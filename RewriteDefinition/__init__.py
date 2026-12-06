"""
RewriteDefinition - Draft three alternative descriptions for one label from a reviewer's note

Input: POST {"label_name": "...", "note": "...", "previous_drafts": ["<optional>", ...]}
Output: {"descriptions": ["...", "...", "..."], "description": "<first candidate, for older clients>"}
Expert annotation rows are not read or passed to the writer.
"""

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Sequence

import azure.functions as func
from azure.storage.blob import BlobServiceClient
from openai import OpenAI
from pydantic import BaseModel

from shared.models import DEFAULT_TEXT_MODEL

SYSTEM_PROMPT = (
    "You rewrite the description of one content label. An AI uses the description to decide, one label at a "
    "time, whether the label applies to a video transcript segment. A reviewer has said what is wrong with the "
    "current description; fix that. Produce exactly three distinct alternative descriptions of this same label. "
    "Each must address the reviewer's note and stand on its own. Offer meaningful differences in how the "
    "decision boundaries are clarified, while preserving the label's intended meaning; avoid cosmetic rephrases.\n"
    "Rules:\n"
    "- Describe the general idea. Do not mention specific people, organizations, events, studies, quotes, or claims.\n"
    "- Keep it about as long as the current description, and never more than twice as long.\n"
    "- Do not contradict the label's examples; they stay as they are.\n"
    "- Keep the label distinct from the other labels listed; where they are close, say what separates them.\n"
    "- Avoid repeating any previous drafts included in the prompt.\n"
    "- Return the three descriptions in the descriptions array."
)


class Drafts(BaseModel):
    descriptions: List[str]


def _read_label_library() -> Dict[str, Any]:
    service = BlobServiceClient(
        account_url=f"https://{os.environ['AZURE_STORAGE_ACCOUNT']}.blob.core.windows.net",
        credential=os.environ["AZURE_STORAGE_KEY"],
    )
    container = os.environ.get("LABELS_CONTAINER", "labels")
    blob = service.get_blob_client(container=container, blob="label_library.json")
    return json.loads(blob.download_blob().readall())


def _build_prompt(label: Dict, others: list, note: str, previous_drafts: List[str]) -> str:
    examples = "\n".join(f"- {ex}" for ex in label.get("examples") or []) or "(none)"
    other_defs = "\n".join(f"- {l['name']}: {l['description']}" for l in others) or "(none)"
    prompt = (
        f"LABEL: {label['name']}\n\n"
        f"CURRENT DESCRIPTION:\n{label['description']}\n\n"
        f"EXAMPLES (unchanged):\n{examples}\n\n"
        f"REVIEWER'S NOTE ON WHAT IS WRONG:\n{note}\n\n"
        f"OTHER LABELS:\n{other_defs}"
    )
    if previous_drafts:
        drafts = "\n".join(f"{i}. {draft}" for i, draft in enumerate(previous_drafts, 1))
        prompt += f"\n\nPREVIOUS DRAFTS (the reviewer asked for another set):\n{drafts}"
    return prompt


def _call_writer(prompt: str, previous_drafts: Sequence[str] = ()) -> Optional[List[str]]:
    previous = {" ".join(d.split()).casefold() for d in previous_drafts}
    client = OpenAI(
        base_url=os.environ["PROXY_BASE_URL"],
        api_key="unused",
        default_headers={"x-functions-key": os.environ["FUNCTION_HOST_KEY"]},
        timeout=60,  # seconds per call; the loop below retries
        max_retries=0,
    )
    for attempt in range(3):
        try:
            resp = client.responses.parse(
                model=DEFAULT_TEXT_MODEL,
                input=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
                text_format=Drafts,
            )
            descriptions = [d.strip() for d in resp.output_parsed.descriptions]
            normalized = {" ".join(d.split()).casefold() for d in descriptions if d}
            if len(descriptions) == 3 and len(normalized) == 3 and normalized.isdisjoint(previous):
                return descriptions
            raise ValueError("expected three distinct, nonempty descriptions that do not repeat previous drafts")
        except Exception as e:
            logging.warning(f"RewriteDefinition attempt {attempt + 1} failed: {e}")
            if attempt < 2:
                time.sleep(2 * 2 ** attempt)
    return None


def _error(message: str, status: int) -> func.HttpResponse:
    return func.HttpResponse(json.dumps({"error": message}), mimetype="application/json", status_code=status)


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        body = req.get_json()
    except ValueError:
        return _error("Request body must be JSON.", 400)

    if not isinstance(body, dict):
        return _error("Request body must be a JSON object.", 400)
    label_name = (body.get("label_name") or "").strip()
    note = (body.get("note") or "").strip()
    previous_drafts = body.get("previous_drafts")
    if previous_drafts is None:
        previous_drafts = [body["previous_draft"]] if body.get("previous_draft") else []
    if not isinstance(previous_drafts, list) or not all(isinstance(d, str) for d in previous_drafts):
        return _error("'previous_drafts' must be a list of strings.", 400)
    if not label_name or not note:
        return _error("'label_name' and 'note' are required.", 400)

    try:
        library = _read_label_library()
    except Exception as e:
        return _error(f"Could not read the label library: {e}", 500)
    active = [l for l in library.get("labels", []) if l.get("is_active", True)]
    label = next((l for l in active if l["name"] == label_name), None)
    if not label:
        return _error(f"Label '{label_name}' not found or inactive.", 404)
    others = [l for l in active if l["name"] != label_name]

    descriptions = _call_writer(_build_prompt(label, others, note, previous_drafts), previous_drafts)
    if descriptions is None:
        return _error("Couldn't write three distinct descriptions. Please try again.", 502)

    return func.HttpResponse(json.dumps({"descriptions": descriptions, "description": descriptions[0]}),
                             mimetype="application/json", status_code=200)
