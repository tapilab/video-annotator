"""
6_Definition_Refinement.py - Compare model labels with expert reviews and pick labels to refine
"""

import copy
import hashlib
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, List
from uuid import uuid4

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv

from utils import (
    SEARCH_FN_URL, get_label_counts, get_segments_with_label, load_refinement_reviews,
    save_definition_suggestion, save_refinement_reviews,
)

load_dotenv()
JUDGE_SEGMENTS_URL = os.environ.get("JUDGE_SEGMENTS_URL", "")
REWRITE_DEFINITION_URL = os.environ.get("REWRITE_DEFINITION_URL", "")
MANAGE_LABELS_URL = os.environ.get("MANAGE_LABELS_URL", "")
APP_TITLE = "VANTAGE-AI: Video ANnotation, TAGging & Exploration"
BATCH_SIZE = 10  # most segments JudgeSegments accepts per request
WORKERS = 5
AGREE_VALUES = {"true", "1", "yes", "y", "x"}
COPY_RUN = 5  # words in a row shared with an expert sample that count as copied
TEST_TAGGED = 10
TEST_UNTAGGED = 10
COMPARISON_CACHE_HOURS = 24
VERSION_NAMES = {"current": "Current definition", **{f"candidate_{i}": f"Candidate {i}" for i in range(1, 4)}}


@st.cache_resource(show_spinner=False)
def comparison_cache() -> Dict:
    """Server-wide {file + descriptions hash: (saved_at, rows)}, so re-uploading skips the AI calls."""
    return {}


@st.cache_data(ttl=300, show_spinner=False)
def cached_label_counts() -> Dict[str, int]:
    return get_label_counts()


@st.cache_data(ttl=120, show_spinner=False)
def cached_labels() -> Dict[str, Dict]:
    """Return {name: label} for active labels, or {} if the label service didn't respond."""
    try:
        r = requests.get(MANAGE_LABELS_URL, timeout=30)
        r.raise_for_status()
        return {l["name"]: l for l in r.json().get("labels", [])}
    except Exception as e:
        print(f"Label lookup failed: {e}")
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


def new_specifics(draft: str, known_text: str) -> List[str]:
    """Capitalized words (not starting a sentence) and numbers in the draft that known_text doesn't have."""
    known = set(_words(known_text))
    found = []
    for sentence in re.split(r"(?<=[.!?])\s+", draft or ""):
        for word in re.findall(r"[A-Za-z0-9']+", sentence)[1:]:
            if (word[0].isupper() or word.isdigit()) and word.lower() not in known and word not in found:
                found.append(word)
    return found


def read_expert_file(file) -> List[Dict]:
    """Return expert rows from an uploaded .csv or .xlsx file."""
    df = pd.read_csv(file) if file.name.lower().endswith(".csv") else pd.read_excel(file)
    missing = [c for c in ("Segment Text", "Label", "Agree?") if c not in df.columns]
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
            "expert_agrees": str(r["Agree?"]).strip().lower() in AGREE_VALUES,  # blank means disagree
            "comment": None if pd.isna(comment) else str(comment),
            "model_applies": None,
            "model_reasoning": None,
            "status": "pending",
        })
    return rows


def judge_batch(label: str, rows: List[Dict], idxs: List[int]) -> requests.Response:
    segments = [{"segment_id": str(i), "text": rows[i]["text"]} for i in idxs]
    return requests.post(JUDGE_SEGMENTS_URL, json={"label_name": label, "segments": segments}, timeout=180)


def run_comparison(rows: List[Dict]) -> None:
    """Judge every row against its own label, updating rows in place, with a progress bar."""
    by_label: Dict[str, List[int]] = {}
    for i, r in enumerate(rows):
        by_label.setdefault(r["label"], []).append(i)
    tasks = [(label, idxs[s:s + BATCH_SIZE]) for label, idxs in by_label.items()
             for s in range(0, len(idxs), BATCH_SIZE)]

    progress = st.progress(0.0, text="Checking samples…")
    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {executor.submit(judge_batch, label, rows, idxs): (label, idxs) for label, idxs in tasks}
        for n, future in enumerate(as_completed(futures), 1):
            label, idxs = futures[future]
            results, status = {}, None
            try:
                resp = future.result()
                if resp.status_code == 404:
                    status = "unknown_label"
                elif resp.status_code >= 400:
                    print(f"JudgeSegments failed for {label}: {resp.status_code} {resp.text[:300]}")
                    status = "failed"
                else:
                    results = resp.json().get("results", {})
            except Exception as e:
                print(f"JudgeSegments request failed for {label}: {e}")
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
            timeout=180,
        )
    except Exception as e:
        print(f"RewriteDefinition request failed: {e}")
        raise RuntimeError("Couldn't reach the rewriting service. Please try again in a moment.")
    if r.status_code >= 400:
        print(f"RewriteDefinition failed: {r.status_code} {r.text[:300]}")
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


def judge_items(label: str, description, items: List[tuple]) -> requests.Response:
    body = {"label_name": label, "segments": [{"segment_id": item_id, "text": text} for item_id, text in items]}
    if description:
        body["description"] = description
    return requests.post(JUDGE_SEGMENTS_URL, json=body, timeout=180)


def run_test(label: str, descriptions: List[str], test: List[Dict], expert_rows: List[Dict],
             run=None, old_description=None) -> Dict:
    """Judge missing decisions, preserving the sample, successful decisions, and review answers on retry."""
    if run is None:
        candidates = validate_candidates(descriptions)
        run = {"id": uuid4().hex,
               "descriptions": {"current": old_description,
                                **{f"candidate_{i}": d for i, d in enumerate(candidates, 1)}},
               "test": [{**s, "decisions": dict.fromkeys(VERSION_NAMES)} for s in test],
               "expert": [{"text": r["text"], "expert_agrees": r["expert_agrees"],
                           "decisions": dict.fromkeys(VERSION_NAMES)} for r in expert_rows]}
    records = {f"{group}-{i}": row for group in ("test", "expert") for i, row in enumerate(run[group])}
    tasks = []
    for version, desc in run["descriptions"].items():
        items = [(key, row["text"]) for key, row in records.items() if row["decisions"][version] is None]
        tasks.extend((version, desc, items[s:s + BATCH_SIZE]) for s in range(0, len(items), BATCH_SIZE))
    progress = st.progress(0.0, text="Testing…")
    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {executor.submit(judge_items, label, desc, batch): (version, batch) for version, desc, batch in tasks}
        for n, future in enumerate(as_completed(futures), 1):
            version, batch = futures[future]
            results = {}
            try:
                resp = future.result()
                if resp.status_code < 400:
                    results = resp.json().get("results", {})
                else:
                    print(f"JudgeSegments test batch failed for {label}: {resp.status_code} {resp.text[:300]}")
            except Exception as e:
                print(f"JudgeSegments test request failed for {label}: {e}")
            for item_id, _ in batch:
                decision = results.get(item_id)
                records[item_id]["decisions"][version] = None if decision is None else bool(decision["applied"])
            progress.progress(n / len(tasks), text=f"Testing… {n}/{len(tasks)}")
    progress.empty()

    return run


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


def test_scores(test: List[Dict], answers: Dict, version: str) -> Dict:
    scores = {}
    for name, tagged in (("tagged", True), ("untagged", False)):
        group = [s for s in test if s["tagged"] == tagged]
        correct = sum(answers[s["segment_key"]] == s["decisions"][version] for s in group)
        scores[name] = {"segments": len(group),
                        "correct": correct, "accuracy_percent": 100 * correct / len(group) if group else None,
                        "videos": len({s["video_id"] for s in group if s.get("video_id")})}
    return scores


def comparison_summary(run: Dict) -> Dict:
    """Score every definition against the same complete set of human answers."""
    answers = run.get("answers", {})
    if any(not checked(s) for s in run["test"] + run["expert"]) or \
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
            "scores_by_group": test_scores(run["test"], answers, version),
            "changed": len(changed), "wins": wins, "losses": len(changed) - wins,
            "expert_samples": len(run["expert"]),
            "expert_matches": expert_matches,
            "expert_accuracy_percent": 100 * expert_matches / len(run["expert"]) if run["expert"] else None,
        }
    original = results["current"]["accuracy_percent"]
    for result in results.values():
        accuracy = result["accuracy_percent"]
        gain = accuracy - original if accuracy is not None and original is not None else None
        result["improvement_percentage_points"] = gain
        result["relative_improvement_percent"] = 100 * gain / original if original and gain is not None else None
    return results


def review_records(label: str, run: Dict) -> List[Dict]:
    comparison_summary(run)
    return [{"schema_version": 2, "run_id": run["id"], "round": run["round"], "label": label,
             "segment_key": s["segment_key"], "text": s["text"], "applies": run["answers"][s["segment_key"]],
             "descriptions": run["descriptions"], "decisions": s["decisions"],
             "tagged": s["tagged"], "video_id": s.get("video_id"),
             "reviewed_at": datetime.now(timezone.utc).isoformat()} for s in run["test"]]


def suggestion_record(label: str, run: Dict, version: str) -> Dict:
    if version not in VERSION_NAMES or version == "current":
        raise ValueError("Choose one of the three candidates to save.")
    comparison = comparison_summary(run)
    result, baseline = comparison[version], comparison["current"]
    return {"schema_version": 2, "run_id": run["id"], "label": label, "candidate_id": version,
            "old_description": run["descriptions"]["current"], "new_description": run["descriptions"][version],
            "descriptions": run["descriptions"], "comparison": comparison, "note": run["note"],
            "round": run["round"], "test_segments": result["test_segments"],
            "old_right": baseline["correct"], "new_right": result["correct"], "changed": result["changed"],
            "old_accuracy_percent": baseline["accuracy_percent"], "new_accuracy_percent": result["accuracy_percent"],
            "relative_improvement_percent": result["relative_improvement_percent"],
            "improvement_percentage_points": result["improvement_percentage_points"],
            "scores_by_group": result["scores_by_group"], "expert_samples": result["expert_samples"],
            "expert_old_matches": baseline["expert_matches"], "expert_new_matches": result["expert_matches"],
            "created_at": datetime.now(timezone.utc).isoformat()}


st.title(APP_TITLE, anchor=False)
st.subheader("Definition Refinement")
st.markdown(
    "Upload the expert annotations to see how often the AI's labels agree with the experts, "
    "for each label, worst first. Select rows to see their samples."
)

if not JUDGE_SEGMENTS_URL:
    st.error("JUDGE_SEGMENTS_URL must be configured in .env")
    st.stop()

uploaded = st.file_uploader(
    "Expert annotations (.csv or .xlsx with Segment Text, Label, Agree?, and optional Comments)",
    type=["csv", "xlsx"],
)
if uploaded and uploaded.file_id != st.session_state.get("refine_file_id"):
    descriptions = sorted((name, l.get("description", "")) for name, l in cached_labels().items())
    cache_key = hashlib.sha256(uploaded.getvalue() + json.dumps(descriptions).encode()).hexdigest()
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
        run_comparison(new_rows)
        if not any(r["status"] == "failed" for r in new_rows):
            comparison_cache()[cache_key] = (time.time(), copy.deepcopy(new_rows))
    st.session_state.refine_rows = new_rows
    st.session_state.refine_file_id = uploaded.file_id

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
    selection_mode="multi-row",
    key="refine_table",
    column_config={
        "Agreement": st.column_config.NumberColumn(format="%.0f%%"),
        "Segments tagged": st.column_config.NumberColumn(help="Segments in the index that currently have this label"),
    },
)
selected = table.iloc[event["selection"]["rows"]]["Label"].tolist()
st.session_state.refine_selected = selected

# --- Samples for the selected labels ---
for label in selected:
    with st.expander(f"{label} — samples", expanded=True):
        for r in (r for r in rows if r["label"] == label and r["model_applies"] is not None):
            col_expert, col_ai = st.columns(2)
            with col_expert:
                st.markdown("**Expert review**")
                st.write("This label applies." if r["expert_agrees"] else "This label does not apply.")
            with col_ai:
                st.markdown("**AI using the current description**")
                st.write("This label applies." if r["model_applies"] else "This label does not apply.")
            st.caption("The AI and expert agree." if r["model_applies"] == r["expert_agrees"]
                       else "The AI and expert disagree.")
            st.write(r["text"])
            if r["model_reasoning"]:
                st.caption(f"AI reasoning: {r['model_reasoning']}")
            if r["comment"]:
                st.caption(f"Expert comment: {r['comment']}")
            st.divider()

# --- Rewrite one selected label's description ---
st.subheader("Refine a label", anchor=False)
if not selected:
    st.caption("Select a label in the table to refine its description.")
    st.stop()
if not REWRITE_DEFINITION_URL or not MANAGE_LABELS_URL:
    st.error("REWRITE_DEFINITION_URL and MANAGE_LABELS_URL must be configured in .env")
    st.stop()

label = st.selectbox("Label to refine", selected, key="refine_label")
current = cached_labels().get(label)
if not current:
    cached_labels.clear()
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
             type="primary", disabled=not note.strip()):
    previous = [st.session_state.get(f"refine_candidate_edit_{label}_{i}", d)
                for i, d in enumerate(candidates or [], 1)]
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
        specifics = new_specifics(text, " ".join([label, current["description"], *examples]))
        if copied:
            st.warning("Shares wording with expert samples: " + "; ".join(f"“{c}”" for c in copied))
        if specifics:
            st.warning("New names or numbers: " + ", ".join(specifics))

validation_error = None
try:
    edited = validate_candidates(edited)
except ValueError as e:
    validation_error = str(e)
    st.info(validation_error)
col_test, col_cancel = st.columns(2)
if col_test.button("Test all definitions", type="primary", disabled=bool(validation_error)):
    approved[label] = edited.copy()
col_cancel.button("Discard drafts", on_click=cancel_draft, args=(label,))
if validation_error or approved.get(label) != edited:
    if label in approved:
        st.info("The candidates have changed. Test all three again to compare the updated definitions.")
    st.stop()

run = runs.get(label)
if run and [run["descriptions"][f"candidate_{i}"] for i in range(1, 4)] != approved[label]:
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
            print(f"Preparing refinement test failed for {label}: {e}")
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
    runs[label] = {**run_test(label, approved[label], test, expert_rows,
                             old_description=current["description"]),
                   "round": rounds[label], "note": note.strip()}
    st.rerun()

complete = [s for s in run["test"] if checked(s)]
missing = sum(not checked(s) for s in run["test"] + run["expert"])
if missing:
    st.warning(f"{missing} passages still need model checks before all four definitions can be compared.")
    if st.button("Retry missing checks"):
        run_test(label, [], [], [], run=run)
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
            st.metric("Accuracy", f"{result['accuracy_percent']:.1f}%")
            st.caption(f"{result['correct']} of {result['test_segments']} test passages correct")
            improvement = result["relative_improvement_percent"]
            st.metric("Relative improvement over original",
                      f"{improvement:+.1f}%" if improvement is not None else "—",
                      delta=f"{result['improvement_percentage_points']:+.1f} percentage points",
                      help="Relative improvement = (candidate accuracy − original accuracy) / original accuracy × 100.")
            if improvement is None:
                st.caption("Relative improvement is undefined because the original accuracy is 0%.")
            for group, title in (("tagged", "Already tagged"), ("untagged", "Untagged search matches")):
                score = result["scores_by_group"][group]
                st.caption(f"{title}: {score['accuracy_percent']:.1f}% ({score['correct']}/{score['segments']})"
                           if score["segments"] else f"{title}: no test passages")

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

if run.get("kept"):
    st.success(f"{VERSION_NAMES[run['kept']]} saved as a suggestion. The live label hasn't been changed.")
else:
    choice = st.radio("Which definition would you like to save as a suggestion?",
                      options=list(VERSION_NAMES)[1:], index=None,
                      format_func=VERSION_NAMES.get, key=f"refine_choice_{run['id']}")
    if st.button("Save selected suggestion", type="primary", disabled=choice is None):
        try:
            save_definition_suggestion(suggestion_record(label, run, choice))
            run["kept"] = choice
            st.rerun()
        except Exception as e:
            print(f"save_definition_suggestion failed: {e}")
            st.error("Couldn't save the suggestion. Please try again.")
    st.caption("Saving records your chosen definition and all four comparison scores for later. "
               "It does not change the live label.")
col_retry, col_discard = st.columns(2)
col_retry.button("Revise candidates", on_click=try_again, args=(label,))
col_discard.button("Discard", on_click=discard, args=(label,))
