import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from core.llm import LLMConfig, OrderAnalyzer
from demo_api import create_app


class LiveReviewTests(unittest.TestCase):
    def test_initial_usage_is_separate_and_cache_costs_zero(self):
        cache = {}
        client = Mock()
        client.complete_json.return_value = ({}, {"prompt_tokens": 25, "completion_tokens": 7})
        analyzer = OrderAnalyzer(LLMConfig(), client=client, cache_get=cache.get,
                                 cache_set=cache.__setitem__)
        fresh = analyzer.analyze("模拟正常巡检", "普通").to_public()
        hit = analyzer.analyze("模拟正常巡检", "普通").to_public()
        self.assertEqual(fresh["usage"]["input_tokens"], 25)
        self.assertEqual(fresh["usage"]["output_tokens"], 7)
        self.assertTrue(hit["cached"])
        self.assertEqual(hit["usage"]["calls"], 0)
        client.complete_json.assert_called_once()

    def test_stream_yields_backend_lane_before_saved_result(self):
        with TemporaryDirectory() as tmp:
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=LLMConfig(), agent_engine="builtin")
            with TestClient(app) as client:
                client.post("/predict", json={
                    "order": {"event_id": "g-1", "title": "轴承复查正常", "content": "运行正常，无缺陷",
                              "level": None, "defect_status": "absent", "unit_no": "#1"},
                    "profile": {"user_id": "u1", "role": "汽轮机专工", "responsible_units": ["#1"]},
                }).raise_for_status()
                url = "/api/orders/g-1/multi-agent-review?stream=true"
                response = client.post(url, json={"mode": "multi_tiered"}).raise_for_status()
                self.assertIn("ndjson", response.headers["content-type"])
                events = [json.loads(line) for line in response.iter_lines()]
                self.assertEqual([e["kind"] for e in events], ["lane", "result"])
                self.assertEqual(events[0]["lane"], "green")
                result = events[-1]["result"]
                self.assertEqual(result["usage"]["calls"], 0)
                saved = client.get("/api/orders/g-1/dispatch-review").json()
                self.assertEqual(saved["review_events"], events[:-1])
                self.assertEqual(saved["run_id"], result["run_id"])

    def test_trace_is_scoped_and_no_model_text_is_broadcast(self):
        from core.review_events import capture
        from core.agent_dispatch import Trace, invoke_traced
        from types import SimpleNamespace

        class Agent:
            async def register_callback(self, event, callback):
                self.callback = callback

            async def invoke(self, args):
                await self.callback(SimpleNamespace(inputs=SimpleNamespace(
                    response=SimpleNamespace(content="PRIVATE", usage_metadata=None))))

        async def task(name):
            messages = []
            with capture(messages.append):
                trace = Trace(name)
                await asyncio.sleep(0)
                await invoke_traced(Agent(), trace, "PRIVATE")
            return messages

        async def both():
            return await asyncio.gather(task("A"), task("B"))
        with patch("core.agent_dispatch.AgentCallbackEvent", SimpleNamespace(AFTER_MODEL_CALL="after"), create=True):
            batches = asyncio.run(both())
        for name, messages in zip("AB", batches):
            self.assertEqual([e["kind"] for e in messages], ["start", "model", "finish"])
            self.assertEqual({e["agent"] for e in messages}, {name})
            self.assertNotIn("PRIVATE", str(messages))
