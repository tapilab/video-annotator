"""
shared/gpt_labeling.py - The GPT labeling call (prompt, validation, retries) shared by LabelSegments and EvalLabels
"""

import logging
import os
import random
import time
from typing import Dict, List, Optional, Tuple

from openai import APIError, APITimeoutError, BadRequestError, OpenAI, RateLimitError
from pydantic import BaseModel

from shared.models import DEFAULT_TEXT_MODEL

BATCH_SIZE = int(os.environ.get("BATCH_SIZE", 10))
GPT_WORKERS = int(os.environ.get("GPT_WORKERS", 5))
GPT_TIMEOUT = float(os.environ.get("GPT_TIMEOUT", 180))
PAGE_CALL_TIMEOUT = 100
MAX_ATTEMPTS = 6
MAX_TIMEOUTS = 2  # a timed-out call is still billed, so stop retrying sooner
MAX_BAD_ANSWERS = 3  # so is a call that comes back incomplete or unreadable


class SegmentDecision(BaseModel):
    segment_id: str
    applied: bool
    rationale: str


class LabelJudgment(BaseModel):
    results: List[SegmentDecision]


def page_deadline() -> float:
    """One budget for all page batches and backoff, leaving time to return the HTTP response."""
    return time.monotonic() + 210


def _format_label(label_def: Dict) -> str:
    description = label_def["description"]
    examples = label_def.get("examples") or []
    if examples:
        description += " " + " ".join(f'For example, the {ex}.' for ex in examples)
    return f"Name: {label_def['name']}\nDescription: {description}"


def _format_segments(seg_inputs: List[Dict]) -> str:
    return "\n".join(f"[{s['segment_id']}] {s['text']}" for s in seg_inputs)


def _call_gpt(label_def: Dict, seg_inputs: List[Dict], model: str = DEFAULT_TEXT_MODEL,
              timeout: float = GPT_TIMEOUT) -> List[SegmentDecision]:
    """Call the model (shared text model by default) via proxy to judge one label against a batch of segments."""
    client = OpenAI(
        base_url=os.environ["PROXY_BASE_URL"],
        api_key="unused",
        default_headers={"x-functions-key": os.environ["FUNCTION_HOST_KEY"]},
        timeout=timeout,
        max_retries=0,
    )

    system_prompt = (
        "You are a content labeler. You will be given one label, the label's definition, and a list of video transcript "
        "segments. For every segment, decide whether the label applies. Mark true if the segment "
        "directly mentions, discusses, or is obviously related to the label topic. Mark false if the label does not "
        "mention, discuss, or if it is not related. Give a brief rationale either way. "
        "Judge every segment listed, including ones where the label clearly does not apply."
    )

    user_prompt = (
        f"LABEL\n{_format_label(label_def)}\n\n"
        f"SEGMENTS\n{_format_segments(seg_inputs)}"
    )

    # GPT-5 models reject a non-default temperature
    extra = {} if model.startswith("gpt-5") else {"temperature": 0}
    resp = client.responses.parse(
        model=model,
        input=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        text_format=LabelJudgment,
        **extra,
    )

    return resp.output_parsed.results


def _retry_wait(error: Exception, attempt: int) -> float:
    """Seconds to wait before the next attempt."""
    if not isinstance(error, RateLimitError):
        return 2 * 2 ** attempt
    try:
        wait = float(error.response.headers.get("retry-after"))
    except (TypeError, ValueError):
        wait = 5 * 2 ** attempt
    # Random extra time so parallel calls don't all retry at the same moment
    return min(wait, 60) * random.uniform(1, 1.25)


def judge_label_batch(
    label_def: Dict,
    batch: List[Dict],
    blob_name: str,
    batch_idx: int,
    model: str = DEFAULT_TEXT_MODEL,
    *,
    deadline: Optional[float] = None,
) -> Tuple[Dict[str, Dict], Optional[Exception]]:
    """Judge one label against one batch, retrying with backoff.

    Returns ({segment_id: {"applied": bool, "rationale": str}}, error). The answers may
    cover only part of the batch; error is None when they cover all of it.
    """
    expected_ids = {s["segment_id"] for s in batch}
    answers: Dict[str, Dict] = {}
    timeouts = bad_answers = 0
    for attempt in range(MAX_ATTEMPTS):
        timeout = GPT_TIMEOUT
        if deadline is not None:
            timeout = min(timeout, PAGE_CALL_TIMEOUT, deadline - time.monotonic())
            if timeout <= 0:
                error = TimeoutError("Page request budget exhausted")
                break
        # Only ask again about segments the model hasn't answered yet
        remaining = [{"segment_id": s["segment_id"], "text": s["text"]} for s in batch if s["segment_id"] not in answers]
        asked_ids = {s["segment_id"] for s in remaining}
        try:
            decisions = _call_gpt(label_def, remaining, model, timeout)
            for d in decisions:
                # The model sometimes copies the prompt's "[0000]" brackets into the ID
                seg_id = d.segment_id.strip().strip("[]").strip()
                if seg_id in asked_ids:
                    answers[seg_id] = {"applied": d.applied, "rationale": d.rationale}
            missing = expected_ids - answers.keys()
            if not missing:
                return answers, None
            raise ValueError(f"model skipped {len(missing)} of {len(expected_ids)} segments")
        except Exception as e:
            error = e
            if isinstance(e, BadRequestError):
                break  # Repeating the same invalid request won't fix it.
            timeouts += isinstance(e, APITimeoutError)
            bad_answers += not isinstance(e, APIError)
            if attempt == MAX_ATTEMPTS - 1 or timeouts >= MAX_TIMEOUTS or bad_answers >= MAX_BAD_ANSWERS:
                break
            delay = _retry_wait(e, attempt)
            if deadline is not None and time.monotonic() + delay >= deadline:
                break
            time.sleep(delay)

    logging.warning(f"GPT call failed for label '{label_def.get('name')}' on {blob_name} batch {batch_idx}: {error}")
    return answers, error


def process_label_batch(
    label_def: Dict,
    batch: List[Dict],
    blob_name: str,
    batch_idx: int,
    model: str = DEFAULT_TEXT_MODEL,
    *,
    deadline: Optional[float] = None,
) -> Optional[Dict[str, Dict]]:
    """Like judge_label_batch, but returns None unless every segment was answered."""
    answers, error = judge_label_batch(label_def, batch, blob_name, batch_idx, model, deadline=deadline)
    return None if error else answers
