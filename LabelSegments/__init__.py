"""
LabelSegments - Queue-triggered Azure Function for AI-powered segment labeling

Triggered by a queue message (one per video) written by ManageLabels.
The GPT call logic lives in shared/gpt_labeling.py
so EvalLabels can use exactly the same code.
Each invocation processes one video. Each parallel GPT call judges one
label against a small batch of segments that still need answers.
Answers are saved to blob storage as they arrive, and written to the search
index once per video, after every label has been processed. If anything is
missing, the queue delivers the video again and only the gaps are asked for.
When a video finishes it records a progress marker, including any labels still
missing answers (those segments keep their old results).
The last video to finish marks that run's labels as applied, flags labels with
failures as incomplete, and starts the next run if any are pending.

Queue message format:
  {
    "blob_name": "vid_xyz_segments.json",
    "round_id": "<uuid of the labeling run>",
    "label_defs": [{"name": ..., "description": ..., "examples": [...]}, ...],
    "strip_names": ["Label1", "OldLabel", ...]
  }

Environment Variables:
  AZURE_STORAGE_ACCOUNT   - Storage account name
  AZURE_STORAGE_KEY       - Storage account key
  LABELS_CONTAINER        - Blob container for label library (default: "labels")
  SEGMENTS_CONTAINER      - Blob container for segments (default: "segments")
  PROXY_BASE_URL          - Azure OpenAI proxy base URL
  FUNCTION_HOST_KEY       - Azure Function host key for the proxy
  SEARCH_ENDPOINT         - Azure AI Search endpoint
  SEARCH_ADMIN_KEY        - Azure AI Search admin key
  SEARCH_INDEX            - Search index name (default: "segments")
  BATCH_SIZE              - Segments per GPT call, per label (default: 10)
  GPT_WORKERS             - Parallel GPT calls per video (default: 5)
  LABEL_QUEUE_NAME        - Azure Storage Queue name (default: "label-jobs")
"""

import json
import logging
import os
import time
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Dict, List, Set, Tuple

import azure.functions as func
import requests
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import BlobServiceClient
from openai import BadRequestError

from shared.gpt_labeling import BATCH_SIZE, GPT_WORKERS, judge_label_batch
from shared.label_overrides import apply_overrides, get_overrides_for_video, manual_details_for_index
from shared.labeling_queue import (
    answers_path, load_answers, mark_video_done, model_paused, record_outage, requeue_later,
    round_is_running, save_answers, try_finish_round, video_is_done, video_lock,
)

INDEX_BATCH_SIZE = 500
SEARCH_LOOKUP_SIZE = 1000
SEARCH_API_VERSION = "2024-05-01-preview"
MAX_DEQUEUE_COUNT = 5  # matches host.json queues.maxDequeueCount
MAX_SERVICE_FAILURES = 5  # consecutive batches with no usable answer
MAX_OUTAGES = 5  # videos stopped that way in one run: stop calling the model for the rest of the run


def _blob_service() -> BlobServiceClient:
    account = os.environ["AZURE_STORAGE_ACCOUNT"]
    key = os.environ["AZURE_STORAGE_KEY"]
    return BlobServiceClient(
        account_url=f"https://{account}.blob.core.windows.net",
        credential=key,
    )


def _read_json_blob(container: str, blob_name: str) -> Any:
    service = _blob_service()
    bc = service.get_blob_client(container=container, blob=blob_name)
    return json.loads(bc.download_blob().readall())


def _read_label_library() -> Dict[str, Any]:
    service = _blob_service()
    container = os.environ.get("LABELS_CONTAINER", "labels")
    bc = service.get_blob_client(container=container, blob="label_library.json")
    return json.loads(bc.download_blob().readall())


def _fetch_existing_labels(segment_keys: List[str]) -> Dict[str, Dict]:
    """Fetch all keys before spending on a video, even if it spans several search pages."""
    existing = {}
    for start in range(0, len(segment_keys), SEARCH_LOOKUP_SIZE):
        existing.update(_fetch_label_page(segment_keys[start:start + SEARCH_LOOKUP_SIZE]))
    return existing


def _fetch_label_page(segment_keys: List[str]) -> Dict[str, Dict]:
    endpoint = os.environ["SEARCH_ENDPOINT"].rstrip("/")
    admin_key = os.environ["SEARCH_ADMIN_KEY"]
    index_name = os.environ.get("SEARCH_INDEX", "segments")
    url = f"{endpoint}/indexes/{index_name}/docs/search?api-version={SEARCH_API_VERSION}"
    headers = {"Content-Type": "application/json", "api-key": admin_key}

    existing = {}
    # Use search.in for efficient key lookup
    keys_str = "|".join(segment_keys)
    body = {
        "search": "*",
        "filter": f"search.in(segment_key, '{keys_str}', '|')",
        "select": "segment_key,pred_labels,pred_label_details",
        "top": len(segment_keys),
    }
    r = requests.post(url, headers=headers, json=body, timeout=60)
    if not r.ok:
        raise RuntimeError(f"Failed to fetch existing labels: {r.status_code}")

    for doc in r.json().get("value", []):
        seg_key = doc.get("segment_key", "")
        pred_labels = doc.get("pred_labels") or []
        raw_details = doc.get("pred_label_details") or "[]"
        try:
            pred_details = json.loads(raw_details)
            if not isinstance(pred_details, list):
                pred_details = []
        except Exception:
            pred_details = []
        existing[seg_key] = {"pred_labels": pred_labels, "pred_label_details": pred_details}

    return existing


def _build_docs(
    segments: List[Dict],
    video_id: str,
    always_strip: Set[str],
    existing_index: Dict[str, Dict],
    results_by_segment: Dict[str, Dict[str, Dict]],
    overrides_by_segment: Dict[str, Dict[str, Dict]],
    id_to_name: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Merge this run's per-label decisions with existing labels into search index docs.

    results_by_segment is {segment_id: {label_name: {"applied": bool, "rationale": str}}},
    accumulated across ALL labels for the video before this runs once.

    pred_label_details always stays the AI's own honest record (untouched by
    manual overrides). pred_labels — the visible/filterable list — is derived
    fresh from it each time, with manual overrides layered on top, so a
    manual add/remove keeps applying on every future run, not just the one
    right after it was made.
    """
    docs = []

    for s in segments:
        seg_id = s["segment_id"]
        segment_key = f"{video_id}_{seg_id}"

        existing = existing_index[segment_key]
        seg_decisions = results_by_segment.get(seg_id, {})
        strip = always_strip | set(seg_decisions)
        kept_details = [d for d in existing["pred_label_details"] if isinstance(d, dict) and d.get("name") not in strip]

        new_details = [
            {"name": name, "applied": dec["applied"], "rationale": dec["rationale"]}
            for name, dec in seg_decisions.items()
        ]
        final_details = kept_details + new_details

        seg_overrides = overrides_by_segment.get(seg_id, {})
        pred_labels = apply_overrides(final_details, seg_overrides, id_to_name)

        docs.append({
            "@search.action": "mergeOrUpload",
            "segment_key": segment_key,
            "pred_labels": pred_labels,
            "pred_label_details": json.dumps(final_details, ensure_ascii=False),
            "manual_label_details": manual_details_for_index(seg_overrides, id_to_name),
        })

    return docs


def _index_documents(docs: List[Dict[str, Any]]) -> None:
    endpoint = os.environ["SEARCH_ENDPOINT"].rstrip("/")
    admin_key = os.environ["SEARCH_ADMIN_KEY"]
    index_name = os.environ.get("SEARCH_INDEX", "segments")

    url = f"{endpoint}/indexes/{index_name}/docs/index?api-version={SEARCH_API_VERSION}"
    headers = {
        "Content-Type": "application/json",
        "api-key": admin_key,
    }

    r = requests.post(url, headers=headers, json={"value": docs}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"Search indexing failed: {r.status_code} {r.text}")

    failed = [v for v in r.json().get("value", []) if not v.get("status", False)]
    if failed:
        raise RuntimeError(f"Search indexing had failures: {failed[:3]}")


def _save_pending(labels_container: str, pending: List[Tuple[str, Dict]]) -> None:
    """Save answers waiting in memory, dropping each from the list once it's stored."""
    while pending:
        save_answers(labels_container, *pending[0])
        pending.pop(0)


def _recovery_blob(labels_container: str, blob_name: str):
    return _blob_service().get_blob_client(container=labels_container, blob=f"recovery/{blob_name}")


def _restore_pending(labels_container: str, blob_name: str) -> None:
    """Flush the last worker's unsaved batches before making any new calls.

    Replaying an append after an interruption is safe: load_answers merges
    by segment ID. Each original path includes the model and input hashes.
    """
    backup = _recovery_blob(labels_container, blob_name)
    try:
        pending = json.loads(backup.download_blob().readall())
    except ResourceNotFoundError:
        return
    _save_pending(labels_container, pending)
    backup.delete_blob()


def _save_after_stop(labels_container: str, round_id: str, blob_name: str, pending: List[Tuple[str, Dict]]) -> bool:
    """Retry briefly, then leave unsaved batches for the next queue delivery."""
    for delay in (0, 2, 5):
        time.sleep(delay)
        try:
            _save_pending(labels_container, pending)
            return True
        except Exception as e:
            logging.warning("Could not save %s batches for %s: %s", len(pending), blob_name, e)

    try:
        record_outage(labels_container, round_id, "storage")
    except Exception:
        logging.exception("Could not record storage outage")

    # A single block write can still work when appends fail.
    try:
        _recovery_blob(labels_container, blob_name).upload_blob(json.dumps(pending), overwrite=False)
    except Exception:
        logging.exception("Recovery write failed, indexing from memory")
        return False
    raise RuntimeError(f"Retry {blob_name} from saved recovery batches")


def _ask_model(tasks: List[Tuple], answers: Dict[str, Dict[str, Dict]], blob_name: str, labels_container: str,
               round_id: str, context: func.Context) -> bool:
    """Save answers as they arrive. Return True if an outage stopped new calls."""
    def judge(label_def, path, batch, batch_idx):
        # Logs from worker threads reach App Insights only when tagged with this invocation
        context.thread_local_storage.invocation_id = context.invocation_id
        return judge_label_batch(label_def, batch, blob_name, batch_idx)

    pending: List[Tuple[str, Dict]] = []
    failures_in_a_row = 0
    outage = False
    stopped = False
    remaining = iter(tasks)
    with ThreadPoolExecutor(max_workers=GPT_WORKERS) as executor:
        # A worker slot is returned only after its results have been checkpointed.
        # A slow write must not let workers run ahead through the entire video.
        futures = {}
        while True:
            while not stopped and len(futures) < GPT_WORKERS:
                task = next(remaining, None)
                if task is None:
                    break
                futures[executor.submit(judge, *task)] = task
            if not futures:
                break
            done, _ = wait(futures, return_when=FIRST_COMPLETED)
            for future in done:
                label_def, path = futures.pop(future)[:2]
                decisions, error = future.result()
                if not decisions:
                    # A content rejection is local to this batch. Empty or unreadable
                    # output across batches is as costly as a service outage.
                    if not isinstance(error, BadRequestError):
                        failures_in_a_row += 1
                        if failures_in_a_row >= MAX_SERVICE_FAILURES:
                            stopped = outage = True
                    continue
                failures_in_a_row = 0
                answers[label_def["name"]].update(decisions)
                pending.append((path, decisions))
            if pending and not stopped:
                try:
                    _save_pending(labels_container, pending)
                except Exception as e:
                    logging.warning(f"Saving answers for {blob_name} failed, so no new model calls: {e}")
                    stopped = True

    # Calls already in flight may have returned answers after we stopped.
    if pending and not _save_after_stop(labels_container, round_id, blob_name, pending):
        return True

    # Short videos can fail before reaching the consecutive-failure threshold.
    if outage or (failures_in_a_row and not any(answers.values())):
        record_outage(labels_container, round_id, blob_name)
        return True
    return False


def _label_video(payload: Dict[str, Any], labels_container: str, delivery: int,
                 context: func.Context) -> Tuple[Dict[str, int], int]:
    """Label one video. Returns ({label: missing answers}, number of segments not in search).

    Raises if the queue should deliver the video again.
    """
    blob_name, round_id, label_defs = payload["blob_name"], payload["round_id"], payload["label_defs"]
    names = [d["name"] for d in label_defs]
    always_strip = set(payload["strip_names"]) - set(names)
    segments: List[Dict] = []
    answers: Dict[str, Dict[str, Dict]] = defaultdict(dict)

    def missing_answers() -> Dict[str, int]:
        counts = {name: sum(s["segment_id"] not in answers[name] for s in segments) for name in names}
        return {name: count for name, count in counts.items() if count}

    try:
        data = _read_json_blob(os.environ.get("SEGMENTS_CONTAINER", "segments"), blob_name)
        if isinstance(data, dict):
            video_id = data.get("video_id")
            raw_segments = data.get("segments", [])
        elif isinstance(data, list):
            video_id = data[0].get("video_id") if data else None
            raw_segments = data
        else:
            logging.warning(f"Unexpected JSON schema: {blob_name}")
            return {}, 0

        transcript = [s for s in raw_segments if (s.get("text") or "").strip()]
        if not video_id or not transcript:
            logging.warning(f"No valid segments in {blob_name}")
            return {}, 0

        existing_index = _fetch_existing_labels([f"{video_id}_{s['segment_id']}" for s in transcript])
        if not existing_index:
            # Deleting a video removes it from search but leaves its transcript
            logging.warning(f"Skipping {blob_name}: the video isn't in the search index")
            return {}, 0
        segments = [s for s in transcript if f"{video_id}_{s['segment_id']}" in existing_index]
        unindexed = len(transcript) - len(segments)

        label_library = _read_label_library()
        id_to_name = {
            l["label_id"]: l["name"] for l in label_library.get("labels", []) if l.get("is_active", True)
        }

        # One task per (label, segment batch), only for segments without a saved answer
        _restore_pending(labels_container, blob_name)
        tasks = []
        for label_def in label_defs:
            path = answers_path(label_def, blob_name, transcript)
            answers[label_def["name"]] = load_answers(labels_container, path)
            unanswered = [s for s in segments if s["segment_id"] not in answers[label_def["name"]]]
            tasks += [(label_def, path, unanswered[i:i + BATCH_SIZE], i) for i in range(0, len(unanswered), BATCH_SIZE)]

        # The last delivery only writes what's saved, so the run always closes
        if tasks and delivery < MAX_DEQUEUE_COUNT and not model_paused(labels_container, round_id, MAX_OUTAGES):
            outage = _ask_model(tasks, answers, blob_name, labels_container, round_id, context)
            if not outage and (missing := missing_answers()):
                raise RuntimeError(f"still missing answers for {len(missing)} labels")

        answers_by_segment = {
            s["segment_id"]: {name: answers[name][s["segment_id"]] for name in names if s["segment_id"] in answers[name]}
            for s in segments
        }
        overrides_by_segment = get_overrides_for_video(video_id)
        for _ in range(3):
            all_docs = _build_docs(
                segments, video_id, always_strip, existing_index, answers_by_segment,
                overrides_by_segment, id_to_name,
            )

            for i in range(0, len(all_docs), INDEX_BATCH_SIZE):
                _index_documents(all_docs[i:i + INDEX_BATCH_SIZE])

            latest = get_overrides_for_video(video_id)
            if latest == overrides_by_segment:
                break
            overrides_by_segment = latest
        else:
            raise RuntimeError(f"Manual label edits kept changing while indexing {blob_name}")

        logging.info(f"Labeled {len(all_docs)} segments for {blob_name}")
        missing = missing_answers()
        if unindexed:
            # Keep the indexed answers until the missing documents become searchable.
            missing = {name: missing.get(name, 0) + unindexed for name in names}
        return missing, unindexed

    except Exception as e:
        if delivery < MAX_DEQUEUE_COUNT:
            logging.warning(f"{blob_name} will be retried from its saved answers: {e}")
            raise
        logging.exception(f"Failed to process {blob_name}: {e}")
        # Nothing reached the search index, so every label is unfinished here even if it was answered
        return {**dict.fromkeys(names, 0), **missing_answers()}, 0


def main(msg: func.QueueMessage, context: func.Context) -> None:
    body = msg.get_body().decode("utf-8")
    payload = json.loads(body)
    blob_name = payload["blob_name"]
    round_id = payload["round_id"]
    labels_container = os.environ.get("LABELS_CONTAINER", "labels")

    with video_lock(labels_container, blob_name) as owned:
        if not owned:
            logging.warning(f"Another worker is labeling {blob_name}; checking again later")
            requeue_later(body)
            return
        if not video_is_done(labels_container, round_id, blob_name):
            # Finishing a round deletes its progress markers. Check the round after the marker.
            if not round_is_running(labels_container, round_id):
                return
            failed_labels, unindexed = _label_video(payload, labels_container, msg.dequeue_count or 1, context)
            mark_video_done(labels_container, round_id, blob_name, failed_labels, unindexed)

    # If this raises, the queue delivers the message again and only this step repeats
    try_finish_round(labels_container, round_id)
