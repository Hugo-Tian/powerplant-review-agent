"""微调数据导出（core/finetune.py、scripts/export_finetune.py）与训练脚本的数据检查。不需要 torch。"""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core import finetune as ft
from core.llm import SYSTEM_PROMPT, build_user_prompt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import export_finetune  # noqa: E402
import train_lora  # noqa: E402

ORDER = {"event_id": "PLANT-0001", "title": "#2机润滑油压低", "content": "主油泵出口油压降至 0.08MPa 并持续下降，轴瓦温度上升",
         "level": "普通", "unit_no": "#2", "device_type_name": "汽轮机"}
RESULT = {"score": 0.62, "push_type": "personal",
          "tags": [{"code": "TURBINE", "category": "device_type", "span": "汽轮机", "confidence": 1.0, "llm": True},
                   {"code": "KW_BEARING", "category": "keyword", "span": "轴瓦", "confidence": 0.8, "llm": False}],
          "analysis": {"status": "ok", "model": "deepseek-flash",
                       "new_terms": [{"term": "主油泵", "category": "keyword", "span": "主油泵"},
                                     {"term": "出口油压", "category": "keyword", "span": "出口油压"}],
                       "level_review": None}}


def review(action, reviewer="张工", corrected=None, comment="与本岗位相关"):
    return {"order": ORDER, "profile": {"role": "汽轮机专工", "responsible_units": ["#2"]}, "result": RESULT,
            "feedback": {"action": action, "corrected_score": corrected, "corrected_push_type": None,
                         "comment": comment, "reviewer": reviewer, "created_at": "", "feedback_id": "f"}}


class FakeStore:
    def __init__(self, orders, results, reviews, rejected=(), dispatch=()):
        self._o, self._r, self._v, self._x, self._d = orders, results, reviews, rejected, dispatch

    def all_orders(self): return self._o
    def latest_results(self): return self._r
    def reviewed_samples(self): return self._v
    def list_term_candidates(self, status=None): return [{"term": t, "category": c} for t, c in self._x]
    def latest_dispatch_runs(self, limit=200): return list(self._d)


class FinetuneTests(unittest.TestCase):
    def test_analysis_sample_uses_live_prompt_and_human_corrections(self):
        duty = {"status": "confirmed", "comment": "润滑油压持续下降", "span": "持续下降"}
        s = ft.analysis_sample(ORDER, RESULT, rejected_terms={("出口油压", "keyword")}, duty=duty, val_ratio=0.1)
        self.assertEqual(s["messages"][0]["content"], SYSTEM_PROMPT)
        self.assertEqual(s["messages"][1]["content"], build_user_prompt(ft.order_text(ORDER), "普通"))
        out = json.loads(s["messages"][2]["content"])
        self.assertEqual([t["code"] for t in out["tags"]], ["TURBINE"])  # 只取大模型给的标签
        self.assertEqual([n["term"] for n in out["new_terms"]], ["主油泵"])  # 驳回的新词被删掉
        self.assertEqual(out["priority_review"]["suggested_priority"], "紧急")
        self.assertEqual(out["priority_review"]["evidence"], "持续下降")
        self.assertEqual(out["states"], [])  # 线上输出的状态原样作为目标（这条没有）
        self.assertEqual(s["meta"]["label_source"], "human")
        self.assertFalse(s["meta"]["synthetic_order"])
        self.assertEqual(ft.check_sample(s), [])

    def test_teacher_only_sample_keeps_level_and_evidence_must_be_in_text(self):
        s = ft.analysis_sample(ORDER, RESULT, rejected_terms=set(), duty=None, val_ratio=0.1)
        self.assertIsNone(json.loads(s["messages"][2]["content"])["priority_review"]["suggested_priority"])
        self.assertEqual(s["meta"]["label_source"], "teacher")
        bad = {"status": "confirmed", "comment": "", "span": "原文没有的话"}
        self.assertIsNone(ft.analysis_sample(ORDER, RESULT, rejected_terms=set(), duty=bad, val_ratio=0.1))
        self.assertIsNone(ft.analysis_sample(ORDER, dict(RESULT, analysis={"status": "disabled"}),
                                             rejected_terms=set(), duty=None, val_ratio=0.1))

    def test_push_sample_targets_follow_the_reviewer(self):
        ok = json.loads(ft.push_sample(review("confirm"), val_ratio=0.1)["messages"][2]["content"])
        self.assertEqual(ok, {"push": True, "score": 0.62, "reason": "与本岗位相关"})
        fixed = ft.push_sample(review("correct", corrected=0.1, comment="其他专业的事"), val_ratio=0.1)
        self.assertEqual(json.loads(fixed["messages"][2]["content"])["push"], False)
        self.assertNotIn("张工", json.dumps(fixed, ensure_ascii=False))  # 审核人只留哈希
        self.assertTrue(ft.push_sample(review("confirm", reviewer="模拟审核（规则）"), val_ratio=0.1)["meta"]["simulated"])

    def test_split_is_per_order_and_stable(self):
        self.assertEqual(ft.split_of("X-1", 0.5), ft.split_of("X-1", 0.5))
        splits = {ft.split_of(f"X-{i}", 0.2) for i in range(200)}
        self.assertEqual(splits, {"train", "val"})
        self.assertEqual({ft.split_of(f"X-{i}", 0.0) for i in range(50)}, {"train"})

    def test_check_sample_rejects_bad_rows(self):
        self.assertTrue(ft.check_sample({"messages": [{"role": "user", "content": "x"}]}))
        s = ft.push_sample(review("confirm"), val_ratio=0.1)
        s["messages"][2]["content"] = "不是 JSON"
        self.assertEqual(ft.check_sample(s), ["assistant 不是 JSON"])

    def test_export_skips_eval_orders_and_simulated_reviews(self):
        synth = dict(ORDER, event_id="SYNTH-00009", title="【模拟】" + ORDER["title"])
        store = FakeStore(
            orders=[ORDER, synth, dict(ORDER, event_id="HOLD4-01")],
            results={("u1", "PLANT-0001"): RESULT, ("u1", "SYNTH-00009"): RESULT, ("u1", "HOLD4-01"): RESULT},
            reviews=[review("confirm"), review("confirm", reviewer="模拟审核（规则）")],
            dispatch=[{"event_id": "PLANT-0001", "urgency": {"level_span": "持续下降"},
                       "suspected_emergency": {"status": "confirmed", "comment": ""}}])
        exclude = frozenset(export_finetune.eval_event_ids())
        self.assertIn("HOLD4-01", exclude)
        self.assertIn("SA-01", exclude)
        samples, skipped = export_finetune.build(store, exclude=exclude)
        self.assertEqual(skipped["eval_set"], 1)
        self.assertEqual(skipped["simulated_review"], 1)
        tasks = sorted((s["meta"]["task"], s["meta"]["event_id"]) for s in samples)
        self.assertEqual(tasks, [("order_analysis", "PLANT-0001"), ("order_analysis", "SYNTH-00009"),
                                 ("push_review", "PLANT-0001")])
        plant = next(s for s in samples if s["meta"]["event_id"] == "PLANT-0001" and s["meta"]["task"] == "order_analysis")
        self.assertEqual(plant["meta"]["human_edits"], ["值班人员确认紧急"])
        self.assertTrue(next(s for s in samples if s["meta"]["event_id"] == "SYNTH-00009")["meta"]["synthetic_order"])
        only_human, sk = export_finetune.build(store, exclude=exclude, human_only=True)
        self.assertEqual(sk["teacher_only"], 1)

    def test_train_preflight_flags_synthetic_data(self):
        with TemporaryDirectory() as d:
            synth = dict(ORDER, title="【模拟】演示")
            s = ft.analysis_sample(synth, RESULT, rejected_terms=set(), duty=None, val_ratio=0.0)
            Path(d, "train.jsonl").write_text(json.dumps(s, ensure_ascii=False) + "\n", encoding="utf-8")
            rows = train_lora.load(Path(d, "train.jsonl"), None)
            info = train_lora.inspect(rows, train_lora.load(Path(d, "val.jsonl"), None))
            self.assertEqual((info["train"], info["val"], info["synthetic_or_simulated"]), (1, 0, 1))
            self.assertEqual(train_lora.load(Path(d, "train.jsonl"), ["push_review"]), [])


class FakeTokenizer:
    """Each message = its length in tokens; the generation prompt adds one token."""
    eos_token = "</s>"

    def apply_chat_template(self, msgs, tokenize=True, add_generation_prompt=False):
        ids = [i for m in msgs for i in range(len(m["content"]))]
        return ids + [7] if add_generation_prompt else ids

    def __call__(self, text, add_special_tokens=False):
        return {"input_ids": [9] * len(text)}


class TokenizeTests(unittest.TestCase):
    def test_loss_only_on_answer(self):
        s = {"messages": [{"role": "system", "content": "ab"}, {"role": "user", "content": "cde"},
                          {"role": "assistant", "content": "{}"}]}
        t = train_lora.tokenize(FakeTokenizer(), s, 100)
        n_prompt = 2 + 3 + 1
        self.assertEqual(t["labels"][:n_prompt], [-100] * n_prompt)
        self.assertTrue(all(x != -100 for x in t["labels"][n_prompt:]))
        self.assertEqual(len(t["labels"]), len(t["input_ids"]))
        self.assertIsNone(train_lora.tokenize(FakeTokenizer(), s, 3))


if __name__ == "__main__":
    unittest.main()
