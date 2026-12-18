"""Offline labeling runs from start to finish, with failures injected: python -m unittest tests.test_label_run."""

import json
import logging
import os
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
import httpx
from openai import APITimeoutError, BadRequestError, RateLimitError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import azure.functions as func
import LabelSegments
import ManageLabels
from shared import gpt_labeling, labeling_queue

REQUEST = httpx.Request("POST", "http://mock")


class Killed(BaseException):
    """The server was stopped partway through a video."""


class FakeStorage:
    """Blob containers, the job queue, and the search index, all in memory."""

    def __init__(self):
        self.blobs, self.queue, self.poison, self.index = {}, [], [], {}
        self.down = False  # True = the server is dead, so nothing it does is saved
        self.search_failures = self.index_failures = self.save_failures = 0
        self.sends_before_failure = None
        self.leases = set()
        self.failing_folders = ()  # uploads to these folders always fail

    # Blobs
    def get_blob_client(self, container, blob):
        key = (container, blob)

        def download_blob(lease=None):
            self.check()
            if key not in self.blobs:
                raise ResourceNotFoundError("missing")
            data = self.blobs[key]
            return SimpleNamespace(readall=lambda: data, properties=SimpleNamespace(etag="etag"))

        def upload_blob(data, overwrite=False, blob_type=None, **kwargs):
            self.check()
            data = data.encode() if isinstance(data, str) else data
            if blob.startswith("answers/") and self.save_failures:
                self.save_failures -= 1
                raise HttpResponseError("storage busy")
            if blob.startswith(self.failing_folders):
                raise HttpResponseError("storage busy")
            if blob_type == "AppendBlob" and not overwrite:
                self.blobs[key] = self.blobs.get(key, b"") + data
            elif key in self.blobs and not overwrite:
                error = ResourceExistsError("exists")
                error.status_code = 409
                raise error
            else:
                self.blobs[key] = data

        def acquire_lease(lease_duration):
            self.check()
            if key in self.leases:
                error = ResourceExistsError("leased")
                error.status_code = 409
                raise error
            self.leases.add(key)
            return SimpleNamespace(release=lambda: self.leases.discard(key), renew=lambda: None)

        return SimpleNamespace(
            download_blob=download_blob, upload_blob=upload_blob, delete_blob=lambda: self.blobs.pop(key),
            acquire_lease=acquire_lease, exists=lambda: key in self.blobs,
        )

    def get_container_client(self, container):
        def list_blobs(name_starts_with=""):
            self.check()
            return [SimpleNamespace(name=n) for c, n in sorted(self.blobs) if c == container and n.startswith(name_starts_with)]
        return SimpleNamespace(list_blobs=list_blobs)

    def check(self):
        if self.down:
            raise Killed()

    # Queue
    def create_queue(self):
        pass

    def send_message(self, message, visibility_timeout=0):
        if self.sends_before_failure is not None:
            self.sends_before_failure -= 1
            if self.sends_before_failure < 0:
                raise HttpResponseError("queue unavailable")
        self.queue.append((message, 1))

    # Search index
    def post(self, url, headers=None, json=None, timeout=None):
        self.check()
        if url.split("?")[0].endswith("/docs/search"):
            if self.search_failures:
                self.search_failures -= 1
                return SimpleNamespace(ok=False, status_code=503, text="busy")
            keys = json["filter"].split("'")[1].split("|")
            return SimpleNamespace(ok=True, json=lambda: {"value": [self.index[k] for k in keys if k in self.index]})
        if self.index_failures:
            self.index_failures -= 1
            return SimpleNamespace(ok=False, status_code=503, text="busy")
        for doc in json["value"]:
            self.index[doc["segment_key"]].update(doc)
        return SimpleNamespace(ok=True, json=lambda: {"value": [{"status": True} for _ in json["value"]]})


class LabelRunTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStorage()
        self.answered = Counter()  # (label, segment key) -> times the model was paid to judge it
        self.returned = Counter()  # successful decisions only, excluding omissions
        self.calls = 0
        self.delay = 0  # seconds per model call
        self.fault = lambda label, seg_ids: None
        self.lock = threading.Lock()
        stack = ExitStack()
        self.addCleanup(stack.close)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        stack.enter_context(patch.dict(os.environ, {
            "AZURE_STORAGE_ACCOUNT": "mock", "AZURE_STORAGE_KEY": "mock",
            "SEARCH_ENDPOINT": "http://mock", "SEARCH_ADMIN_KEY": "mock",
        }))
        for module in (LabelSegments, labeling_queue, ManageLabels):
            stack.enter_context(patch.object(module, "BlobServiceClient", lambda **kwargs: self.store))
        stack.enter_context(patch.object(labeling_queue, "QueueClient", lambda **kwargs: self.store))
        stack.enter_context(patch.object(LabelSegments.requests, "post", self.store.post))
        # Start runs right away instead of on a background thread
        stack.enter_context(patch.object(ManageLabels, "threading", SimpleNamespace(
            Thread=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))))
        stack.enter_context(patch.object(LabelSegments, "get_overrides_for_video", lambda video_id: {}))
        stack.enter_context(patch.object(gpt_labeling, "_call_gpt", self.call_gpt))
        stack.enter_context(patch.object(gpt_labeling.time, "sleep", lambda seconds: None))

    def call_gpt(self, label_def, seg_inputs, *args):
        threading.Event().wait(self.delay)
        self.store.check()
        ids = [s["segment_id"] for s in seg_inputs]
        with self.lock:
            self.calls += 1
            skipped = self.fault(label_def["name"], ids) or ()
            for s in seg_inputs:
                self.answered[label_def["name"], s["text"]] += 1
                if s["segment_id"] not in skipped:
                    self.returned[label_def["name"], s["text"]] += 1
        return [gpt_labeling.SegmentDecision(segment_id=i, applied=True, rationale="r") for i in ids if i not in skipped]

    def build(self, sizes, labels=1, targeted=False):
        for v, size in enumerate(sizes):
            segments = [{"segment_id": f"{i:04d}", "text": f"v{v}_{i:04d}"} for i in range(size)]
            self.store.blobs["segments", f"v{v}.json"] = json.dumps({"video_id": f"v{v}", "segments": segments}).encode()
            for s in segments:
                self.store.index[s["text"]] = {"segment_key": s["text"], "pred_labels": [], "pred_label_details": "[]"}
        library = {"labels": [{"label_id": str(n), "name": f"L{n}", "description": "d", "applied": targeted}
                              for n in range(labels)]}
        self.store.blobs["labels", "label_library.json"] = json.dumps(library).encode()
        if targeted:
            with patch.object(labeling_queue, "_find_unlabeled_video_blobs",
                              return_value=[f"v{i}.json" for i in range(len(sizes))]):
                labeling_queue.enqueue_unlabeled_videos_job(library)
        else:
            labeling_queue.enqueue_labeling_job(library)

    def drain(self):
        """Deliver queue messages the way Azure does: a failed one comes back, up to 5 deliveries."""
        while self.store.queue:
            body, count = self.store.queue.pop(0)
            self.store.down = False
            message = SimpleNamespace(get_body=body.encode, dequeue_count=count)
            context = SimpleNamespace(invocation_id="id", thread_local_storage=threading.local())
            try:
                LabelSegments.main(message, context)
            except (Exception, Killed):
                (self.store.queue if count < 5 else self.store.poison).append((body, count + 1))
        self.store.down = False

    def retry(self):
        """Click "Retry missing labels", then let the run finish."""
        body = {"only_missing": True, "retry_round": self.blob("labeling_status.json")["round_id"]}
        request = func.HttpRequest("POST", "http://test", body=json.dumps(body).encode())
        self.assertEqual(ManageLabels.main(request).status_code, 200)
        self.drain()

    def saved_files(self):
        return [name for _, name in self.store.blobs
                if name.startswith(("answers/", "progress/", "outages/", "recovery/"))]

    def blob(self, name):
        return json.loads(self.store.blobs["labels", name])

    def missing(self, labels=1):
        """Label checks that never reached the search index."""
        names = {f"L{n}" for n in range(labels)}
        return sum(len(names - {d["name"] for d in json.loads(doc["pred_label_details"])})
                   for doc in self.store.index.values())

    def assert_fully_labeled(self, labels=1):
        self.assertEqual(self.missing(labels), 0, "label checks missing from the search index")
        self.assertEqual(self.blob("labeling_status.json")["status"], "complete")
        self.assertEqual(self.blob("labeling_status.json")["failed_labels"], [])
        self.assertTrue(all(l["applied"] and not l["incomplete"] for l in self.blob("label_library.json")["labels"]))
        self.assertEqual(self.store.poison, [])
        self.assertEqual(self.saved_files(), [])

    def test_full_size_run_survives_rate_limits_timeouts_and_skipped_segments(self):
        rng = random.Random(0)

        def fault(label, ids):
            roll = rng.random()
            if roll < 0.35:
                raise RateLimitError("429", response=httpx.Response(429, request=REQUEST), body=None)
            if roll < 0.40:
                raise APITimeoutError(request=REQUEST)
            return ids[-1:] if roll < 0.50 else ()

        self.fault = fault
        self.build([200, 180, 150] + [12] * 90 + [4, 4], labels=55)  # 95 videos, 1,618 segments
        self.assertEqual(len(self.store.index), 1618)
        self.drain()
        self.assert_fully_labeled(55)
        self.assertEqual(len(self.returned), 88990)
        self.assertEqual(set(self.returned.values()), {1})

    def test_server_stopped_partway_keeps_the_answers_already_paid_for(self):
        def fault(label, ids):
            if self.calls % 15 == 0:
                self.store.down = True
                raise Killed()

        self.fault, self.delay = fault, 0.01
        self.build([200], labels=2)  # 40 calls
        self.drain()
        self.assert_fully_labeled(2)
        # Only the few calls in flight at each stop may be paid for twice
        self.assertLess(sum(self.answered.values()), 400 * 1.5)

    def test_failed_index_write_does_not_pay_for_the_video_again(self):
        self.store.index_failures = 1
        self.build([30])
        self.drain()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_failed_search_lookup_spends_nothing_and_is_retried(self):
        self.store.search_failures = 1
        self.build([30])
        self.drain()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_long_video_looks_up_every_segment_before_labeling(self):
        self.build([2001])
        sizes = []
        post = self.store.post

        def capped_search(url, **kwargs):
            body = kwargs["json"]
            if "filter" in body:
                sizes.append(body["top"])
                if body["top"] > 1000:
                    raise ValueError("Search page too large")
            return post(url, **kwargs)

        with patch.object(LabelSegments.requests, "post", capped_search):
            self.drain()
        self.assertEqual(sizes, [1000, 1000, 1])
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})
        self.assertEqual(self.blob("labeling_status.json")["unindexed_segments"], {})

    def test_later_search_page_failure_does_not_start_any_model_calls(self):
        self.build([1001])
        fetch = LabelSegments._fetch_label_page

        def fail_last(keys):
            if len(keys) == 1:
                raise RuntimeError("Search unavailable")
            return fetch(keys)

        with patch.object(LabelSegments, "_fetch_label_page", fail_last):
            self.drain()
        self.assertEqual(self.calls, 0)
        self.retry()
        self.assert_fully_labeled()

    def test_status_errors_preserve_catalog_but_block_retry(self):
        self.build([10])
        self.store.queue.clear()
        key = ("labels", "labeling_status.json")
        valid = self.store.blobs[key]
        for data in (b"{bad json", valid):
            self.store.blobs[key] = data
            with self.subTest(status=data[:10]), patch.object(ManageLabels, "count_done",
                                                              side_effect=HttpResponseError("storage busy")):
                result = ManageLabels.main(func.HttpRequest("GET", "http://test", body=b""))
                self.assertEqual(result.status_code, 200)
                catalog = json.loads(result.get_body())
                self.assertEqual(catalog["labels"][0]["name"], "L0")
                self.assertIn("revision", catalog["labels"][0])
                self.assertNotIn("labeling_status", catalog)
                retry = func.HttpRequest("POST", "http://test", body=b'{"only_missing":true}')
                with patch.object(ManageLabels, "enqueue_labeling_job") as enqueue:
                    self.assertEqual(ManageLabels.main(retry).status_code, 503)
                    enqueue.assert_not_called()
                self.assertEqual(self.store.blobs[key], data)

    def test_only_skipped_segments_are_asked_again(self):
        self.fault = lambda label, ids: ids[-1:] if len(ids) == 10 else ()
        self.build([10])
        self.drain()
        self.assert_fully_labeled()
        self.assertEqual(sum(self.answered.values()), 11)

    def test_proxy_down_stops_early_and_still_closes_the_run(self):
        def fault(label, ids):
            raise APITimeoutError(request=REQUEST)

        self.fault, self.delay = fault, 0.01
        self.build([200], labels=10)  # 200 calls if all were tried
        self.drain()
        self.assertEqual(self.blob("labeling_status.json")["status"], "complete")
        self.assertEqual(len(self.blob("labeling_status.json")["failed_labels"]), 10)
        self.assertTrue(all(l["incomplete"] for l in self.blob("label_library.json")["labels"]))
        self.assertLess(self.calls, 100)

    def test_leftover_message_from_a_finished_run_costs_nothing(self):
        self.build([10])
        leftover = self.store.queue[0]
        self.drain()
        calls = self.calls
        self.store.queue.append(leftover)
        self.drain()
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.saved_files(), [])

    def test_answers_survive_a_failed_run_and_the_retry_is_free(self):
        self.store.index_failures = 5  # every delivery
        self.build([30])
        self.drain()
        self.assertEqual(self.blob("labeling_status.json")["failed_labels"], ["L0"])
        self.assertTrue(self.blob("label_library.json")["labels"][0]["incomplete"])
        calls = self.calls
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(self.calls, calls)

    def test_one_segment_always_skipped_loses_only_that_segment(self):
        self.fault = lambda label, ids: [i for i in ids if i == "0003"]
        self.build([10, 10])
        self.drain()
        self.assertEqual(self.missing(), 2)
        self.assertEqual(self.blob("label_library.json")["labels"][0]["missing_checks"], 2)
        before = sum(self.answered.values())
        self.fault = lambda label, ids: None
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(sum(self.answered.values()) - before, 2)

    def test_brief_storage_failure_while_saving_repeats_no_calls(self):
        self.store.save_failures, self.delay = 3, 0.01
        self.build([200])
        self.drain()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_slow_checkpoint_and_failed_index_do_not_repeat_a_video(self):
        self.store.save_failures = 6
        self.store.index_failures = 1
        self.build([200])
        save = LabelSegments.save_answers
        calls_at_first_save = []

        def slow_save(*args):
            if not calls_at_first_save:
                threading.Event().wait(0.03)
                calls_at_first_save.append(self.calls)
            save(*args)

        with patch.object(LabelSegments, "save_answers", slow_save):
            self.drain()
        self.assertLessEqual(calls_at_first_save[0], gpt_labeling.GPT_WORKERS)
        self.assertLessEqual(self.calls, gpt_labeling.GPT_WORKERS)
        self.assertEqual(self.store.index_failures, 0)
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_run_that_fails_while_being_queued_does_not_block_the_next(self):
        self.store.sends_before_failure = 2
        with self.assertRaises(HttpResponseError):
            self.build([10] * 5)
        self.assertEqual(self.blob("labeling_status.json")["status"], "not_started")
        self.store.sends_before_failure = None
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_run_cut_off_while_being_queued_is_replaced_after_ten_minutes(self):
        self.build([10])
        self.store.queue.clear()
        status = self.blob("labeling_status.json")
        for minutes, queued, stalled in ((1500, True, False), (5, False, False), (11, False, True)):
            started = datetime.now(timezone.utc) - timedelta(minutes=minutes)
            status.update(queued=queued, started_at=started.isoformat())
            self.assertEqual(labeling_queue.run_has_stalled(status), stalled)
        self.store.blobs["labels", "labeling_status.json"] = json.dumps(status).encode()
        self.retry()
        self.assert_fully_labeled()

    def test_long_running_job_cannot_be_replaced_by_retry(self):
        self.build([10])
        status = self.blob("labeling_status.json")
        status["started_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        self.store.blobs["labels", "labeling_status.json"] = json.dumps(status).encode()
        self.retry()
        self.assertEqual(self.blob("labeling_status.json")["round_id"], status["round_id"])
        self.assert_fully_labeled()

    def test_segment_missing_from_search_is_reported(self):
        self.build([10, 10, 10])
        del self.store.index["v0_0004"]
        for key in [k for k in self.store.index if k.startswith("v2_")]:
            del self.store.index[key]  # a deleted video is not a gap
        self.drain()
        self.assertEqual(self.blob("labeling_status.json")["unindexed_segments"], {"v0.json": 1})
        self.assertEqual(sum(self.answered.values()), 19)

    def test_two_workers_never_pay_for_the_same_video(self):
        self.delay = 0.02
        self.build([100])
        body, _ = self.store.queue[0]
        self.store.queue.clear()

        def work():
            LabelSegments.main(SimpleNamespace(get_body=body.encode, dequeue_count=1),
                               SimpleNamespace(invocation_id="id", thread_local_storage=threading.local()))

        workers = [threading.Thread(target=work) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(len(self.store.queue), 1)  # the second worker put it back for later
        self.drain()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_round_can_finish_before_duplicate_takes_video_lock(self):
        self.build([10])
        self.store.queue.append(self.store.queue[0])
        lock = LabelSegments.video_lock

        def finish_first(*args):
            with patch.object(LabelSegments, "video_lock", lock):
                self.drain()
            return lock(*args)

        with patch.object(LabelSegments, "video_lock", finish_first):
            self.drain()
        self.assert_fully_labeled()
        self.assertEqual(self.calls, 1)

    def test_outage_stops_the_whole_run_and_a_retry_finishes_it(self):
        def fault(label, ids):
            raise APITimeoutError(request=REQUEST)

        self.fault, self.delay = fault, 0.005
        self.build([60] * 40, labels=10)  # 2,400 calls in all
        self.drain()
        self.assertEqual(self.blob("labeling_status.json")["status"], "complete")
        self.assertLess(self.calls, 150)
        self.fault, self.delay = (lambda label, ids: None), 0
        self.retry()
        self.assert_fully_labeled(10)
        self.assertEqual(set(self.answered.values()), {1})

    def test_text_the_service_refuses_does_not_stop_other_batches(self):
        def fault(label, ids):
            if "0003" in ids:
                raise BadRequestError("filtered", response=httpx.Response(400, request=REQUEST), body=None)

        self.fault = fault
        self.build([40] * 3, labels=10)
        self.drain()
        # only the batch holding that segment
        self.assertEqual(self.missing(10), 3 * 10 * min(gpt_labeling.BATCH_SIZE, 40))

    def test_changed_definition_does_not_reuse_old_answers(self):
        self.store.index_failures = 5
        self.build([10])
        self.drain()
        library = self.blob("label_library.json")
        library["labels"][0].update(description="new", applied=False)
        self.store.blobs["labels", "label_library.json"] = json.dumps(library).encode()
        labeling_queue.enqueue_labeling_job(library)
        self.drain()
        self.assertEqual(set(self.answered.values()), {2})

    def test_single_video_retry_only_asks_for_one_missing_answer(self):
        self.fault = lambda label, ids: ["0003"] if label == "L0" else ()
        self.build([10], labels=55, targeted=True)
        self.drain()
        self.assertEqual(self.missing(55), 1)
        self.assertEqual(set(self.blob("labeling_status.json")["targeted_retries"]["v0.json"]), {"L0"})
        before = self.answered.copy()
        self.fault = lambda *args: ()
        self.assertTrue(labeling_queue.enqueue_single_video_job(self.blob("label_library.json"), "v0"))
        self.drain()
        self.assertEqual(self.answered - before, {("L0", "v0_0003"): 1})
        self.assertEqual(self.missing(55), 0)
        self.assertFalse(self.blob("labeling_status.json")["targeted_retries"])
        self.assertFalse(self.saved_files())

    def test_targeted_retry_remembers_different_gaps_after_unrelated_run(self):
        self.build([10, 10, 10], labels=3, targeted=True)
        def skip(label, ids):
            return ["0003"] if label == "L0" else ()
        self.fault = skip
        # Process the first video separately, then skip another label on the rest.
        later = self.store.queue[1:]
        self.store.queue = self.store.queue[:1]
        self.drain()
        self.store.queue = later
        self.fault = lambda label, ids: ["0002"] if label == "L1" else ()
        self.drain()
        before = self.answered.copy()
        self.fault = lambda *args: ()
        labeling_queue.enqueue_single_video_job(self.blob("label_library.json"), "v1")
        self.drain()
        self.assertEqual(self.answered - before, {("L1", "v1_0002"): 1})
        self.retry()
        self.assertEqual(self.answered - before, {("L0", "v0_0003"): 1, ("L1", "v1_0002"): 1,
                                                   ("L1", "v2_0002"): 1})
        self.assertEqual(self.missing(3), 0)
        self.assertFalse(self.saved_files())

    def test_empty_or_malformed_output_stops_before_whole_video_is_spent(self):
        self.build([200])
        self.fault = lambda label, ids: ids
        self.drain()
        max_batches = LabelSegments.MAX_SERVICE_FAILURES + gpt_labeling.GPT_WORKERS - 1
        self.assertLessEqual(self.calls, max_batches * gpt_labeling.MAX_BAD_ANSWERS)
        self.assertEqual(self.missing(), 200)
        self.fault = lambda *args: ()
        self.retry()
        self.assert_fully_labeled()

    def test_empty_responses_on_short_videos_pause_the_run(self):
        self.build([5] * 30)
        self.fault = lambda label, ids: ids
        self.drain()
        self.assertEqual(self.calls, LabelSegments.MAX_OUTAGES * gpt_labeling.MAX_BAD_ANSWERS)
        self.assertEqual(self.missing(), 150)
        self.fault = lambda *args: ()
        self.retry()
        self.assert_fully_labeled()

    def test_failed_targeted_dispatch_can_resume_from_label_management(self):
        self.store.sends_before_failure = 1
        with self.assertRaises(HttpResponseError):
            self.build([10, 10], labels=2, targeted=True)
        self.store.sends_before_failure = None
        self.retry()
        self.assertEqual(self.missing(2), 0)
        self.assertEqual(self.calls, 4)
        self.assertFalse(self.blob("labeling_status.json")["targeted_retries"])

    def test_append_outage_and_failed_index_do_not_repeat_paid_answers(self):
        self.store.save_failures = 7
        self.store.index_failures = 1
        self.build([200, 200])
        self.drain()
        self.assertLessEqual(self.calls, gpt_labeling.GPT_WORKERS)
        self.assertGreater(self.calls, 0)
        self.assertEqual(self.store.index_failures, 0)
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_recovery_blob_survives_until_appends_work_again(self):
        self.store.save_failures = 100
        self.build([200])
        self.drain()
        self.assertIn("recovery/v0.json", self.saved_files())
        self.assertLessEqual(self.calls, gpt_labeling.GPT_WORKERS)
        self.store.save_failures = 0
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_answers_reach_search_when_every_storage_write_fails(self):
        self.store.save_failures = 100
        self.store.failing_folders = ("recovery/", "outages/")
        self.build([200])
        self.drain()
        self.assertGreater(len(self.returned), 0)
        self.assertEqual(self.missing(), 200 - len(self.returned))

    def test_retry_answer_cannot_replace_an_earlier_one(self):
        batch = [{"segment_id": f"{i:04d}", "text": f"t{i}"} for i in range(10)]
        replies = [
            [gpt_labeling.SegmentDecision(segment_id=s["segment_id"], applied=True, rationale="seen")
             for s in batch[:9]],
            [gpt_labeling.SegmentDecision(segment_id="0003", applied=False, rationale="wrong segment")],
            [gpt_labeling.SegmentDecision(segment_id="0009", applied=True, rationale="seen"),
             gpt_labeling.SegmentDecision(segment_id="0003", applied=False, rationale="unseen")],
        ]
        with patch.object(gpt_labeling, "_call_gpt", lambda *args: replies.pop(0)):
            answers, error = gpt_labeling.judge_label_batch({"name": "L", "description": "d"}, batch, "v", 0)
        self.assertIsNone(error)
        self.assertEqual(answers["0003"]["rationale"], "seen")
        self.assertEqual(answers["0009"]["rationale"], "seen")

    def test_repaired_search_gap_only_asks_for_missing_segment(self):
        self.build([10])
        doc = self.store.index.pop("v0_0004")
        self.drain()
        self.assertEqual(self.blob("label_library.json")["labels"][0]["missing_checks"], 1)
        self.store.index["v0_0004"] = doc
        self.retry()
        self.assert_fully_labeled()
        self.assertEqual(set(self.answered.values()), {1})

    def test_patch_requires_an_explicit_operation(self):
        self.build([10], labels=2)
        self.drain()
        before = self.store.blobs.copy()
        for body in (b"", b'{"only_missing":tru', b'null', b'[]', b'{}', b'{"only_missing":false}',
                     b'{"rerun_all":1}', b'{"rerun_all":"true"}', b'{"rerun_all":true,"only_missing":true}'):
            with self.subTest(body=body):
                response = ManageLabels.main(func.HttpRequest("PATCH", "http://test", body=body))
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.store.queue)
                self.assertEqual(self.store.blobs, before)
        response = ManageLabels.main(func.HttpRequest("PATCH", "http://test", body=b'{"rerun_all":true}'))
        self.assertEqual(response.status_code, 200)
        self.drain()
        self.assertEqual(set(self.answered.values()), {2})

    def test_late_retry_cannot_replay_completed_round(self):
        self.build([10])
        self.store.index_failures = 5
        self.drain()
        old = self.blob("labeling_status.json")
        stale = self.blob("label_library.json")
        response = ManageLabels.main(func.HttpRequest("PATCH", "http://test", body=b'{"only_missing":true}'))
        self.assertEqual(response.status_code, 200)
        self.drain()
        self.assert_fully_labeled()
        self.assertFalse(labeling_queue.enqueue_labeling_job(stale, retry_status=old))
        body = json.dumps({"only_missing": True, "retry_round": old["round_id"]}).encode()
        self.assertEqual(ManageLabels.main(func.HttpRequest("POST", "http://test", body=body)).status_code, 409)
        self.assertFalse(self.store.queue)
        self.assertEqual(self.calls, 1)

    def test_legacy_markers_close_without_promising_a_free_retry(self):
        self.build([10, 10, 10])
        rid = self.blob("labeling_status.json")["round_id"]
        for i, failed in enumerate(([], ["L0"])):
            self.store.blobs["labels", f"progress/{rid}/v{i}.json"] = json.dumps({"failed_labels": failed}).encode()
        self.drain()
        self.assertFalse(self.store.poison)
        self.assertEqual(self.blob("labeling_status.json")["status"], "complete")
        label = self.blob("label_library.json")["labels"][0]
        self.assertTrue(label["incomplete"])
        self.assertNotIn("missing_checks", label)
        self.retry()
        self.assertEqual(self.calls, 1)

    def test_one_label_update_leaves_other_legacy_incomplete_labels_alone(self):
        # Reproduce the existing library state without using any production data.
        self.build([12, 4], labels=55)
        self.store.queue.clear()
        library = self.blob("label_library.json")
        for label in library["labels"]:
            label.update(applied=True, incomplete=True)
        self.store.blobs["labels", "label_library.json"] = json.dumps(library).encode()
        self.store.blobs["labels", "labeling_status.json"] = json.dumps({
            "status": "complete", "round_id": "old", "failed_labels": [l["name"] for l in library["labels"]]
        }).encode()
        old = [{"name": l["name"], "applied": False, "rationale": "previous"} for l in library["labels"]]
        for doc in self.store.index.values():
            doc["pred_label_details"] = json.dumps(old)

        req = func.HttpRequest("PUT", "http://test", body=b'{"label_id":"0","description":"Updated"}')
        self.assertEqual(ManageLabels.main(req).status_code, 200)
        self.drain()
        self.assertEqual(self.calls, -(-12 // gpt_labeling.BATCH_SIZE) + -(-4 // gpt_labeling.BATCH_SIZE))
        self.assertEqual({label for label, _ in self.answered}, {"L0"})
        self.assertEqual(self.blob("labeling_status.json")["failed_labels"], [])
        after = self.blob("label_library.json")["labels"]
        self.assertFalse(after[0]["incomplete"])
        self.assertEqual(after[1:], library["labels"][1:])
        for doc in self.store.index.values():
            details = json.loads(doc["pred_label_details"])
            self.assertEqual([d for d in details if d["name"] != "L0"], old[1:])
            self.assertEqual(doc["pred_labels"], ["L0"])


if __name__ == "__main__":
    unittest.main()
