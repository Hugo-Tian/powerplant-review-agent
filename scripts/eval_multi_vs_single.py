"""Compare single, tiered, full-specialist and primary-plus-verifier order audits
on the 24-order holdout set (hard_cases_holdout.json + hard_cases_holdout2.json, 72 role judgments).

Usage:
  python scripts/eval_multi_vs_single.py --env-file llm.env.bat --repeats 3
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.agent_dispatch import OrderReviewAgent, confirm_emergency  # noqa: E402
from core.agent_orchestrator import MODES, MultiAgentDispatchOrchestrator, classify_lane, dispatch_prediction  # noqa: E402
from core.inference import PushPredictor, UserProfile, WorkOrder  # noqa: E402
from core.knowledge import rule_synonyms  # noqa: E402
from core.llm import LLMConfig, add_term  # noqa: E402
from core.policy import judge_devices  # noqa: E402

PROFILES = [
    {
        "user_id": "synthetic-turbine", "name": "汽机专工", "role": "汽轮机专工",
        "responsible_units": ["#1"],
        "device_interests": {"TURBINE": 1.0, "TURBINE_HP": 0.9, "TURBINE_LP": 0.9, "FWP": 0.9, "DEH_CTRL": 0.9},
        "mfr_interests": {}, "fault_interests": {}, "keyword_interests": {}, "personal_tags": [],
    },
    {
        "user_id": "synthetic-electric", "name": "电气专工", "role": "电气专工",
        "responsible_units": ["#1"],
        "device_interests": {"GENERATOR": 1.0, "TRANSFORMER": 1.0, "EXCITER": 0.9, "AUX_TRANSFORMER": 0.9},
        "mfr_interests": {}, "fault_interests": {}, "keyword_interests": {}, "personal_tags": [],
    },
    {
        "user_id": "synthetic-boiler", "name": "锅炉专工", "role": "锅炉专工",
        "responsible_units": ["#1"],
        "device_interests": {"BOILER": 1.0, "SCR": 0.9, "FGD": 0.9, "ESP": 0.9},
        "mfr_interests": {}, "fault_interests": {}, "keyword_interests": {}, "personal_tags": [],
    },
]
THRESHOLD = 0.5


def evaluation_profiles(extended: bool) -> list[dict]:
    profiles = list(PROFILES)
    if extended:
        for uid, role, devices in (("thermal", "热控专工", {"DCS": 1.0, "INSTRUMENT": 1.0}),
                                    ("generator", "发电机专工", {"GENERATOR": 1.0, "EXCITER": 0.9})):
            profiles.append({**PROFILES[0], "user_id": f"synthetic-{uid}", "role": role,
                             "name": role, "device_interests": devices})
    return profiles


def route_audit(prepared: list[dict]) -> dict:
    """Run the deterministic router only. Keep reference labels outside model inputs."""
    rows = []
    for item in prepared:
        route = classify_lane(item["order"], item["prediction"], item["users"])
        case = item["case"]
        low = (case.get("true_level") == "紧急" and case.get("level") != "紧急"
               and case.get("defect_status") != "absent")
        rows.append({"event_id": case["event_id"], "underreported": low, **route})
    return {"orders": len(rows), "lanes": dict(Counter(r["lane"] for r in rows)),
            "underreported_ids": [r["event_id"] for r in rows if r["underreported"]],
            "underreported_outside_red": [r["event_id"] for r in rows if r["underreported"] and r["lane"] != "red"],
            "per_order": rows}


def load_env_file(path: Path) -> None:
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if s.lower().startswith("set ") and "=" in s:
            key, value = s[4:].strip().strip('"').split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def prepare_cases(case_files: list[Path], limit: int = 0) -> list[dict]:
    cases = []
    for f in case_files:
        cases.extend(json.loads(f.read_text(encoding="utf-8"))["cases"])
    if limit > 0:
        cases = cases[:limit]
    return cases


ORDER_FIELDS = ("event_id", "title", "content", "level", "unit_no", "device_type_name",
                "manufacturer_name", "model_code", "kks_code", "event_type", "defect_status")


def case_to_order(case: dict, *, strip_demo=False) -> dict:
    order = {k: case[k] for k in ORDER_FIELDS if k in case}
    if strip_demo:
        order["title"] = order["title"].removeprefix("【模拟】")
        order["content"] = order["content"].removeprefix("本条为虚构演示工单。")
    order.setdefault("defect_status", "present")
    return order


def reference_push(case: dict, profile: dict) -> bool:
    if case.get("defect_status") == "absent":
        return False
    level = case.get("true_level") or case.get("level")
    if level == "紧急" and case.get("unit_no") in profile["responsible_units"]:
        return True
    score, _ = judge_devices(
        profile["role"],
        profile["responsible_units"],
        case.get("unit_no"),
        set(case.get("true_devices") or []),
        level,
    )
    return score >= THRESHOLD


def duty_alert_counts(per_order: list[dict]) -> dict:
    """Count orders sent for duty confirmation, independently of their recipient decisions."""
    return {
        "emergency_orders": sum(row["expected_emergency"] for row in per_order),
        "emergencies_flagged": sum(row["expected_emergency"] and row["suspected_emergency"] for row in per_order),
        "non_emergencies_flagged": sum(not row["expected_emergency"] and row["suspected_emergency"] for row in per_order),
    }


def evaluate_mode(mode: str, prepared: list[dict], cfg: LLMConfig, workers: int, *, profiles=None) -> dict:
    profiles = profiles or PROFILES
    def run_one(item: dict) -> dict:
        order = item["order"]
        pred = item["prediction"]
        users = item["users"]
        t0 = time.monotonic()
        if mode == "single":
            agent = OrderReviewAgent(cfg)
        else:
            agent = MultiAgentDispatchOrchestrator(cfg, mode=mode)
        run = agent.run(order, pred, users, similar=lambda k: [], feedback_rows=lambda ids: [])
        elapsed = time.monotonic() - t0
        simulated = run
        if (run.get("suspected_emergency") or {}).get("status") == "pending" and "roles" in run:
            case = item["case"]
            confirmed = case.get("defect_status") != "absent" and (case.get("true_level") or case.get("level")) == "紧急"
            simulated = confirm_emergency(run, order, users, confirmed=confirmed, reviewer="离线模拟")
        return {"case": item["case"], "run": run, "elapsed": elapsed, "simulated": simulated}

    outputs = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(run_one, item) for item in prepared]
        for fut in as_completed(futs):
            outputs.append(fut.result())

    # Score the current recommendation; keep unconfirmed emergency coverage in its own bucket.
    role_total = role_agree = missed = false_push = needs_human = order_exact = 0
    pending_expected = pending_unexpected = 0
    immediate_true_push = expected_push_total = simulated_duty_agree = 0
    lanes: Counter[str] = Counter()
    critic_count = 0
    latencies: list[float] = []
    prompt_toks, comp_toks, total_toks, calls_list = [], [], [], []
    per_order = []

    for out in outputs:
        case = out["case"]
        run = out["run"]
        latencies.append(out["elapsed"])
        usage = run.get("usage") or {}
        in_tok = usage.get("input_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        tot_tok = in_tok + out_tok
        prompt_toks.append(in_tok)
        comp_toks.append(out_tok)
        total_toks.append(tot_tok)
        calls_list.append(usage.get("calls", 0))

        orch_info = run.get("orchestration") or {}
        if orch_info.get("lane"):
            lanes[orch_info["lane"]] += 1
        if orch_info.get("critic_triggered"):
            critic_count += 1

        emergency = run.get("suspected_emergency") or {}
        pending = set(emergency.get("would_notify") or []) if emergency.get("status") == "pending" else set()

        all_match = True
        role_detail = {}
        decisions = {p["user_id"]: p.get("decision") for p in run.get("people") or []}
        after = {p["user_id"]: p.get("decision") for p in out["simulated"].get("people") or []}
        for prof in profiles:
            uid = prof["user_id"]
            expected = reference_push(case, prof)
            role_total += 1
            decision = decisions.get(uid)
            actual = decision in ("must", "reference")
            expected_push_total += int(expected)
            immediate_true_push += int(expected and actual)
            simulated = after.get(uid)
            if simulated in ("must", "reference", "none") and (simulated != "none") == expected:
                simulated_duty_agree += 1
            if uid in decisions and uid in pending and not actual:
                pending_expected += int(expected)
                pending_unexpected += int(not expected)
                all_match = False
                verdict = "pending_emergency"
            elif decision not in ("must", "reference", "none"):
                needs_human += 1
                all_match = False
                verdict = "needs_human"
            else:
                if actual == expected:
                    role_agree += 1
                    verdict = "ok"
                else:
                    all_match = False
                    if expected and not actual:
                        missed += 1
                        verdict = "missed"
                    elif actual and not expected:
                        false_push += 1
                        verdict = "false_push"
            role_detail[prof["role"]] = {"expected_push": expected, "decision": decision, "verdict": verdict,
                                         "simulated_decision": simulated}
        if all_match:
            order_exact += 1
        per_order.append({
            "event_id": case["event_id"],
            "status": run.get("status"),
            "level": run.get("level"),
            "requires_human": run.get("requires_human"),
            "usage": usage,
            "stage_usage": orch_info.get("stage_usage", {}),
            "primary_pending": orch_info.get("primary_pending"),
            "critic_questions": orch_info.get("critic_questions", []),
            "role_issues": {role: report["error"] for role, report in (run.get("roles") or {}).items()
                            if report.get("error")},
            "lane": orch_info.get("lane", "single"),
            "critic_triggered": bool(orch_info.get("critic_triggered")),
            "tokens": tot_tok,
            "calls": usage.get("calls", 0),
            "elapsed_sec": round(out["elapsed"], 2),
            "all_match": all_match,
            "roles": role_detail,
            "urgency_level": (run.get("urgency") or {}).get("level"),
            "veto_level": orch_info.get("veto_level"),
            "veto_span": orch_info.get("veto_span"),
            "veto_verified": orch_info.get("veto_verified"),
            "primary_level": orch_info.get("primary_level"),
            "expected_emergency": case.get("defect_status") != "absent" and (case.get("true_level") or case.get("level")) == "紧急",
            "suspected_emergency": bool((run.get("suspected_emergency") or {}).get("flag")),
            "pending_candidates": sorted(uid for uid in pending if decisions.get(uid) not in ("must", "reference")),
            "initial_decisions": orch_info.get("initial_decisions"),
            "critic_revisions": orch_info.get("critic_revisions") or [],
            "questions": run.get("questions") or [],
            "lane_reasons": orch_info.get("lane_reasons"),
            "critic_reason": orch_info.get("critic_reason"),
            "facility_exclusion": orch_info.get("facility_exclusion", False),
            "emergency_applied_roles": orch_info.get("emergency_applied_roles"),
            "critic_revised_roles": orch_info.get("critic_revised_roles"),
            "error": run.get("error"),
        })

    n = len(outputs)
    return {
        "mode": mode,
        "orders": n,
        "role_agree": role_agree,
        "role_total": role_total,
        "role_accuracy": round(role_agree / role_total, 4) if role_total else 0.0,
        "order_exact_agree": order_exact,
        "missed_push": missed,
        "false_push": false_push,
        "needs_human": needs_human,
        "pending_expected": pending_expected,
        "pending_unexpected": pending_unexpected,
        "expected_push_total": expected_push_total,
        "immediate_true_push": immediate_true_push,
        "simulated_duty_agree": simulated_duty_agree,
        **duty_alert_counts(per_order),
        "error_orders": sum(bool(o["error"] or o["status"] == "error") for o in per_order),
        "avg_prompt_tokens": round(statistics.mean(prompt_toks), 1) if n else 0.0,
        "avg_completion_tokens": round(statistics.mean(comp_toks), 1) if n else 0.0,
        "avg_total_tokens": round(statistics.mean(total_toks), 1) if n else 0.0,
        "avg_model_calls": round(statistics.mean(calls_list), 2) if n else 0.0,
        "median_latency_sec": round(statistics.median(latencies), 2) if n else 0.0,
        "lanes": dict(lanes),
        "critic_triggered": critic_count,
        "per_order": sorted(per_order, key=lambda x: x["event_id"]),
    }


def prepare_inputs(cases: list[dict], *, profiles=None, strip_demo=False) -> list[dict]:
    for name, code in rule_synonyms():
        add_term(name, "device_type", code)
    predictor = PushPredictor()
    prepared = []
    for case in cases:
        order = case_to_order(case, strip_demo=strip_demo)
        wo = WorkOrder(**order)
        users, predictions = [], []
        for prof in profiles or PROFILES:
            profile = UserProfile(**{k: v for k, v in prof.items() if k != "name"})
            res = predictor.predict(wo, profile)
            predictions.append(res)
            users.append({
                "user_id": prof["user_id"], "name": prof["name"], "role": prof["role"],
                "responsible_units": prof["responsible_units"], "current_score": float(res["score"]),
                "currently_pushed": bool(res["score"] >= THRESHOLD),
            })
        prepared.append({"case": case, "order": order, "prediction": dispatch_prediction(predictions, order), "users": users})
    return prepared


def summarize_runs(mode: str, runs: list[dict]) -> dict:
    numeric = ("role_agree", "role_accuracy", "order_exact_agree", "missed_push", "false_push", "needs_human",
               "pending_expected", "pending_unexpected", "immediate_true_push", "expected_push_total", "simulated_duty_agree",
               "avg_total_tokens", "avg_model_calls", "median_latency_sec",
               "critic_triggered", "error_orders", "emergency_orders", "emergencies_flagged", "non_emergencies_flagged")
    agg = {"mode": mode, "runs": len(runs), "role_total": runs[0]["role_total"], "per_run": runs}
    for key in numeric:
        if key == "role_accuracy":
            values = [r["role_agree"] / r["role_total"] if r["role_total"] else 0.0 for r in runs]
        else:
            values = [r[key] for r in runs]
        agg[key] = {"mean": round(statistics.mean(values), 4), "min": round(min(values), 4), "max": round(max(values), 4)}
    agg["role_accuracy_mean"] = agg["role_accuracy"]["mean"]
    return agg


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--env-file", default=str(ROOT / "llm.env.bat"))
    ap.add_argument("--limit", type=int, default=0, help="Limit number of orders (0 = all selected)")
    ap.add_argument("--all-holdouts", action="store_true", help="Use all six synthetic holdout sets")
    ap.add_argument("--five-roles", action="store_true", help="Add instrumentation and generator specialists")
    ap.add_argument("--strip-demo", action="store_true", help="Remove only the two synthetic data prefixes")
    ap.add_argument("--route-only", action="store_true", help="Offline deterministic routing, no model or API key")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--modes", nargs="+", choices=("single", *MODES), default=["single", *MODES])
    ap.add_argument("--out", help="New JSON path. Existing reports will not be overwritten.")
    args = ap.parse_args()
    if args.repeats < 1 or args.workers < 1 or args.limit < 0 or len(set(args.modes)) != len(args.modes):
        ap.error("repeats and workers must be positive, limit non-negative, and modes unique")
    stem = "routing" if args.route_only else "multi_vs_single"
    out_path = Path(args.out) if args.out else ROOT / "data/eval" / f"{stem}_{time.time_ns()}.json"
    if out_path.exists():
        ap.error(f"report already exists: {out_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    files = [ROOT / f"data/synthetic/hard_cases_holdout{suffix}.json"
             for suffix in (("", 2, 3, 4, 5, 6) if args.all_holdouts else ("", 2))]
    cases = prepare_cases(files, limit=args.limit)
    profiles = evaluation_profiles(args.five_roles)
    prepared = prepare_inputs(cases, profiles=profiles, strip_demo=args.strip_demo)
    metadata = {"source_files": [p.name for p in files], "profiles": [p["role"] for p in profiles],
                "strip_demo": args.strip_demo}
    if args.route_only:
        audit = {"mode": "offline_route_only", **metadata, **route_audit(prepared)}
        out_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Offline router: {audit['orders']} orders, {audit['lanes']}, outside red: {audit['underreported_outside_red']}")
        return
    if args.env_file and Path(args.env_file).is_file():
        load_env_file(Path(args.env_file))
    cfg = LLMConfig.from_env()
    if not cfg.enabled:
        raise SystemExit("LLM not configured; check --env-file")

    summary = {**metadata, "model": cfg.model, "cases": len(prepared), "repeats": args.repeats, "modes": args.modes,
               "workers": args.workers, "push_threshold": THRESHOLD, "thinking": cfg.thinking,
               "scoring": "Immediate recommendations. Pending emergency candidates are scored separately. "
                          "Simulated duty uses reference urgency to confirm or reject pending cases only. "
                          "Min and max are observed across repeated runs on the same holdout.",
               "results": {}}
    by_mode = {mode: [] for mode in args.modes}
    for rep in range(args.repeats):
        for mode in args.modes:
            print(f"[benchmark] mode={mode} run {rep + 1}/{args.repeats} on {len(prepared)} orders "
                  f"(workers={args.workers})...", flush=True)
            result = evaluate_mode(mode, prepared, cfg, workers=args.workers, profiles=profiles)
            by_mode[mode].append(result)
            summary["results"][mode] = summarize_runs(mode, by_mode[mode])
            checkpoint = out_path.with_suffix(out_path.suffix + ".tmp")
            checkpoint.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            checkpoint.replace(out_path)
            print(f"  -> agree={result['role_agree']}/{result['role_total']}, missed={result['missed_push']}, "
                  f"false={result['false_push']}, pending_expected={result['pending_expected']}, "
                  f"pending_unexpected={result['pending_unexpected']}, errors={result['error_orders']}", flush=True)
            model_rows = [r for r in result["per_order"] if r["lane"] != "green"]
            if model_rows and all(r["error"] and not r["calls"] for r in model_rows):
                raise SystemExit("Model unavailable for the entire round; partial diagnostics saved.")
    print(f"[benchmark] saved to {out_path}", flush=True)


if __name__ == "__main__":
    main()
