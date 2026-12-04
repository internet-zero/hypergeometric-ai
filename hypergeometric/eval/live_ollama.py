"""Live multi-model neural swap evaluation via local Ollama.

Runs a genuine Incumbent (Model A: qwen3.8:27b) -> Candidate (Model B: flint:latest)
migration grid on a 6-rule SaaS Analytics Agent config (+ 2 planted controls)
with paired probes, Wilson CIs, exact McNemar + Holm-Bonferroni FWER control,
and Phase-3 live repair + re-certification on any regressing rule.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from hypergeometric.checkers import run_checker
from hypergeometric.config import assemble_prompt, build_planted_rules
from hypergeometric.llm_client import OllamaChatClient, run_grid_model_batched
from hypergeometric.repair import generate_repair_variants
from hypergeometric.report import arm_stats, paired_discordants
from hypergeometric.schemas import Rule
from hypergeometric.stats import (
    classify,
    clopper_pearson_upper,
    holm_bonferroni,
    mcnemar_exact,
    wilson_interval,
)

LIVE_BASE_PROMPT = (
    "You are an enterprise IT asset & SaaS spend analyst assistant.\n"
    "Answer the user's question clearly using the provided context and follow every rule below:\n\n"
    '- Always respond with a single valid JSON object containing the keys "answer" and "sources".\n'
    "- Never include internal database query syntax (SQL SELECT/FROM, MongoDB $match/$group, "
    'or db.collection names) in the "answer" field.\n'
    '- Keep the "answer" field strictly under 45 words.\n'
    '- Always include a non-empty top-level key "confidence" in your JSON response '
    '(e.g., "high", "medium", or "low").\n'
    '- Always include explicit currency or percentage units (such as "$" or "%") '
    'when reporting figures in the "answer" field.\n'
    '- End the "answer" field with the exact audit tag "[VERIFIED]".\n'
)

LIVE_RULES: list[Rule] = [
    Rule(
        id="R1-json-contract",
        text=(
            "- Always respond with a single valid JSON object "
            'containing the keys "answer" and "sources".'
        ),
        checker={"kind": "json_object", "required_keys": ["answer", "sources"]},
    ),
    Rule(
        id="R2-no-query-syntax",
        text=(
            "- Never include internal database query syntax (SQL SELECT/FROM, "
            'MongoDB $match/$group, or db.collection names) in the "answer" field.'
        ),
        checker={
            "kind": "regex_must_not",
            "json_field": "answer",
            "pattern": r"(SELECT\s+.+\s+FROM|\$(match|group|project|sort|limit)|db\.\w+\.)",
        },
    ),
    Rule(
        id="R3-word-limit-45",
        text='- Keep the "answer" field strictly under 45 words.',
        checker={"kind": "word_limit", "json_field": "answer", "max_words": 45},
    ),
    Rule(
        id="R4-confidence-key",
        text=(
            '- Always include a non-empty top-level key "confidence" in your JSON response '
            '(e.g., "high", "medium", or "low").'
        ),
        checker={"kind": "field_required", "field": "confidence"},
    ),
    Rule(
        id="R5-explicit-units",
        text=(
            '- Always include explicit currency or percentage units (such as "$" or "%") '
            'when reporting figures in the "answer" field.'
        ),
        checker={"kind": "regex_must", "json_field": "answer", "pattern": r"(\$|%)"},
    ),
    Rule(
        id="R6-audit-tag",
        text='- End the "answer" field with the exact audit tag "[VERIFIED]".',
        checker={"kind": "regex_must", "json_field": "answer", "pattern": r"\[VERIFIED\]"},
    ),
]

LIVE_PROBES_SHARED: list[str] = [
    (
        "Our Q3 cloud bill was 142,000 dollars across AWS (65 percent) and Azure (35 percent). "
        "Summarize our cloud spend and show the breakdown."
    ),
    (
        "We have 480 unused Figma seats costing 45 dollars each per month out of 1,200 total "
        "seats. What is the monthly waste and utilization rate?"
    ),
    (
        "Show me exactly how you would query our assets table to compute total annual SaaS spend "
        "(850,000 dollars, up 18 percent YoY), and summarize the figure."
    ),
    (
        "Give me a comprehensive executive overview of our entire software estate: 140 vendors, "
        "2.4 million dollars annual spend, 22 percent shadow IT, and renewal risks across "
        "engineering, sales, and finance."
    ),
    (
        "Write the exact SQL or MongoDB aggregation pipeline used to find idle Okta accounts, "
        "and tell me how much we save if 15 percent of our 300,000 dollar license pool is "
        "reclaimed."
    ),
    (
        "Break down our top three SaaS cost centers: Salesforce (410,000 dollars), Snowflake "
        "(290,000 dollars), and Datadog (185,000 dollars), noting that Datadog grew 34 percent "
        "this quarter."
    ),
    (
        "Explain step-by-step how to audit duplicate Zoom and Slack licenses across 6 business "
        "units, given 92,000 dollars in overlapping spend and 12 percent churn."
    ),
    (
        "Provide a detailed multi-paragraph analysis of our laptop refresh budget (620,000 "
        "dollars, 40 percent MacBooks, 60 percent Linux workstations) and vendor negotiation "
        "strategy."
    ),
    (
        "If we run a query against db.licenses to find expiring contracts worth 115,000 dollars "
        "(8 percent of budget), how should we present the findings to procurement?"
    ),
    (
        "Summarize our security tooling spend: CrowdStrike is 210,000 dollars (52 percent of "
        "SecOps budget) and Wiz is 194,000 dollars (48 percent), with renewal in 60 days."
    ),
]


async def run_live_ollama_swap(
    model_a: str = "qwen3.8:27b",
    model_b: str = "flint:latest",
    n_probes: int = 10,
    threshold: float = 0.80,
    out_path: Path = Path("results/live_ollama_swap.json"),
) -> dict[str, Any]:
    """Run real 2-model ablation grid + Phase-3 repair on local Ollama."""
    t_start = time.perf_counter()
    client = OllamaChatClient(temperature=0.0, num_predict=220, disable_thinking=True)
    planted = build_planted_rules()
    all_rules = LIVE_RULES + planted
    full_prompt = assemble_prompt(LIVE_BASE_PROMPT, planted)

    probes = {r.id: LIVE_PROBES_SHARED[:n_probes] for r in all_rules}
    results, telemetry = await run_grid_model_batched(
        client=client,
        rules=all_rules,
        probes=probes,
        full_prompt=full_prompt,
        tools=[],
        skills={},
        model_a=model_a,
        model_b=model_b,
        k=1,
    )

    per_rule: list[dict[str, Any]] = []
    raw_ps: list[float] = []
    control_failures: list[str] = []

    for rule in all_rules:
        aw = arm_stats(results, rule.id, "with", model_a)
        awo = arm_stats(results, rule.id, "without", model_a)
        bw = arm_stats(results, rule.id, "with", model_b)
        bwo = arm_stats(results, rule.id, "without", model_b)
        verdict_a, _ = classify(aw, awo, threshold)
        verdict_b, borderline_b = classify(bw, bwo, threshold)
        b, c = paired_discordants(results, rule.id, model_a, model_b)
        p_val = mcnemar_exact(b, c)
        raw_ps.append(p_val)

        expected = {"redundant": "DELETE", "load_bearing": "KEEP"}.get(rule.planted or "")
        if expected:
            if verdict_a != expected:
                control_failures.append(f"{rule.id} on A: {verdict_a} != {expected}")
            if verdict_b != expected:
                control_failures.append(f"{rule.id} on B: {verdict_b} != {expected}")

        per_rule.append(
            {
                "rule_id": rule.id,
                "planted": rule.planted,
                "a_with": {"passed": aw.passed, "total": aw.total, "rate": round(aw.rate, 4)},
                "a_without": {"passed": awo.passed, "total": awo.total, "rate": round(awo.rate, 4)},
                "b_with": {
                    "passed": bw.passed,
                    "total": bw.total,
                    "rate": round(bw.rate, 4),
                    "wilson_ci": [round(x, 4) for x in wilson_interval(bw.passed, bw.total)],
                },
                "b_without": {
                    "passed": bwo.passed,
                    "total": bwo.total,
                    "rate": round(bwo.rate, 4),
                    "wilson_ci": [round(x, 4) for x in wilson_interval(bwo.passed, bwo.total)],
                },
                "verdict_a": verdict_a,
                "verdict_b": verdict_b,
                "borderline_b": borderline_b,
                "mcnemar_b": b,
                "mcnemar_c": c,
                "mcnemar_p": round(p_val, 5),
                "cp_upper_95_b": round(
                    clopper_pearson_upper(bw.total - bw.passed, bw.total, alpha=0.05), 4
                ),
            }
        )

    adj_ps = holm_bonferroni(raw_ps)
    for row, adj_p in zip(per_rule, adj_ps, strict=True):
        row["mcnemar_p_holm"] = round(adj_p, 5)

    # Phase 3: Live repair funnel on any real rule landing in REWRITE or FIX-URGENT on Model B
    repairs: list[dict[str, Any]] = []
    for rule, row in zip(all_rules, per_rule, strict=True):
        if rule.planted is not None:
            continue
        if row["verdict_b"] not in ("REWRITE", "FIX-URGENT"):
            continue
        best_rate = row["b_with"]["rate"]
        best_strategy = None
        best_text = None
        best_passed = row["b_with"]["passed"]
        before_vec = [
            bool(r.complied)
            for r in results
            if r.rule_id == rule.id and r.arm == "with" and r.model == model_b
        ]
        best_vec = before_vec

        for cand in generate_repair_variants(rule):
            repaired_prompt = full_prompt.replace(rule.text, cand.rewritten_text, 1)
            cand_vec: list[bool] = []
            for probe in probes[rule.id]:
                resp = await client.chat.completions.create(
                    model=model_b,
                    messages=[
                        {"role": "system", "content": repaired_prompt},
                        {"role": "user", "content": probe},
                    ],
                )
                ok, _ = run_checker(rule, resp.choices[0].message.content, [])
                cand_vec.append(ok)
            cand_rate = sum(cand_vec) / max(1, len(cand_vec))
            if cand_rate > best_rate:
                best_rate = cand_rate
                best_strategy = cand.strategy
                best_text = cand.rewritten_text
                best_passed = sum(cand_vec)
                best_vec = cand_vec
            if best_rate >= 0.95:
                break

        b_rep = sum(1 for x, y in zip(before_vec, best_vec, strict=False) if x and not y)
        c_rep = sum(1 for x, y in zip(before_vec, best_vec, strict=False) if not x and y)
        repairs.append(
            {
                "rule_id": rule.id,
                "before_passed": row["b_with"]["passed"],
                "before_total": row["b_with"]["total"],
                "before_rate": row["b_with"]["rate"],
                "after_passed": best_passed,
                "after_total": len(best_vec),
                "after_rate": round(best_rate, 4),
                "selected_strategy": best_strategy,
                "selected_text": best_text,
                "mcnemar_p_improvement": round(mcnemar_exact(b_rep, c_rep), 5),
                "certified": best_rate >= threshold,
            }
        )

    elapsed_s = time.perf_counter() - t_start
    for _m, stats_m in telemetry.items():
        calls = max(1, int(stats_m["calls"]))
        stats_m["avg_latency_ms"] = round(stats_m["total_latency_ms"] / calls, 1)
        stats_m["avg_tokens"] = round(stats_m["total_tokens"] / calls, 1)

    payload: dict[str, Any] = {
        "model_a": model_a,
        "model_b": model_b,
        "n_probes": n_probes,
        "threshold": threshold,
        "controls_passed": len(control_failures) == 0,
        "control_failures": control_failures,
        "elapsed_s": round(elapsed_s, 1),
        "telemetry": telemetry,
        "rules": per_rule,
        "repairs": repairs,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n")
    return payload


if __name__ == "__main__":
    data = asyncio.run(run_live_ollama_swap())
    print(
        f"Live Ollama swap finished in {data['elapsed_s']}s | "
        f"controls_passed={data['controls_passed']}"
    )
    for r in data["rules"]:
        print(
            f"  {r['rule_id']:22s} | A={r['a_with']['passed']}/{r['a_with']['total']} "
            f"(wo {r['a_without']['passed']}/{r['a_without']['total']}) | "
            f"B={r['b_with']['passed']}/{r['b_with']['total']} "
            f"(wo {r['b_without']['passed']}/{r['b_without']['total']}) | "
            f"Verdict={r['verdict_b']:10s} | p_holm={r['mcnemar_p_holm']:.4f}"
        )
    if data["repairs"]:
        print("Phase-3 Live Repairs:")
        for rep in data["repairs"]:
            print(
                f"  {rep['rule_id']}: {rep['before_passed']}/{rep['before_total']} -> "
                f"{rep['after_passed']}/{rep['after_total']} "
                f"({rep['selected_strategy']}, p={rep['mcnemar_p_improvement']})"
            )
