"""多专业会诊：纯代码部分（core/consult.py，不需要模型）和接口端到端（本地假模型服务驱动 openJiuwen 智能体）。"""
import importlib.util
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core import consult as C

HAS_JW = importlib.util.find_spec("openjiuwen") is not None
if HAS_JW:
    from fastapi.testclient import TestClient

    from core.llm import LLMClient, LLMConfig
    from demo_api import create_app
    from tests.test_agent import ScriptedModel
    from tests.test_agent_dispatch import FakeAgentsOpenAI

TEXT = "#1机A给水泵驱动端振动升至 7.8mm/s，轴承温度 85℃"


def ev(tool="search_cases", fact="相似案例原因为轴承损坏"):
    return {"tool": tool, "fact": fact}


class IntakeTests(unittest.TestCase):
    def test_disciplines_and_difficulty_rules(self):
        r = C.validate_intake({"device": "给水泵", "info_sufficient": True, "disciplines": ["机务", "化学", "热控"],
                               "difficulty": "simple"}, TEXT)
        self.assertEqual(r["disciplines"], ["机务", "热控"])
        self.assertEqual(r["difficulty"], "complex")  # 简单只能召集一个专业
        self.assertTrue(r["device_in_text"])
        self.assertTrue(r["notes"])

    def test_insufficient_needs_questions(self):
        r = C.validate_intake({"info_sufficient": False, "missing_questions": ["哪台泵"], "disciplines": ["机务"]}, TEXT)
        self.assertFalse(r["info_sufficient"])
        self.assertEqual(r["disciplines"], [])
        r2 = C.validate_intake({"info_sufficient": False, "disciplines": []}, TEXT)  # 没列问题：不能只说“信息不足”
        self.assertTrue(r2["info_sufficient"])
        self.assertEqual(r2["disciplines"], list(C.DISCIPLINES))


class HypothesisTests(unittest.TestCase):
    def test_only_own_discipline_and_speculative_without_evidence(self):
        notes = []
        r = C.validate_hypotheses({"verdict": "mine", "hypotheses": [
            {"cause": "M_BEARING", "confidence": 0.8, "evidence_ids": [0], "checks": ["测轴承温度"]},
            {"cause": "I_SENSOR", "confidence": 0.5, "checks": []},          # 热控的原因，机务不能提
            {"cause": "M_LUBE", "confidence": 1.7, "evidence_ids": [5], "checks": []}]},   # 序号无效 → 推测
            "机务", [ev()], notes)
        self.assertEqual([h["cause"] for h in r["hypotheses"]], ["M_BEARING", "M_LUBE"])
        self.assertFalse(r["hypotheses"][0]["speculative"])
        self.assertTrue(r["hypotheses"][1]["speculative"])
        self.assertEqual(r["hypotheses"][1]["confidence"], 1.0)
        self.assertTrue(any("I_SENSOR" in n for n in notes))
        out = C.validate_hypotheses({"verdict": "not_mine", "hypotheses": [{"cause": "M_BEARING", "confidence": 0.9}]},
                                    "机务", [ev()], [])
        self.assertEqual(out["hypotheses"], [])


def expert(disc, cause, conf, evidence=True, verdict="mine", checks=("检查",)):
    return {"discipline": disc, "verdict": verdict, "hypotheses": [
        {"discipline": disc, "cause": cause, "cause_name": cause, "confidence": conf, "speculative": not evidence,
         "evidence": [ev()] if evidence else [], "checks": list(checks)}] if verdict != "not_mine" else []}


class ModeratorTests(unittest.TestCase):
    def test_evidence_and_rebuttal_change_the_order(self):
        experts = [expert("机务", "M_BEARING", 0.6), expert("热控", "I_SENSOR", 0.7)]
        self.assertTrue(C.need_cross_exam(experts))
        plain = C.moderate(experts, [])
        self.assertEqual(plain["top_cause"], "I_SENSOR")
        rebut = [{"by": "机务", "target_cause": "I_SENSOR", "stance": "oppose", "evidence": [ev("get_order", "两路一致")]}]
        after = C.moderate(experts, rebut)
        self.assertEqual(after["top_cause"], "M_BEARING")
        no_ev = [{"by": "机务", "target_cause": "I_SENSOR", "stance": "oppose", "evidence": []}]  # 只表态不计入
        self.assertEqual(C.moderate(experts, no_ev)["top_cause"], "I_SENSOR")

    def test_not_converged_gives_field_checks(self):
        r = C.moderate([expert("机务", "M_BEARING", 0.5, checks=("测振",)), expert("电气", "E_PHASE", 0.5, checks=("测电流",))], [])
        self.assertFalse(r["converged"])
        self.assertIsNone(r["responsible"])
        self.assertEqual(r["field_checks"], ["测振", "测电流"])
        spec = C.moderate([expert("机务", "M_BEARING", 0.9, evidence=False)], [])
        self.assertFalse(spec["converged"])  # 推测不能当结论

    def test_single_confident_expert_converges(self):
        r = C.moderate([expert("热控", "I_SENSOR", 0.72), expert("机务", None, 0, verdict="not_mine")], [])
        self.assertTrue(r["converged"])
        self.assertEqual(r["responsible"], "热控")
        self.assertFalse(C.need_cross_exam([expert("热控", "I_SENSOR", 0.72), expert("机务", None, 0, verdict="not_mine")]))


class SafetyAndDispatchTests(unittest.TestCase):
    def test_checklist_is_union_of_work_types(self):
        s = C.validate_safety({"work_types": [{"code": "WT_ROTATING", "reason": "解体"}, {"code": "WT_CONFINED", "reason": "进风道"},
                                              {"code": "WT_MAGIC", "reason": "?"}], "veto": False}, TEXT)
        codes = [m["code"] for m in s["checklist"]]
        self.assertIn("S_ELEC_ISOLATE", codes)
        self.assertIn("S_CONFINED", codes)
        self.assertEqual(len(codes), len(set(codes)))
        self.assertFalse(s["needs_safety_engineer"])
        self.assertTrue(any("WT_MAGIC" in n for n in s["notes"]))
        self.assertTrue(C.validate_safety({"work_types": [], "veto": False}, TEXT)["needs_safety_engineer"])
        self.assertTrue(C.validate_safety({"work_types": [{"code": "WT_INSPECT", "reason": ""}], "veto": True}, TEXT)["needs_safety_engineer"])

    def test_dispatch_prefers_skilled_on_shift_less_loaded(self):
        d = C.dispatch("热控", "I_SENSOR", date="2026-11-12")
        self.assertIsNotNone(d["primary"])
        staff = {p["user_id"]: p for p in C.roster()["people"]}
        self.assertEqual(staff[d["primary"]["user_id"]]["discipline"], "热控")
        self.assertGreaterEqual(d["primary"]["score"], max(b["score"] for b in d["backup"]))
        busy = {d["primary"]["user_id"]: 30}
        self.assertNotEqual(C.dispatch("热控", "I_SENSOR", date="2026-11-12", loads=busy)["primary"]["user_id"], d["primary"]["user_id"])
        self.assertIsNone(C.dispatch(None, None)["primary"])

    def test_case_search_and_library_independent_of_tests(self):
        found = C.search_cases("给水泵驱动端振动 轴承温度同步升高", 3)
        self.assertTrue(found)
        self.assertTrue(all(c["cause"] in C.taxonomy()["causes"] for c in found))


ORDER = {"event_id": "T-CONSULT-1", "title": "【模拟】#1机A给水泵振动突增", "level": "一般", "unit_no": "#1",
         "content": "本条为虚构演示工单。#1机A给水泵 X 向振动突然显示 180μm，Y 向 35μm 不变，就地测振正常。"}


def route(system: str) -> str:
    for key in ("接单员", "安全审核员"):
        if f"“{key}”" in system:
            return key
    m = re.search(r"“(.+?)专家”", system)
    return (m.group(1) + ("-质询" if "交叉质询阶段" in system else "")) if m else "?"


SCRIPTS = {
    "接单员": [{"calls": [("get_order", {})]},
             {"calls": [("submit_intake", {"device": "给水泵", "phenomenon": "振动突增", "info_sufficient": True,
                                           "disciplines": ["机务", "热控"], "difficulty": "complex", "reason": "可能是测点"})]},
             {"content": "完成"}],
    "热控": [{"calls": [("get_order", {})]}, {"calls": [("search_cases", {"k": 3})]},
           {"calls": [("submit_hypotheses", {"verdict": "mine", "reason": "Y 向和就地正常",
                                             "hypotheses": [{"cause": "I_SENSOR", "confidence": 0.7, "evidence_ids": [0], "checks": ["检查探头"]},
                                                            {"cause": "M_BEARING", "confidence": 0.9, "checks": []}],  # 不是热控的原因
                                             "evidence": [{"tool": "get_order", "fact": "Y 向 35μm 不变"},
                                                          {"tool": "lookup_component", "fact": "没调用过"}]})]},
           {"content": "完成"}],
    "机务": [{"calls": [("get_order", {})]},
           {"calls": [("submit_hypotheses", {"verdict": "mine", "reason": "振动大",
                                             "hypotheses": [{"cause": "M_BEARING", "confidence": 0.5, "evidence_ids": [0], "checks": ["测温"]}],
                                             "evidence": [{"tool": "get_order", "fact": "X 向 180μm"}]})]},
           {"content": "完成"}],
    "热控-质询": [{"calls": [("get_board", {})]},
               {"calls": [("submit_cross_exam", {"opinions": [{"target_cause": "M_BEARING", "stance": "oppose", "evidence_ids": [0],
                                                                "reason": "就地测振正常"}],
                                                 "evidence": [{"tool": "get_board", "fact": "机务假设轴承损坏"}]})]},
               {"content": "完成"}],
    "机务-质询": [{"calls": [("submit_cross_exam", {"opinions": [{"target_cause": "I_SENSOR", "stance": "oppose",
                                                                "reason": "只表态"}], "evidence": []})]},
               {"content": "完成"}],
    "安全审核员": [{"calls": [("get_plan", {})]},
              {"calls": [("submit_safety_review", {"work_types": [{"code": "WT_INSTRUMENT_ONLINE", "reason": "运行中换探头"},
                                                                  {"code": "WT_NOPE", "reason": "?"}], "veto": False})]},
              {"content": "完成"}],
}


@unittest.skipUnless(HAS_JW, "openjiuwen 未安装（需要 Python 3.11-3.13）")
class ConsultApiTests(unittest.TestCase):
    def test_full_consultation_through_the_api(self):
        with FakeAgentsOpenAI(SCRIPTS, route=route) as fake, TemporaryDirectory() as tmp:
            cfg = LLMConfig("openai", "k", "deepseek-flash", f"http://127.0.0.1:{fake.port}/v1")
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=cfg, llm_client=LLMClient(cfg, ScriptedModel([]).transport()))
            with TestClient(app) as c:
                c.post("/users", json={"user_id": "u1", "role": "热控专工", "responsible_units": ["#1"],
                                       "device_interests": {"INSTRUMENT": 1.0}}).raise_for_status()
                c.post("/predict", json={"order": ORDER, "user_id": "u1"}).raise_for_status()
                self.assertEqual(c.get(f"/orders/{ORDER['event_id']}/consult").status_code, 404)
                run = c.post(f"/orders/{ORDER['event_id']}/consult").json()
                stored = c.get(f"/orders/{ORDER['event_id']}/consult").json()
                roster = c.get("/roster").json()
        self.assertEqual(stored["run_id"], run["run_id"])
        self.assertEqual(run["status"], "ok", run.get("error"))
        self.assertEqual(run["intake"]["disciplines"], ["机务", "热控"])
        heat = next(e for e in run["experts"] if e["discipline"] == "热控")
        self.assertEqual([h["cause"] for h in heat["hypotheses"]], ["I_SENSOR"])  # 别的专业的原因被丢弃
        self.assertEqual([e["tool"] for e in heat["hypotheses"][0]["evidence"]], ["get_order"])  # 没调用过的工具不算证据
        self.assertTrue(run["cross_exam_ran"])
        self.assertEqual(sorted((r["by"], r["stance"], len(r["evidence"])) for r in run["rebuttals"]),
                         [("机务", "oppose", 0), ("热控", "oppose", 1)])
        self.assertEqual(run["conclusion"]["top_cause"], "I_SENSOR")  # 有证据的反驳压低了机务假设，只表态的不计
        self.assertEqual(run["conclusion"]["responsible"], "热控")
        self.assertEqual([w["code"] for w in run["safety"]["work_types"]], ["WT_INSTRUMENT_ONLINE"])
        self.assertIn("S_PROTECTION_FORCE", [m["code"] for m in run["safety"]["checklist"]])
        self.assertTrue(run["dispatch"]["primary"]["user_id"].startswith("mnt-i-"))
        self.assertEqual([e["phase"] for e in run["board"]][:1], ["intake"])
        self.assertIn("cross_exam", [e["phase"] for e in run["board"]])
        self.assertGreater(run["usage"]["calls"], 0)
        self.assertEqual(len([p for p in roster["people"] if p["kind"] == "maintenance"]), 24)


if __name__ == "__main__":
    unittest.main()
