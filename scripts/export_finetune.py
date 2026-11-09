"""Export reviewed records as fine-tuning data (chat-format JSONL) for a local model.

Writes <out>/train.jsonl, <out>/val.jsonl and <out>/manifest.json. Two tasks (see core/finetune.py):
  order_analysis  same prompt as the live order-understanding call; targets = the live model's output
                  corrected by people (duty-confirmed emergencies, rejected new terms)
  push_review     should this order go to this engineer; targets = engineers' confirm / correct reviews

Excluded by default:
  * every order in the evaluation sets (data/synthetic/hard_cases*.json, shift_cases.json), so a
    fine-tuned model can still be evaluated on them;
  * reviews written by scripts/simulate_review.py (rule-generated; training on them only teaches the
    rules back). --include-simulated keeps them, for testing the pipeline only.
Reviewer names are replaced by a hash; engineers appear only as role + units. No model is called.

Usage:
  python scripts/export_finetune.py --db data/demo.sqlite3 --out data/finetune
  python scripts/export_finetune.py --human-only          # drop teacher-only order_analysis samples
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import finetune as ft  # noqa: E402
from core.sqlite_store import SQLiteOrderStore  # noqa: E402


def eval_event_ids() -> set:
    ids = set()
    for f in (ROOT / "data/synthetic").glob("hard_cases*.json"):
        ids |= {c["event_id"] for c in json.loads(f.read_text(encoding="utf-8"))["cases"]}
    shifts = ROOT / "data/synthetic/shift_cases.json"
    if shifts.exists():
        for s in json.loads(shifts.read_text(encoding="utf-8"))["shifts"]:
            ids |= {o["event_id"] for o in s["orders"]}
    return ids


def duty_decisions(store) -> dict:
    """event_id -> {status, comment, span} for suspected emergencies that duty staff decided."""
    out = {}
    for run in store.latest_dispatch_runs(limit=100000):
        s = run.get("suspected_emergency") or {}
        if s.get("status") in ("confirmed", "rejected"):
            span = (run.get("urgency") or {}).get("level_span") or next(
                (u.get("span") for u in s.get("by_roles") or [] if u.get("span")), None)
            out[run["event_id"]] = {"status": s["status"], "comment": s.get("comment") or "", "span": span}
    return out


def build(store, *, val_ratio=0.1, include_simulated=False, human_only=False, exclude=frozenset()) -> tuple[list, dict]:
    orders = {o["event_id"]: o for o in store.all_orders()}
    skipped = {"eval_set": 0, "simulated_review": 0, "teacher_only": 0, "no_analysis": 0, "bad_format": 0}
    samples = []

    rejected = {(t["term"], t["category"]) for t in store.list_term_candidates("rejected")}
    duty = duty_decisions(store)
    one_result = {}
    for (_, event_id), result in sorted(store.latest_results().items()):
        one_result.setdefault(event_id, result)  # 工单理解与人无关，每条工单取一个结果即可
    for event_id, result in one_result.items():
        if event_id in exclude:
            skipped["eval_set"] += 1
            continue
        s = ft.analysis_sample(orders[event_id], result, rejected_terms=rejected, duty=duty.get(event_id),
                               val_ratio=val_ratio) if event_id in orders else None
        if s is None:
            skipped["no_analysis"] += 1
        elif human_only and s["meta"]["label_source"] != "human":
            skipped["teacher_only"] += 1
        else:
            samples.append(s)

    for r in store.reviewed_samples():
        if r["order"]["event_id"] in exclude:
            skipped["eval_set"] += 1
            continue
        s = ft.push_sample(r, val_ratio=val_ratio)
        if s["meta"]["simulated"] and not include_simulated:
            skipped["simulated_review"] += 1
            continue
        samples.append(s)

    good = []
    for s in samples:
        if ft.check_sample(s):
            skipped["bad_format"] += 1
        else:
            good.append(s)
    return good, skipped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data/demo.sqlite3"))
    ap.add_argument("--out", default=str(ROOT / "data/finetune"))
    ap.add_argument("--val-ratio", type=float, default=0.1)
    ap.add_argument("--include-simulated", action="store_true", help="keep rule-simulated reviews (pipeline tests only)")
    ap.add_argument("--human-only", action="store_true", help="only samples whose target a person decided or edited")
    args = ap.parse_args()

    store = SQLiteOrderStore(Path(args.db))
    samples, skipped = build(store, val_ratio=args.val_ratio, include_simulated=args.include_simulated,
                             human_only=args.human_only, exclude=frozenset(eval_event_ids()))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for split in ("train", "val"):
        with open(out / f"{split}.jsonl", "w", encoding="utf-8", newline="\n") as f:
            for s in samples:
                if s["meta"]["split"] == split:
                    f.write(json.dumps(s, ensure_ascii=False) + "\n")
    warnings = []
    if args.include_simulated:
        warnings.append("含模拟审核记录（规则生成），只能用于测试管线，不能用于报告效果")
    n_syn = sum(bool(s["meta"].get("synthetic_order")) for s in samples)
    if n_syn:
        warnings.append(f"{n_syn} / {len(samples)} 条样本来自模拟工单：只能用于测试管线，训练结果不能当作效果报告")
    if not any(s["meta"]["label_source"] == "human" for s in samples):
        warnings.append("没有人工标签：order_analysis 全部是教师模型输出（蒸馏），push_review 为空")
    manifest = {"format": ft.FORMAT_VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
                "db": Path(args.db).name, "val_ratio": args.val_ratio, "include_simulated": args.include_simulated,
                "human_only": args.human_only, "counts": ft.summarize(samples), "skipped": skipped, "warnings": warnings}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
