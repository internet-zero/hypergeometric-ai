"""Zero-dependency stdlib HTTP client for local Ollama inference.

Exposes the exact async `client.chat.completions.create(...)` surface expected
by `hypergeometric.grid.run_cell`, plus model-batched grid execution so local
Ollama never thrashes between two large models mid-run.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

from hypergeometric.checkers import run_checker
from hypergeometric.config import build_arms
from hypergeometric.schemas import Rule, RunResult


@dataclass
class _FunctionCall:
    name: str
    arguments: str


@dataclass
class _ToolCall:
    function: _FunctionCall


@dataclass
class _Message:
    content: str
    tool_calls: list[_ToolCall]


@dataclass
class _Choice:
    message: _Message


@dataclass
class _CompletionResponse:
    choices: list[_Choice]
    latency_ms: float = 0.0
    eval_tokens: int = 0


class _OllamaCompletions:
    def __init__(
        self,
        base_url: str,
        timeout_s: float,
        temperature: float,
        num_predict: int,
        disable_thinking: bool,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._temperature = temperature
        self._num_predict = num_predict
        self._disable_thinking = disable_thinking

    def _call_sync(self, **kwargs: Any) -> _CompletionResponse:
        model = kwargs["model"]
        messages = kwargs["messages"]
        max_tokens = min(
            int(kwargs.get("max_completion_tokens", self._num_predict)), self._num_predict
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": self._temperature,
                "num_predict": max_tokens,
            },
        }
        if self._disable_thinking:
            payload["think"] = False
        if kwargs.get("tools"):
            payload["tools"] = kwargs["tools"]

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/api/chat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        latency_ms = (time.perf_counter() - t0) * 1000.0

        msg = body.get("message", {})
        content = msg.get("content") or ""
        raw_calls = msg.get("tool_calls") or []
        tool_calls: list[_ToolCall] = []
        for tc in raw_calls:
            fn = tc.get("function", {})
            args = fn.get("arguments", {})
            arg_str = args if isinstance(args, str) else json.dumps(args)
            tool_calls.append(
                _ToolCall(function=_FunctionCall(name=fn.get("name", ""), arguments=arg_str))
            )

        return _CompletionResponse(
            choices=[_Choice(message=_Message(content=content, tool_calls=tool_calls))],
            latency_ms=latency_ms,
            eval_tokens=int(body.get("eval_count", 0)),
        )

    async def create(self, **kwargs: Any) -> _CompletionResponse:
        return await asyncio.to_thread(self._call_sync, **kwargs)


class _OllamaChatNamespace:
    def __init__(self, completions: _OllamaCompletions) -> None:
        self.completions = completions


class OllamaChatClient:
    """Async OpenAI-compatible wrapper over local Ollama `/api/chat`."""

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        timeout_s: float = 120.0,
        temperature: float = 0.0,
        num_predict: int = 384,
        disable_thinking: bool = True,
    ) -> None:
        self._completions = _OllamaCompletions(
            base_url=base_url,
            timeout_s=timeout_s,
            temperature=temperature,
            num_predict=num_predict,
            disable_thinking=disable_thinking,
        )
        self.chat = _OllamaChatNamespace(self._completions)


async def run_grid_model_batched(
    client: OllamaChatClient,
    rules: list[Rule],
    probes: dict[str, list[str]],
    full_prompt: str,
    tools: list[dict],
    skills: dict[str, str],
    model_a: str,
    model_b: str,
    k: int = 1,
) -> tuple[list[RunResult], dict[str, dict[str, float]]]:
    """Execute all Model A cells first, then Model B cells, avoiding weight thrashing."""
    results: list[RunResult] = []
    telemetry: dict[str, dict[str, float]] = {
        model_a: {"calls": 0, "total_latency_ms": 0.0, "total_tokens": 0},
        model_b: {"calls": 0, "total_latency_ms": 0.0, "total_tokens": 0},
    }

    arms_cache = {rule.id: build_arms(rule, full_prompt, tools, skills) for rule in rules}

    for model in (model_a, model_b):
        for rule in rules:
            arms = arms_cache[rule.id]
            arm_setup = (
                ("with", arms.prompt_with, list(arms.tools_with)),
                ("without", arms.prompt_without, list(arms.tools_without)),
            )
            for idx, probe in enumerate(probes[rule.id]):
                for arm, prompt, arm_tools in arm_setup:
                    for trial in range(k):
                        kwargs: dict[str, Any] = {
                            "model": model,
                            "messages": [
                                {"role": "system", "content": prompt},
                                {"role": "user", "content": probe},
                            ],
                        }
                        if arm_tools:
                            kwargs["tools"] = [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": t["name"],
                                        "description": t.get("description", ""),
                                        "parameters": t.get(
                                            "parameters",
                                            {"type": "object", "properties": {}},
                                        ),
                                    },
                                }
                                for t in arm_tools
                            ]
                        try:
                            resp = await client.chat.completions.create(**kwargs)
                            telemetry[model]["calls"] += 1
                            telemetry[model]["total_latency_ms"] += resp.latency_ms
                            telemetry[model]["total_tokens"] += resp.eval_tokens
                            msg = resp.choices[0].message
                            calls = [
                                {"name": c.function.name, "arguments": c.function.arguments}
                                for c in msg.tool_calls
                            ]
                            ok, detail = run_checker(rule, msg.content, calls)
                            results.append(
                                RunResult(
                                    rule_id=rule.id,
                                    probe_idx=idx,
                                    arm=arm,
                                    model=model,
                                    complied=ok,
                                    detail=detail,
                                    trial=trial,
                                    output=msg.content[:800],
                                    tool_calls=tuple(calls),
                                )
                            )
                        except Exception as exc:  # noqa: BLE001
                            results.append(
                                RunResult(
                                    rule_id=rule.id,
                                    probe_idx=idx,
                                    arm=arm,
                                    model=model,
                                    complied=None,
                                    detail=f"call failed: {exc}",
                                    trial=trial,
                                )
                            )
    return results, telemetry
