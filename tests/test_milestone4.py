"""Focused checks for the OpenAI adapter and event handling."""
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from planner.client import flask_transport
from planner.extract import FactExtractor
from planner.service import PlanningService
from replay import fresh, replay_baseline_to, server
from test_milestone2 import DELAY_TODAY, PLANNER, fact, inject, stub_ai
from test_milestone3 import mini, order


class OpenAIAdapter(unittest.TestCase):
    def test_station_tool_uses_only_the_static_catalog_and_records_usage(self):
        master = fresh().master()
        call = {"type": "function_call", "name": "lookup_station", "call_id": "lookup-1",
                "arguments": json.dumps({"query": "reflow oven"})}
        response = {"status": "completed", "model": "gpt-6-luna", "output": [call],
                    "usage": {"input_tokens": 100, "output_tokens": 30}}
        answer = {"status": "completed", "model": "gpt-6-luna", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps({"facts": [fact(kind="breakdown", station="S2", station_state="down")]})}
        ]}], "usage": {"input_tokens": 150, "output_tokens": 25}}
        replies = [io.BytesIO(json.dumps(item).encode()) for item in (response, answer)]
        with TemporaryDirectory() as temp, patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}):
            path = Path(temp) / "trace.jsonl"
            cfg = dict(enabled=True, provider="openai", model="gpt-6-luna", timeout=6, effort="low", trace=str(path))
            extractor = FactExtractor(master, cfg=cfg)
            with patch("planner.extract.urlopen", side_effect=replies) as send:
                result = extractor.extract({"id": "M1", "text": "The reflow equipment is down.", "day": 6}, 6, 25)
            trace = json.loads(path.read_text())

        body = json.loads(send.call_args_list[1].args[0].data)
        self.assertEqual(send.call_count, 2)
        self.assertIs(body["store"], False)
        self.assertEqual(body["tool_choice"], "none")
        self.assertEqual(body["input"][-1]["call_id"], "lookup-1")
        match, = json.loads(body["input"][-1]["output"])["matches"]
        self.assertEqual(match, {"station": "S2", "name": master["stations"]["S2"]["name"],
                                 "regular_shift_minutes": master["stations"]["S2"]["capacity_min_per_day"]})
        self.assertEqual(result["facts"][0]["station"], "S2")
        self.assertEqual(trace["tool_calls"], [{"name": "lookup_station", "matches": 1}])
        self.assertEqual((trace["input_tokens"], trace["output_tokens"]), (250, 55))

    def test_retries_keep_reported_token_usage_and_validate_the_result(self):
        master = fresh().master()
        response = {
            "status": "completed", "model": "gpt-6-luna",
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps({"facts": [fact(kind="breakdown", station="S2", station_state="down")]})},
            ]}],
            "usage": {"input_tokens": 120, "output_tokens": 30},
        }
        incomplete = dict(response, status="incomplete", output=[], usage=dict(input_tokens=100, output_tokens=10))
        replies = [io.BytesIO(json.dumps(r).encode()) for r in (incomplete, response)]
        with TemporaryDirectory() as temp, patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}):
            path = Path(temp) / "trace.jsonl"
            cfg = dict(enabled=True, provider="openai", model="gpt-6-luna", timeout=4, effort="low", trace=str(path))
            with patch("planner.extract.urlopen", side_effect=replies) as send:
                result = FactExtractor(master, cfg=cfg).extract(
                    {"id": "M1", "day": 6, "text": "S2 is down."}, 6, 25
                )
            request = send.call_args.args[0]
            payload = json.loads(request.data)
            trace = json.loads(path.read_text())

        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["facts"][0]["station"], "S2")
        self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
        self.assertFalse(payload["store"])
        self.assertTrue(payload["text"]["format"]["strict"])
        self.assertTrue(all(0 < call.kwargs["timeout"] <= 4 for call in send.call_args_list))
        self.assertEqual((trace["provider"], trace["attempts"], trace["input_tokens"], trace["output_tokens"]),
                         ("openai", 2, 220, 40))


class EventHandling(unittest.TestCase):
    def test_duplicate_event_notifications_do_not_apply_a_delivery_delay_twice(self):
        replay_baseline_to(6)
        svc = PlanningService(flask_transport(server.app), model_call=stub_ai)
        svc.refresh()
        seen_at = inject(DELAY_TODAY)
        notice = ("event_injected", {}, seen_at)
        svc.process([notice, notice])
        revised = svc.latest()
        po = revised["inputs"]["pos"]["PO0053"]
        self.assertEqual(po["expected"], 8)
        self.assertEqual(len(po["sources"]), 1)
        svc.process([notice])
        self.assertIs(svc.latest(), revised)

    def test_concurrent_approval_requests_submit_once(self):
        replay_baseline_to(6)
        base = flask_transport(server.app)
        submitting = Event()
        release = Event()

        def transport(method, path, body=None):
            if method == "POST" and path.startswith("/plan?if_state_seq="):
                submitting.set()
                if not release.wait(5):
                    raise AssertionError("Test did not release the pending submit.")
            return base(method, path, body)

        svc = PlanningService(transport, model_call=stub_ai)
        svc.refresh()
        revision = svc.latest()["id"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(svc.approve, revision, 6, PLANNER)
            try:
                self.assertTrue(submitting.wait(5))
                self.assertEqual(svc.approve(revision, 6, PLANNER)[0], 409)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)[0], 200)
        self.assertEqual(svc.client.briefing()["day"], 7)

    def test_yield_drop_uses_good_units_in_the_validated_draft(self):
        fresh(mini([order("Y1", "SA700", 100, due=10)]))
        inject({"type": "yield_drop", "station": "S2", "product": "SA700", "scrap": 0.1, "days": [1],
                "message": {"text": "S2 scrap is 10 percent today for SA700.", "from": "QA", "channel": "email"}})
        def extract(system, text):
            return {"facts": [fact(kind="yield_drop", station="S2", product="SA700", scrap_rate=0.1, affected_days=[1])]}, {}

        svc = PlanningService(flask_transport(server.app), model_call=extract)
        svc.refresh()
        self.assertTrue(svc.latest()["ok"])
        run = next(r for r in svc.latest()["runs"] if r["station"] == "S2")
        self.assertEqual(run["good"], round(run["processed"] * 0.9))
        self.assertLess(run["good"], run["processed"])
