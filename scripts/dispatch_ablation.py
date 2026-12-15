"""Offline paired dispatch ablations for the three-role, 24-case model benchmark.

Rebuild the pre-critic decisions with the production person-level policy. Use only
the saved traces. The router comparison calls no model and writes no dispatch state.
"""
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
import argparse
import hashlib
import json
import math
import random
from pathlib import Path
import statistics
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import agent_orchestrator as router
from core import dispatch_risk
from core.agent_dispatch import aggregate
from scripts import eval_multi_vs_single as bench

MODES = ("single", "multi_tiered", "multi_full", "primary_verified")
PUSH = ("must", "reference")


def verdict(decision, expected, pending=False):
    if pending:
        return "pending_emergency"
    if decision is None:
        return "needs_human"
    if (decision in PUSH) == expected:
        return "ok"
    return "missed" if expected else "false_push"


def replay(row, unit, variant):
    """Keep model output fixed. Drop terminal stages, then recompute policy and score."""
    if variant not in ("complete", "no_critic", "primary_alone"):
        raise ValueError(variant)
    out = deepcopy(row)
    initial = row.get("initial_decisions")
    if initial is None:
        if variant == "primary_alone" or row.get("critic_triggered"):
            raise ValueError("Missing initial decision trace")
        return out
    pending = row["suspected_emergency"]
    if variant == "primary_alone":
        if not isinstance(row.get("primary_pending"), bool):
            raise ValueError("Missing pre-verification duty flag")
        pending = row["primary_pending"]
    out["suspected_emergency"] = pending
    if variant == "complete":
        for edit in row["critic_revisions"]:
            out["initial_decisions"][edit["role"]][edit["scope"]] = edit["after"]
    elif variant == "primary_alone" or row["critic_triggered"]:
        stages = row.get("stage_usage", {})
        drop = ("verifier", "critic") if variant == "primary_alone" else ("critic",)
        if all(stage in stages for stage in drop):
            out["tokens"] -= sum(stages[k]["input_tokens"] + stages[k]["output_tokens"] for k in drop)
            out["calls"] -= sum(stages[k]["calls"] for k in drop)
        else:
            out["tokens"] = out["calls"] = None
        out["critic_triggered"] = False
    roles = {role: {"result": {"decisions": {scope: {"decision": value} for scope, value in d.items()}}}
             for role, d in out["initial_decisions"].items()}
    users = [dict(profile, current_score=0, currently_pushed=False)
             for profile in bench.PROFILES if profile["role"] in roles]
    base = row.get("level")
    now = aggregate({"unit_no": unit}, users, roles, base, pending_emergency=pending)
    resolved_level = "紧急" if pending and row["expected_emergency"] else base
    after = aggregate({"unit_no": unit}, users, roles, resolved_level)
    resolved = {p["role"]: p["decision"] for p in after["people"]}
    for p in now["people"]:
        role = p["role"]
        r = out["roles"][role]
        r.update(decision=p["decision"], simulated_decision=resolved[role],
                 verdict=verdict(p["decision"], r["expected_push"], p.get("pending_emergency")))
    return out


def manual_issues(rows):
    """A role may have a warning about another scope despite a valid local decision."""
    if any("role_issues" not in r for r in rows):
        return None
    return dict(Counter(r["role_issues"].get(role) or "未记录岗位原因"
                        for r in rows for role, item in r["roles"].items()
                        if item["verdict"] == "needs_human"))


def metrics(rows):
    roles = [role for r in rows for role in r["roles"].values()]
    counts = Counter(r["verdict"] for r in roles)
    simulated = Counter(verdict(r["simulated_decision"], r["expected_push"]) for r in roles)
    alerts = bench.duty_alert_counts(rows)
    return dict(orders=len(rows), judgments=len(roles), correct=counts["ok"], missed=counts["missed"],
                false_push=counts["false_push"], pending=counts["pending_emergency"],
                human=counts["needs_human"], expected_push=sum(r["expected_push"] for r in roles),
                immediate_true_push=sum(r["expected_push"] and r["decision"] in PUSH for r in roles),
                simulated_correct=simulated["ok"], simulated_human=simulated["needs_human"],
                simulated_missed=simulated["missed"], simulated_false=simulated["false_push"],
                simulated_true_push=sum(r["expected_push"] and r["simulated_decision"] in PUSH for r in roles),
                triggers=sum(r["critic_triggered"] for r in rows),
                tokens=sum(r["tokens"] for r in rows) if all(r["tokens"] is not None for r in rows) else None,
                calls=sum(r["calls"] for r in rows) if all(r["calls"] is not None for r in rows) else None,
                **alerts)


def checked_complete(row, unit):
    """Discard comparisons if the saved trace cannot exactly reproduce the observed result."""
    partial = (row.get("status") == "partial" and row.get("requires_human") is True
               and row.get("initial_decisions") and row.get("stage_usage"))
    if row.get("status") == "error" or (row.get("error") and not partial):
        raise ValueError(f"Model error for {row['event_id']}. Inspect raw row before reporting.")
    out = replay(row, unit, "complete")
    if set(row["roles"]) != {p["role"] for p in bench.PROFILES}:
        raise ValueError("Requires the original three-role roster")
    for role, r in row["roles"].items():
        if not row["suspected_emergency"]:
            out["roles"][role].setdefault("simulated_decision", r["decision"])
        if any(out["roles"][role].get(k) != r[k] for k in r) or "simulated_decision" not in out["roles"][role]:
            raise ValueError(f"Cannot reconstruct {row['event_id']} / {role}")
    stages = row.get("stage_usage") or {}
    if stages and (sum(v["calls"] for v in stages.values()) != row["calls"] or
                   sum(v["input_tokens"] + v["output_tokens"] for v in stages.values()) != row["tokens"]):
        raise ValueError(f"Inconsistent token accounting: {row['event_id']}")
    return out


def usage_summary(items):
    """DeepSeek Flash off-peak CNY schedule checked 2026-12-13. Not an account statement."""
    fields = ("input_tokens", "output_tokens", "cache_hit_tokens", "calls")
    if not items or not all(all(k in v for k in fields) for v in items):
        return None
    if any(not 0 <= v["cache_hit_tokens"] <= v["input_tokens"] for v in items):
        raise ValueError("Invalid cache usage")
    sums = {k: sum(v[k] for v in items) for k in fields}
    cached = sums["cache_hit_tokens"]
    cost = (cached * 0.02 + (sums["input_tokens"] - cached) + 4 * sums["output_tokens"]) / 1_000_000
    return dict(sums, tokens=sums["input_tokens"]+sums["output_tokens"], off_peak_cny=round(cost, 6))


def stability(rows):
    """Count each order and each order-role pair once, irrespective of the number of repeats."""
    alerts, roles = {}, {}
    for r in rows:
        eid = r["event_id"]
        alerts.setdefault(eid, set()).add(r["suspected_emergency"])
        for role, entry in r["roles"].items():
            roles.setdefault((eid, role), set()).add((entry["decision"], entry["verdict"]))
    return {"unstable_alerts": sorted(e for e, s in alerts.items() if len(s) > 1),
            "unstable_roles": sum(len(s)>1 for s in roles.values()),
            "unique_orders": len(alerts), "unique_roles": len(roles)}


def paired_interval(before, after, key):
    """Resample paired event IDs with all repeats and roles together; equal denominators per event."""
    if not before or set(before) != set(after) or len({x["judgments"] for x in [*before.values(), *after.values()]}) != 1:
        raise ValueError("Unpaired or unequal event blocks")
    diffs = [after[e][key] - before[e][key] for e in sorted(before)]
    scale = 100 / sum(s["judgments"] for s in before.values())
    rng = random.Random(20261213)
    draws = sorted(sum(rng.choices(diffs, k=len(diffs))) for _ in range(10000))
    return {"delta_pp": round(sum(diffs)*scale, 2), "p025": round(draws[249]*scale, 2),
            "p975": round(draws[9749]*scale, 2), "wins": sum(d > 0 for d in diffs),
            "ties": diffs.count(0), "losses": sum(d < 0 for d in diffs)}


def routed_replay(single, full, tiered):
    """Reuse the same red model draws in the full baseline and the routing counterfactual."""
    by_lane = {"red": {r["event_id"]: r for r in full}, "yellow": {r["event_id"]: r for r in single},
               "green": {r["event_id"]: r for r in tiered}}
    return [by_lane[r["lane"]][r["event_id"]] for r in tiered]


def matched_subset(rows, size, exclusions):
    """Remove the same (one-based round, order ID) pairs in every mode."""
    return metrics([r for i, r in enumerate(rows) if (i // size + 1, r["event_id"]) not in exclusions])


def analyze(data, cases):
    if (set(data["results"]) != set(MODES) or len(cases) != data["cases"]
            or data["repeats"] < 1 or data["cases"] != 24):
        raise ValueError("Expected the complete four-mode 24-case benchmark")
    result, by_mode, exclusions = {}, {}, set()
    for mode in MODES:
        rounds = data["results"][mode]["per_run"]
        if len(rounds) != data["repeats"]:
            raise ValueError("Incomplete checkpoint")
        raw, observed, no_critic, primary = [], [], [], []
        errors = []
        for repeat, run in enumerate(rounds, start=1):
            rows = run["per_order"]
            if len(rows) != len(cases) or {r["event_id"] for r in rows} != set(cases):
                raise ValueError("Missing or duplicate order")
            for row in rows:
                case = cases[row["event_id"]]
                if any(bench.reference_push(case, p) != row["roles"][p["role"]]["expected_push"]
                       for p in bench.PROFILES):
                    raise ValueError("Reference or profile changed")
                if row["expected_emergency"] != ((case.get("true_level") or case["level"]) == "紧急"):
                    raise ValueError("Emergency reference changed")
                unit = case["unit_no"]
                raw.append(row)
                complete = checked_complete(row, unit)
                if row.get("error"):
                    errors.append({"repeat": repeat, "event_id": row["event_id"], "status": row["status"]})
                    exclusions.add((repeat, row["event_id"]))
                observed.append(complete)
                if row["critic_triggered"]:
                    no_critic.append(replay(row, unit, "no_critic"))
                else:
                    no_critic.append(complete)
                if mode == "primary_verified" and row.get("primary_pending") is not None:
                    primary.append(replay(row, unit, "primary_alone"))
            stats = metrics(observed[-len(rows):])
            if stats["correct"] != run["role_agree"] or stats["simulated_correct"] != run.get(
                    "simulated_duty_agree", stats["simulated_correct"]):
                raise ValueError("Aggregate differs from raw decisions")
        latency = sorted(r["elapsed_sec"] for r in raw)
        entry = {"observed": metrics(observed), "no_critic": metrics(no_critic), "partial_errors": errors,
                 "stability": stability(raw), "manual_issues": manual_issues(raw),
                 "median_s": round(statistics.median(latency), 2), "p95_s": latency[math.ceil(.95*len(raw))-1],
                 "revisions": sum(bool(r["critic_revisions"]) for r in raw),
                 "facility_skips": sum(r.get("facility_exclusion", False) for r in raw),
                 "critic_with_questions": sum(bool(r["critic_questions"]) for r in raw) if "critic_questions" in raw[0] else None,
                 "any_human": (sum(r["requires_human"] for r in raw)
                               if all(isinstance(r.get("requires_human"), bool) for r in raw) else None),
                 "per_repeat": [metrics(observed[i:i+len(cases)]) for i in range(0, len(raw), len(cases))],
                 "per_event": {eid: metrics([r for r in observed if r["event_id"] == eid]) for eid in cases}}
        if len(primary) == len(raw):
            entry["primary_alone"] = metrics(primary)
        if data.get("model") == "deepseek-flash":
            entry["model_usage"] = usage_summary([r.get("usage", {}) for r in raw])
            entry["stage_totals"] = {
                k: usage_summary([r["stage_usage"][k] for r in raw if k in r.get("stage_usage", {})])
                for k in ("primary", "verifier", "specialists", "critic")}
        result[mode] = entry
        by_mode[mode] = observed
    routed = []
    for i in range(0, len(by_mode["single"]), len(cases)):
        routed.extend(routed_replay(*(by_mode[m][i:i+len(cases)] for m in ("single", "multi_full", "multi_tiered"))))
    result["multi_tiered"]["shared_red_replay"] = metrics(routed)
    for mode, entry in result.items():
        if exclusions:
            entry["excluding_matched_errors"] = matched_subset(by_mode[mode], len(cases), exclusions)
        if mode != "multi_tiered":
            entry["tiered_minus_this_mode"] = {
                k: paired_interval(entry["per_event"], result["multi_tiered"]["per_event"], k)
                for k in ("correct", "simulated_correct")}
    return result


def router_ablation():
    files = sorted((ROOT / "data/synthetic").glob("hard_cases_holdout*.json"))
    cases = bench.prepare_cases(files)
    result = {}
    for extended in (False, True):
        items = bench.prepare_inputs(cases, profiles=bench.evaluation_profiles(extended))
        scenarios = {}
        for name, settings in (("none", {"RISK_TERMS": (), "COMPOUND_CUES": ()}),
                               ("terms", {"COMPOUND_CUES": ()}), ("compound", {"RISK_TERMS": ()}),
                               ("both", {}), ("current", {})):
            if name != "current":
                settings["REDUNDANCY_CUES"] = ()
            # This script is a standalone, single-threaded offline experiment.
            with patch.multiple(dispatch_risk, **settings) if settings else nullcontext():
                audit = bench.route_audit(items)
            emergency = {case["event_id"] for case in cases if (case.get("true_level") or case["level"]) == "紧急"}
            rows = audit["per_order"]
            counts = Counter(r["lane"] for r in rows if r["underreported"])
            scenarios[name] = {"lanes": audit["lanes"], "low_red": counts["red"], "low_green": counts["green"],
                               "nonurgent_red": sum(r["lane"] == "red" and r["event_id"] not in emergency for r in rows),
                               "outside_red": audit["underreported_outside_red"],
                               "by_id": {r["event_id"]: r["lane"] for r in rows}}
        result["five" if extended else "three"] = scenarios
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cases = bench.prepare_cases([ROOT / f"data/synthetic/hard_cases_holdout{suffix}.json" for suffix in ("", "2")])
    raw = args.benchmark.read_bytes()
    data = json.loads(raw)
    report = {"source": args.benchmark.name, "sha256": hashlib.sha256(raw).hexdigest(),
              "model": data["model"], "repeats": data["repeats"], "cases": data["cases"],
              "cost_basis": "deepseek-flash off-peak CNY per million cache hit/miss/output: 0.02/1/4. "
                            "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ (2026-12-13). Estimate only.",
              "intervals": "10000 paired bootstraps of whole event IDs, RNG seed 20261213. "
                           "Effects in percentage points, tiered minus comparator.",
              "methods": "Decision replay uses saved initial scopes, accepted revisions and production aggregation. "
                         "Simulated duty uses reference urgency only for pending cases. Missing stage costs are null.",
              "router_methods": "none, terms, compound and both use the previous risk cues. "
                                "current also checks for simultaneous loss of redundant functions.",
              "paired": analyze(data, {c["event_id"]: c for c in cases}), "router": router_ablation()}
    with args.out.open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    for mode, result in report["paired"].items():
        print(mode, result["observed"])


if __name__ == "__main__":
    main()
