"""Offline checks for the three-candidate rewrite API."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import azure.functions as func

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import RewriteDefinition as writer


class RefinementWriterTests(unittest.TestCase):
    def test_writer_retries_empty_and_duplicate_candidates(self):
        responses = [SimpleNamespace(output_parsed=SimpleNamespace(descriptions=values)) for values in (
            ["one", "two", ""], ["one", " ONE ", "two"], [" one ", "two", "three"])]
        with patch.dict(writer.os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(writer, "OpenAI") as client, patch.object(writer.time, "sleep"):
            client.return_value.responses.parse.side_effect = responses
            self.assertEqual(writer._call_writer("prompt"), ["one", "two", "three"])
            self.assertEqual(client.return_value.responses.parse.call_count, 3)

    def test_writer_exhausts_retries_for_identical_candidates(self):
        response = SimpleNamespace(output_parsed=SimpleNamespace(descriptions=["same"] * 3))
        with patch.dict(writer.os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock"}), \
                patch.object(writer, "OpenAI") as client, patch.object(writer.time, "sleep"):
            client.return_value.responses.parse.return_value = response
            self.assertIsNone(writer._call_writer("prompt"))
            self.assertEqual(client.return_value.responses.parse.call_count, 3)

    def test_writer_retries_when_a_candidate_repeats_a_previous_draft(self):
        responses = [
            SimpleNamespace(output_parsed=writer.Drafts(descriptions=values))
            for values in (["OLD  DRAFT", "two", "three"], ["one", "two", "three"])
        ]
        with patch.dict(writer.os.environ, {"PROXY_BASE_URL": "mock", "FUNCTION_HOST_KEY": "mock",
                                           "REWRITE_MODEL": "different-model"}), \
                patch.object(writer, "OpenAI") as client, patch.object(writer.time, "sleep"):
            parse = client.return_value.responses.parse
            parse.side_effect = responses
            self.assertEqual(writer._call_writer("prompt", [" Old draft "]), ["one", "two", "three"])
            self.assertEqual(parse.call_count, 2)
            self.assertEqual(parse.call_args.kwargs["model"], "gpt-5-mini")

    def test_api_returns_three_definitions_without_forwarding_expert_rows(self):
        request = func.HttpRequest(method="POST", url="http://test", body=json.dumps({
            "label_name": "label", "note": "Clarify the boundary", "previous_drafts": ["A", "B", "C"],
            "expert_annotations": [{"text": "PRIVATE EXPERT PASSAGE"}],
        }).encode())
        library = {"labels": [{"name": "label", "description": "Old", "examples": ["Example"]},
                               {"name": "other", "description": "Other definition"}]}
        with patch.object(writer, "_read_label_library", return_value=library), \
                patch.object(writer, "_call_writer", return_value=["one", "two", "three"]) as call:
            response = writer.main(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body()), {"descriptions": ["one", "two", "three"],
                                                          "description": "one"})
        prompt = call.call_args.args[0]
        self.assertEqual(call.call_args.args[1], ["A", "B", "C"])
        self.assertIn("1. A\n2. B\n3. C", prompt)
        self.assertIn("Other definition", prompt)
        self.assertNotIn("PRIVATE EXPERT PASSAGE", prompt)

    def test_api_rejects_invalid_previous_drafts_before_calling_services(self):
        request = func.HttpRequest(method="POST", url="http://test", body=json.dumps({
            "label_name": "label", "note": "note", "previous_drafts": "not a list"}).encode())
        with patch.object(writer, "_read_label_library") as read:
            self.assertEqual(writer.main(request).status_code, 400)
            read.assert_not_called()
