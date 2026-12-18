"""
6_Definition_Refinement.py - Compare model labels with expert reviews and pick labels to refine
"""

import copy
import hashlib
import io
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, List
from uuid import uuid4

import openpyxl
import pandas as pd
import requests
from openpyxl.styles import Alignment
from openpyxl.worksheet.datavalidation import DataValidation
import streamlit as st
from dotenv import load_dotenv

from utils import (
    SEARCH_FN_URL, get_label_counts, get_segments_with_label, load_refinement_reviews,
    save_refinement_reviews,
)

load_dotenv()
JUDGE_SEGMENTS_URL = os.environ.get("JUDGE_SEGMENTS_URL", "")
REWRITE_DEFINITION_URL = os.environ.get("REWRITE_DEFINITION_URL", "")
MANAGE_LABELS_URL = os.environ.get("MANAGE_LABELS_URL", "")
APP_TITLE = "VANTAGE-AI: Video ANnotation, TAGging & Exploration"
WORKERS = 5
AGREE_VALUES = {"true", "1", "yes", "y", "x"}
COPY_RUN = 5  # words in a row shared with an expert sample that count as copied
TEST_TAGGED = 10
TEST_UNTAGGED = 10
COMPARISON_CACHE_HOURS = 24
VERSION_NAMES = {"current": "Current definition", **{f"candidate_{i}": f"Candidate {i}" for i in range(1, 4)}}
LABEL_DECISION_BADGES = {
    True: ":green-badge[:material/check: Applies]",
    False: ":gray-badge[:material/remove: No label]",
}


@st.cache_resource(show_spinner=False)
def comparison_cache() -> Dict:
    """Cache completed comparisons by file content, label revisions, and judge model."""
    return {}


@st.cache_data(ttl=300, show_spinner=False)
def cached_label_counts() -> Dict[str, int]:
    return get_label_counts()


@st.cache_data(ttl=120, show_spinner=False)
def cached_label_catalog() -> Dict:
    """Return the active labels and the text model reported by the backend."""
    try:
        r = requests.get(MANAGE_LABELS_URL, timeout=30)
        r.raise_for_status()
        data = r.json()
        labels = {label["name"]: label for label in data["labels"]}
        batch_size = data.get("batch_size")
        if not data["text_model"] or any(not label.get("revision") for label in labels.values()) or \
                not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError("The label service did not return revision, model and batch size metadata.")
        return {"labels": labels, "text_model": data["text_model"], "batch_size": batch_size}
    except Exception as e:
        print(f"Label lookup failed: {type(e).__name__}")
        return {}


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def copied_phrases(draft: str, texts: List[str]) -> List[str]:
    """Stretches of the draft made of COPY_RUN-word runs that also appear in any of texts."""
    sample_runs = set()
    for t in texts:
        w = _words(t)
        sample_runs.update(" ".join(w[i:i + COPY_RUN]) for i in range(len(w) - COPY_RUN + 1))
    words = _words(draft)
    covered = [False] * len(words)
    for i in range(len(words) - COPY_RUN + 1):
        if " ".join(words[i:i + COPY_RUN]) in sample_runs:
            covered[i:i + COPY_RUN] = [True] * COPY_RUN
    spans, current = [], []
    for word, is_copied in zip(words, covered):
        if is_copied:
            current.append(word)
        elif current:
            spans.append(" ".join(current))
            current = []
    if current:
        spans.append(" ".join(current))
    return spans


def read_expert_file(file) -> List[Dict]:
    """Return expert rows from an uploaded .csv or .xlsx file."""
    file.seek(0)
    df = pd.read_csv(file) if file.name.lower().endswith(".csv") else pd.read_excel(file)
    agree_column = next((name for name in ("Agree", "agree", "Agree?") if name in df.columns), "Agree")
    missing = [c for c in ("Segment Text", "Label", agree_column) if c not in df.columns]
    if missing:
        raise ValueError(f"The file is missing these columns: {', '.join(missing)}")
    rows = []
    for _, r in df.iterrows():
        text, label, comment = r["Segment Text"], r["Label"], r.get("Comments")
        if pd.isna(text) or pd.isna(label) or not str(text).strip():
            continue
        rows.append({
            "text": str(text).strip(),
            "label": str(label).strip(),
            "expert_agrees": str(r[agree_column]).strip().lower() in AGREE_VALUES,  # blank means disagree
            "comment": None if pd.isna(comment) else str(comment),
            "model_applies": None,
            "model_reasoning": None,
            "status": "pending",
        })
    return rows


def judge_items(label: str, description: str | None, items: List[tuple], revision: str, model: str,
                batch_size: int) -> requests.Response:
    body = {
        "label_name": label,
        "expected_label_revision": revision,
        "expected_model": model,
        "expected_batch_size": batch_size,
        "segments": [{"segment_id": item_id, "text": text} for item_id, text in items],
    }
    if description is not None:
        body["description"] = description
    return requests.post(JUDGE_SEGMENTS_URL, json=body, timeout=240)


def run_comparison(rows: List[Dict], revisions: Dict[str, str], model: str, batch_size: int) -> None:
    """Judge every row against its own label, updating rows in place, with a progress bar."""
    by_label: Dict[str, List[int]] = {}
    for i, r in enumerate(rows):
        label = r["label"]
        if label in revisions:
            by_label.setdefault(label, []).append(i)
        else:
            r["status"] = "unknown_label"
    tasks = [(label, idxs[s:s + batch_size]) for label, idxs in by_label.items()
             for s in range(0, len(idxs), batch_size)]

    progress = st.progress(0.0, text="Checking samples…")
    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {
            executor.submit(judge_items, label, None, [(str(i), rows[i]["text"]) for i in idxs],
                            revisions[label], model, batch_size): (label, idxs)
            for label, idxs in tasks
        }
        for n, future in enumerate(as_completed(futures), 1):
            label, idxs = futures[future]
            results, status = {}, None
            try:
                resp = future.result()
                if resp.status_code == 409:
                    status = "inputs_changed"
                elif resp.status_code == 404:
                    status = "unknown_label"
                elif resp.status_code >= 400:
                    print(f"JudgeSegments failed for {label}: HTTP {resp.status_code}")
                    status = "failed"
                else:
                    results = resp.json().get("results", {})
            except Exception as e:
                print(f"JudgeSegments request failed for {label}: {type(e).__name__}")
                status = "failed"
            for i in idxs:
                decision = results.get(str(i))
                if status or decision is None:
                    rows[i]["status"] = status or "failed"
                else:
                    rows[i].update(model_applies=bool(decision["applied"]),
                                   model_reasoning=decision.get("rationale"), status="done")
            progress.progress(n / len(tasks), text=f"Checking samples… {n}/{len(tasks)}")
    progress.empty()


def validate_candidates(values) -> List[str]:
    if not isinstance(values, list) or len(values) != 3 or not all(isinstance(d, str) for d in values):
        raise ValueError("Enter three distinct, nonempty definitions.")
    descriptions = [d.strip() for d in values]
    if any(not d for d in descriptions) or len({" ".join(d.split()).casefold() for d in descriptions}) != 3:
        raise ValueError("Enter three distinct, nonempty definitions.")
    return descriptions


def request_rewrite(label: str, note: str, previous_drafts: List[str]) -> List[str]:
    """Return three candidate descriptions, or raise RuntimeError with a message to show."""
    try:
        r = requests.post(
            REWRITE_DEFINITION_URL,
            json={"label_name": label, "note": note, "previous_drafts": previous_drafts},
            timeout=240,
        )
    except Exception as e:
        print(f"RewriteDefinition request failed: {type(e).__name__}")
        raise RuntimeError("Couldn't reach the rewriting service. Please try again in a moment.")
    if r.status_code >= 400:
        print(f"RewriteDefinition failed: HTTP {r.status_code}")
        raise RuntimeError("Couldn't write three definitions. Please try again.")
    try:
        return validate_candidates(r.json()["descriptions"])
    except (ValueError, KeyError, TypeError) as e:
        print(f"RewriteDefinition returned invalid candidates: {e}")
        raise RuntimeError("The rewriting service didn't return three distinct definitions. Please try again.") from e


def sample_by_video(segments: List[Dict], limit: int) -> List[Dict]:
    """Take one random passage per video per pass, skipping duplicate keys and text."""
    groups = {}
    for segment in segments:
        groups.setdefault(segment.get("video_id") or segment["segment_key"], []).append(segment)
    pools = list(groups.values())
    random.shuffle(pools)
    for pool in pools:
        random.shuffle(pool)
    chosen, keys, texts = [], set(), set()
    while pools and len(chosen) < limit:
        for pool in pools:
            while pool:
                segment = pool.pop()
                text = segment["text"].strip()
                if segment["segment_key"] not in keys and text not in texts:
                    chosen.append(segment)
                    keys.add(segment["segment_key"])
                    texts.add(text)
                    break
            if len(chosen) == limit:
                break
        pools = [pool for pool in pools if pool]
    return chosen


def review_spreadsheet(labels: List[str], per_label: int) -> tuple:
    """Return (xlsx bytes, rows written, labels short of passages, labels that failed)."""
    progress = st.progress(0.0, text="Finding passages…")
    chosen, failed = {}, []
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {executor.submit(get_segments_with_label, label, max(200, per_label * 20), True): label
                   for label in labels}
        for n, future in enumerate(as_completed(futures), 1):
            label = futures[future]
            try:
                usable = [s for s in future.result() if s["text"].strip()]
                chosen[label] = sample_by_video(usable, per_label)
            except Exception as e:
                print(f"Sampling review passages failed for {label}: {type(e).__name__}")
                failed.append(label)
            progress.progress(n / len(labels), text=f"Finding passages… {n}/{len(labels)}")
    progress.empty()

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Reviews"
    sheet.append(["Segment Text", "Label", "Agree", "Comments"])
    for label in sorted(chosen):
        for segment in chosen[label]:
            row = sheet.max_row + 1
            for column, value in ((1, segment["text"].strip()), (2, label)):
                cell = sheet.cell(row=row, column=column, value=value)
                cell.data_type = "s"  # passage text starting with "=" must not become a formula
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    rows = sheet.max_row - 1
    if rows:
        choices = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
        sheet.add_data_validation(choices)
        choices.add(f"C2:C{rows + 1}")
    sheet.freeze_panes = "A2"
    for column, width in zip("ABCD", (90, 30, 10, 40)):
        sheet.column_dimensions[column].width = width
    buffer = io.BytesIO()
    workbook.save(buffer)
    short = sorted(label for label, segments in chosen.items() if len(segments) < per_label)
    return buffer.getvalue(), rows, short, sorted(failed)


def choose_test_segments(label: str, skip_texts: List[str], skip_keys: set) -> List[Dict]:
    """Video-balanced tagged candidates plus video-balanced hybrid search candidates."""
    skip = {t.strip() for t in skip_texts}

    def usable(key, text):
        return text and text not in skip and key not in skip_keys

    tagged = [s for s in get_segments_with_label(label) if usable(s["segment_key"], s["text"].strip())]
    tagged = sample_by_video(tagged, TEST_TAGGED)
    skip.update(s["text"].strip() for s in tagged)
    skip_keys = skip_keys | {s["segment_key"] for s in tagged}

    r = requests.post(
        SEARCH_FN_URL,
        json={"q": label, "mode": "hybrid", "top": 100,
              "exclude_labels": [label]},
        timeout=60,
    )
    r.raise_for_status()
    untagged = []
    for hit in r.json().get("hits", []):
        text = (hit.get("text") or "").strip()
        if usable(hit["segment_key"], text):
            untagged.append({"segment_key": hit["segment_key"], "text": text, "video_id": hit.get("video_id")})
    untagged = sample_by_video(untagged, TEST_UNTAGGED)
    return [{**s, "tagged": True} for s in tagged] + [{**s, "tagged": False} for s in untagged]


def new_test_run(inputs: Dict, old_description: str, test: List[Dict], expert_rows: List[Dict]) -> Dict:
    return {
        "id": uuid4().hex,
        "inputs": inputs,
        "descriptions": {
            "current": old_description,
            **{f"candidate_{i}": d for i, d in enumerate(inputs["candidates"], 1)},
        },
        "test": [{**s, "decisions": dict.fromkeys(VERSION_NAMES)} for s in test],
        "expert": [{"text": r["text"], "expert_agrees": r["expert_agrees"],
                    "decisions": dict.fromkeys(VERSION_NAMES)} for r in expert_rows],
    }


def run_test(label: str, run: Dict) -> None:
    """Judge missing decisions, preserving the sample, successful decisions, and review answers on retry."""
    inputs = run["inputs"]
    records = {f"{group}-{i}": row for group in ("test", "expert") for i, row in enumerate(run[group])}
    tasks = []
    for version, desc in run["descriptions"].items():
        items = [(key, row["text"]) for key, row in records.items() if row["decisions"][version] is None]
        size = inputs["batch_size"]
        tasks.extend((version, desc, items[s:s + size]) for s in range(0, len(items), size))
    progress = st.progress(0.0, text="Testing…")
    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {
            executor.submit(judge_items, label, desc, batch, inputs["label_revision"], inputs["judge_model"],
                            inputs["batch_size"]):
                (version, batch)
            for version, desc, batch in tasks
        }
        for n, future in enumerate(as_completed(futures), 1):
            version, batch = futures[future]
            results = {}
            try:
                resp = future.result()
                if resp.status_code == 409:
                    run["inputs_changed"] = True
                elif resp.status_code < 400:
                    results = resp.json().get("results", {})
                else:
                    print(f"JudgeSegments test batch failed for {label}: HTTP {resp.status_code}")
            except Exception as e:
                print(f"JudgeSegments test request failed for {label}: {type(e).__name__}")
            for item_id, _ in batch:
                decision = results.get(item_id)
                records[item_id]["decisions"][version] = None if decision is None else bool(decision["applied"])
            progress.progress(n / len(tasks), text=f"Testing… {n}/{len(tasks)}")
    progress.empty()


def cancel_draft(label: str) -> None:
    st.session_state.setdefault("refine_candidates", {}).pop(label, None)
    try_again(label)
    for i in range(1, 4):
        st.session_state.pop(f"refine_candidate_edit_{label}_{i}", None)


def try_again(label: str) -> None:
    st.session_state.setdefault("refine_approved_candidates", {}).pop(label, None)
    st.session_state.setdefault("refine_candidate_runs", {}).pop(label, None)


def discard(label: str) -> None:
    cancel_draft(label)


def checked(row: Dict) -> bool:
    return all(row["decisions"].get(version) is not None for version in VERSION_NAMES)


def comparison_summary(run: Dict) -> Dict:
    """Score every definition against the same complete set of human answers."""
    answers = run.get("answers", {})
    if run.get("inputs_changed") or any(not checked(s) for s in run["test"] + run["expert"]) or \
            any(s["segment_key"] not in answers for s in run["test"]):
        raise ValueError("Complete all model checks and passage reviews before comparing definitions.")
    results = {}
    for version in VERSION_NAMES:
        changed = [s for s in run["test"] if s["decisions"][version] != s["decisions"]["current"]]
        wins = sum(answers[s["segment_key"]] == s["decisions"][version] for s in changed)
        correct = sum(answers[s["segment_key"]] == s["decisions"][version] for s in run["test"])
        expert_matches = sum(r["expert_agrees"] == r["decisions"][version] for r in run["expert"])
        results[version] = {
            "test_segments": len(run["test"]),
            "correct": correct,
            "accuracy_percent": 100 * correct / len(run["test"]) if run["test"] else None,
            "wins": wins, "losses": len(changed) - wins,
            "expert_samples": len(run["expert"]),
            "expert_matches": expert_matches,
            "expert_accuracy_percent": 100 * expert_matches / len(run["expert"]) if run["expert"] else None,
        }
    original = results["current"]["accuracy_percent"]
    for result in results.values():
        accuracy = result["accuracy_percent"]
        result["improvement_percentage_points"] = (
            accuracy - original if accuracy is not None and original is not None else None
        )
    return results


def review_records(label: str, run: Dict) -> List[Dict]:
    comparison_summary(run)
    return [{"schema_version": 2, "run_id": run["id"], "round": run["round"], "label": label,
             "segment_key": s["segment_key"], "text": s["text"], "applies": run["answers"][s["segment_key"]],
             "descriptions": run["descriptions"], "decisions": s["decisions"],
             "tagged": s["tagged"], "video_id": s.get("video_id"),
             "reviewed_at": datetime.now(timezone.utc).isoformat()} for s in run["test"]]


def overwrite_definition(label: str, label_id: str, run: Dict, proposal: str) -> None:
    try:
        response = requests.put(MANAGE_LABELS_URL, json={
            "label_id": label_id,
            "description": proposal,
            "expected_label_revision": run["inputs"]["label_revision"],
        }, timeout=60)
        if response.status_code in (404, 409):
            run.pop("overwrite_candidate", None)
            cached_label_catalog.clear()
            st.session_state.refine_overwrite_conflict = True
            return
        response.raise_for_status()
    except requests.RequestException:
        run["overwrite_error"] = "Couldn't confirm the definition update. Please try again."
        return

    cancel_draft(label)
    cached_label_catalog.clear()
    st.session_state.refine_applied_label = label


st.title(APP_TITLE, anchor=False)
st.subheader("Definition Refinement")
if applied_label := st.session_state.get("refine_applied_label"):
    st.success(f"Updated the live definition for “{applied_label}”. Re-labeling runs in the background.")
if st.session_state.pop("refine_overwrite_conflict", False):
    st.warning("The label library changed before the overwrite. Review the latest definition before trying again.")
st.markdown(
    "Upload expert reviews to see how often the AI agrees with the experts for each label. "
    "Select a label in the results to see its reviewed passages and refine its definition."
)

with st.expander("How to format your spreadsheet"):
    st.markdown(
        """Save your reviews as `.csv` or `.xlsx`. Use the exact headers below in the first row.
For Excel, put the table on the first worksheet. Use one row per passage and label pair.

- **`Segment Text`** (required) — The transcript passage the expert reviewed.
- **`Label`** (required) — The exact label name from the Label Library.
- **`Agree`** (required) — Enter `Yes` if the expert thinks the label applies to the passage or `No` if it doesn't.
  A blank counts as `No`, so remove any rows the expert hasn't reviewed.
- **`Comments`** (optional) — The expert's explanation or notes.

**Example spreadsheet**

| Segment Text | Label | Agree | Comments |
| --- | --- | --- | --- |
| Try to get seven to nine hours of sleep and keep the same bedtime every night. | Sleep advice | Yes | Gives practical sleep guidance. |
| The clinic is open Monday through Friday from nine to five. | Sleep advice | No | Only gives opening hours. |
"""
    )

with st.expander("Create a review spreadsheet"):
    st.markdown("Download passages the AI tagged, one label per row, for an expert to review. "
                "They fill in **Agree** with Yes or No, and you upload the finished file below.")
    sheet_catalog = cached_label_catalog()
    label_names = sorted(sheet_catalog.get("labels", {}))
    if not label_names:
        cached_label_catalog.clear()
        st.warning("Couldn't load the labels. Refresh the page to try again.")
    else:
        sheet_labels = st.multiselect("Labels", label_names, default=label_names, key="refine_sheet_labels")
        per_label = st.number_input("Passages per label", min_value=1, max_value=10, value=3, step=1,
                                    key="refine_sheet_count")
        if st.button("Create spreadsheet", key="refine_create_sheet", disabled=not sheet_labels):
            data, sheet_rows, short, failed_labels = review_spreadsheet(sheet_labels, int(per_label))
            st.session_state.refine_sheet = {"data": data, "rows": sheet_rows, "short": short,
                                             "failed": failed_labels, "per_label": int(per_label)}
        sheet = st.session_state.get("refine_sheet")
        if sheet:
            if sheet["failed"]:
                st.warning(f"Couldn't get passages for: {', '.join(sheet['failed'])}. Create the spreadsheet again to retry.")
            if sheet["short"]:
                st.info(f"Fewer than {sheet['per_label']} tagged passages were found for: {', '.join(sheet['short'])}.")
            if sheet["rows"]:
                st.download_button(
                    f"Download spreadsheet ({sheet['rows']} passages)", sheet["data"],
                    file_name=f"expert_review_{datetime.now():%Y-%m-%d}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    on_click="ignore", key="refine_download_sheet",
                )
            else:
                st.warning("No tagged passages were found for the selected labels.")

if not JUDGE_SEGMENTS_URL:
    st.error("JUDGE_SEGMENTS_URL must be configured in .env")
    st.stop()

uploaded = st.file_uploader(
    "Upload expert reviews (.csv or .xlsx)",
    type=["csv", "xlsx"],
)
file_changed = uploaded is not None and uploaded.file_id != st.session_state.get("refine_file_id")
if applied_label:
    if uploaded is None:
        st.stop()
    if not file_changed and not st.button("Recheck expert reviews", key="refine_recheck_after_overwrite"):
        st.stop()
    st.session_state.pop("refine_applied_label")

catalog = {}
if uploaded:
    catalog = cached_label_catalog()
    if not catalog:
        cached_label_catalog.clear()
        st.error("Couldn't load the label settings. Check the label service and try again.")
        st.button("Reload labels")
        st.stop()
    file_hash = st.session_state.get("refine_file_hash")
    if file_changed or file_hash is None:
        file_hash = hashlib.sha256(uploaded.getvalue()).hexdigest()
    revisions = {name: label["revision"] for name, label in catalog["labels"].items()}
    cache_key = hashlib.sha256(json.dumps([file_hash, revisions, catalog["text_model"], catalog["batch_size"]],
                                          sort_keys=True).encode()).hexdigest()

if uploaded and (file_changed or cache_key != st.session_state.get("refine_comparison_key")):
    cached = comparison_cache().get(cache_key)
    if cached and time.time() - cached[0] < COMPARISON_CACHE_HOURS * 3600:
        new_rows = copy.deepcopy(cached[1])
    else:
        try:
            new_rows = read_expert_file(uploaded)
        except ValueError as e:
            st.error(str(e))
            st.stop()
        except Exception as e:
            print(f"read_expert_file failed: {e}")
            st.error("Couldn't read that file. Check that it's a valid .csv or .xlsx.")
            st.stop()
        if not new_rows:
            st.error("The file has no rows with both segment text and a label.")
            st.stop()
        run_comparison(new_rows, revisions, catalog["text_model"], catalog["batch_size"])
        if any(r["status"] == "inputs_changed" for r in new_rows):
            cached_label_catalog.clear()
            st.warning("The label settings changed during the expert comparison. Run the comparison again.")
            st.button("Recheck expert samples")
            st.stop()
        if not any(r["status"] == "failed" for r in new_rows):
            comparison_cache()[cache_key] = (time.time(), copy.deepcopy(new_rows))
    st.session_state.refine_rows = new_rows
    st.session_state.refine_file_id = uploaded.file_id
    st.session_state.refine_file_hash = file_hash
    st.session_state.refine_comparison_key = cache_key

rows: List[Dict] = st.session_state.get("refine_rows") or []
if not rows:
    st.stop()
exposed_texts = st.session_state.setdefault("refine_exposed_texts", set())
exposed_texts.update(r["text"].strip() for r in rows)
unknown = sum(r["status"] == "unknown_label" for r in rows)
failed = sum(r["status"] == "failed" for r in rows)
if unknown:
    st.warning(f"{unknown} samples use labels that aren't in the label library and were skipped.")
if failed:
    st.warning(f"{failed} samples couldn't be checked. Upload the file again to retry them.")

judged = [r for r in rows if r["model_applies"] is not None]
if not judged:
    st.info("No samples could be checked. Check the labels or upload the file again to retry.")
    st.stop()
matches = [r for r in judged if bool(r["model_applies"]) == r["expert_agrees"]]
col1, col2, col3 = st.columns(3)
col1.metric("Agreement with expert reviews", f"{len(matches) / len(judged):.1%}" if judged else "—")
col2.metric("Reviewed samples", len(judged))
col3.metric("Labels", len({r["label"] for r in judged}))

# --- Per-label table, worst agreement first ---
counts = cached_label_counts()
per_label: Dict[str, List[int]] = {}
for r in judged:
    stats = per_label.setdefault(r["label"], [0, 0])
    stats[0] += bool(r["model_applies"]) == r["expert_agrees"]
    stats[1] += 1
table = pd.DataFrame([
    {"Label": label, "Agreement": 100 * m / n, "Matches": f"{m}/{n}", "Segments tagged": counts.get(label, 0)}
    for label, (m, n) in per_label.items()
]).sort_values(["Agreement", "Segments tagged"], ascending=[True, False], ignore_index=True)

event = st.dataframe(
    table,
    hide_index=True,
    width="stretch",
    on_select="rerun",
    selection_mode="single-row",
    key="refine_table",
    column_config={
        "Agreement": st.column_config.NumberColumn(format="%.0f%%"),
        "Segments tagged": st.column_config.NumberColumn(help="Segments in the index that currently have this label"),
    },
)
selected_rows = event["selection"]["rows"]
if not selected_rows:
    st.caption("Select a label in the table to refine its description.")
    st.stop()
label = table.at[selected_rows[0], "Label"]

samples = sorted(
    (r for r in judged if r["label"] == label),
    key=lambda r: r["expert_agrees"] == r["model_applies"],
)
with st.expander(f"{label} — samples", expanded=True):
    for r in samples:
        expert, model = r["expert_agrees"], r["model_applies"]
        with st.container(border=True):
            with st.container(horizontal=True, vertical_alignment="center", gap="medium"):
                st.markdown(f"**Expert** {LABEL_DECISION_BADGES[expert]}", width="content")
                st.markdown(f"**AI** {LABEL_DECISION_BADGES[model]}", width="content")
            st.write(r["text"])
            if r["model_reasoning"]:
                st.caption(f"AI reasoning: {r['model_reasoning']}")
            if r["comment"]:
                st.caption(f"Expert comment: {r['comment']}")

st.subheader(f"Refine {label}", anchor=False)
if not REWRITE_DEFINITION_URL or not MANAGE_LABELS_URL:
    st.error("REWRITE_DEFINITION_URL and MANAGE_LABELS_URL must be configured in .env")
    st.stop()

catalog = catalog or cached_label_catalog()
current = catalog.get("labels", {}).get(label)
if not current:
    cached_label_catalog.clear()
    st.warning("Couldn't find this label in the label library. Please try again in a moment.")
    st.stop()
drafts = st.session_state.setdefault("refine_candidates", {})
approved = st.session_state.setdefault("refine_approved_candidates", {})
runs = st.session_state.setdefault("refine_candidate_runs", {})
candidates = drafts.get(label)

with st.container(border=True):
    st.markdown("**Current definition**")
    st.write(current["description"])
    examples = current.get("examples") or []
    if examples:
        st.caption("Examples (unchanged): " + " · ".join(examples))

note = st.text_area(
    "What's wrong with the current definition?",
    key=f"refine_note_{label}",
    placeholder="e.g., Too broad: it catches general criticism of doctors, not distrust of expert consensus.",
)
if st.button("Generate new definitions" if candidates else "Generate definitions",
             key="refine_generate_definitions", type="primary", disabled=not note.strip()):
    previous = [st.session_state.get(f"refine_candidate_edit_{label}_{i}", d)
                for i, d in enumerate(candidates or [], 1)]
    previous = list(dict.fromkeys([*previous, *(candidates or [])]))
    with st.spinner("Writing alternative definitions…"):
        try:
            generated = request_rewrite(label, note.strip(), previous)
        except RuntimeError as e:
            st.error(str(e))
            st.stop()
    drafts[label] = generated
    try_again(label)
    for i, description in enumerate(generated, 1):
        st.session_state[f"refine_candidate_edit_{label}_{i}"] = description
    st.rerun()

if not candidates:
    st.stop()

st.caption("Review or edit the alternatives. Testing compares all three with the current definition "
           "on the same passages; it does not change the live label.")
edited = []
sample_texts = [r["text"] for r in rows if r["label"] == label]
for i, (column, description) in enumerate(zip(st.columns(3), candidates), 1):
    with column:
        edit_key = f"refine_candidate_edit_{label}_{i}"
        st.session_state.setdefault(edit_key, description)
        text = st.text_area(f"Candidate {i}", key=edit_key, height=240)
        edited.append(text.strip())
        copied = copied_phrases(text, sample_texts)
        if copied:
            st.warning("Shares wording with expert samples: " + "; ".join(f"“{c}”" for c in copied))

validation_error = None
try:
    edited = validate_candidates(edited)
except ValueError as e:
    validation_error = str(e)
    st.info(validation_error)
col_test, col_cancel = st.columns(2)
inputs = {
    "expert_file_hash": st.session_state.get("refine_file_hash"),
    "label_revision": current["revision"],
    "judge_model": catalog["text_model"],
    "batch_size": catalog["batch_size"],
    "candidates": edited,
}
run = runs.get(label)
if col_test.button("Test all definitions", key="refine_test_definitions", type="primary",
                   disabled=bool(validation_error), on_click=cached_label_catalog.clear):
    approved[label] = inputs
    if run and run.get("inputs_changed"):
        runs.pop(label)
        run = None
col_cancel.button("Discard drafts", on_click=cancel_draft, args=(label,))
if run and run.get("inputs_changed"):
    st.warning("The label settings changed during testing. Select Test all definitions to start a fresh round.")
    st.stop()
if validation_error or approved.get(label) != inputs:
    if label in approved:
        st.info("The expert file, label settings, or candidates changed. Select Test all definitions to start a fresh round.")
    st.stop()

if run and run.get("inputs") != inputs:
    run = None
if run is None:
    used = st.session_state.setdefault("refine_used_keys", set())
    with st.spinner("Preparing one shared test for all four definitions…"):
        try:
            reviews = load_refinement_reviews()
            reviewed = {r["segment_key"] for r in reviews}
            skip_texts = exposed_texts | {r["text"].strip() for r in reviews}
            test = choose_test_segments(label, skip_texts, used | reviewed)
        except Exception as e:
            print(f"Preparing refinement test failed for {label}: {type(e).__name__}")
            st.error("Couldn't prepare the test right now. Please try again in a moment.")
            st.button("Try again")
            st.stop()
    if not test:
        st.warning("No unseen segments were found in the candidate pool for this label.")
        st.stop()
    used.update(s["segment_key"] for s in test)
    expert_rows = [r for r in rows if r["label"] == label]
    rounds = st.session_state.setdefault("refine_rounds", {})
    rounds[label] = rounds.get(label, 0) + 1
    run = new_test_run(inputs, current["description"], test, expert_rows)
    run["round"] = rounds[label]
    runs[label] = run
    run_test(label, run)
    if run.get("inputs_changed"):
        cached_label_catalog.clear()
    st.rerun()

complete = [s for s in run["test"] if checked(s)]
missing = sum(not checked(s) for s in run["test"] + run["expert"])
if missing:
    st.warning(f"{missing} passages still need model checks before all four definitions can be compared.")
    if st.button("Retry missing checks", key="refine_retry_checks"):
        run_test(label, run)
        if run.get("inputs_changed"):
            cached_label_catalog.clear()
        st.rerun()

# One blind human decision per passage scores every definition.
answers = run.setdefault("answers", {})
queue = sorted(complete, key=lambda s: random.Random(f"{label}|{s['segment_key']}").random())
pending = [s for s in queue if s["segment_key"] not in answers]
if not queue:
    st.info("No passage has all four model checks yet. Retry the missing checks to continue.")
elif pending:
    st.markdown("**Review the test passages**")
    st.caption("Review each passage once. Your answers will score all four definitions; "
               "their predictions stay hidden until you finish.")
    st.progress(len(answers) / len(run["test"]), text=f"{len(answers)} of {len(run['test'])} reviewed")
    segment = pending[0]
    exposed_texts.add(segment["text"].strip())
    with st.container(border=True):
        st.markdown(f"**Does “{label}” apply to this passage?**")
        st.write(segment["text"])
        col_yes, col_no = st.columns(2)
        if col_yes.button("Applies", key=f"review_yes_{run['id']}_{segment['segment_key']}"):
            answers[segment["segment_key"]] = True
            st.rerun()
        if col_no.button("Doesn't apply", key=f"review_no_{run['id']}_{segment['segment_key']}"):
            answers[segment["segment_key"]] = False
            st.rerun()
    if answers and st.button("Undo last answer"):
        answers.pop(next(reversed(answers)))
        st.rerun()
elif missing:
    st.info("Retry the missing checks to finish this round.")
elif not run.get("saved"):
    try:
        save_refinement_reviews(review_records(label, run))
        run["saved"] = True
        st.rerun()
    except Exception as e:
        print(f"save_refinement_reviews failed: {e}")
        st.error("Couldn't save your answers. They're still kept here, so you can try again.")
        st.button("Try saving again")
else:
    st.success(f"All {len(queue)} passages reviewed and saved.")

if not run.get("saved"):
    st.stop()

st.markdown(f"### Compare definitions · round {run['round']}")
comparison = comparison_summary(run)
baseline = comparison["current"]
with st.container(border=True):
    original_text, original_score = st.columns([3, 1])
    with original_text:
        st.markdown("**Original definition**")
        st.write(run["descriptions"]["current"])
    with original_score:
        st.metric("Original accuracy", f"{baseline['accuracy_percent']:.1f}%")
        st.caption(f"{baseline['correct']} of {baseline['test_segments']} test passages correct")

for version, column in zip(list(VERSION_NAMES)[1:], st.columns(3)):
    with column:
        with st.container(border=True):
            st.markdown(f"**{VERSION_NAMES[version]}**")
            st.write(run["descriptions"][version])
            result = comparison[version]
            gain = result["improvement_percentage_points"]
            points = f"{gain:+.1f}".removesuffix(".0") if gain else "0"
            st.metric("Accuracy", f"{result['accuracy_percent']:.1f}%", delta=f"{points} percentage points",
                      delta_color="normal" if gain else "off", delta_arrow="auto" if gain else "off",
                      help="Percentage-point change from the original accuracy.")
            st.caption(f"{result['correct']} of {result['test_segments']} test passages correct")
            st.caption(f"{result['wins']} passages fixed · {result['losses']} regressed")

st.caption("All four definitions used the same passages and your same review answers. "
           "The sample balances videos among tagged passages and the top 100 untagged search matches. "
           "These accuracies describe this sample; they do not estimate accuracy across the collection.")

if run["expert"]:
    with st.expander("Check against the expert samples used to write your note"):
        for (version, result), column in zip(comparison.items(), st.columns(4)):
            with column:
                st.metric(VERSION_NAMES[version], f"{result['expert_accuracy_percent']:.1f}%")
                st.caption(f"{result['expert_matches']} of {result['expert_samples']} match the experts")
        st.caption("These samples informed your note, so this checks that the original problems are addressed. "
                   "Use the unseen test passages above to compare the candidates.")

pending_candidate = run.get("overwrite_candidate")
choice = st.radio("Candidate to apply", options=list(VERSION_NAMES)[1:], index=None,
                  format_func=VERSION_NAMES.get, key=f"refine_choice_{run['id']}", disabled=bool(pending_candidate))
if not pending_candidate:
    st.button("Apply selected definition", type="primary", key="refine_apply_definition", disabled=choice is None,
              on_click=run.update, kwargs={"overwrite_candidate": choice})
else:
    proposal = run["descriptions"][pending_candidate]
    label_id = current.get("label_id")
    with st.container(border=True):
        st.markdown(f"**Overwrite the live definition for “{label}”?**")
        before, after = st.columns(2)
        with before:
            st.markdown("**Current definition**")
            st.write(run["descriptions"]["current"])
        with after:
            st.markdown("**Proposed definition**")
            st.write(proposal)
        st.caption("Overwriting starts re-labeling with the proposed definition.")
        if not label_id:
            st.error("The label service did not return an ID for this label.")
        if error := run.pop("overwrite_error", None):
            st.error(error)
        confirm, cancel = st.columns(2)
        cancel.button("Cancel", key="refine_cancel_overwrite", on_click=run.pop, args=("overwrite_candidate", None))
        confirm.button("Overwrite definition", type="primary", key="refine_confirm_overwrite",
                       disabled=not label_id, on_click=overwrite_definition, args=(label, label_id, run, proposal))

if run.get("confirm_revision"):
    with st.container(border=True):
        st.markdown("**Revise candidates?**")
        st.caption("This closes the current comparison and returns you to editing your candidates. "
                   "Test them again to start a fresh round.")
        confirm, cancel = st.columns(2)
        confirm.button("Start revising", type="primary", key="refine_confirm_revision",
                       on_click=try_again, args=(label,))
        cancel.button("Cancel", key="refine_cancel_revision", on_click=run.update, kwargs={"confirm_revision": False})
else:
    col_retry, col_discard = st.columns(2)
    col_retry.button("Revise candidates", key="refine_revise_candidates",
                     on_click=run.update, kwargs={"confirm_revision": True})
    col_discard.button("Discard", on_click=discard, args=(label,))
