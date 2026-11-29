import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from core.llm import LLMConfig
from core.r4_extractor import R4Extractor
from demo_api import create_app


class R4DeploymentTests(unittest.TestCase):
    def predict(self, handler):
        with TemporaryDirectory() as directory:
            app = create_app(Path(directory) / "test.sqlite3", llm_config=LLMConfig(),
                             r4_extractor=R4Extractor("http://127.0.0.1:8014/v1", transport=httpx.MockTransport(handler)))
            with TestClient(app) as client:
                response = client.post("/predict", json={
                    "order": {"event_id": "r4-test", "title": "汽轮机振动超标", "content": "检查轴承",
                              "level": "紧急", "unit_no": "#1", "device_type_name": "锅炉"},
                    "profile": {"user_id": "r4-reviewer", "role": "汽轮机专工", "responsible_units": ["#1"]},
                })
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

    def test_predict_publishes_only_grounded_candidates_and_keeps_filed_emergency(self):
        def respond(request):
            payload = json.loads(request.content)
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(payload["model"], "powerplant-r4")
            self.assertTrue(payload["messages"][0]["content"].endswith(
                "【工单原文】\n汽轮机振动超标\n检查轴承\n\n【预填优先级】紧急"))
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
                "issues": [
                    {"device_name": "汽轮机", "problem": "振动超标", "evidence": "汽轮机振动超标", "is_failed": True},
                    {"device_name": "锅炉", "problem": "漏水", "evidence": "锅炉漏水", "is_failed": True},
                ],
                "defect_review": {"status": "absent", "evidence": ""},
                "priority_review": {"suggested_priority": "普通", "evidence": ""},
            })}}]})

        result = self.predict(respond)
        self.assertEqual(result["inference_mode"], "rule_tfidf_r4")
        self.assertEqual(result["analysis"]["observations"],
                         [{"device_name": "汽轮机", "problem": "振动超标", "evidence": "汽轮机振动超标"}])
        self.assertFalse({"defect_review", "priority_review", "level_review", "states"} & result["analysis"].keys())
        self.assertEqual(result["defect_review"]["status"], "unknown")
        self.assertEqual(result["effective_level"], "紧急")
        self.assertEqual(result["push_type"], "emergency")

    def test_unavailable_model_falls_back_to_rule_scoring(self):
        def fail(request):
            raise httpx.ConnectError("model unavailable", request=request)

        result = self.predict(fail)
        self.assertEqual(result["inference_mode"], "rule_tfidf_builtin")
        self.assertEqual(result["analysis"]["status"], "error")
        self.assertEqual(result["analysis"]["observations"], [])
        self.assertEqual(result["push_type"], "emergency")
