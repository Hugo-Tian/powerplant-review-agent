from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from api.auth import AuthConfig
from demo_api import create_app


class WindDemoTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "demo.sqlite3"
        self.client = self.enterContext(TestClient(create_app(self.db)))
        self.base = "/api/wind"

    def review(self, text, unit="WT-17", level="普通"):
        response = self.client.post(self.base + "/reviews", json=dict(unit_no=unit, content=text, level=level))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def decide(self, run, confirmed=True, extra=()):
        return self.client.post(self.base + "/reviews/" + run["event_id"] + "/confirm", json={
            "confirmed": confirmed, "run_id": run["run_id"], "additional_user_ids": list(extra),
            "reviewer": "模拟值班员"})

    def test_wind_board_never_seeds_or_mutates_thermal(self):
        response = self.client.get(self.base)
        self.assertEqual(response.status_code, 200)
        board = response.json()
        self.assertEqual(len(board["roster"]), 8)
        self.assertGreaterEqual(len(board["samples"]), 4)
        self.assertEqual(board["runs"], [])
        self.review("变桨系统反馈异常")
        store = self.client.app.state.store
        self.assertEqual(store.list_users(), [])
        self.assertEqual(store.all_orders(), [])
        self.assertEqual(store.latest_dispatch_runs(), [])
        self.assertEqual(store.pending_reviews(), [])
        with TestClient(create_app(self.db)) as other:
            self.assertEqual(len(other.get("/wind").json()["runs"]), 1)

    def test_compound_risk_transfers_from_yellow_and_alerts_first(self):
        run = self.review("齿轮箱高速轴轴承温度持续升高，近三日多次报警。")
        self.assertEqual(run["lane_path"], ["yellow", "red"])
        self.assertIn("温度持续升高", run["evidence"])
        self.assertEqual(run["level"], "普通")
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        self.assertCountEqual(run["delivery"]["new_ids"],
                              ["north-mech", "north-electric", "north-control", "north-monitor", "south-mech"])
        self.assertIn("状态监测专工", run["experts"])

    def test_supplement_only_new_and_no_double_confirmation(self):
        run = self.review("齿轮箱冒烟")
        self.assertEqual(self.decide(run, extra=["synthetic-electric"]).status_code, 422)
        response = self.decide(run, extra=["north-mech", "south-electric", "south-electric"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["delivery"]["new_ids"], ["south-electric"])
        self.assertEqual(self.decide(run).status_code, 409)
        self.assertEqual(self.client.get(self.base).json()["runs"][0]["level"], "紧急")

    def test_confirm_requires_duty_authorization(self):
        run = self.review("变流器冒烟")
        self.client.app.state.auth_config = AuthConfig(enabled=True, tokens={"demo": "viewer"})
        self.assertEqual(self.decide(run).status_code, 401)

    def test_reject_does_not_supplement(self):
        run = self.review("变流器冒烟")
        self.assertEqual(self.decide(run, False, ["south-mech"]).status_code, 422)
        out = self.decide(run, False).json()
        self.assertEqual(out["delivery"]["status"], "rejected")
        self.assertEqual(out["delivery"]["new_ids"], [])

    def test_other_zone_and_single_role_review(self):
        run = self.review("变流器通讯异常", "WT-27")
        self.assertEqual(run["lane_path"], ["yellow"])
        self.assertEqual([p["user_id"] for p in run["people"] if p["decision"] == "must"], ["south-electric"])
        self.assertNotIn("delivery", run)

    def test_multirole_is_not_an_emergency_by_itself(self):
        run = self.review("变桨反馈异常，变流器报故障")
        self.assertEqual(run["lane_path"], ["red"])
        self.assertEqual(run["push_count"], 4)
        self.assertNotIn("delivery", run)

    def test_conclusive_routine_and_negated_smoke(self):
        run = self.review("齿轮箱例行巡检，未见冒烟，检查正常。")
        self.assertEqual(run["lane_path"], ["green"])
        self.assertEqual(run["push_count"], 0)

    def test_normal_phrase_cannot_hide_an_unresolved_issue(self):
        for text in ("叶片例行巡检，检查正常，但叶片开裂。", "齿轮箱例行巡检，未检查正常。"):
            with self.subTest(text=text):
                self.assertNotEqual(self.review(text)["lane_path"], ["green"])

    def test_unknown_device_not_given_thermal_roles(self):
        run = self.review("锅炉压力异常")
        self.assertEqual(run["lane_path"], ["red"])
        self.assertTrue(run["requires_human"])
        self.assertEqual(run["push_count"], 0)

    def test_filed_emergency_stays_urgent(self):
        run = self.review("发电机检修", level="紧急")
        self.assertEqual(run["lane_path"], ["red"])
        self.assertEqual(len(run["fast_path"]["people"]), 4)
        self.assertNotIn("delivery", run)

    def test_reject_invalid_or_thermal_unit(self):
        for body in ({"unit_no": "#1", "content": "齿轮箱"},
                     {"unit_no": "WT-17", "content": " "},
                     {"unit_no": "WT-17", "content": "WT-27 变桨异常"}):
            self.assertEqual(self.client.post(self.base + "/reviews", json=body).status_code, 422)
