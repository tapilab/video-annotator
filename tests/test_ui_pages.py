"""Exercise all seven Streamlit routes without sending requests or writing to Azure."""

import io
import json
import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import azure.functions as func
import requests
import streamlit as st
from streamlit.testing.v1 import AppTest

UI = Path(__file__).resolve().parents[1] / "ui"
sys.path.insert(0, str(UI))
import utils
import EvalLabels
import JudgeSegments
import ManageLabels
from shared import gpt_labeling


class WebsiteTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        st.cache_data.clear()
        self.addCleanup(st.cache_data.clear)
        services = ("MANAGE_LABELS", "EVAL_LABELS", "JUDGE_SEGMENTS", "REWRITE_DEFINITION",
                    "LABEL_OVERRIDE", "RELABEL_VIDEOS", "STAGE_MEDIA", "TRANSCRIBE", "EMBED_INDEX")
        stack.enter_context(patch.dict(os.environ, {name + "_URL": "http://mock/" + name for name in services}))
        self.pending = {}
        self.requests = []
        self.upload = None
        self.video = {"video_id": "demo", "video_name": "Demo video", "source_type": "direct",
                      "source_url": "https://example.invalid/demo.mp3"}
        self.label = {"name": "Reading", "label_id": "1", "description": "Reads a book", "applied": True,
                      "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}
        self.status = {}
        stack.enter_context(patch.multiple(
            utils, SEARCH_FN_URL="http://mock/SEARCH", SEARCH_ENDPOINT="http://mock/index",
            SEARCH_ADMIN_KEY="fake", AZURE_STORAGE_KEY="fake", get_pending_uploads=lambda: (self.pending.copy(), "etag"),
            save_pending_uploads=lambda original, value, etag: setattr(self, "pending", value),
            get_stored_videos=lambda **kw: [self.video], get_label_counts=lambda: {"Reading": 1},
        ))
        stack.enter_context(patch.object(st, "file_uploader", side_effect=lambda *a, **kw: self.upload))
        stack.enter_context(patch.object(requests.Session, "request", side_effect=self.request))
        stack.enter_context(patch.object(ManageLabels, "_read_label_json",
                                         side_effect=lambda: ({"labels": [self.label.copy()]}, "etag")))
        stack.enter_context(patch.object(ManageLabels, "_read_labeling_status", side_effect=lambda: self.status))
        stack.enter_context(patch.object(JudgeSegments, "_read_label_library", return_value={"labels": [self.label]}))
        stack.enter_context(patch.object(EvalLabels, "_read_label_json", return_value={"labels": [self.label]}))
        stack.enter_context(patch.object(gpt_labeling, "_call_gpt", side_effect=lambda label, batch, *args: [
            gpt_labeling.SegmentDecision(segment_id=s["segment_id"], applied=True, rationale="A book")
            for s in batch]))
        self.app = AppTest.from_file(str(UI / "ui_search.py"), default_timeout=10).run()
        self.check_page()

    def request(self, method, url, **kwargs):
        service = url.rsplit("/", 1)[-1]
        body = kwargs.get("json")
        self.requests.append((method.upper(), service, body))
        result = requests.Response()
        result.status_code = 200
        if service in ("MANAGE_LABELS", "JUDGE_SEGMENTS", "EVAL_LABELS"):
            handler = {"MANAGE_LABELS": ManageLabels, "JUDGE_SEGMENTS": JudgeSegments, "EVAL_LABELS": EvalLabels}[service]
            resp = handler.main(func.HttpRequest(method.upper(), url, body=json.dumps(body).encode()))
            result.status_code = resp.status_code
            result._content = resp.get_body()
            return result
        if service == "SEARCH":
            data = {"count": 1, "hits": [dict(self.video, segment_id="0001", text="Reading chapter one",
                                              start_ms=0, end_ms=30000, pred_labels=["Reading"])]}
        elif service == "TRANSCRIBE":
            data = ({"job_url": "mock-job"} if "media_url" in body else
                    {"status": "Succeeded", "segments_blob": "segments/example.json"})
        elif service == "EMBED_INDEX":
            data = {"indexed": 1}
        else:
            raise AssertionError(f"Unexpected service {service}")
        result._content = json.dumps(data).encode()
        return result

    def check_page(self):
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])
        self.assertFalse(self.app.error, [e.value for e in self.app.error])

    def page(self, name):
        self.app.switch_page(f"app_pages/{name}.py").run()
        self.check_page()

    def click(self, label):
        next(b for b in self.app.button if b.label == label).click().run()
        self.check_page()

    def csv(self, content):
        self.upload = io.BytesIO(content.encode())
        self.upload.name = "sample.csv"
        self.upload.file_id = "sample"
        self.app.run()
        self.check_page()

    def test_all_pages_open_from_main_navigation(self):
        self.assertEqual(self.app.subheader[0].value, "Search Video Segments")
        for name, heading in [
            ("1_Upload", "Upload Video for Transcription"),
            ("2_Manage_Videos", "Manage Stored Videos"),
            ("3_Label_Management", "Label Library Management"),
            ("4_Label_Evaluation", "Label Accuracy Evaluation"),
            ("6_Definition_Refinement", "Definition Refinement"),
            ("5_System_Diagnostics", "⚙️ System Diagnostics"),
        ]:
            with self.subTest(page=name):
                self.page(name)
                self.assertEqual(self.app.subheader[0].value, heading)

    def test_search_with_labels_and_open_editor(self):
        self.app.multiselect[0].select("Reading").run()
        self.click("Search")
        self.assertEqual(self.requests[-1][2]["labels"], ["Reading"])
        self.assertEqual(self.app.session_state["search_hits"][0]["text"], "Reading chapter one")
        self.click("Edit Labels")
        self.assertTrue(any(b.label == "See AI Labels" for b in self.app.button))

    def test_csv_upload_to_pending_and_index(self):
        self.page("1_Upload")
        self.app.radio[0].set_value("📁 Batch CSV Upload").run()
        self.csv("url\nhttps://example.invalid/one/interview.mp3\nhttps://example.invalid/two/interview.mp3\n")
        self.click("🚀 Submit 2 Videos for Transcription")
        self.assertEqual(len(self.pending), 2)
        self.upload = None
        self.page("2_Manage_Videos")
        self.click("Check Pending Uploads")
        self.assertFalse(self.pending)
        self.assertEqual(sum(service == "EMBED_INDEX" for _, service, _ in self.requests), 2)

    def test_removing_csv_disables_paid_batch_submission(self):
        self.page("1_Upload")
        self.app.radio[0].set_value("📁 Batch CSV Upload").run()
        self.csv("url\nhttps://example.invalid/test.mp3\n")
        self.assertFalse(self.app.button[0].disabled)
        self.upload = None
        self.app.run()
        self.assertTrue(self.app.button[0].disabled)

    def test_retry_uses_the_current_round_and_never_sends_reset(self):
        self.status = {"round_id": "abc", "status": "complete", "targeted_retries": {"v.json": ["Reading"]}}
        self.page("3_Label_Management")
        with patch.object(ManageLabels, "enqueue_labeling_job", return_value=True) as enqueue:
            self.click("Retry missing labels")
        enqueue.assert_called_once()
        self.assertEqual(self.requests[-1], ("POST", "MANAGE_LABELS", {"only_missing": True, "retry_round": "abc"}))
        self.click("Re-run all labels")
        self.click("Cancel")
        self.assertNotIn("PATCH", [method for method, _, _ in self.requests])

    def test_evaluation_and_refinement_reach_their_handlers(self):
        self.page("4_Label_Evaluation")
        self.csv("text,labels\nA book,Reading\n")
        self.click("Run Evaluation")
        self.assertEqual(self.app.metric[0].value, "1.000")
        self.upload = None
        self.page("6_Definition_Refinement")
        self.csv("Segment Text,Label,Agree\nReading a book,Reading,Yes\n")
        self.assertEqual(self.app.metric[0].value, "100.0%")
        self.assertTrue(any(service == "JUDGE_SEGMENTS" for _, service, _ in self.requests))
