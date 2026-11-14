"""
RewriteDefinition - Draft a new description for one label from a reviewer's note

Input: POST {"label_name": "...", "note": "...", "previous_draft": "<optional>"}
Output: {"description": "..."}
Only these fields are read, so expert annotations can never reach the writer.
"""

import json
import logging
import os
import time
from typing import Any, Dict, Optional

import azure.functions as func
from azure.storage.blob import BlobServiceClient
from openai import OpenAI
from pydantic import BaseModel

MODEL = os.environ.get("REWRITE_MODEL", "gpt-5-mini")

SYSTEM_PROMPT = (
    "You rewrite the description of one content label. An AI uses the description to decide, one label at a "
    "time, whether the label applies to a video transcript segment. A reviewer has said what is wrong with the "
    "current description; fix that.\n"
    "Rules:\n"
    "- Describe the general idea. Do not mention specific people, organizations, events, studies, quotes, or claims.\n"
    "- Keep it about as long as the current description, and never more than twice as long.\n"
    "- Do not contradict the label's examples; they stay as they are.\n"
    "- Keep the label distinct from the other labels listed; where they are close, say what separates them.\n"
    "- Return only the new description."
)


class Draft(BaseModel):
    description: str


def _read_label_library() -> Dict[str, Any]:
    service = BlobServiceClient(
        account_url=f"https://{os.environ['AZURE_STORAGE_ACCOUNT']}.blob.core.windows.net",
        credential=os.environ["AZURE_STORAGE_KEY"],
    )
    container = os.environ.get("LABELS_CONTAINER", "labels")
    blob = service.get_blob_client(container=container, blob="label_library.json")
    return json.loads(blob.download_blob().readall())


def _build_prompt(label: Dict, others: list, note: str, previous_draft: str) -> str:
    examples = "\n".join(f"- {ex}" for ex in label.get("examples") or []) or "(none)"
    other_defs = "\n".join(f"- {l['name']}: {l['description']}" for l in others) or "(none)"
    prompt = (
        f"LABEL: {label['name']}\n\n"
        f"CURRENT DESCRIPTION:\n{label['description']}\n\n"
        f"EXAMPLES (unchanged):\n{examples}\n\n"
        f"REVIEWER'S NOTE ON WHAT IS WRONG:\n{note}\n\n"
        f"OTHER LABELS:\n{other_defs}"
    )
    if previous_draft:
        prompt += f"\n\nYOUR PREVIOUS DRAFT (the reviewer asked for another try):\n{previous_draft}"
    return prompt


def _call_writer(prompt: str) -> Optional[str]:
    client = OpenAI(
        base_url=os.environ["PROXY_BASE_URL"],
        api_key="unused",
        default_headers={"x-functions-key": os.environ["FUNCTION_HOST_KEY"]},
    )
    for attempt in range(3):
        try:
            resp = client.responses.parse(
                model=MODEL,
                input=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
                text_format=Draft,
            )
            description = (resp.output_parsed.description or "").strip()
            if description:
                return description
            raise ValueError("empty description")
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

    label_name = (body.get("label_name") or "").strip()
    note = (body.get("note") or "").strip()
    previous_draft = (body.get("previous_draft") or "").strip()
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

    description = _call_writer(_build_prompt(label, others, note, previous_draft))
    if description is None:
        return _error("Couldn't write a new description. Please try again.", 502)

    return func.HttpResponse(json.dumps({"description": description}), mimetype="application/json", status_code=200)
