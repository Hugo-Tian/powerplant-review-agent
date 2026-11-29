import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from core.agent_dispatch import order_view
from core.llm import LLMConfig
from core.priority14b import MODEL, PROMPT, Priority14BAnalyzer
from demo_api import create_app


ORDER = {
    "event_id": "local-test",
    "title": "给水泵振动大",
    "content": "保护已动作，值长要求立即处置。",
    "unit_no": "#1",
}


class Priority14BTests(unittest.TestCase):
    def predict(self, reply, **fields):
        sent = []

        def model(request):
            sent.append(json.loads(request.content))
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

        analyzer = Priority14BAnalyzer("http://127.0.0.1:8015/v1", transport=httpx.MockTransport(model))
        with TemporaryDirectory() as folder:
            app = create_app(Path(folder) / "test.sqlite3", llm_config=LLMConfig(), agent_engine="builtin",
                             priority_analyzer=analyzer)
            with TestClient(app) as client:
                order = {**ORDER, **fields}
                data = client.post("/predict", json={
                    "order": order, "profile": {"user_id": "test", "responsible_units": ["#1"]},
                }).raise_for_status().json()
                return data, order_view(order, data)[0], sent

    def test_unfilled_order_shows_grounded_suggestion_and_requires_confirmation(self):
        reply = {"priority_review": {"suggested_priority": "紧急", "evidence": "保护已动作，值长要求立即处置。"}}
        result, downstream, requests = self.predict(reply, legacy_level="HIDDEN_GRADE")
        self.assertEqual(result["inference_mode"], "rule_tfidf_priority_14b")
        self.assertIsNone(result["effective_level"])
        self.assertEqual(result["display_result"], "待确认")
        self.assertNotEqual(result["push_type"], "emergency")
        self.assertTrue(result["triage"]["needs_review"])
        self.assertIn("FAULT_VIBRATION", {tag["code"] for tag in downstream["tags"]})
        self.assertIsNone(downstream["effective_level"])
        self.assertEqual(downstream["priority_review"]["suggested_priority"], "紧急")
        self.assertEqual(downstream["priority_review"]["evidence"], "保护已动作，值长要求立即处置。")
        self.assertEqual(requests[0]["model"], MODEL)
        self.assertEqual(requests[0]["messages"], [{
            "role": "user", "content": f"{PROMPT}\n给水泵振动大\n保护已动作，值长要求立即处置。"
        }])

    def test_unverifiable_quote_does_not_supply_a_grade(self):
        reply = {"priority_review": {"suggested_priority": "紧急", "evidence": "不存在的原文"}}
        result, downstream, _ = self.predict(reply)
        self.assertIsNone(result["effective_level"])
        self.assertIsNone(downstream["priority_review"]["suggested_priority"])
        self.assertEqual(result["analysis"]["status"], "error")
        self.assertTrue(result["triage"]["needs_review"])

    def test_filed_grade_is_kept_and_not_sent_to_model(self):
        reply = {"priority_review": {"suggested_priority": "普通", "evidence": "给水泵振动大"}}
        result, _, requests = self.predict(reply, level="紧急")
        self.assertEqual(result["effective_level"], "紧急")
        self.assertEqual(result["priority_review"]["suggested_priority"], "普通")
        self.assertEqual(result["display_result"], "待确认")
        self.assertTrue(result["triage"]["needs_review"])
        self.assertTrue(requests[0]["messages"][0]["content"].endswith("保护已动作，值长要求立即处置。"))
        self.assertNotIn("预填优先级", requests[0]["messages"][0]["content"])

    def test_ordinary_suggestion_also_requires_confirmation_when_unfilled(self):
        reply = {"priority_review": {"suggested_priority": "普通", "evidence": "给水泵振动大"}}
        result, _, _ = self.predict(reply, defect_status="present")
        self.assertIsNone(result["effective_level"])
        self.assertEqual(result["display_result"], "待确认")
        self.assertIn("请值班人员确认后再定档", " ".join(result["triage"]["reasons"]))

    def test_non_emergency_priority_disagreement_is_preserved_for_duty_review(self):
        reply = {"priority_review": {"suggested_priority": "高", "evidence": "给水泵振动大"}}
        result, _, _ = self.predict(reply, level="普通", defect_status="present")
        self.assertTrue(result["triage"]["needs_review"])
        self.assertFalse(result["triage"]["needs_dispatch_review"])

    def test_emergency_signal_still_requests_dispatch_investigation(self):
        reply = {"priority_review": {"suggested_priority": "紧急", "evidence": "保护已动作，值长要求立即处置。"}}
        result, _, _ = self.predict(reply, level="普通", defect_status="present")
        self.assertTrue(result["triage"]["needs_dispatch_review"])

    def test_explicit_absence_skips_model(self):
        result, downstream, requests = self.predict({}, defect_status="absent")
        self.assertEqual(requests, [])
        self.assertIsNone(downstream["effective_level"])
        self.assertEqual(result["score"], 0)

    def test_model_timeout_falls_back_to_rule_extraction(self):
        result, downstream, _ = self.predict(httpx.ReadTimeout("test"), level="高")
        self.assertEqual(result["inference_mode"], "rule_tfidf_builtin")
        self.assertEqual(result["effective_level"], "高")
        self.assertIn("FAULT_VIBRATION", {tag["code"] for tag in downstream["tags"]})
