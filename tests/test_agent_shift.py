"""值班长智能体（openJiuwen ReActAgent），用本地假 OpenAI 兼容服务端驱动。

openjiuwen 需要 Python 3.11-3.13；没装时依赖它的用例跳过，纯函数用例照常运行。
"""
import importlib.util
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core.agent_shift import text_similarity

HAS_JW = importlib.util.find_spec("openjiuwen") is not None
ROOT = Path(__file__).resolve().parents[1]

if HAS_JW:
    from fastapi.testclient import TestClient

    from core.llm import LLMClient, LLMConfig
    from demo_api import create_app
    from tests.test_agent import ScriptedModel
    from tests.test_agent_dispatch import FakeAgentsOpenAI

SHIFT = json.loads((ROOT / "data/synthetic/shift_cases.json").read_text(encoding="utf-8"))["shifts"][0]
REPORT = [
    {"calls": [("list_shift_orders", {})]},
    {"calls": [("compare_orders", {"a": "SA-02", "b": "SA-05"})]},
    {"calls": [("submit_shift_report", {"summary": "测试", "findings": [
        {"type": "duplicate", "event_ids": ["SA-02", "SA-05"], "summary": "B磨出口温度高录了两次", "suggestion": "合并",
         "evidence": [{"tool": "compare_orders", "fact": "同一机组，原文相似"}, {"tool": "unit_history", "fact": "没调用过"}]},
        {"type": "repeated", "event_ids": ["SA-01", "SA-03"], "summary": "凝结水泵", "suggestion": "x",
         "evidence": [{"tool": "list_shift_orders", "fact": "两条凝结水泵"}]},
        {"type": "repeated", "event_ids": ["SA-01", "SA-07", "NOT-IN-SHIFT"], "summary": "#2机A凝泵接连出问题",
         "suggestion": "通知汽机专工", "evidence": [{"tool": "list_shift_orders", "fact": "振动、轴承温度先后出现"}]},
        {"type": "nonsense", "event_ids": ["SA-04"], "summary": "x", "suggestion": "x", "evidence": []}]})]},
    {"content": "完成"},
]


@unittest.skipUnless(HAS_JW, "openjiuwen 未安装（需要 Python 3.11-3.13）")
class ShiftAgentTests(unittest.TestCase):
    def test_report_is_checked_against_the_shift(self):
        # 假服务按 system prompt 区分智能体；值班长的提示词不含“岗位代理”，落在默认键上
        with FakeAgentsOpenAI({"urgency": REPORT}) as fake, TemporaryDirectory() as tmp:
            cfg = LLMConfig("openai", "k", "deepseek-flash", f"http://127.0.0.1:{fake.port}/v1")
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=cfg, llm_client=LLMClient(cfg, ScriptedModel([]).transport()))
            with TestClient(app) as c:
                c.post("/users", json={"user_id": "u1", "role": "汽轮机专工", "responsible_units": ["#1"]})
                for o in SHIFT["orders"]:
                    c.post("/predict", json={"order": o, "user_id": "u1"}).raise_for_status()
                run = c.post("/shift/review", json={"event_ids": [o["event_id"] for o in SHIFT["orders"]]}).json()
                latest = c.get("/shift/latest").json()
        self.assertEqual(run["status"], "ok", run.get("error"))
        self.assertEqual(latest["run_id"], run["run_id"])
        got = {(f["type"], tuple(f["event_ids"])) for f in run["findings"]}
        # 跨机组的 repeated、无效类型被丢弃；班次外的工单号被去掉
        self.assertEqual(got, {("duplicate", ("SA-02", "SA-05")), ("repeated", ("SA-01", "SA-07"))})
        dup = next(f for f in run["findings"] if f["type"] == "duplicate")
        self.assertEqual([e["tool"] for e in dup["evidence"]], ["compare_orders"])  # 没调用过的工具不算证据
        self.assertTrue(any("不同机组" in n for n in run["notes"]))
        self.assertTrue(any("NOT-IN-SHIFT" in n for n in run["notes"]))
        self.assertGreater(run["usage"]["calls"], 0)


class ShiftPureTests(unittest.TestCase):
    def test_text_similarity(self):
        a = SHIFT["orders"][1]["content"]   # SA-02
        b = SHIFT["orders"][4]["content"]   # SA-05：同一件事换了说法
        c = SHIFT["orders"][5]["content"]   # SA-06：无关
        self.assertGreater(text_similarity(a, b), text_similarity(a, c))
        self.assertEqual(text_similarity("", "x"), 0.0)


if __name__ == "__main__":
    unittest.main()
