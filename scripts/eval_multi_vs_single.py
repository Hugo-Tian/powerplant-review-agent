"""Benchmark Single-Agent (OrderReviewAgent) vs. Tiered Multi-Agent vs. Full Multi-Agent
on the 24-order holdout set (hard_cases_holdout.json + hard_cases_holdout2.json, 72 role judgments).

Usage:
  python scripts/eval_multi_vs_single.py --env-file llm.env.bat --out data/eval/multi_vs_single_comparison.json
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
sys.path.insert(0, str(ROOT / "scripts"))

from core.agent_dispatch import OrderReviewAgent  # noqa: E402
from core.agent_orchestrator import MultiAgentDispatchOrchestrator  # noqa: E402
from core.inference import PushPredictor, UserProfile, WorkOrder  # noqa: E402
from core.knowledge import rule_synonyms  # noqa: E402
from core.llm import LLMConfig, add_term  # noqa: E402
from simulate_review import judge_devices  # noqa: E402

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
                "manufacturer_name", "model_code", "kks_code", "event_type")


def case_to_order(case: dict) -> dict:
    order = {k: case[k] for k in ORDER_FIELDS if k in case}
    order.setdefault("defect_status", "present")
    return order


def reference_push(case: dict, profile: dict) -> bool:
    score, _ = judge_devices(
        profile["role"],
        profile["responsible_units"],
        case.get("unit_no"),
        set(case.get("true_devices") or []),
        case.get("true_level") or case.get("level"),
    )
    return score >= THRESHOLD


def evaluate_mode(mode: str, prepared: list[dict], cfg: LLMConfig, workers: int) -> dict:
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
        return {"case": item["case"], "run": run, "elapsed": elapsed}

    outputs = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(run_one, item) for item in prepared]
        for fut in as_completed(futs):
            outputs.append(fut.result())

    # Score against reference answers
    role_total = role_agree = missed = false_push = needs_human = order_exact = 0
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

        pushed_ids = {
            p["user_id"]
            for p in run.get("people") or []
            if p.get("decision") in ("must", "reference")
        }
        human_ids = {p["user_id"] for p in run.get("needs_human") or []}

        all_match = True
        for prof in PROFILES:
            uid = prof["user_id"]
            expected = reference_push(case, prof)
            role_total += 1
            if uid in human_ids:
                needs_human += 1
                all_match = False
            else:
                actual = uid in pushed_ids
                if actual == expected:
                    role_agree += 1
                else:
                    all_match = False
                    if expected and not actual:
                        missed += 1
                    elif actual and not expected:
                        false_push += 1
        if all_match:
            order_exact += 1
        per_order.append({
            "event_id": case["event_id"],
            "status": run.get("status"),
            "lane": orch_info.get("lane", "single"),
            "critic_triggered": bool(orch_info.get("critic_triggered")),
            "tokens": tot_tok,
            "calls": usage.get("calls", 0),
            "elapsed_sec": round(out["elapsed"], 2),
            "all_match": all_match,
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
        "avg_prompt_tokens": round(statistics.mean(prompt_toks), 1) if n else 0.0,
        "avg_completion_tokens": round(statistics.mean(comp_toks), 1) if n else 0.0,
        "avg_total_tokens": round(statistics.mean(total_toks), 1) if n else 0.0,
        "avg_model_calls": round(statistics.mean(calls_list), 2) if n else 0.0,
        "median_latency_sec": round(statistics.median(latencies), 2) if n else 0.0,
        "lanes": dict(lanes),
        "critic_triggered": critic_count,
        "per_order": sorted(per_order, key=lambda x: x["event_id"]),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default=str(ROOT / "llm.env.bat"))
    ap.add_argument("--limit", type=int, default=0, help="Limit number of orders (0 = all 24)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--modes", nargs="+", default=["single", "multi_tiered", "multi_full"])
    ap.add_argument("--out", default=str(ROOT / "data/eval/multi_vs_single_comparison.json"))
    args = ap.parse_args()

    if args.env_file and Path(args.env_file).is_file():
        load_env_file(Path(args.env_file))
    cfg = LLMConfig.from_env()
    if not cfg.enabled:
        raise SystemExit("LLM not configured; check --env-file")

    for name, code in rule_synonyms():
        add_term(name, "device_type", code)

    cases = prepare_cases(
        [ROOT / "data/synthetic/hard_cases_holdout.json", ROOT / "data/synthetic/hard_cases_holdout2.json"],
        limit=args.limit,
    )
    predictor = PushPredictor()
    prepared = []
    for case in cases:
        order = case_to_order(case)
        wo = WorkOrder(**order)
        users = []
        first_pred = None
        for prof in PROFILES:
            up = UserProfile(**{k: v for k, v in prof.items() if k != "name"})
            res = predictor.predict(wo, up)
            if first_pred is None:
                first_pred = res
            users.append({
                "user_id": prof["user_id"], "name": prof["name"], "role": prof["role"],
                "responsible_units": prof["responsible_units"],
                "current_score": float(res["score"]),
                "currently_pushed": bool(res["score"] >= THRESHOLD),
            })
        # Merge triage across all 3 users so needs_dispatch_review reflects any user's ambiguity
        any_dispatch = any(
            (predictor.predict(wo, UserProfile(**{k: v for k, v in prof.items() if k != "name"})).get("triage") or {}).get("needs_dispatch_review")
            for prof in PROFILES
        )
        merged_pred = dict(first_pred)
        merged_triage = dict(merged_pred.get("triage") or {})
        merged_triage["needs_dispatch_review"] = any_dispatch
        merged_pred["triage"] = merged_triage
        prepared.append({"case": case, "order": order, "prediction": merged_pred, "users": users})

    summary = {"model": cfg.model, "cases": len(prepared), "results": {}}
    for mode in args.modes:
        print(f"[benchmark] running mode={mode} on {len(prepared)} orders (workers={args.workers})...", flush=True)
        res = evaluate_mode(mode, prepared, cfg, workers=args.workers)
        summary["results"][mode] = res
        print(
            f"  -> {mode}: agree={res['role_agree']}/{res['role_total']} ({res['role_accuracy']*100:.1f}%), "
            f"missed={res['missed_push']}, false={res['false_push']}, human={res['needs_human']}, "
            f"avg_tokens={res['avg_total_tokens']}, avg_calls={res['avg_model_calls']}, "
            f"median_lat={res['median_latency_sec']}s, lanes={res['lanes']}, critic={res['critic_triggered']}",
            flush=True,
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[benchmark] saved to {out_path}", flush=True)


if __name__ == "__main__":
    main()
