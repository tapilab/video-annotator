"""Offline checks for the text model used by production labeling and evaluation."""

import importlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import azure.functions as func
import httpx
from openai import APITimeoutError, RateLimitError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import EvalLabels
import JudgeSegments
from shared import gpt_labeling
from shared.models import DEFAULT_TEXT_MODEL


class LabelingModelTests(unittest.TestCase):
    def test_page_requests_use_shorter_timeout_on_both_attempts(self):
        label = {"name": "Topic", "description": "Definition"}
        segments = [{"segment_id": "0", "text": "Passage"}]
        decision = gpt_labeling.SegmentDecision(segment_id="0", applied=True, rationale="Matches")
        success = SimpleNamespace(output_parsed=SimpleNamespace(results=[decision]))
        timeout = APITimeoutError(request=httpx.Request("POST", "http://mock"))
        with patch.dict(os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(gpt_labeling, "OpenAI") as client, patch.object(gpt_labeling.time, "sleep"), \
                patch.object(gpt_labeling, "GPT_TIMEOUT", 180):
            client.return_value.responses.parse.side_effect = [timeout, success, timeout, success, success]
            for handler, reader, body in (
                (JudgeSegments, "_read_label_library", {"label_name": "Topic", "segments": segments}),
                (EvalLabels, "_read_label_json", {"test_cases": [{"text": "Passage"}]}),
            ):
                with patch.object(handler, reader, return_value={"labels": [label]}):
                    req = func.HttpRequest("POST", "http://test", body=json.dumps(body).encode())
                    self.assertEqual(handler.main(req).status_code, 200)
            gpt_labeling.judge_label_batch(label, segments, "video.json", 0)
            self.assertEqual([call.kwargs["timeout"] for call in client.call_args_list], [100, 100, 100, 100, 180])

    def test_page_budget_bounds_backoff_and_prevents_late_calls(self):
        label = {"name": "Topic", "description": "Definition"}
        segments = [{"segment_id": "0", "text": "Passage"}]
        with patch.object(gpt_labeling.time, "monotonic", return_value=100), \
                patch.object(gpt_labeling.time, "sleep") as sleep, \
                patch.object(gpt_labeling, "_call_gpt", side_effect=ValueError("bad result")) as call:
            for deadline in (101, 100):
                self.assertIsNone(gpt_labeling.process_label_batch(label, segments, "eval", 0, deadline=deadline))
            call.assert_called_once()
            self.assertEqual(call.call_args.args[-1], 1)
            sleep.assert_not_called()

    def test_shared_labeler_sends_gpt5_mini_without_temperature(self):
        label = {"name": "example", "description": "Definition"}
        segments = [{"segment_id": "0", "text": "Passage"}]
        decision = gpt_labeling.SegmentDecision(segment_id="0", applied=True, rationale="Matches")
        with patch.dict(os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(gpt_labeling, "OpenAI") as client:
            parse = client.return_value.responses.parse
            parse.return_value = SimpleNamespace(output_parsed=SimpleNamespace(results=[decision]))
            self.assertEqual(gpt_labeling.process_label_batch(label, segments, "test", 0)["0"]["applied"], True)
            self.assertEqual(parse.call_args.kwargs["model"], "gpt-5-mini")
            self.assertNotIn("temperature", parse.call_args.kwargs)
            gpt_labeling._call_gpt(label, segments)
            self.assertEqual(parse.call_args.kwargs["model"], "gpt-5-mini")
            self.assertNotIn("temperature", parse.call_args.kwargs)

    def test_bracketed_segment_ids_still_match(self):
        label = {"name": "example", "description": "Definition"}
        segments = [{"segment_id": "0000", "text": "Passage"}, {"segment_id": "0001", "text": "Another"}]
        decisions = [gpt_labeling.SegmentDecision(segment_id="[0000]", applied=True, rationale="Matches"),
                     gpt_labeling.SegmentDecision(segment_id=" [0001] ", applied=False, rationale="No")]
        with patch.dict(os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(gpt_labeling, "OpenAI") as client:
            client.return_value.responses.parse.return_value = SimpleNamespace(
                output_parsed=SimpleNamespace(results=decisions))
            result = gpt_labeling.process_label_batch(label, segments, "test", 0)
        self.assertEqual(result, {"0000": {"applied": True, "rationale": "Matches"},
                                  "0001": {"applied": False, "rationale": "No"}})
        self.assertEqual(client.return_value.responses.parse.call_count, 1)

    def test_rate_limited_calls_wait_longer_and_retry(self):
        def rate_limit(retry_after=None):
            headers = {"retry-after": retry_after} if retry_after else {}
            response = httpx.Response(429, headers=headers, request=httpx.Request("POST", "http://mock"))
            return RateLimitError("rate limited", response=response, body=None)

        label = {"name": "example", "description": "Definition"}
        segments = [{"segment_id": "0", "text": "Passage"}]
        decision = gpt_labeling.SegmentDecision(segment_id="0", applied=True, rationale="Matches")
        success = SimpleNamespace(output_parsed=SimpleNamespace(results=[decision]))
        with patch.dict(os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(gpt_labeling, "OpenAI") as client, \
                patch.object(gpt_labeling.time, "sleep") as sleep:
            client.return_value.responses.parse.side_effect = [
                rate_limit("12"), rate_limit(), rate_limit("600"), ValueError("bad output"), success]
            result = gpt_labeling.process_label_batch(label, segments, "test", 0)
        self.assertEqual(result["0"]["applied"], True)
        waits = [c.args[0] for c in sleep.call_args_list]
        self.assertTrue(12 <= waits[0] <= 15)   # uses the service's Retry-After
        self.assertTrue(10 <= waits[1] <= 12.5)  # no header: 5 * 2 ** 1, plus jitter
        self.assertTrue(60 <= waits[2] <= 75)   # capped at 60, plus jitter
        self.assertEqual(waits[3], 16)          # other errors keep the short backoff

    def test_gives_up_after_max_attempts(self):
        refused = RateLimitError("429", response=httpx.Response(429, request=httpx.Request("POST", "http://mock")), body=None)
        for error, limit in ((refused, gpt_labeling.MAX_ATTEMPTS), (ValueError("bad output"), gpt_labeling.MAX_BAD_ANSWERS)):
            with self.subTest(error=error):
                self.check_gives_up(error, limit)

    def check_gives_up(self, error, limit):
        label = {"name": "example", "description": "Definition"}
        segments = [{"segment_id": "0", "text": "Passage"}]
        with patch.dict(os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(gpt_labeling, "OpenAI") as client, \
                patch.object(gpt_labeling.time, "sleep") as sleep:
            client.return_value.responses.parse.side_effect = error
            self.assertIsNone(gpt_labeling.process_label_batch(label, segments, "test", 0))
        self.assertEqual(client.return_value.responses.parse.call_count, limit)
        self.assertEqual(sleep.call_count, limit - 1)

    def test_stops_after_max_timeouts(self):
        label = {"name": "example", "description": "Definition"}
        segments = [{"segment_id": "0", "text": "Passage"}]
        timeout = APITimeoutError(request=httpx.Request("POST", "http://mock"))
        with patch.dict(os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(gpt_labeling, "OpenAI") as client, \
                patch.object(gpt_labeling.time, "sleep"):
            client.return_value.responses.parse.side_effect = [ValueError("bad output"), timeout, timeout]
            self.assertIsNone(gpt_labeling.process_label_batch(label, segments, "test", 0))
        self.assertEqual(client.return_value.responses.parse.call_count, 1 + gpt_labeling.MAX_TIMEOUTS)

    def test_refinement_and_comparison_use_the_same_model(self):
        self.assertEqual(DEFAULT_TEXT_MODEL, "gpt-5-mini")
        modules = ("JudgeSegments", "RewriteDefinition", "ManageLabels", "scripts.compare_label_samples")
        for name in modules:
            self.assertEqual(importlib.import_module(name).DEFAULT_TEXT_MODEL, DEFAULT_TEXT_MODEL)
