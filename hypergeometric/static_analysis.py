"""Phase 1b (REPRESENT): Static twin-cluster and conflict detection.

Detects near-duplicate rules (twins) and opposing-polarity directives
(conflicts) BEFORE execution, without mutating the config (Law 4: detect early,
edit late). Twin clusters are ablated jointly during Phase 2 so a surviving
copy cannot mask the ablated rule's marginal behavioral effect.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from hypergeometric.config import placebo_ablate
from hypergeometric.schemas import Arms, Rule

_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "in",
        "of",
        "to",
        "for",
        "with",
        "and",
        "or",
        "is",
        "be",
        "always",
        "never",
        "must",
        "should",
        "do",
        "not",
        "your",
        "field",
        "response",
        "output",
    }
)


@dataclass(frozen=True)
class TwinCluster:
    cluster_id: str
    rule_ids: tuple[str, ...]
    similarity: float
    reason: str


@dataclass(frozen=True)
class ConflictPair:
    rule_a: str
    rule_b: str
    reason: str


def _content_tokens(text: str) -> set[str]:
    tokens = set(re.findall(r"[a-z0-9_]+", text.lower()))
    return {t for t in tokens if len(t) > 1 and t not in _STOPWORDS}


def _checker_signature(rule: Rule) -> tuple[str, str]:
    kind = str(rule.checker.get("kind", ""))
    target = str(
        rule.checker.get("json_field")
        or rule.checker.get("field")
        or rule.checker.get("tool")
        or ",".join(sorted(rule.checker.get("required_keys", [])))
        or ""
    )
    return kind, target


def rule_similarity(a: Rule, b: Rule) -> tuple[float, str]:
    """Compute structural + lexical similarity between two rules in [0, 1]."""
    sig_a = _checker_signature(a)
    sig_b = _checker_signature(b)
    toks_a = _content_tokens(a.text)
    toks_b = _content_tokens(b.text)
    union = toks_a | toks_b
    jaccard = len(toks_a & toks_b) / len(union) if union else 0.0

    # Same checker kind + same target field/tool is strong twin evidence
    if sig_a[0] == sig_b[0] and sig_a[1] and sig_a[1] == sig_b[1]:
        # Check whether patterns / values actually match (not conflicting)
        if sig_a[0] == "field_equals" and a.checker.get("value") != b.checker.get("value"):
            return 0.0, "opposing_field_values"
        if sig_a[0] == "word_limit":
            wa = float(a.checker.get("max_words", 0))
            wb = float(b.checker.get("max_words", 0))
            if max(wa, wb) > 0 and min(wa, wb) / max(wa, wb) >= 0.75:
                return max(0.85, jaccard), "same_word_limit_target"
        return max(0.80, jaccard), "same_checker_and_target"

    if sig_a[0] == sig_b[0] and sig_a[0] == "json_object":
        ka = set(a.checker.get("required_keys", []))
        kb = set(b.checker.get("required_keys", []))
        if ka and kb and len(ka & kb) / len(ka | kb) >= 0.5:
            return max(0.80, jaccard), "overlapping_json_contract"

    return jaccard, "lexical_overlap"


def detect_twins(
    rules: Sequence[Rule],
    similarity_threshold: float = 0.45,
) -> list[TwinCluster]:
    """Group non-planted rules into connected twin clusters."""
    real_rules = [r for r in rules if r.planted is None]
    n = len(real_rules)
    parent = list(range(n))
    edge_info: dict[tuple[int, int], tuple[float, str]] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for i in range(n):
        for j in range(i + 1, n):
            sim, reason = rule_similarity(real_rules[i], real_rules[j])
            if sim >= similarity_threshold:
                union(i, j)
                edge_info[(i, j)] = (sim, reason)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    clusters: list[TwinCluster] = []
    cid = 1
    for members in groups.values():
        if len(members) < 2:
            continue
        sims = [
            edge_info[(min(a, b), max(a, b))]
            for idx_a, a in enumerate(members)
            for b in members[idx_a + 1 :]
            if (min(a, b), max(a, b)) in edge_info
        ]
        max_sim = max(s for s, _ in sims)
        reason = sims[0][1]
        clusters.append(
            TwinCluster(
                cluster_id=f"TWIN-{cid}",
                rule_ids=tuple(real_rules[i].id for i in members),
                similarity=round(max_sim, 3),
                reason=reason,
            )
        )
        cid += 1
    return clusters


def detect_conflicts(rules: Sequence[Rule]) -> list[ConflictPair]:
    """Detect static opposing-polarity directives before execution."""
    real_rules = [r for r in rules if r.planted is None]
    conflicts: list[ConflictPair] = []
    for i in range(len(real_rules)):
        for j in range(i + 1, len(real_rules)):
            a, b = real_rules[i], real_rules[j]
            ka, kb = a.checker.get("kind"), b.checker.get("kind")
            if {ka, kb} == {"regex_must", "regex_must_not"}:
                fa = a.checker.get("json_field", "")
                fb = b.checker.get("json_field", "")
                if fa == fb:
                    pa = str(a.checker.get("pattern", ""))
                    pb = str(b.checker.get("pattern", ""))
                    if pa == pb or (pa and pa in pb) or (pb and pb in pa):
                        conflicts.append(
                            ConflictPair(a.id, b.id, f"opposing regex polarity on field '{fa}'")
                        )
            elif ka == kb == "field_equals":
                if a.checker.get("field") == b.checker.get("field") and a.checker.get(
                    "value"
                ) != b.checker.get("value"):
                    conflicts.append(
                        ConflictPair(
                            a.id,
                            b.id,
                            f"incompatible field_equals on '{a.checker.get('field')}'",
                        )
                    )
            elif {ka, kb} == {"tool_called", "tool_not_called"}:
                if a.checker.get("tool") == b.checker.get("tool"):
                    conflicts.append(
                        ConflictPair(
                            a.id,
                            b.id,
                            f"opposing tool invocation constraints on '{a.checker.get('tool')}'",
                        )
                    )
    return conflicts


def build_twin_cluster_arms(
    cluster: TwinCluster,
    rules_by_id: dict[str, Rule],
    full_prompt: str,
    tools: list[dict],
    skills: dict[str, str],
) -> Arms:
    """Ablate ALL rules in a twin cluster jointly across their respective surfaces."""
    prompt_with = full_prompt
    prompt_without = full_prompt
    tools_with = list(tools)
    tools_without = [dict(t) for t in tools]
    loaded_skills: dict[str, str] = {}
    loaded_skills_without: dict[str, str] = {}

    cluster_rules = [rules_by_id[rid] for rid in cluster.rule_ids]
    any_tools = any(r.tools_enabled for r in cluster_rules)

    for rule in cluster_rules:
        if rule.source == "prompt":
            prompt_without = placebo_ablate(prompt_without, rule.text)
        elif rule.source.startswith("skill:"):
            sname = rule.source.split(":", 1)[1]
            if sname not in skills:
                raise ValueError(f"rule {rule.id}: unknown skill '{sname}'")
            if sname not in loaded_skills:
                loaded_skills[sname] = skills[sname]
                loaded_skills_without[sname] = skills[sname]
            loaded_skills_without[sname] = placebo_ablate(loaded_skills_without[sname], rule.text)
        elif rule.source.startswith("tool:"):
            tname = rule.source.split(":", 1)[1]
            any_tools = True
            for t in tools_without:
                if t["name"] == tname:
                    t["description"] = placebo_ablate(t.get("description", ""), rule.text)

    for sname in sorted(loaded_skills):
        header = f"\n\n## Skill: {sname} (loaded)\n\n"
        prompt_with += header + loaded_skills[sname]
        prompt_without += header + loaded_skills_without[sname]

    tw = tuple(tools_with) if any_tools else ()
    two = tuple(tools_without) if any_tools else ()
    return Arms(prompt_with, prompt_without, tw, two)
