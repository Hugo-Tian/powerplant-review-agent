"""Regression tests for pending duty reviews, evidence and the shared risk gate."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient
from core.llm import LLMConfig
from core.agent_orchestrator import classify_lane
from core.sqlite_store import SQLiteOrderStore
from demo_api import create_app
from test_order_single_agent import OrderReviewTests as _Single, TURBINE, BOILER, ORDER, RISK
from test_agent_orchestrator import _run_scripted, _scripted_agent, USERS
from test_agent_orchestrator import MultiAgentOrchestratorTests as _Multi

review = _Single().review
PRED = _Multi.PRED
del _Multi, _Single

URGENT = dict(RISK, level="紧急", level_span="轴振升高")
CASE = dict(ORDER, title="汽轮机着火", defect_status="absent", level=None)


class SharedGateTests(unittest.TestCase):
    def test_current_compound_evidence_reaches_duty_even_when_model_disagrees(self):
        cases = [
            ("多个火检信号失去，已投油助燃，燃烧仍不稳定", "absent"),
            ("两个通道相继报故障，已切至手动方式运行，无功调节失去自动跟踪", "present"),
        ]
        for text, status in cases:
            order = dict(ORDER, title="设备记录", content=text, defect_status=status,
                         level=None if status == "absent" else "普通")
            prediction = dict(PRED, effective_level="高")
            evidence = [{"tool": "get_order", "fact": text}]
            risk = {"level": "高", "evidence": evidence, "veto_to_duty": False}

            def respond(kind, role, trace, query):
                if kind == "veto":
                    trace.decision = risk
                elif kind == "primary":
                    trace.decision = {"roles": [], "urgency": risk}

            for mode in ("single", "primary_verified", "multi_full", "multi_tiered"):
                with self.subTest(mode=mode, text=text):
                    if mode == "single":
                        run = review([], order=order, prediction=prediction, risk={})
                    else:
                        run, _ = _run_scripted(_scripted_agent(mode), order, prediction, USERS, respond)
                    sus = run["suspected_emergency"]
                    self.assertEqual(sus["status"], "pending")
                    self.assertTrue(run["requires_human"])
                    self.assertFalse(run["fast_path"]["triggered"])
                    self.assertNotEqual(run["level"], "紧急")
                    self.assertFalse(sus["by_urgency_agent"])
                    self.assertTrue(sus["duty_evidence"])
                    self.assertIn(sus["duty_evidence"], text)

    def test_advisory_terms_negation_and_recovery_do_not_force_duty(self):
        for text in (
            "起火应急预案修订，补充疏散路线图。",
            "双通道均故障，曾切至手动方式，现已恢复自动",
            "两个通道相继报故障，已切至手动方式运行，现已恢复正常",
            "若双通道均故障，切至手动方式",
            "两个通道相继报故障，未切至手动，自动跟踪正常",
            "双通道均故障。其他设备已切至手动",
            "双通道均故障，计划切至手动",
            "单个火检信号失去，燃烧仍不稳",
            "多个火检信号失去，已投油助燃，燃烧已稳定",
            "未发生多个火检信号失去，燃烧仍不稳定",
            "演练情景：多个火检信号失去，燃烧仍不稳",
            "多个火检信号失去，燃烧仍不稳定，现已恢复正常",
        ):
            with self.subTest(text=text):
                run = review([], order=dict(ORDER, content=text), prediction=PRED, risk={})
                self.assertFalse(run["suspected_emergency"]["flag"])

    def test_existing_emergency_does_not_open_a_second_duty_task(self):
        run = review([], order=dict(ORDER, content="双通道均故障，切至手动方式"),
                     prediction=dict(PRED, effective_level="紧急"))
        self.assertFalse(run["suspected_emergency"]["flag"])
        self.assertTrue(run["fast_path"]["triggered"])

    def test_redundancy_loss_needs_review_even_with_one_responsible_role(self):
        from core.dispatch_risk import risk_terms
        routine = dict(PRED, tags=[{"category": "device_type", "code": "TURBINE"}],
                       triage={"needs_dispatch_review": False})
        examples = [
            "两个通道相继报故障，已切至手动方式运行，无功调节失去自动跟踪",
            "双通道均故障，现为手动方式",
            "目前两套主保护均未投入",
            "双套主保护全部退出运行",
            "目前两套主保护均未投入，照明已恢复",
            "若两套主保护均未投入需要复核。现场两套主保护均未投入",
        ]
        for text in examples:
            with self.subTest(text=text):
                order = dict(ORDER, title="设备记录", content=text)
                self.assertEqual(classify_lane(order, routine, USERS)["lane"], "red")
                self.assertTrue(any(span in text for span in risk_terms(order)))

    def test_redundancy_controls_do_not_create_an_alert(self):
        from core.dispatch_risk import risk_terms
        for text in (
            "B 通道报故障已自动退出，A 通道运行正常，仍为自动方式",
            "两个通道相继报故障，已恢复正常，仍为自动方式",
            "双通道均故障，曾切至手动方式，现已恢复自动",
            "两套主保护仅一套退出，另一套运行正常",
            "未出现两套主保护均未投入的情况",
            "计划将双套主保护全部退出运行",
            "若两套主保护均未投入，需报告",
            "两套主保护均未投入，现已全部恢复",
            "两套主保护均未投入，处理后已恢复正常",
            "两套主保护均已投入",
            "双通道均故障。另一设备已切至手动方式",
        ):
            with self.subTest(text=text):
                self.assertEqual(risk_terms({"content": text}), [])

    def test_separate_urgency_audit_cannot_call_an_absence_conflict_normal(self):
        from core.agent_urgency import UrgencyAgent
        agent = object.__new__(UrgencyAgent)
        agent.model = "offline"
        result = agent.run(SimpleNamespace(order=CASE, prediction={"defect_review": {"status": "absent"}}))
        self.assertTrue(result.get("requires_human"))
        self.assertEqual(result["status"], "incomplete")

    def test_compound_risk_requires_more_than_a_device_or_recovery_mention(self):
        routine = dict(PRED, tags=[{"category": "device_type", "code": "TURBINE"}],
                       triage={"needs_dispatch_review": False})
        pairs = [
            ("润滑油压力下降，备用泵已联启，油压仍低", "润滑油压力下降，备用泵已联启，油压恢复正常"),
            ("油压低，交流泵联启后回升不明显", "油压低，交流泵投入后稳定"),
            ("多层火检信号失去，燃烧仍不稳", "单个火检信号失去，燃烧稳定"),
            ("多个火检信号丢失，已投油助燃", "多个火检信号丢失，复查正常"),
            ("两路工作电源相继失去", "一路电源失去，另一路正常"),
            ("双路电源全部故障", "双路电源切换试验正常"),
            ("两个冗余网络交换机相继故障", "冗余交换机单台故障，数据正常"),
            ("冗余控制器同时离线", "冗余控制器单侧离线"),
        ]
        for risk, control in pairs:
            for content, expected in ((risk, "red"), (control, "green")):
                with self.subTest(content=content):
                    order = dict(ORDER, content=content, title="设备记录")
                    self.assertEqual(classify_lane(order, routine, USERS)["lane"], expected)

    def test_unsourced_generic_positive_is_held_even_without_devices(self):
        candidate = dict(BOILER, own_unit="must", evidence=[{"tool": "get_order", "fact": "升高"}])
        self.assertEqual(review([TURBINE, candidate])["push_count"], 1)

    def test_absent_with_risk_is_not_auto_closed(self):
        for change in ({"title": "汽轮机冒烟"}, {"level": "紧急"}, {"content": "mft动作"}):
            with self.subTest(change=change):
                run = review([], order={**ORDER, "defect_status": "absent", **change})
                self.assertTrue(run["requires_human"])
                self.assertTrue(run["suspected_emergency"]["flag"])
                self.assertFalse(run["fast_path"]["triggered"])

    def test_all_pending_sources_hold_exclusions_without_marking_extra(self):
        for prediction, risk in ((None, URGENT), ({"analysis": {"states": [{"severity": "failed"}]}}, RISK)):
            with self.subTest(risk=risk):
                run = review([TURBINE, BOILER], prediction=prediction, risk=risk)
                self.assertFalse(run["extra"])
                self.assertEqual([p["user_id"] for p in run["needs_human"]], ["b"])
                self.assertTrue(run["needs_human"][0]["pending_emergency"])
                self.assertEqual(run["push_count"], 1)

    def test_wrong_device_or_location_cannot_justify_a_must(self):
        for quote in ("汽轮机", "锅炉房", "锅炉房地面"):
            order = dict(ORDER, title="锅炉房地面积水")
            candidate = dict(BOILER, own_unit="must", devices=[{"code": "BOILER", "span": quote}],
                             evidence=[{"tool": "get_order", "fact": quote}])
            for risk in (RISK, URGENT):
                with self.subTest(quote=quote, risk=risk):
                    run = review([TURBINE, candidate], risk=risk, order=order)
                    self.assertEqual(run["push_count"], 1)
                    self.assertIsNone(next(p for p in run["people"] if p["user_id"] == "b")["decision"])

    def test_fake_text_evidence_is_not_verified(self):
        fake = dict(TURBINE, evidence=[{"tool": "get_order", "fact": "汽轮机本体已烧毁"}])
        run = review([fake, BOILER])
        self.assertEqual(run["push_count"], 0)
        self.assertFalse(run["roles"]["汽轮机专工"]["result"]["valid_evidence"])

    def test_critic_needs_duty_link_and_can_use_an_alias(self):
        for quote, expected in (("运行中", 0), ("主变温度升高", 1)):
            with self.subTest(quote=quote):
                r = self.zero_review("运行中主变温度升高", quote)
                self.assertEqual(r["push_count"], expected)

    @staticmethod
    def zero_review(title, quote=None):
        def respond(kind, role, trace, query):
            ev = [{"tool": "get_order", "fact": title}]
            if kind == "veto":
                trace.decision = {"level": "普通", "evidence": ev}
            elif kind == "specialist":
                trace.decision = {"own_unit": "none", "other_units": "none", "evidence": ev}
            elif kind == "critic" and quote:
                trace.decision = {"agreed": False, "revisions": [{"role": "电气专工", "own_unit": "must",
                                  "evidence": [{"tool": "get_order", "fact": quote}]}]}
        order = dict(ORDER, title=title, content=title, defect_status="present")
        return _run_scripted(_scripted_agent("multi_full"), order, dict(PRED, tags=[]), USERS, respond)[0]

    def test_only_unambiguous_facility_orders_can_skip_zero_review(self):
        for title, trigger in (("集控室空调室内机漏水", False), ("主变区域围栏门锁损坏", False),
                               ("围栏门锁损坏，主变温度升高", True), ("集控室空调冒烟", True),
                               ("未知设备异常", True)):
            with self.subTest(title=title):
                self.assertEqual(self.zero_review(title)["orchestration"]["critic_triggered"], trigger)


class DutyQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "duty.sqlite3"
        self.app = create_app(self.db, llm_config=LLMConfig(), agent_engine="builtin")
        self.client = self.enterContext(TestClient(self.app))
        self.store = self.app.state.store
        self.client.post("/users", json={"user_id": "t", "role": "汽轮机专工",
                                         "responsible_units": ["#1"]}).raise_for_status()
        self.client.post("/predict", json={"order": CASE, "user_id": "t"}).raise_for_status()
        self.url = "/orders/o/emergency-confirm"
        self.body = {"confirmed": True, "reviewer": "值班员"}

    def pending(self):
        return self.store.save_dispatch_run("o", review([TURBINE, BOILER], risk=URGENT))

    def alert_with_roster(self):
        for uid, unit in (("own", "#1"), ("related", "#2"), ("extra", "#3")):
            self.client.post("/users", json={"user_id": uid, "name": uid, "role": "锅炉专工",
                                             "responsible_units": [unit]}).raise_for_status()
        run = review([TURBINE, BOILER], risk=URGENT)
        run["people"] = [run["people"][0]] + [
            dict(run["people"][1], user_id=uid, relation=rel, currently_pushed=matched)
            for uid, rel, matched in (("own", "own_unit", False), ("related", "other_units", True),
                                      ("extra", "other_units", False))]
        return self.store.save_dispatch_run("o", run)

    def test_first_alert_then_only_supplement_once(self):
        first = self.alert_with_roster()
        self.assertEqual(set(first["delivery"]["new_ids"]), {"t", "own", "related"})
        self.assertEqual(first["level"], "普通")
        second = self.alert_with_roster()
        self.assertEqual(second["delivery"]["new_ids"], [])
        view = self.client.get("/dispatch/overview").json()
        self.assertEqual(set(view["order_dispatches"]["o"]["delivery"]["recipient_ids"]), {"t", "own", "related"})
        self.assertEqual([p["user_id"] for p in view["suspected"][0]["additional_candidates"]], ["extra"])
        data = dict(self.body, run_id=second["run_id"], additional_user_ids=["own", "extra", "extra"])
        out = self.client.post(self.url, json=data).raise_for_status().json()
        self.assertEqual(out["delivery"]["new_ids"], ["extra"])
        self.assertEqual(set(out["delivery"]["recipient_ids"]), {"t", "own", "related", "extra"})
        self.assertEqual(self.client.post(self.url, json=data).status_code, 409)
        self.assertEqual(self.store.latest_dispatch_run("o")["delivery"], out["delivery"])

    def test_invalid_supplement_is_rejected_and_dismissal_closes_alert(self):
        run = self.alert_with_roster()
        for confirmed, uid in [(True, "unknown"), (False, "extra")]:
            data = dict(self.body, confirmed=confirmed, run_id=run["run_id"], additional_user_ids=[uid])
            self.assertEqual(self.client.post(self.url, json=data).status_code, 422)
        out = self.client.post(self.url, json=dict(self.body, confirmed=False, run_id=run["run_id"])).json()
        self.assertEqual(out["delivery"]["new_ids"], [])
        self.assertEqual(out["delivery"]["status"], "rejected")
        self.assertEqual(self.store.pending_reviews("o"), [])

    def test_late_joint_review_cannot_reopen_confirmed_case(self):
        first = self.alert_with_roster()
        confirmed = self.client.post(self.url, json=dict(self.body, run_id=first["run_id"])).raise_for_status().json()
        outcome = self.store.save_dispatch_run("o", first, replace_pending_id=first["run_id"])
        self.assertIsNone(outcome)
        self.assertEqual(self.store.latest_dispatch_run("o")["run_id"], confirmed["run_id"])
        self.assertEqual(self.store.pending_reviews("o"), [])

    def test_duty_card_keeps_compound_quote_when_model_also_says_absent(self):
        content = "双通道均故障，已切至手动方式"
        order = dict(CASE, event_id="review-source", title="设备记录", content=content)
        self.client.post("/predict", json={"order": order, "user_id": "t"}).raise_for_status()
        result = self.client.post("/orders/review-source/dispatch-review", json={}).raise_for_status().json()
        self.assertFalse(result["fast_path"]["triggered"])
        card, = self.client.get("/dispatch/overview").json()["suspected"]
        self.assertEqual(card["run_id"], result["run_id"])
        self.assertEqual(card["duty_evidence"], "双通道均故障，已切至手动")
        self.assertIn(card["duty_evidence"], content)

    def test_conflict_stays_visible_even_without_a_model(self):
        self.assertEqual(self.client.get("/dispatch/overview").json()["todo"], 1)
        for path, data in (("dispatch-review", {}), ("multi-agent-review", {"mode": "multi_tiered"}),
                           ("multi-agent-review", {"mode": "primary_verified"})):
            with self.subTest(path=path, data=data):
                run = self.client.post("/orders/o/" + path, json=data).json()
                self.assertEqual(run["status"], "partial")
                self.assertEqual(len(self.client.get("/dispatch/overview").json()["suspected"]), 1)

    def test_batch_can_find_an_absent_order_with_risk_text(self):
        self.assertEqual(self.client.get("/dispatch/overview").json().get("offline_todo"), 1)
        report = self.client.post("/dispatch/review-focus", json={"limit": 1}).json()
        self.assertEqual([r["event_id"] for r in report["reviewed"]], ["o"])
        self.assertEqual(len(self.client.get("/dispatch/overview").json()["suspected"]), 1)

    def test_conflicting_filed_urgency_survives_normalization_without_auto_push(self):
        order = dict(CASE, event_id="mismatch", title="例行复查", content="核对记录", level="紧急")
        pred = self.client.post("/predict", json={"order": order, "user_id": "t"}).json()
        self.assertEqual(pred["display_result"], "待确认")
        self.assertIsNone(pred["effective_level"])
        run = self.client.post("/orders/mismatch/dispatch-review").json()
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        self.assertEqual(run["push_count"], 0)
        self.assertFalse(run["fast_path"]["triggered"])

    def test_rereview_restart_and_more_than_200_recent_orders_do_not_hide_pending(self):
        alert = self.pending()
        self.store.save_dispatch_run("o", review([TURBINE, BOILER]))
        self.assertEqual(self.client.get("/orders/o/dispatch-review").json().get("pending_review", {}).get("run_id"),
                         alert["run_id"])
        with self.store.connection() as conn:
            conn.executemany("INSERT INTO dispatch_runs(run_id,event_id,status,result_json,created_at) VALUES(?,?,?,?,?)",
                             [(str(i), str(i), "ok", '{"event_id":"other"}', "now") for i in range(201)])
        with TestClient(create_app(self.db, llm_config=LLMConfig())) as c:
            suspects = c.get("/dispatch/overview").json()["suspected"]
            self.assertEqual([s["run_id"] for s in suspects], [alert["run_id"]])
            decided = c.post(self.url, json=self.body).json()
            self.assertEqual(decided["suspected_emergency"]["source_run_id"], alert["run_id"])
            self.assertEqual(decided["fast_path"]["people"], ["t"])
            self.assertEqual(c.get("/dispatch/overview").json()["suspected"], [])
            self.assertEqual(c.post(self.url, json=self.body).status_code, 409)

    def test_stale_review_id_cannot_resolve_a_newer_alert(self):
        old = self.pending()
        new = self.pending()
        result = self.client.post(self.url, json=dict(self.body, run_id=old["run_id"]))
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.client.post(self.url, json=dict(self.body, run_id=new["run_id"])).status_code, 200)

    def test_later_recipient_risk_is_not_lost_by_multi_review(self):
        from unittest.mock import patch
        from api.context import AppContext
        normal = dict(PRED, defect_review={"status": "absent"}, effective_level=None)
        failed = dict(normal, analysis={"states": [{"severity": "failed", "span": "轴振升高"}]})
        with patch.object(AppContext, "dispatch_users", return_value=({"a": normal, "b": failed}, USERS)), \
             patch.object(AppContext, "find_order", return_value=ORDER):
            for path in ("dispatch-review", "multi-agent-review"):
                with self.subTest(path=path):
                    run = self.client.post("/orders/o/" + path, json={}).json()
                    self.assertTrue(run["suspected_emergency"]["flag"])

    def test_concurrent_decisions_only_close_one_alert_once(self):
        alert = self.pending()
        def resolve(yes):
            return self.client.post(self.url, json=dict(self.body, confirmed=yes, run_id=alert["run_id"])).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(resolve, [True, False])), [200, 409])

    def test_migration_restores_hidden_alert_but_not_closed_alert(self):
        alert = self.pending()
        self.store.save_dispatch_run("o", review([TURBINE, BOILER]))
        self.store.save_dispatch_run("closed", review([TURBINE, BOILER], risk=URGENT))
        with self.store.connection() as conn:
            conn.execute("DROP TABLE IF EXISTS pending_emergencies")
            conn.execute("""INSERT INTO dispatch_runs(run_id,event_id,status,result_json,created_at)
                            VALUES('closed-id','closed','ok','{"event_id":"closed","suspected_emergency":{"status":"rejected","reviewer":"A","comment":""}}','now')""")
        SQLiteOrderStore(self.db)
        items = self.client.get("/dispatch/overview").json()["suspected"]
        self.assertEqual([s["run_id"] for s in items], [alert["run_id"]])
