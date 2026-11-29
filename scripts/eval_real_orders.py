"""Evaluate rule baseline, local 14B, cloud LLM, or offline JSONL predictions on real desensitized work orders.

Supports Alpaca-style JSON datasets (e.g. ``validation_powerplant_priority_raw_history_v1.json``)
where each item has ``input`` (raw order text) and ``output`` (JSON with ``priority_review.suggested_priority``).

Usage:
  python scripts/eval_real_orders.py --dataset ../../真实工单数据/无预填判级_真实原文_v1/validation_powerplant_priority_raw_history_v1.json --mode rule
  python scripts/eval_real_orders.py --dataset <path> --mode priority14b --api-url http://127.0.0.1:8015/v1
  python scripts/eval_real_orders.py --dataset <path> --mode llm --env-file llm.env.bat
  python scripts/eval_real_orders.py --dataset <path> --predictions-jsonl <generated_predictions.jsonl>
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.inference import PushPredictor, UserProfile, WorkOrder  # noqa: E402
from core.llm import LLMConfig, OrderAnalyzer  # noqa: E402
from core.priority import PRIORITIES  # noqa: E402
from core.priority14b import Priority14BAnalyzer  # noqa: E402


def load_env_file(path: Path) -> None:
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if s.lower().startswith("set ") and "=" in s:
            key, value = s[4:].strip().strip('"').split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def parse_target_priority(raw_output: str | dict) -> str | None:
    if isinstance(raw_output, str):
        try:
            data = json.loads(raw_output)
        except ValueError:
            return None
    elif isinstance(raw_output, dict):
        data = raw_output
    else:
        return None
    pr = data.get("priority_review")
    if isinstance(pr, dict) and pr.get("suggested_priority") in PRIORITIES:
        return pr["suggested_priority"]
    return None


def score_predictions(records: list[dict]) -> dict:
    total = len(records)
    valid = [r for r in records if r["predicted"] in PRIORITIES]
    correct = [r for r in records if r["predicted"] == r["expected"]]
    quoted = [r for r in records if r.get("quote_valid")]
    confusion: dict[str, dict[str, int]] = {g: {p: 0 for p in PRIORITIES + ["none"]} for g in PRIORITIES}
    per_grade: dict[str, dict] = {}
    for r in records:
        exp = r["expected"]
        pred = r["predicted"] if r["predicted"] in PRIORITIES else "none"
        if exp in confusion:
            confusion[exp][pred] += 1
    for g in PRIORITIES:
        sub = [r for r in records if r["expected"] == g]
        hit = sum(1 for r in sub if r["predicted"] == g)
        per_grade[g] = {"total": len(sub), "correct": hit, "accuracy": round(hit / len(sub), 4) if sub else None}
    return {
        "total": total,
        "valid_json_or_grade": len(valid),
        "exact_match": len(correct),
        "accuracy": round(len(correct) / total, 4) if total else 0.0,
        "quote_valid_count": len(quoted),
        "per_grade": per_grade,
        "confusion": confusion,
    }


def evaluate_rule_coverage(samples: list[dict]) -> dict:
    predictor = PushPredictor()
    dummy_profile = UserProfile(
        user_id="eval",
        role="汽轮机专工",
        responsible_units=["#1"],
        device_interests={},
        mfr_interests={},
        fault_interests={},
        keyword_interests={},
        personal_tags=[],
    )
    device_hits = 0
    fault_hits = 0
    triage_flagged = 0
    device_counts: Counter[str] = Counter()
    for i, item in enumerate(samples):
        text = str(item.get("input", "")).strip()
        order = WorkOrder(event_id=f"real-{i}", title=text[:120] or "空", content=text, level=None, defect_status="present")
        res = predictor.predict(order, dummy_profile)
        devices = [t["code"] for t in res["tags"] if t["category"] == "device_type"]
        faults = [t["code"] for t in res["tags"] if t["category"] == "fault_type"]
        if devices:
            device_hits += 1
            device_counts.update(devices)
        if faults:
            fault_hits += 1
        if (res.get("triage") or {}).get("needs_review"):
            triage_flagged += 1
    n = len(samples)
    return {
        "total": n,
        "device_recognized": device_hits,
        "device_coverage": round(device_hits / n, 4) if n else 0.0,
        "fault_recognized": fault_hits,
        "fault_coverage": round(fault_hits / n, 4) if n else 0.0,
        "triage_needs_review": triage_flagged,
        "top_devices": device_counts.most_common(10),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True, help="Real work-order JSON dataset (Alpaca format)")
    ap.add_argument("--mode", choices=["rule", "priority14b", "llm", "jsonl"], default="rule")
    ap.add_argument("--api-url", default=os.getenv("PRIORITY14B_API_URL", "http://127.0.0.1:8015/v1"))
    ap.add_argument("--env-file", help="Optional Windows .bat env file for cloud LLM mode")
    ap.add_argument("--predictions-jsonl", help="LLaMA Factory generated_predictions.jsonl for --mode jsonl")
    ap.add_argument("--limit", type=int, default=0, help="Evaluate only the first N samples (0 = all)")
    ap.add_argument("--out", help="Write full evaluation summary JSON to this path")
    args = ap.parse_args()

    if args.env_file:
        load_env_file(Path(args.env_file))

    samples = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    if args.limit > 0:
        samples = samples[: args.limit]

    report: dict = {"dataset": str(args.dataset), "mode": args.mode, "samples": len(samples)}

    if args.mode == "rule":
        report["rule_coverage"] = evaluate_rule_coverage(samples)
    elif args.mode == "jsonl":
        if not args.predictions_jsonl:
            raise SystemExit("--predictions-jsonl is required when --mode jsonl")
        lines = Path(args.predictions_jsonl).read_text(encoding="utf-8").splitlines()
        rows = []
        for item, line in zip(samples, lines):
            obj = json.loads(line)
            text = str(item.get("input", ""))
            expected = parse_target_priority(item.get("output", ""))
            pred_raw = obj.get("predict", "")
            predicted = parse_target_priority(pred_raw)
            quote_valid = False
            try:
                parsed = json.loads(pred_raw)
                ev = (parsed.get("priority_review") or {}).get("evidence", "")
                quote_valid = isinstance(ev, str) and bool(ev.strip()) and ev in text
            except ValueError:
                pass
            rows.append({"expected": expected, "predicted": predicted, "quote_valid": quote_valid})
        report["metrics"] = score_predictions(rows)
    elif args.mode == "priority14b":
        analyzer = Priority14BAnalyzer(args.api_url)
        rows = []
        for item in samples:
            text = str(item.get("input", ""))
            expected = parse_target_priority(item.get("output", ""))
            res = analyzer.analyze(text)
            pr = res.priority_review or {}
            ev = pr.get("evidence", "")
            rows.append({
                "expected": expected,
                "predicted": pr.get("suggested_priority"),
                "quote_valid": isinstance(ev, str) and bool(ev.strip()) and ev in text,
                "status": res.status,
            })
        report["metrics"] = score_predictions(rows)
    elif args.mode == "llm":
        analyzer = OrderAnalyzer(LLMConfig.from_env())
        if not analyzer.enabled:
            raise SystemExit("Cloud LLM not configured; pass --env-file or set LLM_* env vars")
        rows = []
        for item in samples:
            text = str(item.get("input", ""))
            expected = parse_target_priority(item.get("output", ""))
            res = analyzer.analyze(text, None)
            pr = res.priority_review or {}
            ev = pr.get("evidence", "")
            rows.append({
                "expected": expected,
                "predicted": pr.get("suggested_priority"),
                "quote_valid": isinstance(ev, str) and bool(ev.strip()) and ev in text,
                "status": res.status,
            })
        report["metrics"] = score_predictions(rows)

    text_out = json.dumps(report, ensure_ascii=False, indent=2)
    print(text_out)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text_out, encoding="utf-8")


if __name__ == "__main__":
    main()
