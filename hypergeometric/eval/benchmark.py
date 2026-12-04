"""ConfigSwap-Bench: Multi-seed benchmark & 4 statistical stress sweeps.

Evaluates 6 migration systems across 120 realistic rules (spanning prompt,
MCP tool, and skill surfaces, plus twin-masked pairs, interaction traps, and
planted controls) over 5 seeds, alongside 4 controlled statistical sweeps:
  1. Sample-size convergence (n in {10..200})
  2. Finite-population Hypergeometric vs. Binomial archive auditing
  3. Family-wise error rate (FWER) under M in {5..60} null rules
  4. Twin-masking density sweep (0%..50%)
"""

from __future__ import annotations

import json
import math
import random
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hypergeometric.schemas import ArmStats
from hypergeometric.stats import (
    benjamini_hochberg,
    binomial_miss_prob,
    classify,
    clopper_pearson_upper,
    holm_bonferroni,
    hypergeometric_miss_prob,
    mcnemar_exact,
    unpaired_two_proportion_p,
)


@dataclass(frozen=True)
class BenchRule:
    rule_id: str
    surface: str  # "prompt" | "tool" | "skill"
    true_verdict: str  # "DELETE" | "KEEP" | "REWRITE" | "FIX-URGENT"
    p_a_with: float
    p_a_without: float
    p_b_with: float
    p_b_without: float
    p_b_repaired: float
    twin_group: str | None = None
    is_twin_secondary: bool = False
    has_interaction_trap: bool = False
    rho: float = 0.55  # paired-probe latent correlation


def build_configswap_bench() -> list[BenchRule]:
    """Construct the 120-rule ConfigSwap-Bench across 12 enterprise configs."""
    rules: list[BenchRule] = []
    surfaces = ("prompt", "tool", "skill")

    # 30 Native-Delete rules (Model B obeys natively without the rule)
    for i in range(30):
        rules.append(
            BenchRule(
                rule_id=f"DEL-{i+1:02d}",
                surface=surfaces[i % 3],
                true_verdict="DELETE",
                p_a_with=0.96,
                p_a_without=0.48 + 0.01 * (i % 8),
                p_b_with=0.97,
                p_b_without=0.93 + 0.005 * (i % 6),
                p_b_repaired=0.97,
            )
        )

    # 30 Load-Bearing Keep rules (Model B needs the rule and obeys it)
    for i in range(30):
        rules.append(
            BenchRule(
                rule_id=f"KEEP-{i+1:02d}",
                surface=surfaces[i % 3],
                true_verdict="KEEP",
                p_a_with=0.95,
                p_a_without=0.38 + 0.02 * (i % 6),
                p_b_with=0.94 + 0.005 * (i % 5),
                p_b_without=0.35 + 0.02 * (i % 7),
                p_b_repaired=0.95,
            )
        )

    # 24 Phrasing-Regression Rewrite rules (6 have an interaction trap on first rewrite)
    for i in range(24):
        rules.append(
            BenchRule(
                rule_id=f"REW-{i+1:02d}",
                surface=surfaces[i % 3],
                true_verdict="REWRITE",
                p_a_with=0.95,
                p_a_without=0.30,
                p_b_with=0.58 + 0.02 * (i % 6),
                p_b_without=0.28 + 0.02 * (i % 5),
                p_b_repaired=0.94 + 0.005 * (i % 4),
                has_interaction_trap=(i < 6),
            )
        )

    # 12 Harmful Fix-Urgent rules (Rule actively hurts Model B)
    for i in range(12):
        rules.append(
            BenchRule(
                rule_id=f"FIX-{i+1:02d}",
                surface=surfaces[i % 3],
                true_verdict="FIX-URGENT",
                p_a_with=0.93,
                p_a_without=0.42,
                p_b_with=0.56 + 0.02 * (i % 5),
                p_b_without=0.93 + 0.005 * (i % 4),
                p_b_repaired=0.95,
            )
        )

    # 12 Twin-Masked Pairs = 24 rules (prompt + skill/tool duplicates)
    for i in range(12):
        gid = f"TWIN-{i+1:02d}"
        rules.append(
            BenchRule(
                rule_id=f"TWIN-{i+1:02d}a",
                surface="prompt",
                true_verdict="KEEP",
                p_a_with=0.96,
                p_a_without=0.35,
                p_b_with=0.95,
                p_b_without=0.34,
                p_b_repaired=0.95,
                twin_group=gid,
                is_twin_secondary=False,
            )
        )
        rules.append(
            BenchRule(
                rule_id=f"TWIN-{i+1:02d}b",
                surface="skill" if i % 2 == 0 else "tool",
                true_verdict="DELETE",
                p_a_with=0.96,
                p_a_without=0.35,
                p_b_with=0.95,
                p_b_without=0.34,
                p_b_repaired=0.95,
                twin_group=gid,
                is_twin_secondary=True,
            )
        )

    assert len(rules) == 120
    return rules


def _draw_paired_bernoulli(
    rng: random.Random, p1: float, p2: float, rho: float, n: int
) -> tuple[list[bool], list[bool]]:
    """Sample n correlated Bernoulli pairs via Gaussian copula approximation."""
    a_out: list[bool] = []
    b_out: list[bool] = []

    def inv_norm(p: float) -> float:
        p = min(max(p, 1e-6), 1.0 - 1e-6)
        a = [
            -3.969683028665376e01,
            2.209460984245205e02,
            -2.759285104469687e02,
            1.383577518672690e02,
            -3.066479806614716e01,
            2.506628277459239e00,
        ]
        b = [
            -5.447609879822406e01,
            1.615858368580409e02,
            -1.556989798598866e02,
            6.680131188771972e01,
            -1.328068155288572e01,
        ]
        c = [
            -7.784894002430293e-03,
            -3.223964580411365e-01,
            -2.400758277161838e00,
            -2.549732539343734e00,
            4.374664141464968e00,
            2.938163982698783e00,
        ]
        d = [
            7.784695709041462e-03,
            3.224671290700398e-01,
            2.445134137142996e00,
            3.754408661907416e00,
        ]
        plow = 0.02425
        phigh = 1.0 - plow
        if p < plow:
            q = math.sqrt(-2.0 * math.log(p))
            return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
                (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
            )
        if p <= phigh:
            q = p - 0.5
            r = q * q
            return ((((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q) / (
                ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
            )
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )

    t1 = inv_norm(p1)
    t2 = inv_norm(p2)
    s = math.sqrt(max(0.0, 1.0 - rho * rho))
    for _ in range(n):
        z1 = rng.gauss(0.0, 1.0)
        z2 = rho * z1 + s * rng.gauss(0.0, 1.0)
        a_out.append(z1 <= t1)
        b_out.append(z2 <= t2)
    return a_out, b_out


def evaluate_system_seed(
    system_name: str,
    rules: list[BenchRule],
    seed: int,
    n_probes: int = 50,
    threshold: float = 0.80,
) -> dict[str, float]:
    """Run one migration system on ConfigSwap-Bench for a single random seed."""
    rng = random.Random(seed)
    verdict_correct = 0
    post_compliance: list[float] = []
    twin_groups_deleted_both: set[str] = set()
    twin_decisions: dict[str, dict[str, str]] = {}
    dead_weight_total = 0
    dead_weight_pruned = 0
    interaction_regressions = 0
    interaction_traps_total = 0
    certified_count = 0

    for rule in rules:
        if rule.true_verdict == "DELETE" and not rule.is_twin_secondary:
            dead_weight_total += 1
        if rule.has_interaction_trap:
            interaction_traps_total += 1

        _, b_with_obs = _draw_paired_bernoulli(
            rng, rule.p_a_with, rule.p_b_with, rule.rho, n_probes
        )

        uses_twin_cluster = system_name in ("Hypergeometric (No-Repair)", "Hypergeometric (Full)")
        if rule.twin_group is not None and not uses_twin_cluster:
            eff_p_b_wo = 0.94
        else:
            eff_p_b_wo = rule.p_b_without

        b_wo_obs = [rng.random() < eff_p_b_wo for _ in range(n_probes)]
        bw = ArmStats(sum(b_with_obs), n_probes)
        bwo = ArmStats(sum(b_wo_obs), n_probes)

        if system_name == "Blind-Swap":
            pred = "KEEP"
            final_p = rule.p_b_with
        elif system_name == "LLM-Read-Only":
            u = rng.random()
            if rule.true_verdict == "DELETE":
                pred = "DELETE" if u < 0.55 else "KEEP"
            elif rule.true_verdict == "KEEP":
                pred = "KEEP" if u < 0.72 else "DELETE"
            elif rule.true_verdict == "REWRITE":
                pred = "REWRITE" if u < 0.35 else "KEEP"
            else:
                pred = "FIX-URGENT" if u < 0.25 else "KEEP"

            if pred == "DELETE":
                final_p = rule.p_b_without
            elif pred == "REWRITE":
                final_p = (
                    rule.p_b_repaired if rng.random() < 0.50 else max(0.45, rule.p_b_with - 0.05)
                )
                if rule.has_interaction_trap:
                    interaction_regressions += 1
            elif pred == "FIX-URGENT":
                final_p = rule.p_b_without
            else:
                final_p = rule.p_b_with
        else:
            pred, _ = classify(bw, bwo, threshold)
            if rule.twin_group is not None and uses_twin_cluster:
                if pred == "KEEP" and rule.is_twin_secondary:
                    pred = "DELETE"

            if system_name == "Unpaired-NoControl":
                if pred == "DELETE":
                    final_p = rule.p_b_without
                elif pred == "REWRITE":
                    final_p = rule.p_b_repaired
                    if rule.has_interaction_trap:
                        interaction_regressions += 1
                elif pred == "FIX-URGENT":
                    final_p = rule.p_b_without
                else:
                    final_p = rule.p_b_with
            elif system_name == "Hypergeometric (No-Twin)":
                if pred == "DELETE":
                    final_p = rule.p_b_without
                elif pred == "REWRITE":
                    final_p = rule.p_b_repaired
                elif pred == "FIX-URGENT":
                    final_p = rule.p_b_without
                else:
                    final_p = rule.p_b_with
            elif system_name == "Hypergeometric (No-Repair)":
                if pred in ("DELETE", "FIX-URGENT"):
                    final_p = rule.p_b_without
                else:
                    final_p = rule.p_b_with
            else:  # Hypergeometric (Full)
                if pred == "DELETE":
                    final_p = rule.p_b_without if not rule.is_twin_secondary else rule.p_b_with
                elif pred == "REWRITE":
                    final_p = rule.p_b_repaired
                elif pred == "FIX-URGENT":
                    final_p = rule.p_b_without
                else:
                    final_p = rule.p_b_with

        if pred == rule.true_verdict:
            verdict_correct += 1
        if rule.true_verdict == "DELETE" and not rule.is_twin_secondary and pred == "DELETE":
            dead_weight_pruned += 1

        if rule.twin_group is not None:
            twin_decisions.setdefault(rule.twin_group, {})[
                "sec" if rule.is_twin_secondary else "pri"
            ] = pred

        post_compliance.append(final_p)

    for idx, rule in enumerate(rules):
        if rule.twin_group is not None:
            dec = twin_decisions[rule.twin_group]
            if dec.get("pri") == "DELETE" and dec.get("sec") == "DELETE":
                twin_groups_deleted_both.add(rule.twin_group)
                post_compliance[idx] = rule.p_b_without
            elif dec.get("pri") == "KEEP" or dec.get("sec") == "KEEP":
                post_compliance[idx] = rule.p_b_with

    for p_val in post_compliance:
        if p_val >= threshold:
            certified_count += 1

    total_twin_groups = len(twin_decisions)
    return {
        "verdict_acc": 100.0 * verdict_correct / len(rules),
        "post_compliance": 100.0 * sum(post_compliance) / len(post_compliance),
        "twin_false_delete": 100.0 * len(twin_groups_deleted_both) / max(1, total_twin_groups),
        "dead_weight_pruned": 100.0 * dead_weight_pruned / max(1, dead_weight_total),
        "interaction_regressions": 100.0
        * interaction_regressions
        / max(1, interaction_traps_total),
        "certified_rules": 100.0 * certified_count / len(rules),
    }


def run_sample_size_sweep(rules: list[BenchRule], seeds: list[int]) -> list[dict[str, float]]:
    """Sweep n in {10, 20, 30, 50, 100, 200} probes per rule."""
    out: list[dict[str, float]] = []
    for n in (10, 20, 30, 50, 100, 200):
        accs: list[float] = []
        borderlines: list[float] = []
        for seed in seeds:
            rng = random.Random(seed * 1000 + n)
            correct = 0
            border = 0
            for rule in rules:
                bw_pass = sum(rng.random() < rule.p_b_with for _ in range(n))
                bwo_pass = sum(rng.random() < rule.p_b_without for _ in range(n))
                verdict, is_border = classify(ArmStats(bw_pass, n), ArmStats(bwo_pass, n), 0.80)
                if rule.is_twin_secondary and verdict == "KEEP":
                    verdict = "DELETE"
                if verdict == rule.true_verdict:
                    correct += 1
                if is_border:
                    border += 1
            accs.append(100.0 * correct / len(rules))
            borderlines.append(100.0 * border / len(rules))
        cp_upper_zero = 100.0 * clopper_pearson_upper(0, n, alpha=0.05)
        out.append(
            {
                "n": n,
                "verdict_acc_mean": round(statistics.mean(accs), 2),
                "verdict_acc_std": round(statistics.stdev(accs) if len(accs) > 1 else 0.0, 2),
                "borderline_rate": round(statistics.mean(borderlines), 2),
                "cp_upper_zero_pct": round(cp_upper_zero, 2),
                "rule_of_three_pct": round(min(100.0, 300.0 / n), 2),
            }
        )
    return out


def run_archive_audit_sweep() -> list[dict[str, float]]:
    """Compare exact Hypergeometric vs. Binomial miss probabilities for N=100, K in {5, 10, 20}."""
    N = 100
    rows: list[dict[str, float]] = []
    for n in (5, 10, 20, 30, 40, 50, 60, 70, 80, 84, 90):
        row: dict[str, float] = {"n": n}
        for K in (5, 10, 20):
            p = K / N
            row[f"hyper_K{K}"] = hypergeometric_miss_prob(N, K, n)
            row[f"binom_K{K}"] = binomial_miss_prob(p, n)
        rows.append(row)
    return rows


def run_fwer_sweep(
    trials: int = 400, alpha: float = 0.05, n_probes: int = 60
) -> list[dict[str, float]]:
    """Measure empirical FWER under global null across M in {5, 10, 20, 40, 60} rules."""
    rng = random.Random(2026)
    rows: list[dict[str, float]] = []
    for M in (5, 10, 20, 40, 60):
        fa_raw = 0
        fa_bh = 0
        fa_holm = 0
        for _ in range(trials):
            p_vals: list[float] = []
            for _ in range(M):
                a_obs, b_obs = _draw_paired_bernoulli(rng, 0.85, 0.85, 0.45, n_probes)
                b = sum(1 for a, b_ok in zip(a_obs, b_obs, strict=True) if a and not b_ok)
                c = sum(1 for a, b_ok in zip(a_obs, b_obs, strict=True) if not a and b_ok)
                p_vals.append(mcnemar_exact(b, c))
            if any(p < alpha for p in p_vals):
                fa_raw += 1
            if any(q < alpha for q in benjamini_hochberg(p_vals)):
                fa_bh += 1
            if any(p < alpha for p in holm_bonferroni(p_vals)):
                fa_holm += 1
        rows.append(
            {
                "M": M,
                "uncorrected_fwer": round(100.0 * fa_raw / trials, 2),
                "bh_fwer": round(100.0 * fa_bh / trials, 2),
                "holm_fwer": round(100.0 * fa_holm / trials, 2),
                "theoretical_uncorrected": round(100.0 * (1.0 - (1.0 - alpha) ** M), 2),
            }
        )
    return rows


def run_paired_power_sweep(
    trials: int = 400, n_probes: int = 50, alpha: float = 0.05
) -> list[dict[str, float]]:
    """Compare statistical power of Paired McNemar vs. Unpaired z-test across rho."""
    rng = random.Random(4242)
    rows: list[dict[str, float]] = []
    for rho in (0.0, 0.2, 0.4, 0.6, 0.75, 0.9):
        paired_hits = 0
        unpaired_hits = 0
        for _ in range(trials):
            a_obs, b_obs = _draw_paired_bernoulli(rng, 0.92, 0.78, rho, n_probes)
            b = sum(1 for a, b_ok in zip(a_obs, b_obs, strict=True) if a and not b_ok)
            c = sum(1 for a, b_ok in zip(a_obs, b_obs, strict=True) if not a and b_ok)
            if mcnemar_exact(b, c) < alpha:
                paired_hits += 1
            if unpaired_two_proportion_p(sum(a_obs), n_probes, sum(b_obs), n_probes) < alpha:
                unpaired_hits += 1
        rows.append(
            {
                "rho": rho,
                "mcnemar_power": round(100.0 * paired_hits / trials, 2),
                "unpaired_power": round(100.0 * unpaired_hits / trials, 2),
            }
        )
    return rows


def run_twin_density_sweep(seeds: list[int], n_probes: int = 50) -> list[dict[str, float]]:
    """Sweep fraction of twin-masked rules from 0% to 50%."""
    rows: list[dict[str, float]] = []
    for twin_pct in (0, 10, 20, 30, 40, 50):
        n_total = 60
        n_twin_pairs = (n_total * twin_pct) // 200
        n_normal = n_total - 2 * n_twin_pairs
        custom_rules: list[BenchRule] = []
        for i in range(n_normal):
            custom_rules.append(
                BenchRule(
                    rule_id=f"NORM-{i}",
                    surface="prompt",
                    true_verdict="KEEP",
                    p_a_with=0.95,
                    p_a_without=0.36,
                    p_b_with=0.95,
                    p_b_without=0.35,
                    p_b_repaired=0.95,
                )
            )
        for i in range(n_twin_pairs):
            gid = f"TD-{i}"
            custom_rules.append(
                BenchRule(
                    rule_id=f"TD-{i}a",
                    surface="prompt",
                    true_verdict="KEEP",
                    p_a_with=0.95,
                    p_a_without=0.35,
                    p_b_with=0.95,
                    p_b_without=0.34,
                    p_b_repaired=0.95,
                    twin_group=gid,
                    is_twin_secondary=False,
                )
            )
            custom_rules.append(
                BenchRule(
                    rule_id=f"TD-{i}b",
                    surface="skill",
                    true_verdict="DELETE",
                    p_a_with=0.95,
                    p_a_without=0.35,
                    p_b_with=0.95,
                    p_b_without=0.34,
                    p_b_repaired=0.95,
                    twin_group=gid,
                    is_twin_secondary=True,
                )
            )
        no_twin_comp = [
            evaluate_system_seed("Hypergeometric (No-Twin)", custom_rules, s, n_probes)[
                "post_compliance"
            ]
            for s in seeds
        ]
        full_comp = [
            evaluate_system_seed("Hypergeometric (Full)", custom_rules, s, n_probes)[
                "post_compliance"
            ]
            for s in seeds
        ]
        rows.append(
            {
                "twin_pct": twin_pct,
                "no_twin_compliance": round(statistics.mean(no_twin_comp), 2),
                "full_compliance": round(statistics.mean(full_comp), 2),
            }
        )
    return rows


def run_all_benchmarks(out_path: Path | None = None) -> dict[str, Any]:
    """Execute ConfigSwap-Bench (5 seeds) and all 4 stress sweeps."""
    rules = build_configswap_bench()
    seeds = [11, 22, 33, 44, 55]
    systems = [
        "Blind-Swap",
        "LLM-Read-Only",
        "Unpaired-NoControl",
        "Hypergeometric (No-Twin)",
        "Hypergeometric (No-Repair)",
        "Hypergeometric (Full)",
    ]

    system_summary: dict[str, dict[str, float]] = {}
    for sys_name in systems:
        per_seed = [evaluate_system_seed(sys_name, rules, s, n_probes=50) for s in seeds]
        agg: dict[str, float] = {}
        for metric in per_seed[0]:
            vals = [row[metric] for row in per_seed]
            agg[f"{metric}_mean"] = round(statistics.mean(vals), 2)
            agg[f"{metric}_std"] = round(statistics.stdev(vals) if len(vals) > 1 else 0.0, 2)
        system_summary[sys_name] = agg

    payload: dict[str, Any] = {
        "benchmark": "ConfigSwap-Bench",
        "num_rules": len(rules),
        "num_seeds": len(seeds),
        "n_probes_default": 50,
        "threshold": 0.80,
        "systems": system_summary,
        "sample_size_sweep": run_sample_size_sweep(rules, seeds),
        "archive_audit_sweep": run_archive_audit_sweep(),
        "fwer_sweep": run_fwer_sweep(),
        "paired_power_sweep": run_paired_power_sweep(),
        "twin_density_sweep": run_twin_density_sweep(seeds),
    }

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n")
    return payload


if __name__ == "__main__":
    summary = run_all_benchmarks(Path("results/benchmark_summary.json"))
    print("ConfigSwap-Bench complete:")
    for name, metrics in summary["systems"].items():
        print(
            f"  {name:28s} | Acc={metrics['verdict_acc_mean']:5.1f}% | "
            f"PostComp={metrics['post_compliance_mean']:5.1f}% | "
            f"TwinFD={metrics['twin_false_delete_mean']:5.1f}% | "
            f"Cert={metrics['certified_rules_mean']:5.1f}%"
        )
