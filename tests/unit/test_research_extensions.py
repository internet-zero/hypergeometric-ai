"""Scientific-integrity & Phase 1-3 unit tests for Hypergeometric."""

from __future__ import annotations

import json
from pathlib import Path

from hypergeometric.eval.benchmark import build_configswap_bench, evaluate_system_seed
from hypergeometric.repair import (
    LedgerEntry,
    apply_config_edits,
    build_migration_certificate,
    generate_repair_variants,
    select_best_repair,
)
from hypergeometric.schemas import Rule
from hypergeometric.static_analysis import (
    build_twin_cluster_arms,
    detect_conflicts,
    detect_twins,
)
from hypergeometric.stats import (
    benjamini_hochberg,
    binomial_miss_prob,
    clopper_pearson_upper,
    holm_bonferroni,
    hypergeometric_miss_prob,
    min_probes_binomial,
    min_probes_hypergeometric,
    rule_of_three_bound,
)


def test_hypergeometric_strictly_dominates_binomial():
    # For N=100, K=10 (p=0.10), sampling without replacement is strictly more informative
    for n in (10, 30, 60, 84):
        hg = hypergeometric_miss_prob(100, 10, n)
        bn = binomial_miss_prob(0.10, n)
        assert hg < bn
    # Specific design claim from DESIGN.md: N=100, K=10, n=84 -> ~4.6e-10
    assert hypergeometric_miss_prob(100, 10, 84) < 1e-9
    assert min_probes_hypergeometric(100, 10, 1e-9) == 84
    assert min_probes_binomial(0.10, 1e-9) == 197


def test_clopper_pearson_and_rule_of_three():
    # 0 failures in 200 probes -> 95% upper violation bound <= 1.5%
    cp_200 = clopper_pearson_upper(0, 200, alpha=0.05)
    assert abs(cp_200 - rule_of_three_bound(200)) < 0.001
    assert cp_200 < 0.015
    # Monotonicity in failure count
    assert (
        clopper_pearson_upper(0, 50) < clopper_pearson_upper(2, 50) < clopper_pearson_upper(10, 50)
    )


def test_holm_bonferroni_and_bh_properties():
    ps = [0.001, 0.01, 0.04, 0.20]
    holm = holm_bonferroni(ps)
    bh = benjamini_hochberg(ps)
    assert len(holm) == len(ps)
    assert len(bh) == len(ps)
    # Holm is always >= BH >= raw p
    for raw, h, q in zip(ps, holm, bh, strict=True):
        assert raw <= q + 1e-12
        assert q <= h + 1e-12
        assert h <= 1.0


def test_twin_detection_and_joint_ablation():
    r1 = Rule(
        id="R1",
        text='- Always respond with valid JSON containing "answer" and "sources".',
        checker={"kind": "json_object", "required_keys": ["answer", "sources"]},
        source="prompt",
    )
    r2 = Rule(
        id="R2",
        text='- Format output as valid JSON with "answer" and "sources" keys.',
        checker={"kind": "json_object", "required_keys": ["answer", "sources"]},
        source="skill:reporting",
    )
    r3 = Rule(
        id="R3",
        text='- Keep the "answer" field under 150 words.',
        checker={"kind": "word_limit", "json_field": "answer", "max_words": 150},
        source="prompt",
    )
    clusters = detect_twins([r1, r2, r3])
    assert len(clusters) == 1
    assert set(clusters[0].rule_ids) == {"R1", "R2"}

    prompt = f"Base\n{r1.text}\n{r3.text}\n"
    skills = {"reporting": f"Skill header\n{r2.text}\n"}
    arms = build_twin_cluster_arms(clusters[0], {"R1": r1, "R2": r2, "R3": r3}, prompt, [], skills)
    assert r1.text in arms.prompt_with and r2.text in arms.prompt_with
    assert r1.text not in arms.prompt_without and r2.text not in arms.prompt_without
    assert r3.text in arms.prompt_without


def test_conflict_detection():
    a = Rule(
        id="A",
        text="- Always include SQL query in answer.",
        checker={"kind": "regex_must", "json_field": "answer", "pattern": "SELECT"},
    )
    b = Rule(
        id="B",
        text="- Never include SQL query in answer.",
        checker={"kind": "regex_must_not", "json_field": "answer", "pattern": "SELECT"},
    )
    conflicts = detect_conflicts([a, b])
    assert len(conflicts) == 1
    assert {conflicts[0].rule_a, conflicts[0].rule_b} == {"A", "B"}


def test_repair_funnel_and_certificate():
    rule = Rule(
        id="R3",
        text='- Keep the "answer" field under 150 words.',
        checker={"kind": "word_limit", "json_field": "answer", "max_words": 150},
    )
    variants = generate_repair_variants(rule)
    assert len(variants) >= 4
    before = [True] * 12 + [False] * 8  # 60%

    def fake_eval(cand):
        if cand.strategy == "budget_anchored":
            return [True] * 19 + [False] * 1  # 95%
        return [True] * 14 + [False] * 6

    outcome = select_best_repair(rule, before, fake_eval, threshold=0.80)
    assert outcome.certified
    assert outcome.selected_strategy == "budget_anchored"
    assert outcome.after_stats.rate == 0.95

    ported = apply_config_edits(
        f"Header\n{rule.text}\nFooter\n",
        deletes=set(),
        rewrites={"R3": outcome.selected_text or ""},
        rules_by_id={"R3": rule},
    )
    assert rule.text not in ported
    assert outcome.selected_text in ported

    cert = build_migration_certificate(
        model_a="A",
        model_b="B",
        threshold=0.80,
        controls_passed=True,
        smoke_passed=True,
        per_rule_stats={"R3": {"final_passed": 19, "final_total": 20, "mcnemar_p": 0.01}},
        ledger=[LedgerEntry("R3", "prompt", "REWRITE", rule.text, outcome.selected_text, {})],
    )
    assert cert.certified
    assert cert.max_violation_upper_bound < 0.25


def test_configswap_bench_invariants():
    rules = build_configswap_bench()
    assert len(rules) == 120
    full = evaluate_system_seed("Hypergeometric (Full)", rules, seed=11, n_probes=50)
    no_twin = evaluate_system_seed("Hypergeometric (No-Twin)", rules, seed=11, n_probes=50)
    read_only = evaluate_system_seed("LLM-Read-Only", rules, seed=11, n_probes=50)
    assert full["twin_false_delete"] == 0.0
    assert no_twin["twin_false_delete"] > 80.0
    assert full["post_compliance"] > no_twin["post_compliance"]
    assert full["post_compliance"] > read_only["post_compliance"]


def test_committed_benchmark_json_matches_tables_if_present():
    bench_json = Path("results/benchmark_summary.json")
    tab_main = Path("paper/tables/tab_main_benchmark.tex")
    if bench_json.is_file() and tab_main.is_file():
        data = json.loads(bench_json.read_text())
        tex = tab_main.read_text()
        full_acc = f"{data['systems']['Hypergeometric (Full)']['verdict_acc_mean']:.1f}"
        assert full_acc in tex
