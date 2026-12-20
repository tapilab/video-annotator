"""Exercise refinement decisions and the Streamlit failure path without live services."""

import ast
import io
import os
import random
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd
from streamlit.testing.v1 import AppTest

PAGE = Path(__file__).resolve().parents[1] / "ui/app_pages/6_Definition_Refinement.py"
sys.path.insert(0, str(PAGE.parents[1]))
# Load the page's imports and functions without rendering its top-level UI.
tree = ast.parse(PAGE.read_text())
boundary = next(i for i, node in enumerate(tree.body)
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and ast.unparse(node.value.func) == "st.title")
page = {}
exec(compile(ast.Module(body=tree.body[:boundary], type_ignores=[]), str(PAGE), "exec"), page)


class RefinementFlowTests(unittest.TestCase):
    def setUp(self):
        # The page caches the label list, so one test's fake labels must not leak into the next
        import streamlit as st
        st.cache_data.clear()
        self.addCleanup(st.cache_data.clear)

    def test_all_failed_or_unknown_rows_stop_cleanly_and_retain_exposure(self):
        with patch.dict(os.environ, {"JUDGE_SEGMENTS_URL": "mock"}):
            app = AppTest.from_file(str(PAGE))
            for status in ("failed", "unknown_label"):
                with self.subTest(status=status):
                    app.session_state["refine_rows"] = [{"text": status, "label": "example",
                                                          "status": status, "model_applies": None}]
                    app.run()
                    self.assertFalse(app.exception)
                    self.assertFalse(app.dataframe)
                    self.assertIn("No samples could be checked", app.info[0].value)
            self.assertEqual(app.session_state["refine_exposed_texts"], {"failed", "unknown_label"})

    def test_retry_preserves_sample_answers_and_successful_decisions(self):
        calls = []

        def judge(label, description, items, revision, model, batch_size):
            calls.append((description, items, revision, model))
            results = {key: {"applied": False} for key, _ in items}
            if description == "second candidate" and len(items) > 1:
                results.pop("test-1")
            return SimpleNamespace(status_code=200, json=lambda: {"results": results})

        with patch.dict(page, {"judge_items": judge, "st": Mock()}):
            candidates = ["first candidate", "second candidate", "third candidate"]
            inputs = {"candidates": candidates, "label_revision": "r1", "judge_model": "gpt-5-mini", "batch_size": 10}
            run = page["new_test_run"](inputs, "old", [
                {"segment_key": "a", "text": "first"}, {"segment_key": "b", "text": "second"}],
                [{"text": "expert", "expert_agrees": True}])
            page["run_test"]("label", run)
            run.update(answers={"a": True}, round=2)
            self.assertIsNone(run["test"][1]["decisions"]["candidate_2"])
            self.assertEqual({desc for desc, *_ in calls}, {"old", *candidates})
            self.assertTrue(all(items == calls[0][1] for _, items, _, _ in calls))
            calls.clear()
            page["run_test"]("label", run)
        self.assertEqual(calls, [("second candidate", [("test-1", "second")], "r1", "gpt-5-mini")])
        self.assertEqual(run["answers"], {"a": True})
        self.assertEqual(run["round"], 2)
        self.assertEqual([s["segment_key"] for s in run["test"]], ["a", "b"])
        self.assertTrue(all(s["decisions"][version] is False for s in run["test"] + run["expert"]
                            for version in page["VERSION_NAMES"]))

    def test_exposed_text_and_keys_are_excluded_from_both_pools(self):
        candidates = [{"segment_key": "other-label", "text": "Already read under another label"},
                      {"segment_key": "used", "text": "Previously reviewed"},
                      {"segment_key": "fresh", "text": "New passage"}]
        response = Mock()
        response.json.return_value = {"hits": candidates[:2]}
        with patch.dict(page, {"get_segments_with_label": lambda label: candidates,
                               "requests": SimpleNamespace(post=lambda *a, **k: response)}):
            chosen = page["choose_test_segments"]("label", [candidates[0]["text"]], {"used"})
        self.assertEqual([s["segment_key"] for s in chosen], ["fresh"])

    def test_excel_upload_reads_expert_annotations(self):
        upload = io.BytesIO()
        upload.name = "review.xlsx"
        pd.DataFrame([{"Segment Text": "A passage", "Label": "example", "Agree?": "yes"}]).to_excel(
            upload, index=False)
        upload.seek(0)
        rows = page["read_expert_file"](upload)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["expert_agrees"])

    def test_video_sampling_spreads_passages_and_removes_duplicates(self):
        segments = [{"segment_key": str(i), "text": f"passage {i}", "video_id": "large"} for i in range(30)]
        segments += [{"segment_key": video, "text": video, "video_id": video} for video in ("small", "late")]
        segments += [segments[0], {"segment_key": "duplicate-text", "text": "passage 0", "video_id": "large"}]
        chosen = page["sample_by_video"](segments, 5)
        self.assertEqual(len({s["video_id"] for s in chosen[:3]}), 3)
        self.assertEqual(len({s["segment_key"] for s in chosen}), 5)
        self.assertEqual(len({s["text"] for s in chosen}), 5)
        self.assertEqual(page["sample_by_video"]([], 10), [])

    def test_accuracy_and_improvement_use_the_original_as_baseline(self):
        run = {"id": "metrics", "round": 1, "expert": [],
               "descriptions": dict(zip(page["VERSION_NAMES"], ["Old", "First", "Second", "Third"])),
               "answers": {str(i): True for i in range(20)},
               "test": [{"segment_key": str(i), "tagged": i < 10, "text": str(i), "video_id": "v",
                         "decisions": {"current": i < 12, "candidate_1": i < 15,
                                       "candidate_2": i < 12, "candidate_3": i < 6}} for i in range(20)]}
        comparison = page["comparison_summary"](run)
        self.assertEqual(comparison["current"]["accuracy_percent"], 60)
        for version, accuracy, points in (("candidate_1", 75, 15), ("candidate_2", 60, 0), ("candidate_3", 30, -30)):
            with self.subTest(version=version):
                self.assertEqual(comparison[version]["accuracy_percent"], accuracy)
                self.assertEqual(comparison[version]["improvement_percentage_points"], points)
        for segment in run["test"]:
            segment["decisions"]["current"] = False
        result = page["comparison_summary"](run)["candidate_1"]
        self.assertEqual(result["improvement_percentage_points"], 75)

    def test_invalid_candidate_sets_are_rejected(self):
        for values in (["one"], ["one", "two", ""], ["one", " ONE ", "two"], ["one", 2, "three"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                page["validate_candidates"](values)
        response = Mock(status_code=200)
        response.json.return_value = {"description": "legacy single draft"}
        with patch.dict(page, {"requests": SimpleNamespace(post=lambda *a, **k: response)}):
            with self.assertRaisesRegex(RuntimeError, "three distinct definitions"):
                page["request_rewrite"]("label", "note", [])

    def test_tagged_candidates_include_later_videos_and_random_windows(self):
        import utils
        payloads = []

        def search(url, *, json, **kwargs):
            payloads.append(json)
            if "facets" in json:
                result = {"@search.facets": {"video_id": [{"value": "first", "count": 3000},
                                                         {"value": "later", "count": 5}]}}
            else:
                video = "first" if "video_id eq 'first'" in json["filter"] else "later"
                result = {"value": [{"segment_key": f"{video}-{json['skip']}", "text": video, "video_id": video}]}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)

        with patch.multiple(utils, SEARCH_ENDPOINT="mock", SEARCH_ADMIN_KEY="mock"), \
                patch.object(utils.requests, "post", side_effect=search), \
                patch.object(utils.random, "randint", side_effect=lambda low, high: high):
            candidates = utils.get_segments_with_label("reviewer's label", limit=2)
        self.assertEqual({s["video_id"] for s in candidates}, {"first", "later"})
        self.assertIn("first-2999", {s["segment_key"] for s in candidates})
        self.assertEqual(payloads[0]["facets"], ["video_id,count:0"])
        self.assertTrue(all("reviewer''s label" in payload["filter"] for payload in payloads))

    def test_shared_review_retry_selection_and_fresh_round_in_streamlit(self):
        import requests
        import streamlit as st
        import utils

        label = "Comparison label"
        candidates = ["First candidate definition", "Second candidate definition", "Third candidate definition"]
        tagged = [{"segment_key": "a", "text": "Alpha", "video_id": "v1"},
                  {"segment_key": "b", "text": "Beta", "video_id": "v2"}]
        untagged = [{"segment_key": "c", "text": "Gamma", "video_id": "v3"}]
        truth = {"a": False, "b": True, "c": False}
        predictions = dict(zip(["Old", *candidates], [(True, False, True), (False, False, True),
                                                       (False, True, False), (False, True, True)]))
        omitted, judge_calls, rewrite_calls = [], [], []

        def post(url, *, json, **kwargs):
            if url == "mock-rewrite":
                rewrite_calls.append(json)
                result = {"descriptions": candidates if len(rewrite_calls) == 1 else [f"{d} revised" for d in candidates]}
            elif url == "mock-search":
                result = {"hits": untagged}
            else:
                self.assertEqual(url, "mock-judge")
                judge_calls.append(json)
                result = {"results": {}}
                for segment in json["segments"]:
                    if json["description"] == candidates[2] and segment["text"] == "Beta" and not omitted:
                        omitted.append(True)
                        continue
                    position = {"Alpha": 0, "Beta": 1, "Gamma": 2}.get(segment["text"])
                    value = predictions[json["description"]][position] if position is not None else False
                    result["results"][segment["segment_id"]] = {"applied": value}
            return SimpleNamespace(status_code=200, json=lambda: result, raise_for_status=lambda: None)

        labels = SimpleNamespace(raise_for_status=lambda: None,
                                 json=lambda: {"text_model": "gpt-5-mini", "batch_size": 10, "labels": [
                                     {"name": label, "description": "Old", "examples": [], "revision": "r1"}]})
        with patch.dict(os.environ, {"JUDGE_SEGMENTS_URL": "mock-judge", "REWRITE_DEFINITION_URL": "mock-rewrite",
                                     "MANAGE_LABELS_URL": "mock-labels"}), \
                patch.object(utils, "SEARCH_FN_URL", "mock-search"), \
                patch.object(utils, "get_label_counts", return_value={label: 3}), \
                patch.object(utils, "get_segments_with_label", side_effect=lambda name: tagged), \
                patch.object(utils, "load_refinement_reviews", return_value=[]), \
                patch.object(utils, "save_refinement_reviews") as save_reviews, \
                patch.object(requests, "post", side_effect=post), patch.object(requests, "get", return_value=labels), \
                patch.object(st, "dataframe", return_value={"selection": {"rows": [0]}}):
            app = AppTest.from_file(str(PAGE))
            app.session_state["refine_rows"] = [{"text": "Expert passage", "label": label, "status": "done",
                                                 "model_applies": False, "expert_agrees": True,
                                                 "model_reasoning": "", "comment": None}]

            def click(title):
                next(button for button in app.button if button.label == title).click().run()
                self.assertFalse(app.exception)

            def click_key(key):
                app.button(key=key).click().run()
                self.assertFalse(app.exception)

            app.run()
            next(area for area in app.text_area if area.label == "What's wrong with the current definition?").input(
                "Clarify the boundary").run()
            click_key("refine_generate_definitions")
            self.assertEqual([area.value for area in app.text_area if area.label.startswith("Candidate")], candidates)
            click_key("refine_test_definitions")
            self.assertEqual(len(judge_calls), 4)
            self.assertTrue(all(call["segments"] == judge_calls[0]["segments"] for call in judge_calls))
            self.assertFalse(app.table)
            save_reviews.assert_not_called()
            run = app.session_state["refine_candidate_runs"][label]

            def review_available():
                while True:
                    current_run = app.session_state["refine_candidate_runs"][label]
                    queue = sorted(current_run["test"], key=lambda s: random.Random(f"{label}|{s['segment_key']}").random())
                    available = [s for s in queue if page["checked"](s) and s["segment_key"] not in current_run["answers"]]
                    if not available:
                        break
                    segment = available[0]
                    click("Applies" if truth[segment["segment_key"]] else "Doesn't apply")

            review_available()
            self.assertEqual(len(run["answers"]), 2)
            save_reviews.assert_not_called()
            click("Retry missing checks")
            self.assertEqual(len(judge_calls), 5)
            self.assertEqual(len(judge_calls[-1]["segments"]), 1)
            review_available()
            self.assertEqual(save_reviews.call_count, 1)
            records = save_reviews.call_args.args[0]
            self.assertEqual(len(records), 3)
            self.assertTrue(all(len(r["decisions"]) == 4 and len(r["descriptions"]) == 4 for r in records))
            self.assertFalse(app.table)
            self.assertEqual([metric.value for metric in app.metric if metric.label == "Original accuracy"], ["0.0%"])
            accuracy = [metric for metric in app.metric if metric.label == "Accuracy"]
            self.assertEqual([metric.value for metric in accuracy], ["33.3%", "100.0%", "66.7%"])
            self.assertEqual([metric.delta for metric in accuracy],
                             ["+33.3 percentage points", "+100 percentage points", "+66.7 percentage points"])
            self.assertTrue(app.button(key="refine_apply_definition").disabled)
            app.radio[0].set_value("candidate_2").run()
            with patch.object(requests, "put") as put:
                click_key("refine_apply_definition")
                self.assertEqual(app.session_state["refine_candidate_runs"][label]["overwrite_candidate"], "candidate_2")
                click_key("refine_cancel_overwrite")
                put.assert_not_called()

            old_id = run["id"]
            tagged[:] = [{"segment_key": "fresh", "text": "Fresh passage", "video_id": "v4"}]
            untagged.clear()
            click_key("refine_generate_definitions")
            self.assertEqual(rewrite_calls[-1]["previous_drafts"], candidates)
            click_key("refine_test_definitions")
            fresh_run = app.session_state["refine_candidate_runs"][label]
            self.assertNotEqual(fresh_run["id"], old_id)
            self.assertEqual(fresh_run["round"], 2)
            self.assertEqual(fresh_run["answers"], {})
            self.assertEqual([s["segment_key"] for s in fresh_run["test"]], ["fresh"])
