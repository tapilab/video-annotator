"""Offline regression coverage for refinement input changes."""

import hashlib
import io
import json
from contextlib import ExitStack
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import azure.functions as func
from azure.core.exceptions import ResourceModifiedError
import requests
import streamlit as st
from streamlit.testing.v1 import AppTest

import JudgeSegments
import ManageLabels
from shared.label_revision import label_revision
from shared.labeling_queue import _finish_library_round

UI = Path(__file__).resolve().parents[1] / "ui"
sys.path.insert(0, str(UI))
import utils


class RevisionApiTests(unittest.TestCase):
    def test_judge_rejects_changed_catalog_inputs_before_calling_model(self):
        label = {"name": "Topic", "description": "Original", "examples": ["First example"]}
        with patch.object(ManageLabels, "_read_label_json", return_value=({"labels": [label]}, "etag")), \
                patch.object(ManageLabels, "_read_labeling_status", return_value=None):
            request = func.HttpRequest("GET", "http://test", body=b"")
            catalog = json.loads(ManageLabels.main(request).get_body())
        self.assertEqual(catalog["text_model"], "gpt-5-mini")
        payload = {
            "label_name": "Topic",
            "expected_label_revision": catalog["labels"][0]["revision"],
            "expected_model": catalog["text_model"],
            "segments": [{"segment_id": "1", "text": "A passage"}],
        }

        def judge():
            return JudgeSegments.main(func.HttpRequest("POST", "http://test", body=json.dumps(payload).encode()))

        with patch.object(JudgeSegments, "_read_label_library", return_value={"labels": [label]}), \
                patch.object(JudgeSegments, "process_label_batch", return_value={}) as batch:
            self.assertEqual(judge().status_code, 200)
            batch.assert_called_once()
            batch.reset_mock()
            label["examples"] = ["New example"]
            self.assertEqual(judge().status_code, 409)
            payload["expected_model"] = "different-model"
            self.assertEqual(judge().status_code, 409)
            batch.assert_not_called()

    def test_overwrite_updates_only_the_definition_and_requeues_labeling(self):
        label = {"label_id": "topic-id", "name": "Topic", "description": "Original", "applied": True,
                 "examples": ["Example"], "is_active": True}
        library = {"labels": [label]}
        payload = {"label_id": "topic-id", "description": "Proposal", "expected_label_revision": label_revision(label)}
        request = func.HttpRequest("PUT", "http://test", body=json.dumps(payload).encode())

        with patch.object(ManageLabels, "_read_label_json", return_value=(library, "etag")), \
                patch.object(ManageLabels, "_write_label_json") as write, \
                patch.object(ManageLabels.threading, "Thread") as thread:
            self.assertEqual(ManageLabels.main(request).status_code, 200)
            self.assertEqual(label["description"], "Proposal")
            self.assertEqual(label["name"], "Topic")
            self.assertEqual(label["examples"], ["Example"])
            self.assertTrue(label["is_active"])
            self.assertFalse(label["applied"])
            write.assert_called_once_with(library, "etag")
            thread.assert_called_once_with(target=ManageLabels._start_labeling_job, args=(library,), daemon=True)
            thread.return_value.start.assert_called_once()

            write.reset_mock()
            thread.reset_mock()
            self.assertEqual(ManageLabels.main(request).status_code, 409)
            write.assert_not_called()
            thread.assert_not_called()

    def test_overwrite_conflicts_when_blob_changes_between_read_and_write(self):
        label = {"label_id": "topic-id", "name": "Topic", "description": "Original"}
        blob = SimpleNamespace(
            download_blob=lambda: SimpleNamespace(readall=lambda: json.dumps({"labels": [label]}),
                                                 properties=SimpleNamespace(etag="old-etag")),
        )
        payload = {"label_id": "topic-id", "description": "Proposal", "expected_label_revision": label_revision(label)}
        request = func.HttpRequest("PUT", "http://test", body=json.dumps(payload).encode())
        service = SimpleNamespace(get_blob_client=lambda **kwargs: blob)
        with patch.object(ManageLabels, "_blob_service", return_value=service), \
                patch.object(blob, "upload_blob", create=True, side_effect=ResourceModifiedError()) as upload, \
                patch.object(ManageLabels.threading, "Thread") as thread:
            self.assertEqual(ManageLabels.main(request).status_code, 409)
            self.assertEqual(upload.call_args.kwargs["etag"], "old-etag")
            self.assertEqual(upload.call_args.kwargs["match_condition"], ManageLabels.MatchConditions.IfNotModified)
            thread.assert_not_called()

    def test_finishing_an_older_round_keeps_the_new_definition_pending(self):
        original = {"name": "Topic", "description": "Original", "updated_at": "2026-11-30T12:00:00+00:00"}
        revised = {**original, "description": "Proposal", "updated_at": "2026-11-30T12:02:00+00:00", "applied": False}
        other = {"name": "Other", "description": "Another label", "applied": False}
        status = {"label_names": ["Topic", "Other"], "started_at": "2026-11-30T12:01:00+00:00"}
        for version in ({}, {"label_revisions": {"Topic": label_revision(original), "Other": label_revision(other)}}):
            with self.subTest(version=version):
                blob = SimpleNamespace(download_blob=lambda: SimpleNamespace(
                    readall=lambda: json.dumps({"labels": [revised, other]}), properties=SimpleNamespace(etag="etag"),
                ))
                with patch.object(blob, "upload_blob", create=True) as upload:
                    library = _finish_library_round(blob, {**status, **version}, set())
                self.assertEqual(library["labels"][0], revised)
                self.assertTrue(library["labels"][1]["applied"])
                self.assertEqual(json.loads(upload.call_args.args[0]), library)


class RevisionPageTests(unittest.TestCase):
    def setUp(self):
        self.label = {"label_id": "topic-id", "name": "Topic", "description": "Original", "examples": [],
                      "revision": "first"}
        self.catalog = {"labels": [self.label], "text_model": "gpt-5-mini", "batch_size": 10}
        self.upload = self.make_upload("first", "First expert passage")
        self.passage = {"segment_key": "first", "text": "First fresh passage", "video_id": "video"}
        self.selected_rows = [0]
        self.judge_calls = []
        self.fail_once = False
        stack = ExitStack()
        self.addCleanup(stack.close)
        st.cache_data.clear()
        st.cache_resource.clear()
        self.addCleanup(st.cache_data.clear)
        self.addCleanup(st.cache_resource.clear)
        stack.enter_context(patch.dict("os.environ", {
            "JUDGE_SEGMENTS_URL": "judge", "REWRITE_DEFINITION_URL": "rewrite", "MANAGE_LABELS_URL": "labels",
        }))
        stack.enter_context(patch.multiple(utils, SEARCH_FN_URL="search"))
        stack.enter_context(patch.object(utils, "get_label_counts", return_value={}))
        stack.enter_context(patch.object(utils, "get_segments_with_label", side_effect=lambda name: [self.passage]))
        stack.enter_context(patch.object(utils, "load_refinement_reviews", return_value=[]))
        self.save_reviews = stack.enter_context(patch.object(utils, "save_refinement_reviews"))
        stack.enter_context(patch.object(st, "file_uploader", side_effect=lambda *a, **kw: self.upload))
        self.label_table = stack.enter_context(patch.object(
            st, "dataframe", side_effect=lambda *a, **kw: {"selection": {"rows": self.selected_rows}},
        ))
        self.get_catalog = stack.enter_context(patch.object(
            requests, "get", side_effect=lambda *a, **kw: self.response(self.catalog),
        ))
        stack.enter_context(patch.object(requests, "post", side_effect=self.post))
        self.app = AppTest.from_file(str(UI / "app_pages/6_Definition_Refinement.py")).run()
        self.app.text_area(key="refine_note_Topic").input("Clarify the definition").run()
        self.click("refine_generate_definitions")
        self.click("refine_test_definitions")

    @staticmethod
    def make_upload(file_id, text, agree_header="Agree"):
        upload = io.BytesIO(f"Segment Text,Label,{agree_header}\n{text},Topic,yes\n".encode())
        upload.name, upload.file_id = "review.csv", file_id
        return upload

    @staticmethod
    def response(body, status=200):
        return SimpleNamespace(status_code=status, json=lambda: body, raise_for_status=lambda: None, text="")

    def post(self, url, *, json, **kwargs):
        if url == "rewrite":
            return self.response({"descriptions": ["Candidate A", "Candidate B", "Candidate C"]})
        if url == "search":
            return self.response({"hits": []})
        self.assertEqual(url, "judge")
        self.judge_calls.append(json)
        self.assertEqual(json["expected_model"], self.catalog["text_model"])
        if json["expected_label_revision"] != self.label["revision"]:
            return self.response({}, 409)
        if json.get("description") == "Candidate B" and self.fail_once:
            self.fail_once = False
            return self.response({}, 502)
        return self.response({"results": {item["segment_id"]: {"applied": True} for item in json["segments"]}})

    def click(self, key):
        self.app.button(key=key).click().run()
        self.assertFalse(self.app.exception)

    def current_run(self):
        return self.app.session_state["refine_candidate_runs"]["Topic"]

    def request_second_candidate(self):
        run = self.current_run()
        self.click(f"review_yes_{run['id']}_first")
        self.assertTrue(self.app.button(key="refine_apply_definition").disabled)
        self.app.radio[0].set_value("candidate_2").run()
        self.click("refine_apply_definition")

    def test_confirming_applies_the_tested_proposal_and_waits_for_an_explicit_recheck(self):
        def overwrite(url, *, json, timeout):
            self.assertEqual(url, "labels")
            self.assertEqual(json, {"label_id": "topic-id", "description": "Candidate B", "expected_label_revision": "first"})
            self.label.update(description=json["description"], revision="second")
            return self.response(self.label)

        with patch.object(requests, "put", side_effect=requests.Timeout) as put:
            self.request_second_candidate()
            self.assertTrue(any("Overwrite the live definition" in message.value for message in self.app.markdown))
            put.assert_not_called()
            self.click("refine_cancel_overwrite")
            put.assert_not_called()
            self.assertFalse(any(button.key == "refine_confirm_overwrite" for button in self.app.button))
            self.assertEqual(self.app.radio[0].value, "candidate_2")
            self.click("refine_apply_definition")
            self.click("refine_confirm_overwrite")
            put.assert_called_once()
            self.assertTrue(any("Couldn't confirm the definition update" in message.value for message in self.app.error))
            put.side_effect = overwrite
            previous_judges = len(self.judge_calls)
            previous_gets = self.get_catalog.call_count
            self.click("refine_confirm_overwrite")
            self.assertEqual(put.call_count, 2)
        self.assertTrue(any("Updated the live definition" in message.value for message in self.app.success))
        self.assertFalse(self.app.metric)
        self.assertFalse(any(button.key == "refine_confirm_overwrite" for button in self.app.button))
        self.app.run()
        self.assertTrue(any("Updated the live definition" in message.value for message in self.app.success))
        self.assertEqual(len(self.judge_calls), previous_judges)
        # The review spreadsheet's label picker reloads the label list once; nothing is rechecked
        self.assertEqual(self.get_catalog.call_count, previous_gets + 1)

        self.click("refine_recheck_after_overwrite")
        self.assertEqual(len(self.judge_calls), previous_judges + 1)
        self.assertEqual(self.judge_calls[-1]["expected_label_revision"], "second")
        self.assertTrue(any(message.value == "Candidate B" for message in self.app.markdown))
        self.save_reviews.assert_called_once()

    def test_conflicting_overwrite_refreshes_definition_and_blocks_stale_confirmation(self):
        def overwrite(*args, **kwargs):
            self.label.update(description="Concurrent edit", revision="second")
            return self.response({}, 409)

        with patch.object(requests, "put", side_effect=overwrite) as put:
            self.request_second_candidate()
            self.click("refine_confirm_overwrite")
            put.assert_called_once()
        self.assertTrue(any("changed before the overwrite" in message.value for message in self.app.warning))
        self.assertTrue(any(message.value == "Concurrent edit" for message in self.app.markdown))
        self.assertFalse(any(button.key == "refine_confirm_overwrite" for button in self.app.button))

    def test_revising_candidates_requires_confirmation(self):
        run_id = self.current_run()["id"]
        self.click(f"review_yes_{run_id}_first")
        edited = self.app.text_area(key="refine_candidate_edit_Topic_2").value

        self.click("refine_revise_candidates")
        self.assertEqual(self.current_run()["id"], run_id)
        self.click("refine_cancel_revision")
        self.assertEqual(self.current_run()["id"], run_id)
        self.assertTrue(any(metric.label == "Original accuracy" for metric in self.app.metric))

        self.click("refine_revise_candidates")
        self.click("refine_confirm_revision")
        self.assertNotIn("Topic", self.app.session_state["refine_candidate_runs"])
        self.assertFalse(any(metric.label == "Original accuracy" for metric in self.app.metric))
        self.assertEqual(self.app.text_area(key="refine_candidate_edit_Topic_2").value, edited)
        self.save_reviews.assert_called_once()

    def test_expert_samples_show_two_decisions_with_disagreements_first(self):
        agreed = self.app.session_state["refine_rows"][0]
        self.app.session_state["refine_rows"] = [
            agreed,
            {**agreed, "text": "Missed passage", "model_applies": False},
            {**agreed, "text": "Another disagreement", "expert_agrees": False},
            {**agreed, "text": "Agreed negative", "expert_agrees": False, "model_applies": False},
        ]
        self.app.run()
        self.assertFalse(self.app.exception)
        samples = next(block for block in self.app.expander if block.label == "Topic — samples")
        badges = [item.value for item in samples.markdown if "-badge[" in item.value]
        self.assertEqual(len(badges), 8)
        for i, (expert, ai) in enumerate((
            ("Applies", "No label"),
            ("No label", "Applies"),
            ("Applies", "Applies"),
            ("No label", "No label"),
        )):
            self.assertTrue(badges[2 * i].startswith("**Expert**"))
            self.assertTrue(badges[2 * i].endswith(f"{expert}]"))
            self.assertTrue(badges[2 * i + 1].startswith("**AI**"))
            self.assertTrue(badges[2 * i + 1].endswith(f"{ai}]"))

    def test_table_selection_opens_only_that_labels_samples_and_editor(self):
        self.catalog["labels"].append({**self.label, "label_id": "other-id", "name": "Other"})
        st.cache_data.clear()
        self.upload = self.make_upload("two-labels", "Expert reviews this topic")
        self.upload.seek(0, io.SEEK_END)
        self.upload.write(b"Expert reviews a different topic,Other,yes\n")

        for index, label in enumerate(("Topic", "Other")):
            with self.subTest(label=label):
                self.selected_rows = [index]
                self.app.run()
                self.assertFalse(self.app.exception)
                self.assertEqual(self.label_table.call_args.kwargs["selection_mode"], "single-row")
                self.assertEqual([block.label for block in self.app.expander if block.label.endswith("— samples")],
                                 [f"{label} — samples"])
                self.assertIn(f"refine_note_{label}", [area.key for area in self.app.text_area])
                self.assertFalse(self.app.selectbox)

    def test_agree_header_still_accepts_existing_uploads(self):
        for header in ("agree", "Agree?"):
            with self.subTest(header=header):
                self.upload = self.make_upload(header, f"Review with {header}", agree_header=header)
                self.app.run()
                self.assertFalse(self.app.exception)
                row, = self.app.session_state["refine_rows"]
                self.assertEqual(row["text"], f"Review with {header}")
                self.assertTrue(row["expert_agrees"])

    def test_new_expert_upload_requires_and_creates_a_fresh_round(self):
        original = self.current_run()
        next(button for button in self.app.button if button.label == "Applies").click().run()
        accuracy = [metric for metric in self.app.metric if metric.label == "Accuracy"]
        self.assertEqual([metric.delta for metric in accuracy], ["0 percentage points"] * 3)
        self.assertFalse(any(metric.label == "Relative improvement over original" for metric in self.app.metric))
        self.assertEqual(sum(caption.value == "0 passages fixed · 0 regressed" for caption in self.app.caption), 3)
        self.upload = self.make_upload("second", "Different expert passage")
        self.passage = {"segment_key": "second", "text": "Another fresh passage", "video_id": "video"}
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertFalse(any(metric.label == "Original accuracy" for metric in self.app.metric))
        self.click("refine_test_definitions")
        fresh = self.current_run()
        self.assertNotEqual(fresh["id"], original["id"])
        self.assertEqual(fresh["expert"][0]["text"], "Different expert passage")
        self.assertEqual(fresh["inputs"]["expert_file_hash"], hashlib.sha256(self.upload.getvalue()).hexdigest())

    def test_changed_revision_before_retry_requires_a_fresh_round(self):
        self.fail_once = True
        self.passage = {"segment_key": "second", "text": "Another fresh passage", "video_id": "video"}
        self.app.text_area(key="refine_candidate_edit_Topic_1").input("Edited candidate").run()
        self.click("refine_test_definitions")
        incomplete = self.current_run()
        self.label.update(revision="second", examples=["A new example"])
        self.passage = {"segment_key": "third", "text": "A third fresh passage", "video_id": "video"}
        self.click("refine_retry_checks")
        self.assertTrue(incomplete["inputs_changed"])
        self.assertTrue(any("start a fresh round" in warning.value for warning in self.app.warning))
        self.save_reviews.assert_not_called()
        self.click("refine_test_definitions")
        self.assertNotEqual(self.current_run()["id"], incomplete["id"])
        self.assertEqual(self.current_run()["inputs"]["label_revision"], "second")
        self.assertTrue(all(call["expected_label_revision"] == "second" for call in self.judge_calls[-4:]))

    def test_expert_comparison_cache_uses_the_reported_judge_model(self):
        self.upload = self.make_upload("duplicate", "First expert passage")
        calls_before = len(self.judge_calls)
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertEqual(len(self.judge_calls), calls_before)
        self.passage = {"segment_key": "second", "text": "Another fresh passage", "video_id": "video"}
        self.catalog["text_model"] = "updated-model"
        self.click("refine_test_definitions")
        expert_checks = [call["expected_model"] for call in self.judge_calls if "description" not in call]
        self.assertEqual(expert_checks, ["gpt-5-mini", "updated-model"])
