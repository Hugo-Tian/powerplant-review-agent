"""Tests for modular API additions: async agent tasks, optional role auth guard, and local LLM health."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from api.auth import AuthConfig
from core.llm import LLMConfig
from core.priority14b import Priority14BAnalyzer
from core.r4_extractor import R4Extractor
from demo_api import create_app


ORDER = {
    "event_id": "imp-001",
    "title": "复查轴承运行正常",
    "content": "复查轴承运行正常，无缺陷。",
    "level": None,
    "defect_status": "absent",
    "unit_no": "#1",
}
PROFILE = {
    "user_id": "imp-user",
    "role": "汽轮机专工",
    "responsible_units": ["#1"],
    "device_interests": {"TURBINE": 1.0},
}


class AsyncTaskAndAuthTests(unittest.TestCase):
    def test_async_dispatch_task_completes_and_is_queryable(self):
        with TemporaryDirectory() as tmp:
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=LLMConfig(), agent_engine="builtin")
            with TestClient(app) as client:
                client.post("/predict", json={"order": ORDER, "profile": PROFILE}).raise_for_status()
                resp = client.post("/tasks/dispatch-review/imp-001")
                self.assertEqual(resp.status_code, 202, resp.text)
                task_id = resp.json()["task_id"]
                self.assertIn(resp.json()["status"], ("pending", "running", "completed"))

                deadline = time.monotonic() + 5.0
                final = None
                while time.monotonic() < deadline:
                    polled = client.get(f"/tasks/{task_id}")
                    self.assertEqual(polled.status_code, 200)
                    final = polled.json()
                    if final["status"] in ("completed", "failed"):
                        break
                    time.sleep(0.05)

                self.assertIsNotNone(final)
                self.assertEqual(final["status"], "completed", final)
                self.assertEqual(final["result"]["status"], "ok")
                self.assertEqual(final["result"]["push_count"], 0)
                listing = client.get("/tasks").json()
                self.assertTrue(any(item["task_id"] == task_id for item in listing))
                self.assertEqual(client.get("/tasks/does-not-exist").status_code, 404)

    def test_auth_guard_enforces_roles_when_enabled(self):
        auth = AuthConfig(enabled=True, tokens={"duty-tok": "duty", "viewer-tok": "viewer", "admin-tok": "admin"})
        payload = {
            "weights": {"device_type": 0.4, "behavior": 0.3, "role": 0.2, "manufacturer": 0.1},
            "reviewer": "值班长",
            "note": "test",
        }
        with TemporaryDirectory() as tmp:
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=LLMConfig(), agent_engine="builtin", auth_config=auth)
            with TestClient(app) as client:
                status = client.get("/llm/status").json()
                self.assertTrue(status["auth"]["enabled"])
                self.assertEqual(client.put("/learning/weights", json=payload).status_code, 401)
                self.assertEqual(
                    client.put("/learning/weights", json=payload, headers={"X-API-Key": "viewer-tok"}).status_code,
                    403,
                )
                ok_duty = client.put(
                    "/learning/weights",
                    json=payload,
                    headers={"Authorization": "Bearer duty-tok"},
                )
                self.assertEqual(ok_duty.status_code, 200, ok_duty.text)
                ok_admin = client.delete(
                    "/learning/weights?reviewer=管理员",
                    headers={"X-API-Key": "admin-tok"},
                )
                self.assertEqual(ok_admin.status_code, 200, ok_admin.text)

    def test_local_llm_health_and_from_env(self):
        ok_transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"data": [{"id": "powerplant-priority-14b"}]})
        )
        fail_transport = httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("down", request=req)))
        p14 = Priority14BAnalyzer("http://127.0.0.1:8015/v1", transport=ok_transport)
        r4 = R4Extractor("http://127.0.0.1:8014/v1", transport=fail_transport)
        with TemporaryDirectory() as tmp:
            app = create_app(
                Path(tmp) / "t.sqlite3",
                llm_config=LLMConfig(),
                agent_engine="builtin",
                priority_analyzer=p14,
                r4_extractor=r4,
            )
            with TestClient(app) as client:
                health = client.get("/llm/local-health").json()
                self.assertTrue(health["priority_14b"]["ok"])
                self.assertIn("powerplant-priority-14b", health["priority_14b"]["available_models"])
                self.assertFalse(health["r4_extractor"]["ok"])

        with patch.dict(
            "os.environ",
            {"PRIORITY14B_API_URL": "http://127.0.0.1:9015/v1", "PRIORITY14B_MODEL": "custom-14b", "PRIORITY14B_TIMEOUT": "30"},
        ):
            env_p14 = Priority14BAnalyzer.from_env()
            self.assertIsNotNone(env_p14)
            self.assertEqual(env_p14.model, "custom-14b")
            self.assertEqual(env_p14.timeout, 30.0)


if __name__ == "__main__":
    unittest.main()
