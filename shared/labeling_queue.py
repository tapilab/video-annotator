"""
shared/labeling_queue.py - Shared logic for starting and tracking AI labeling runs

Used by both ManageLabels (whenever a label is added/edited/deactivated/reset)
and LabelSegments (to record each video's progress and to automatically chain
the next run once the current one finishes). Ensures only one labeling run is
in flight at a time: if a run is already "running", enqueue_labeling_job is a
no-op — whatever labels/removals triggered the call simply stay pending
(applied=False / still in removed_labels) until the current run completes.

Each run is either library-wide (pending labels against every video) or
targeted (every active label against one video, or only unlabeled videos).
Only a library-wide run marks labels applied/incomplete or clears
removed_labels when it finishes, since a targeted run hasn't covered every video.

Progress is tracked with one marker blob per video per run
(labels/progress/<round_id>/<blob_name>) rather than a shared counter, so
videos never write to the same place. Closing out a finished run is guarded
by a blob lease so it happens exactly once.

AI answers are kept under labels/answers/<label definition>/ until that label
has finished on every video, so any later run of it only asks for what's missing.
"""

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient
from azure.storage.queue import QueueClient

from shared.label_revision import label_revision
from shared.models import DEFAULT_TEXT_MODEL

SEARCH_API_VERSION = "2024-05-01-preview"
QUEUEING_LIMIT = timedelta(minutes=10)  # a run still not fully queued after this was cut off
VIDEO_LOCK_SECONDS = 60


def _blob_service() -> BlobServiceClient:
    account = os.environ["AZURE_STORAGE_ACCOUNT"]
    key = os.environ["AZURE_STORAGE_KEY"]
    return BlobServiceClient(
        account_url=f"https://{account}.blob.core.windows.net",
        credential=key,
    )


@contextmanager
def _status_lease(status_bc):
    """Hold the status blob so only one worker changes it at a time."""
    for attempt in range(5):
        try:
            lease = status_bc.acquire_lease(lease_duration=15)
            break
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))
    try:
        yield lease
    finally:
        try:
            lease.release()
        except Exception:
            pass


def _update_run(status_bc, round_id: str, **changes) -> None:
    """Change fields of a run's status, unless that run is already over."""
    with _status_lease(status_bc) as lease:
        status = json.loads(status_bc.download_blob(lease=lease).readall())
        if status.get("round_id") == round_id and status.get("status") == "running":
            status.update(changes)
            status_bc.upload_blob(json.dumps(status, ensure_ascii=False), overwrite=True, lease=lease)


def run_has_stalled(status: Dict) -> bool:
    """Only interrupted dispatch expires. Fully queued runs may still be working."""
    if status.get("status") != "running" or status.get("queued") is not False or not status.get("started_at"):
        return False
    return datetime.now(timezone.utc) - datetime.fromisoformat(status["started_at"]) > QUEUEING_LIMIT


def _claim_run(status_bc, label_defs: List[Dict], strip_names: List[str], blob_names: List[str], scope: str,
               expected_round: Optional[str] = None) -> Optional[Dict]:
    """Atomically check no run is in progress, and if so, claim one.

    A retry belongs to a specific round. A delayed request must not start
    the same work again after another retry has already finished.
    """
    try:
        status_bc.upload_blob(json.dumps({"status": "idle"}), overwrite=False)
    except ResourceExistsError:
        pass  # blob already exists

    with _status_lease(status_bc) as lease:
        current = json.loads(status_bc.download_blob(lease=lease).readall())
        if expected_round is not None and current.get("round_id", "") != expected_round:
            return None
        if current.get("status") == "running" and not run_has_stalled(current):
            return None

        round_id = str(uuid.uuid4())
        status = {
            "status": "running",
            "queued": False,
            "round_id": round_id,
            "total": len(blob_names),
            "completed": 0,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "label_names": [definition["name"] for definition in label_defs],
            "label_revisions": {definition["name"]: definition["revision"]
                                for definition in label_defs if "revision" in definition},
            "answer_keys": {definition["name"]: answer_key(definition) for definition in label_defs},
            "strip_names": strip_names,
            "scope": scope,
            "targeted_retries": current.get("targeted_retries", {}),
        }
        if scope == "targeted":
            # Keep the intended work even if dispatch is interrupted. Completion
            # replaces these lists with just the labels still missing per video.
            for blob_name in blob_names:
                status["targeted_retries"].setdefault(blob_name, status["label_names"])
        status_bc.upload_blob(json.dumps(status, ensure_ascii=False), overwrite=True, lease=lease)
        return status


def _start_round(label_defs: List[Dict], strip_names: List[str], blob_names: List[str], scope: str,
                 expected_round: Optional[str] = None) -> bool:
    total = len(blob_names)
    if total == 0:
        return False

    service = _blob_service()
    labels_container = os.environ.get("LABELS_CONTAINER", "labels")
    status_bc = service.get_blob_client(container=labels_container, blob="labeling_status.json")

    status = _claim_run(status_bc, label_defs, strip_names, blob_names, scope, expected_round)
    if status is None:
        return False  # a run is already in progress; picked up automatically when it finishes
    round_id = status["round_id"]

    try:
        queue_client = _queue_client()
        try:
            queue_client.create_queue()
        except ResourceExistsError:
            pass
        for blob_name in blob_names:
            definitions = label_defs
            if scope == "targeted":
                # A targeted run can have different missing labels on every video.
                gaps = set(status["targeted_retries"][blob_name])
                definitions = [d for d in label_defs if d["name"] in gaps]
            queue_client.send_message(json.dumps({
                "blob_name": blob_name,
                "round_id": round_id,
                "label_defs": definitions,
                "strip_names": strip_names,
            }))
    except Exception:
        # Close the run so it can't block later ones; workers ignore the messages already sent
        _update_run(status_bc, round_id, status="not_started")
        raise
    _update_run(status_bc, round_id, queued=True)

    return True


def _queue_client() -> QueueClient:
    return QueueClient(
        account_url=f"https://{os.environ['AZURE_STORAGE_ACCOUNT']}.queue.core.windows.net",
        queue_name=os.environ.get("LABEL_QUEUE_NAME", "label-jobs"),
        credential=os.environ["AZURE_STORAGE_KEY"],
    )


def requeue_later(body: str, seconds: int = 300) -> None:
    _queue_client().send_message(body, visibility_timeout=seconds)


def enqueue_labeling_job(library: Dict[str, Any], retry_status: Optional[Dict] = None) -> bool:
    """List all segment blobs and enqueue one message per video for this labeling round.

    No-ops if a labeling run is already in progress; the labels/removals that
    triggered this call stay pending and get picked up automatically once the
    current run finishes (see try_finish_round).
    """
    all_labels = library.get("labels", [])
    active_labels = [l for l in all_labels if l.get("is_active", True)]
    unapplied_labels = [l for l in active_labels if not l.get("applied", False) or
                        (retry_status is not None and l.get("incomplete") and "missing_checks" in l)]
    removed_label_names = set(library.get("removed_labels", []))
    expected_round = retry_status.get("round_id", "") if retry_status is not None else None

    if not unapplied_labels and not removed_label_names:
        gaps = (retry_status or {}).get("targeted_retries", {})
        if not gaps:
            return False
        missing_names = {name for video in gaps.values() for name in video}
        definitions = [{"name": l["name"], "description": l["description"], "examples": l.get("examples", [])}
                       for l in active_labels if l["name"] in missing_names]
        return _start_round(definitions, [], list(gaps), "targeted", expected_round)

    label_defs = [{"name": l["name"], "description": l["description"], "examples": l.get("examples", []),
                   "revision": label_revision(l)} for l in unapplied_labels]
    strip_names = list({l["name"] for l in unapplied_labels} | removed_label_names)

    service = _blob_service()
    segments_container = os.environ.get("SEGMENTS_CONTAINER", "segments")
    cc = service.get_container_client(segments_container)
    blob_names = [b.name for b in cc.list_blobs() if b.name.endswith(".json")]

    return _start_round(label_defs, strip_names, blob_names, "library", expected_round)


def _find_unlabeled_video_blobs() -> List[str]:
    service = _blob_service()
    segments_container = os.environ.get("SEGMENTS_CONTAINER", "segments")
    cc = service.get_container_client(segments_container)
    all_video_ids = {b.name[:-5] for b in cc.list_blobs() if b.name.endswith(".json")}
    if not all_video_ids:
        return []

    endpoint = os.environ["SEARCH_ENDPOINT"].rstrip("/")
    admin_key = os.environ["SEARCH_ADMIN_KEY"]
    index_name = os.environ.get("SEARCH_INDEX", "segments")
    url = f"{endpoint}/indexes/{index_name}/docs/search?api-version={SEARCH_API_VERSION}"
    headers = {"Content-Type": "application/json", "api-key": admin_key}

    labeled_video_ids = set()
    skip = 0
    page_size = 1000
    while True:
        body = {
            "search": "*",
            "select": "video_id,pred_label_details",
            "top": page_size,
            "skip": skip,
            "orderby": "video_id asc, start_ms asc",
        }
        r = requests.post(url, headers=headers, json=body, timeout=60)
        r.raise_for_status()
        docs = r.json().get("value", [])
        if not docs:
            break
        for doc in docs:
            raw = doc.get("pred_label_details")
            if raw and raw != "[]" and doc.get("video_id"):
                labeled_video_ids.add(doc["video_id"])
        if len(docs) < page_size:
            break
        skip += page_size

    return [f"{vid}.json" for vid in (all_video_ids - labeled_video_ids)]


def enqueue_unlabeled_videos_job(library: Dict[str, Any]) -> Dict[str, Any]:
    active_labels = [l for l in library.get("labels", []) if l.get("is_active", True)]
    blob_names = _find_unlabeled_video_blobs() if active_labels else []
    if not blob_names:
        return {"found": 0, "started": False}

    label_defs = [{"name": l["name"], "description": l["description"], "examples": l.get("examples", [])} for l in active_labels]
    started = _start_round(label_defs, [], blob_names, "targeted")
    return {"found": len(blob_names), "started": started}


def enqueue_single_video_job(library: Dict[str, Any], video_id: str) -> bool:
    active_labels = [l for l in library.get("labels", []) if l.get("is_active", True)]
    if not active_labels:
        return False
    label_defs = [{"name": l["name"], "description": l["description"], "examples": l.get("examples", [])} for l in active_labels]
    return _start_round(label_defs, [], [f"{video_id}.json"], "targeted")


def round_is_running(labels_container: str, round_id: str) -> bool:
    bc = _blob_service().get_blob_client(container=labels_container, blob="labeling_status.json")
    status = json.loads(bc.download_blob().readall())
    return status.get("round_id") == round_id and status.get("status") == "running"


def answer_key(label_def: Dict) -> str:
    """Saved answers stay valid only for this exact definition and model."""
    inputs = (label_def["name"], label_def.get("description", ""), label_def.get("examples") or [], DEFAULT_TEXT_MODEL)
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()[:32]


def answers_path(label_def: Dict, blob_name: str, segments: List[Dict]) -> str:
    text = json.dumps([[s["segment_id"], s["text"]] for s in segments])
    return f"answers/{answer_key(label_def)}/{blob_name}-{hashlib.sha256(text.encode()).hexdigest()[:16]}"


def save_answers(labels_container: str, path: str, answers: Dict[str, Dict]) -> None:
    bc = _blob_service().get_blob_client(container=labels_container, blob=path)
    bc.upload_blob((json.dumps(answers) + "\n").encode(), blob_type="AppendBlob")


def load_answers(labels_container: str, path: str) -> Dict[str, Dict]:
    """Answers already saved for one label on one video, as {segment_id: decision}."""
    bc = _blob_service().get_blob_client(container=labels_container, blob=path)
    try:
        raw = bc.download_blob().readall()
    except ResourceNotFoundError:
        return {}
    answers: Dict[str, Dict] = {}
    for line in raw.decode("utf-8").splitlines():
        answers.update(json.loads(line))
    return answers


@contextmanager
def video_lock(labels_container: str, blob_name: str):
    """Yields True if this worker now owns the video, or False if another one does."""
    bc = _blob_service().get_blob_client(container=labels_container, blob=f"locks/{blob_name}")
    try:
        bc.upload_blob(b"", overwrite=False)
    except HttpResponseError as e:
        if e.status_code not in (409, 412):  # already there, or held by another worker
            raise
    try:
        lease = bc.acquire_lease(lease_duration=VIDEO_LOCK_SECONDS)
    except HttpResponseError as e:
        if e.status_code != 409:
            raise
        yield False
        return

    finished = threading.Event()

    def keep_lock():
        while not finished.wait(VIDEO_LOCK_SECONDS / 3):
            try:
                lease.renew()
            except Exception as e:
                logging.warning(f"Could not renew the lock on {blob_name}: {e}")

    threading.Thread(target=keep_lock, daemon=True).start()
    try:
        yield True
    finally:
        finished.set()
        try:
            lease.release()
        except Exception:
            pass  # it expires by itself


def record_outage(labels_container: str, round_id: str, name: str) -> None:
    """Note that one video stopped because the AI service kept failing."""
    bc = _blob_service().get_blob_client(container=labels_container, blob=f"outages/{round_id}/{name}")
    bc.upload_blob(b"", overwrite=True)


def model_paused(labels_container: str, round_id: str, limit: int) -> bool:
    cc = _blob_service().get_container_client(labels_container)
    prefix = f"outages/{round_id}/"
    for count, blob in enumerate(cc.list_blobs(name_starts_with=prefix), 1):
        if blob.name == prefix + "storage" or count >= limit:
            return True
    return False


def video_is_done(labels_container: str, round_id: str, blob_name: str) -> bool:
    return _blob_service().get_blob_client(container=labels_container, blob=f"progress/{round_id}/{blob_name}").exists()


def mark_video_done(labels_container: str, round_id: str, blob_name: str,
                    failed_labels: Dict[str, int], unindexed: int = 0) -> None:
    """Mark one video done for this round. Each video writes to its own unique
    path, so this can never conflict with any other video's write. failed_labels
    is {label name: number of segments it still has no answer for}."""
    service = _blob_service()
    bc = service.get_blob_client(container=labels_container, blob=f"progress/{round_id}/{blob_name}")
    bc.upload_blob(json.dumps({"failed_labels": failed_labels, "unindexed": unindexed}).encode(), overwrite=True)


def count_done(labels_container: str, round_id: str) -> int:
    service = _blob_service()
    cc = service.get_container_client(labels_container)
    return sum(1 for _ in cc.list_blobs(name_starts_with=f"progress/{round_id}/"))


def _round_results(service: BlobServiceClient, labels_container: str, round_id: str) -> tuple:
    """Keep failures by video as well as totals. Older workers stored names without counts."""
    cc = service.get_container_client(labels_container)
    prefix = f"progress/{round_id}/"
    failed: Dict[str, Optional[int]] = {}
    by_video = {}
    unindexed: Dict[str, int] = {}
    for b in cc.list_blobs(name_starts_with=prefix):
        marker = json.loads(service.get_blob_client(container=labels_container, blob=b.name).download_blob().readall())
        gaps = marker["failed_labels"]
        if isinstance(gaps, list):
            gaps = dict.fromkeys(gaps)  # legacy counts and checkpoints are unknown
        blob_name = b.name[len(prefix):]
        by_video[blob_name] = gaps
        for name, missing in gaps.items():
            prior = failed.get(name, 0)
            failed[name] = None if prior is None or missing is None else prior + missing
        if marker.get("unindexed"):
            unindexed[blob_name] = marker["unindexed"]
    return failed, unindexed, by_video


def _delete_folders(service: BlobServiceClient, labels_container: str, folders: List[str]) -> None:
    cc = service.get_container_client(labels_container)
    names = [b.name for folder in folders for b in cc.list_blobs(name_starts_with=folder)]

    def delete(name):
        try:
            service.get_blob_client(container=labels_container, blob=name).delete_blob()
        except Exception as e:
            logging.warning(f"Could not delete {name}: {e}")

    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(delete, names))


def _finish_library_round(label_bc, status: Dict, failed_labels: Dict[str, Optional[int]]) -> Dict:
    revisions = status.get("label_revisions")
    applied_names = set(status.get("label_names", []))
    stripped_names = set(status.get("strip_names", []))
    started_at = status.get("started_at")
    for attempt in range(5):
        download = label_bc.download_blob()
        library = json.loads(download.readall())
        for label in library.get("labels", []):
            name = label["name"]
            if name not in applied_names or not label.get("is_active", True):
                continue
            if revisions is not None:
                if revisions.get(name) != label_revision(label):
                    continue
            # A run started before revision tracking can still be in flight.
            elif started_at and (label.get("updated_at") or "") > started_at:
                continue
            label["applied"] = True
            label["incomplete"] = name in failed_labels
            label.pop("missing_checks", None)
            if name in failed_labels and failed_labels[name] is not None:
                label["missing_checks"] = failed_labels[name]
        library["removed_labels"] = [name for name in library.get("removed_labels", []) if name not in stripped_names]
        try:
            label_bc.upload_blob(json.dumps(library, ensure_ascii=False, indent=2), overwrite=True,
                                 etag=download.properties.etag, match_condition=MatchConditions.IfNotModified)
            return library
        except ResourceModifiedError:
            if attempt == 4:
                raise


def try_finish_round(labels_container: str, round_id: str) -> None:
    service = _blob_service()
    status_bc = service.get_blob_client(container=labels_container, blob="labeling_status.json")
    status = json.loads(status_bc.download_blob().readall())

    if status.get("round_id") != round_id or status.get("status") != "running":
        return

    if count_done(labels_container, round_id) < status["total"]:
        return

    failed_labels, unindexed, by_video = _round_results(service, labels_container, round_id)
    if failed_labels:
        logging.warning(f"Round {round_id} finished with missing results for labels: {sorted(failed_labels)}")
    if unindexed:
        logging.warning(f"Round {round_id} skipped segments that aren't in the search index: {unindexed}")

    with _status_lease(status_bc) as lease:
        status = json.loads(status_bc.download_blob(lease=lease).readall())
        if status.get("round_id") != round_id or status.get("status") != "running":
            return

        label_bc = service.get_blob_client(container=labels_container, blob="label_library.json")
        pending = status.setdefault("targeted_retries", {})
        if status.get("scope", "library") == "library":
            library = _finish_library_round(label_bc, status, failed_labels)
            # These labels are now covered by the library's own completion/retry state.
            covered = set(status["label_names"]) | set(status.get("strip_names", []))
            for blob_name in list(pending):
                pending[blob_name] = [name for name in pending[blob_name] if name not in covered]
                if not pending[blob_name]:
                    del pending[blob_name]
        else:
            library = json.loads(label_bc.download_blob().readall())
            for blob_name, gaps in by_video.items():
                pending.pop(blob_name, None)
                retryable = [name for name, count in gaps.items() if count is not None]
                if retryable:
                    pending[blob_name] = retryable

        status["status"] = "complete"
        status["completed"] = status["total"]
        status["failed_labels"] = sorted(failed_labels)
        status["unindexed_segments"] = unindexed
        status_bc.upload_blob(json.dumps(status, ensure_ascii=False), overwrite=True, lease=lease)

    # Answers are kept until their label has finished on every video, so a retry can reuse them
    unfinished = set(failed_labels) | {l["name"] for l in library.get("labels", [])
                                       if l.get("incomplete") or not l.get("applied", False)}
    unfinished.update(name for video in pending.values() for name in video)
    folders = [f"{folder}/{round_id}/" for folder in ("progress", "outages")]
    folders += [f"answers/{key}/" for name, key in status.get("answer_keys", {}).items() if name not in unfinished]
    try:
        _delete_folders(service, labels_container, folders)
    except Exception as e:
        logging.warning(f"Could not clean up after round {round_id}: {e}")

    enqueue_labeling_job(library)
