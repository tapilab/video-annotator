"""
JudgeSegments - Judge one batch of segments against one label

Input: POST {"label_name": "...", "description": "<optional replacement>",
             "expected_label_revision": "<optional>", "expected_model": "<optional>",
             "expected_batch_size": <optional int>,
             "segments": [{"segment_id": "...", "text": "..."}, ...]}  (at most BATCH_SIZE segments)
Output: {"results": {segment_id: {"applied": bool, "rationale": str}}}
Returns 409 if an expected revision, model or batch size has changed.
"""

import json
import os
from typing import Any, Dict

import azure.functions as func
from azure.storage.blob import BlobServiceClient

from shared.gpt_labeling import BATCH_SIZE, page_deadline, process_label_batch
from shared.label_revision import label_revision
from shared.models import DEFAULT_TEXT_MODEL


def _read_label_library() -> Dict[str, Any]:
    service = BlobServiceClient(
        account_url=f"https://{os.environ['AZURE_STORAGE_ACCOUNT']}.blob.core.windows.net",
        credential=os.environ["AZURE_STORAGE_KEY"],
    )
    container = os.environ.get("LABELS_CONTAINER", "labels")
    blob = service.get_blob_client(container=container, blob="label_library.json")
    return json.loads(blob.download_blob().readall())


def _error(message: str, status: int) -> func.HttpResponse:
    return func.HttpResponse(json.dumps({"error": message}), mimetype="application/json", status_code=status)


def main(req: func.HttpRequest) -> func.HttpResponse:
    deadline = page_deadline()
    try:
        body = req.get_json()
    except ValueError:
        return _error("Request body must be JSON.", 400)

    if not isinstance(body, dict):
        return _error("Request body must be a JSON object.", 400)
    expected_revision = body.get("expected_label_revision")
    expected_model = body.get("expected_model")
    if expected_model is not None and expected_model != DEFAULT_TEXT_MODEL:
        return _error("The judging model changed. Start a fresh comparison.", 409)
    expected_batch_size = body.get("expected_batch_size")
    if expected_batch_size is not None and expected_batch_size != BATCH_SIZE:
        return _error("The batch size changed. Start a fresh comparison.", 409)

    label_name = (body.get("label_name") or "").strip()
    segments = [
        {"segment_id": str(s.get("segment_id")), "text": s.get("text") or ""}
        for s in body.get("segments") or []
        if (s.get("text") or "").strip()
    ]
    if not label_name or not segments:
        return _error("'label_name' and at least one segment with text are required.", 400)
    if len(segments) > BATCH_SIZE:
        return _error(f"Send at most {BATCH_SIZE} segments per request.", 400)

    try:
        library = _read_label_library()
    except Exception as e:
        return _error(f"Could not read the label library: {e}", 500)
    label = next(
        (l for l in library.get("labels", []) if l["name"] == label_name and l.get("is_active", True)),
        None,
    )
    if expected_revision is not None and (label is None or label_revision(label) != expected_revision):
        return _error("The label changed. Start a fresh comparison.", 409)
    if not label:
        return _error(f"Label '{label_name}' not found or inactive.", 404)

    # Examples always come from the library; only the description can be swapped for a test
    label_def = {
        "name": label["name"],
        "description": (body.get("description") or label["description"]).strip(),
        "examples": label.get("examples", []),
    }
    results = process_label_batch(label_def, segments, "JudgeSegments", 0, deadline=deadline)
    if results is None:
        return _error("The AI call failed after retries. Please try again.", 502)

    return func.HttpResponse(json.dumps({"results": results}), mimetype="application/json", status_code=200)
