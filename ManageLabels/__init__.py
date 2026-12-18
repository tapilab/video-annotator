"""
ManageLabels - Azure Function for Label Library Management

This Azure Function manages label definitions for AI-powered segment labeling:
1. Stores label definitions in Azure Blob Storage (labels/label_library.json)
2. Supports CRUD operations (Create, Read, Update, Delete)
3. Validates label uniqueness and format

Architecture Role:
- Provides label management for the annotation system
- Accessed by UI for label CRUD operations
- Read by future function for AI labeling

Input: HTTP request (GET/POST/PUT/DELETE)
Output: JSON with label data or operation status
"""

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import azure.functions as func
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient

from shared.gpt_labeling import BATCH_SIZE
from shared.label_revision import label_revision
from shared.labeling_queue import count_done, enqueue_labeling_job, run_has_stalled
from shared.models import DEFAULT_TEXT_MODEL


def _blob_service() -> BlobServiceClient:
    account = os.environ["AZURE_STORAGE_ACCOUNT"]
    key = os.environ["AZURE_STORAGE_KEY"]
    return BlobServiceClient(
        account_url=f"https://{account}.blob.core.windows.net",
        credential=key,
    )


def _read_label_json() -> Tuple[Dict[str, Any], Optional[str]]:
    try:
        service = _blob_service()
        container = os.environ.get("LABELS_CONTAINER", "labels")
        bc = service.get_blob_client(container=container, blob="label_library.json")
        download = bc.download_blob()
        return json.loads(download.readall()), download.properties.etag
    except ResourceNotFoundError:
        return {
            "labels": [],
            "last_updated": datetime.now(timezone.utc).isoformat()
        }, None


def _write_label_json(library: Dict[str, Any], etag: Optional[str]) -> None:
    service = _blob_service()
    container = os.environ.get("LABELS_CONTAINER", "labels")

    condition = {}
    if etag is None:
        try:
            service.get_container_client(container).create_container()
        except ResourceExistsError:
            pass
    else:
        condition = {"etag": etag, "match_condition": MatchConditions.IfNotModified}

    bc = service.get_blob_client(container=container, blob="label_library.json")
    bc.upload_blob(json.dumps(library, ensure_ascii=False, indent=2), overwrite=bool(condition), **condition)


def _read_labeling_status() -> Optional[Dict]:
    try:
        service = _blob_service()
        container = os.environ.get("LABELS_CONTAINER", "labels")
        bc = service.get_blob_client(container=container, blob="labeling_status.json")
        status = json.loads(bc.download_blob().readall())
    except ResourceNotFoundError:
        return None

    if status.get("status") == "running" and status.get("round_id"):
        status["completed"] = count_done(container, status["round_id"])
        status["stalled"] = run_has_stalled(status)
    return status


def _start_labeling_job(library: Dict[str, Any]) -> None:
    try:
        enqueue_labeling_job(library)
    except Exception as e:
        logging.exception(f"Failed to enqueue labeling job: {e}")


def _validate_label_name(name: str, library: Dict[str, Any], exclude_id: Optional[str] = None) -> bool:
    """Check if label name is unique among active labels"""
    for label in library.get("labels", []):
        if label["label_id"] == exclude_id:
            continue
        if label["name"].lower() == name.lower() and label.get("is_active", True):
            return False
    return True


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        method = req.method.upper()

        if method == "GET":
            library, _ = _read_label_json()
            # Filter to active labels only (unless query param says otherwise)
            include_inactive = req.params.get("include_inactive", "false").lower() == "true"
            if not include_inactive:
                library["labels"] = [l for l in library["labels"] if l.get("is_active", True)]

            library["labels"] = [{**label, "revision": label_revision(label)}
                                 for label in library.get("labels", [])]
            library["text_model"] = DEFAULT_TEXT_MODEL
            library["batch_size"] = BATCH_SIZE

            # Progress is optional when browsing. A retry still needs a reliable
            # status read below before it can safely start any work.
            try:
                status = _read_labeling_status()
            except Exception:
                logging.warning("Could not load labeling progress", exc_info=True)
            else:
                if status:
                    library["labeling_status"] = status

            return func.HttpResponse(
                json.dumps(library, ensure_ascii=False),
                mimetype="application/json",
                status_code=200,
            )

        # POST/PUT/DELETE/PATCH: Modify labels
        try:
            body = req.get_json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return func.HttpResponse(json.dumps({"error": "Expected a JSON object."}),
                                     mimetype="application/json", status_code=400)

        # Older servers interpret every PATCH as a full reset. The UI sends
        # retries as a nameless POST, which those servers safely reject.
        if method in ("POST", "PATCH") and "only_missing" in body:
            if (body["only_missing"] is not True or set(body) - {"only_missing", "retry_round"}
                    or not isinstance(body.get("retry_round", ""), str)):
                return func.HttpResponse(json.dumps({"error": "Invalid retry request."}),
                                         mimetype="application/json", status_code=400)
            try:
                status = _read_labeling_status() or {}
            except Exception:
                logging.exception("Could not verify labeling status for retry")
                return func.HttpResponse(json.dumps({"error": "Could not verify labeling status. Refresh and try again."}),
                                         mimetype="application/json", status_code=503)
            if "retry_round" in body and body["retry_round"] != status.get("round_id", ""):
                return func.HttpResponse(json.dumps({"error": "Labeling status changed. Refresh before retrying."}),
                                         mimetype="application/json", status_code=409)
            library, _ = _read_label_json()
            started = enqueue_labeling_job(library, retry_status=status)
            message = "Labeling started." if started else "No new work started. Refresh to check labeling status."
            return func.HttpResponse(json.dumps({"started": started, "message": message}),
                                     mimetype="application/json", status_code=200)
        if method == "PATCH" and (set(body) != {"rerun_all"} or body["rerun_all"] is not True):
            return func.HttpResponse(json.dumps({"error": "A full rerun requires explicit confirmation."}),
                                     mimetype="application/json", status_code=400)
        library, etag = _read_label_json()

        # POST: Add new label
        if method == "POST":
            name = body.get("name", "").strip()
            description = body.get("description", "").strip()

            if not name:
                return func.HttpResponse(
                    json.dumps({"error": "Label 'name' is required"}),
                    mimetype="application/json",
                    status_code=400,
                )

            if not _validate_label_name(name, library):
                return func.HttpResponse(
                    json.dumps({"error": f"Label '{name}' already exists"}),
                    mimetype="application/json",
                    status_code=400,
                )

            now = datetime.now(timezone.utc).isoformat()
            examples = [e.strip() for e in body.get("examples", []) if e.strip()][:3]
            new_label = {
                "label_id": str(uuid.uuid4()),
                "name": name,
                "description": description,
                "examples": examples,
                "created_at": now,
                "updated_at": now,
                "is_active": True,
                "applied": False,
            }

            library["labels"].append(new_label)
            library["last_updated"] = now
            _write_label_json(library, etag)
            threading.Thread(target=_start_labeling_job, args=(library,), daemon=True).start()

            return func.HttpResponse(
                json.dumps(new_label, ensure_ascii=False),
                mimetype="application/json",
                status_code=201,
            )

        # PUT: Update existing label
        elif method == "PUT":
            label_id = body.get("label_id")
            if not label_id:
                return func.HttpResponse(
                    json.dumps({"error": "'label_id' is required for update"}),
                    mimetype="application/json",
                    status_code=400,
                )

            label = next((l for l in library["labels"] if l["label_id"] == label_id), None)
            if not label:
                return func.HttpResponse(
                    json.dumps({"error": f"Label '{label_id}' not found"}),
                    mimetype="application/json",
                    status_code=404,
                )

            if "expected_label_revision" in body and (
                not label.get("is_active", True) or body["expected_label_revision"] != label_revision(label)
            ):
                return func.HttpResponse(
                    json.dumps({"error": "The label changed. Review the latest definition before overwriting it."}),
                    mimetype="application/json",
                    status_code=409,
                )

            # Update fields
            old_name = label["name"]
            if "name" in body:
                new_name = body["name"].strip()
                if new_name and not _validate_label_name(new_name, library, exclude_id=label_id):
                    return func.HttpResponse(
                        json.dumps({"error": f"Label '{new_name}' already exists"}),
                        mimetype="application/json",
                        status_code=400,
                    )
                label["name"] = new_name
                # Track old name so LabelSegments can strip it from existing assignments
                if old_name != new_name:
                    removed = library.setdefault("removed_labels", [])
                    if old_name not in removed:
                        removed.append(old_name)

            if "description" in body:
                label["description"] = body["description"].strip()

            if "examples" in body:
                label["examples"] = [e.strip() for e in body["examples"] if e.strip()][:3]

            if "is_active" in body:
                label["is_active"] = bool(body["is_active"])

            # Reset applied so LabelSegments re-runs this label against all segments
            label["applied"] = False
            label["updated_at"] = datetime.now(timezone.utc).isoformat()
            library["last_updated"] = label["updated_at"]
            _write_label_json(library, etag)
            threading.Thread(target=_start_labeling_job, args=(library,), daemon=True).start()

            return func.HttpResponse(
                json.dumps(label, ensure_ascii=False),
                mimetype="application/json",
                status_code=200,
            )

        # DELETE: Soft delete label
        elif method == "DELETE":
            label_id = body.get("label_id")
            if not label_id:
                return func.HttpResponse(
                    json.dumps({"error": "'label_id' is required for delete"}),
                    mimetype="application/json",
                    status_code=400,
                )

            label = next((l for l in library["labels"] if l["label_id"] == label_id), None)
            if not label:
                return func.HttpResponse(
                    json.dumps({"error": f"Label '{label_id}' not found"}),
                    mimetype="application/json",
                    status_code=404,
                )

            label["is_active"] = False
            # Track name so LabelSegments strips this label from all segment assignments
            removed = library.setdefault("removed_labels", [])
            if label["name"] not in removed:
                removed.append(label["name"])
            label["updated_at"] = datetime.now(timezone.utc).isoformat()
            library["last_updated"] = label["updated_at"]
            _write_label_json(library, etag)
            threading.Thread(target=_start_labeling_job, args=(library,), daemon=True).start()

            return func.HttpResponse(
                json.dumps({"success": True, "message": "Label deactivated"}),
                mimetype="application/json",
                status_code=200,
            )

        # PATCH: Reset all labels to force a full re-run
        elif method == "PATCH":
            now = datetime.now(timezone.utc).isoformat()
            count = 0
            for label in library["labels"]:
                if label.get("is_active", True):
                    label["applied"] = False
                    count += 1

            # Re-queue every inactive label for stripping too - otherwise a label
            # only gets removed from segments on the one run right after it's
            # deactivated, and any later full re-run silently leaves it in place.
            inactive_names = {l["name"] for l in library["labels"] if not l.get("is_active", True)}
            if inactive_names:
                removed = library.setdefault("removed_labels", [])
                for name in inactive_names:
                    if name not in removed:
                        removed.append(name)

            library["last_updated"] = now
            _write_label_json(library, etag)
            threading.Thread(target=_start_labeling_job, args=(library,), daemon=True).start()

            return func.HttpResponse(
                json.dumps({"message": f"Reset {count} labels, re-labeling queued."}),
                mimetype="application/json",
                status_code=200,
            )

        else:
            return func.HttpResponse(
                json.dumps({"error": f"Unsupported HTTP method '{method}'"}),
                mimetype="application/json",
                status_code=405,
            )

    except (ResourceExistsError, ResourceModifiedError):
        return func.HttpResponse(
            json.dumps({"error": "The label library changed. Refresh and try again."}),
            mimetype="application/json",
            status_code=409,
        )
    except Exception as e:
        return func.HttpResponse(
            json.dumps({"error": str(e)}),
            mimetype="application/json",
            status_code=500,
        )
