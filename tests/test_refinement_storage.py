"""Offline regression tests: python -m unittest discover -s tests -p 'test_refinement_*.py'."""

import json
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import utils


class RacingBlob:
    def __init__(self, initial):
        self.records, self.version = initial, 0
        self.lock, self.readers = threading.Lock(), threading.Barrier(2)
        self.read_count = 0

    def download_blob(self):
        with self.lock:
            snapshot, version = json.dumps(self.records), self.version
            self.read_count += 1
            wait = self.read_count <= 2
        if wait:
            self.readers.wait(timeout=5)
        if snapshot == "null":
            raise ResourceNotFoundError()
        return SimpleNamespace(readall=lambda: snapshot, properties=SimpleNamespace(etag=str(version)))

    def upload_blob(self, content, *, overwrite, etag=None, match_condition=None):
        with self.lock:
            if not overwrite and self.records is not None:
                raise ResourceExistsError()
            if overwrite:
                assert match_condition == MatchConditions.IfNotModified
                if etag != str(self.version):
                    raise ResourceModifiedError()
            self.records = json.loads(content)
            self.version += 1


class RefinementStorageTests(unittest.TestCase):
    def test_concurrent_saves_preserve_both_batches(self):
        for initial in (None, [{"existing": True}]):
            with self.subTest(initial=initial):
                blob = RacingBlob(initial)
                with patch.object(utils, "BlobServiceClient") as service:
                    service.return_value.get_blob_client.return_value = blob
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        jobs = [pool.submit(utils._append_to_labels_blob, "reviews.json", [{"reviewer": name}])
                                for name in ("A", "B")]
                        for job in jobs:
                            job.result(timeout=5)
                self.assertCountEqual(blob.records, (initial or []) + [{"reviewer": "A"}, {"reviewer": "B"}])

    def test_persistent_conflict_is_reported(self):
        with patch.object(utils, "BlobServiceClient") as service:
            blob = service.return_value.get_blob_client.return_value
            blob.download_blob.return_value.readall.return_value = "[]"
            blob.upload_blob.side_effect = ResourceModifiedError()
            with self.assertRaises(ResourceModifiedError):
                utils.save_definition_suggestion({"label": "example"})
            self.assertEqual(blob.upload_blob.call_count, 5)

    def test_storage_errors_are_not_retried_as_conflicts(self):
        with patch.object(utils, "BlobServiceClient") as service:
            blob = service.return_value.get_blob_client.return_value
            blob.download_blob.side_effect = PermissionError("denied")
            with self.assertRaises(PermissionError):
                utils.save_refinement_reviews([{"label": "example"}])
            blob.upload_blob.assert_not_called()
