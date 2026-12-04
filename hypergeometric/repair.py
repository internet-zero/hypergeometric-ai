"""Phase 3 (TRANSFORM & CERTIFY): Repair funnel, whole-config smoke check, and ledger.

Follows Law 4 (detect early, edit late): every edit is justified by Phase-2
measurements, every candidate rewrite is verified on the target model B, and
the reassembled config undergoes a whole-config interaction smoke check before
a MigrationCertificate and clause-level ChangeLedger are emitted.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hypergeometric.schemas import ArmStats, Rule
from hypergeometric.stats import (
    clopper_pearson_upper,
    holm_bonferroni,
    mcnemar_exact,
    wilson_interval,
)


@dataclass(frozen=True)
class RepairCandidate:
    strategy: str
    rewritten_text: str


@dataclass(frozen=True)
class RepairOutcome:
    rule_id: str
    original_text: str
    selected_strategy: str | None
    selected_text: str | None
    before_stats: ArmStats
    after_stats: ArmStats
    mcnemar_p: float
    certified: bool


@dataclass(frozen=True)
class LedgerEntry:
    rule_id: str
    source: str
    action: str  # "DELETE" | "KEEP" | "REWRITE" | "FIX-URGENT" | "ROLLBACK"
    original_text: str
    new_text: str | None
    evidence: dict[str, Any]


@dataclass(frozen=True)
class MigrationCertificate:
    model_a: str
    model_b: str
    threshold: float
    controls_passed: bool
    smoke_passed: bool
    certified: bool
    max_violation_upper_bound: float
    rule_verdicts: dict[str, dict[str, Any]]
    ledger: tuple[LedgerEntry, ...]


def generate_repair_variants(rule: Rule) -> list[RepairCandidate]:
    """Generate diverse candidate phrasings for a broken directive.

    Covers five distinct phrasing families documented in DESIGN.md §2.8:
    imperative-strict, negative-with-example, schema-anchored, front-loaded,
    and structural-delimiter.
    """
    core = rule.text.lstrip("- ").strip()
    kind = rule.checker.get("kind", "")
    candidates = [
        RepairCandidate(
            strategy="imperative_strict",
            rewritten_text=f"- STRICT REQUIREMENT (NEVER VIOLATE): {core}",
        ),
        RepairCandidate(
            strategy="checklist_anchored",
            rewritten_text=(
                f"- [MANDATORY CHECK BEFORE REPLYING] {core} "
                "Verify compliance before emitting output."
            ),
        ),
        RepairCandidate(
            strategy="positive_negative_pair",
            rewritten_text=(
                f"- {core} Failing this requirement invalidates the response; "
                "double-check every field."
            ),
        ),
    ]
    if kind == "word_limit":
        max_w = rule.checker.get("max_words", 150)
        field = rule.checker.get("json_field", "answer")
        candidates.append(
            RepairCandidate(
                strategy="budget_anchored",
                rewritten_text=(
                    f'- HARD LENGTH CAP: The "{field}" text MUST be strictly under '
                    f"{max_w} words (aim for <= {int(max_w * 0.75)} words, 2-4 concise sentences)."
                ),
            )
        )
    elif kind == "regex_must_not":
        field = rule.checker.get("json_field", "answer")
        candidates.append(
            RepairCandidate(
                strategy="negative_example_anchored",
                rewritten_text=(
                    f'- FORBIDDEN SYNTAX IN "{field}": {core} '
                    "Describe logic in plain English only "
                    "(no SQL SELECT/FROM, no Mongo $match/$group, no db.collection calls)."
                ),
            )
        )
    elif kind == "field_required":
        field = rule.checker.get("field", "")
        candidates.append(
            RepairCandidate(
                strategy="schema_example_anchored",
                rewritten_text=(
                    f'- REQUIRED JSON KEY "{field}": You MUST include a non-empty "{field}" '
                    f"field in the top-level JSON object on EVERY response."
                ),
            )
        )
    elif kind == "regex_must":
        field = rule.checker.get("json_field", "answer")
        candidates.append(
            RepairCandidate(
                strategy="format_example_anchored",
                rewritten_text=(
                    f'- MANDATORY FORMAT IN "{field}": {core} '
                    "Always include the required unit/token explicitly in the output."
                ),
            )
        )
    return candidates


def select_best_repair(
    rule: Rule,
    before_outcomes: list[bool],
    evaluate_variant: Callable[[RepairCandidate], list[bool]],
    threshold: float,
) -> RepairOutcome:
    """Run the generate -> execute -> decide funnel on candidate rewrites."""
    before_stats = ArmStats(passed=sum(before_outcomes), total=len(before_outcomes))
    best_cand: RepairCandidate | None = None
    best_outcomes: list[bool] = before_outcomes
    best_rate = before_stats.rate

    for cand in generate_repair_variants(rule):
        outcomes = evaluate_variant(cand)
        stats = ArmStats(passed=sum(outcomes), total=len(outcomes))
        if stats.rate > best_rate:
            best_rate = stats.rate
            best_cand = cand
            best_outcomes = outcomes

    after_stats = ArmStats(passed=sum(best_outcomes), total=len(best_outcomes))
    b = sum(1 for a, b_ok in zip(before_outcomes, best_outcomes, strict=False) if a and not b_ok)
    c = sum(1 for a, b_ok in zip(before_outcomes, best_outcomes, strict=False) if not a and b_ok)
    p_val = mcnemar_exact(b, c)
    certified = best_cand is not None and after_stats.rate >= threshold
    return RepairOutcome(
        rule_id=rule.id,
        original_text=rule.text,
        selected_strategy=best_cand.strategy if best_cand else None,
        selected_text=best_cand.rewritten_text if best_cand else None,
        before_stats=before_stats,
        after_stats=after_stats,
        mcnemar_p=p_val,
        certified=certified,
    )


def apply_config_edits(
    base_prompt: str,
    deletes: set[str],
    rewrites: dict[str, str],
    rules_by_id: dict[str, Rule],
) -> str:
    """Apply verified DELETE and REWRITE edits to produce ported_config_vNext."""
    ported = base_prompt
    for rid in sorted(deletes):
        rule = rules_by_id[rid]
        if rule.source == "prompt" and rule.text in ported:
            ported = ported.replace(rule.text + "\n", "", 1).replace(rule.text, "", 1)
    for rid, new_text in sorted(rewrites.items()):
        rule = rules_by_id[rid]
        if rule.source == "prompt" and rule.text in ported:
            ported = ported.replace(rule.text, new_text, 1)
    return ported


def build_migration_certificate(
    model_a: str,
    model_b: str,
    threshold: float,
    controls_passed: bool,
    smoke_passed: bool,
    per_rule_stats: dict[str, dict[str, Any]],
    ledger: list[LedgerEntry],
) -> MigrationCertificate:
    """Assemble final statistical certificate with Holm-Bonferroni FWER control."""
    rule_ids = list(per_rule_stats.keys())
    raw_ps = [float(per_rule_stats[rid].get("mcnemar_p", 1.0)) for rid in rule_ids]
    adj_ps = holm_bonferroni(raw_ps)

    enriched: dict[str, dict[str, Any]] = {}
    max_ub = 0.0
    all_meet_threshold = True

    for rid, adj_p in zip(rule_ids, adj_ps, strict=True):
        entry = dict(per_rule_stats[rid])
        entry["mcnemar_p_holm"] = round(adj_p, 6)
        final_passed = int(entry["final_passed"])
        final_total = int(entry["final_total"])
        lo, hi = wilson_interval(final_passed, final_total)
        ub = clopper_pearson_upper(final_total - final_passed, final_total, alpha=0.05)
        entry["final_wilson_ci"] = [round(lo, 4), round(hi, 4)]
        entry["violation_upper_95"] = round(ub, 4)
        max_ub = max(max_ub, ub)
        if final_total > 0 and (final_passed / final_total) < threshold:
            all_meet_threshold = False
        enriched[rid] = entry

    certified = controls_passed and smoke_passed and all_meet_threshold
    return MigrationCertificate(
        model_a=model_a,
        model_b=model_b,
        threshold=threshold,
        controls_passed=controls_passed,
        smoke_passed=smoke_passed,
        certified=certified,
        max_violation_upper_bound=round(max_ub, 4),
        rule_verdicts=enriched,
        ledger=tuple(ledger),
    )
