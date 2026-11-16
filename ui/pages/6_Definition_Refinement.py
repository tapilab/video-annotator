"""
6_Definition_Refinement.py - Compare model labels with expert reviews and pick labels to refine
"""

import copy
import hashlib
import json
import math
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, List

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


def request_rewrite(label: str, note: str, previous_draft: str) -> str:
    """Return a new description, or raise RuntimeError with a message to show."""
    try:
        r = requests.post(
            REWRITE_DEFINITION_URL,
            json={"label_name": label, "note": note, "previous_draft": previous_draft},
            timeout=180,
        )
    except Exception as e:
        print(f"RewriteDefinition request failed: {e}")
        raise RuntimeError("Couldn't reach the rewriting service. Please try again in a moment.")
    if r.status_code >= 400:
        print(f"RewriteDefinition failed: {r.status_code} {r.text[:300]}")
        raise RuntimeError("Couldn't write a new description. Please try again.")
    return r.json()["description"]


def choose_test_segments(label: str, skip_texts: List[str], skip_keys: set) -> List[Dict]:
    """Fresh random tagged segments plus untagged ones from a hybrid search on the label name."""
    skip = {t.strip() for t in skip_texts}

    def usable(key, text):
        return text and text not in skip and key not in skip_keys

    tagged = [s for s in get_segments_with_label(label) if usable(s["segment_key"], s["text"].strip())]
    tagged = random.sample(tagged, min(TEST_TAGGED, len(tagged)))

    r = requests.post(
        SEARCH_FN_URL,
        json={"q": label, "mode": "hybrid", "top": min(100, TEST_UNTAGGED + len(skip) + len(skip_keys) + 5),
              "exclude_labels": [label]},
        timeout=60,
    )
    r.raise_for_status()
    untagged = []
    for hit in r.json().get("hits", []):
        text = (hit.get("text") or "").strip()
        if usable(hit["segment_key"], text) and len(untagged) < TEST_UNTAGGED:
            untagged.append({"segment_key": hit["segment_key"], "text": text})
    return [{**s, "tagged": True} for s in tagged] + [{**s, "tagged": False} for s in untagged]


def judge_items(label: str, description, items: List[tuple]) -> requests.Response:
    body = {"label_name": label, "segments": [{"segment_id": item_id, "text": text} for item_id, text in items]}
    if description:
        body["description"] = description
    return requests.post(JUDGE_SEGMENTS_URL, json=body, timeout=180)


def run_test(label: str, description: str, test: List[Dict], expert_rows: List[Dict]) -> Dict:
    """Judge the test and expert segments with the current and the new description, with a progress bar."""
    items = [(f"test-{i}", s["text"]) for i, s in enumerate(test)]
    items += [(f"expert-{i}", r["text"]) for i, r in enumerate(expert_rows)]
    tasks = [(version, desc, items[s:s + BATCH_SIZE])
             for version, desc in (("old", None), ("new", description))
             for s in range(0, len(items), BATCH_SIZE)]

    decisions: Dict[str, Dict] = {"old": {}, "new": {}}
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
                decisions[version][item_id] = None if decision is None else bool(decision["applied"])
            progress.progress(n / len(tasks), text=f"Testing… {n}/{len(tasks)}")
    progress.empty()

    def pair(item_id):
        return {"old": decisions["old"].get(item_id), "new": decisions["new"].get(item_id)}
    return {
        "description": description,
        "test": [{**s, **pair(f"test-{i}")} for i, s in enumerate(test)],
        "expert": [{"text": r["text"], "expert_agrees": r["expert_agrees"], **pair(f"expert-{i}")}
                   for i, r in enumerate(expert_rows)],
    }


def cancel_draft(label: str) -> None:
    st.session_state.refine_drafts.pop(label, None)
    st.session_state.refine_approved.pop(label, None)
    st.session_state.pop(f"refine_edit_{label}", None)


def try_again(label: str) -> None:
    st.session_state.refine_approved.pop(label, None)
    st.session_state.setdefault("refine_runs", {}).pop(label, None)


def discard(label: str) -> None:
    cancel_draft(label)
    st.session_state.setdefault("refine_runs", {}).pop(label, None)


def verdict(new_wins: int, changed: int) -> str:
    """Plain-language call on the segments where the two descriptions disagreed."""
    low, high = wilson_range(new_wins, changed)
    if low > 0.5:
        return "The new description is clearly better." if changed >= 10 else \
            f"Promising, but based on only {changed} segments."
    if high < 0.5:
        return "The new description is clearly worse." if changed >= 10 else \
            f"Looks worse, but based on only {changed} segments."
    return "No clear winner."


def wilson_range(k: int, n: int, z: float = 1.96) -> tuple:
    """95% range for the true share behind k successes out of n."""
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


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
unknown = sum(r["status"] == "unknown_label" for r in rows)
failed = sum(r["status"] == "failed" for r in rows)
if unknown:
    st.warning(f"{unknown} samples use labels that aren't in the label library and were skipped.")
if failed:
    st.warning(f"{failed} samples couldn't be checked. Upload the file again to retry them.")

judged = [r for r in rows if r["model_applies"] is not None]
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
            expert = "✅ label applies" if r["expert_agrees"] else "❌ label doesn't apply"
            ai = "applied it" if r["model_applies"] else "didn't apply it"
            st.markdown(f"**Expert: {expert} · AI {ai}**")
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
drafts = st.session_state.setdefault("refine_drafts", {})
approved = st.session_state.setdefault("refine_approved", {})
draft = drafts.get(label)

note = st.text_area(
    "What's wrong with the current description?",
    key=f"refine_note_{label}",
    placeholder="e.g., Too broad: it catches general criticism of doctors, not distrust of expert consensus.",
)
if st.button("Regenerate" if draft else "Write new description", type="primary", disabled=not note.strip()):
    with st.spinner("Writing a new description…"):
        try:
            new_description = request_rewrite(label, note.strip(), draft or "")
        except RuntimeError as e:
            st.error(str(e))
            st.stop()
    drafts[label] = new_description
    approved.pop(label, None)
    st.session_state[f"refine_edit_{label}"] = new_description
    st.rerun()

if draft:
    col_old, col_new = st.columns(2)
    with col_old:
        st.markdown("**Current description**")
        st.write(current["description"])
    with col_new:
        edited = st.text_area("New description (you can edit it)", key=f"refine_edit_{label}", height=200)
    examples = current.get("examples") or []
    if examples:
        st.caption("Examples (unchanged): " + " · ".join(examples))

    sample_texts = [r["text"] for r in rows if r["label"] == label]
    copied = copied_phrases(edited, sample_texts)
    specifics = new_specifics(edited, " ".join([label, current["description"], *examples]))
    if copied:
        st.warning("Shares wording with this label's expert samples: " + "; ".join(f"“{c}”" for c in copied))
    if specifics:
        st.warning("New names or numbers not in the current description: " + ", ".join(specifics))

    col_approve, col_cancel = st.columns(2)
    if col_approve.button("Approve", type="primary", disabled=not edited.strip()):
        approved[label] = edited.strip()
    col_cancel.button("Cancel", on_click=cancel_draft, args=(label,))
    if label in approved and approved[label] == edited.strip():
        st.success("Approved.")
        runs = st.session_state.setdefault("refine_runs", {})
        run = runs.get(label)
        if run and run["description"] != approved[label]:
            run = None

        # Testing starts as soon as a description is approved
        if run is None:
            used = st.session_state.setdefault("refine_used", {}).setdefault(label, set())
            with st.spinner("Preparing the test…"):
                try:
                    reviewed = {r["segment_key"] for r in load_refinement_reviews() if r.get("label") == label}
                except Exception as e:
                    print(f"load_refinement_reviews failed: {e}")
                    reviewed = set()
                try:
                    test = choose_test_segments(label, sample_texts, used | reviewed)
                except Exception as e:
                    print(f"choose_test_segments failed for {label}: {e}")
                    st.error("Couldn't prepare the test right now. Please try again in a moment.")
                    st.button("Try again")
                    st.stop()
            if not test:
                st.warning("There are no unreviewed segments left to test this label on.")
                st.stop()
            used.update(s["segment_key"] for s in test)
            expert_rows = [r for r in rows if r["label"] == label]
            rounds = st.session_state.setdefault("refine_rounds", {})
            rounds[label] = rounds.get(label, 0) + 1
            runs[label] = {**run_test(label, approved[label], test, expert_rows), "round": rounds[label]}
            st.rerun()

        if run:
            checked = [s for s in run["test"] if s["old"] is not None and s["new"] is not None]
            missing = len(run["test"]) - len(checked) + sum(r["old"] is None or r["new"] is None for r in run["expert"])
            if missing:
                st.warning(f"{missing} segments couldn't be checked.")
                if not run.get("answers") and st.button("Check them again"):
                    runs.pop(label)
                    st.rerun()

            # --- Blind review of every test segment ---
            answers = run.setdefault("answers", {})
            queue = sorted(checked, key=lambda s: random.Random(f"{label}|{s['segment_key']}").random())
            pending = [s for s in queue if s["segment_key"] not in answers]
            if not queue:
                st.info("No test segments could be checked. Try again in a moment.")
            elif pending:
                st.markdown("**Review the test segments**")
                st.caption("Decide whether the label applies to each one. You won't see what either description said.")
                st.progress(len(answers) / len(queue), text=f"{len(answers)} of {len(queue)} reviewed")
                segment = pending[0]
                with st.container(border=True):
                    st.markdown(f"**Does “{label}” apply to this segment?**")
                    st.write(segment["text"])
                    col_yes, col_no = st.columns(2)
                    if col_yes.button("Applies", key=f"review_yes_{label}_{segment['segment_key']}"):
                        answers[segment["segment_key"]] = True
                        st.rerun()
                    if col_no.button("Doesn't apply", key=f"review_no_{label}_{segment['segment_key']}"):
                        answers[segment["segment_key"]] = False
                        st.rerun()
                if answers and st.button("Undo last answer"):
                    answers.pop(next(reversed(answers)))
                    st.rerun()
            elif not run.get("saved"):
                reviewed_at = datetime.now(timezone.utc).isoformat()
                records = [{
                    "label": label,
                    "segment_key": s["segment_key"],
                    "text": s["text"],
                    "applies": answers[s["segment_key"]],
                    "old_description": current["description"],
                    "new_description": run["description"],
                    "old_applied": s["old"],
                    "new_applied": s["new"],
                    "reviewed_at": reviewed_at,
                } for s in queue]
                try:
                    save_refinement_reviews(records)
                    run["saved"] = True
                    st.rerun()
                except Exception as e:
                    print(f"save_refinement_reviews failed: {e}")
                    st.error("Couldn't save your answers. They're still kept here, so you can try again.")
                    st.button("Try saving again")
            else:
                st.success(f"All {len(queue)} segments reviewed and saved.")

            # --- Results: new vs current description ---
            if queue and run.get("saved"):
                st.markdown(f"### Results · round {run.get('round', 1)}")
                old_right = sum(answers[s["segment_key"]] == s["old"] for s in queue)
                new_right = sum(answers[s["segment_key"]] == s["new"] for s in queue)
                st.markdown(f"**Test segments** ({len(queue)} segments neither you nor the AI saw while writing)")
                st.markdown(f"Current description: **{old_right} of {len(queue)}** correct · "
                            f"New description: **{new_right} of {len(queue)}** correct")

                changed = [s for s in queue if s["old"] != s["new"]]
                if changed:
                    new_wins = sum(answers[s["segment_key"]] == s["new"] for s in changed)
                    st.markdown(f"**Where the two descriptions gave different answers** ({len(changed)} segments)")
                    st.write(f"You agreed with the new description on {new_wins} and the current one on "
                             f"{len(changed) - new_wins}. {verdict(new_wins, len(changed))}")
                    stopped = [s for s in changed if s["old"] and not s["new"]]
                    started = [s for s in changed if s["new"] and not s["old"]]
                    if stopped:
                        st.write(f"- It stopped applying the label to {len(stopped)} segments. You agreed with "
                                 f"{sum(not answers[s['segment_key']] for s in stopped)} of those.")
                    if started:
                        st.write(f"- It started applying the label to {len(started)} segments. You agreed with "
                                 f"{sum(answers[s['segment_key']] for s in started)} of those.")
                else:
                    st.write("Both descriptions gave the same answer on every test segment.")

                expert_checked = [r for r in run["expert"] if r["old"] is not None and r["new"] is not None]
                if expert_checked:
                    old_hits = sum(r["old"] == r["expert_agrees"] for r in expert_checked)
                    new_hits = sum(r["new"] == r["expert_agrees"] for r in expert_checked)
                    st.markdown("**The expert samples you based your note on**")
                    st.write(f"Current description: {old_hits} of {len(expert_checked)} match the experts · "
                             f"New description: {new_hits} of {len(expert_checked)}")
                    st.caption("You read these while writing your note, so this only checks that the problems "
                               "you saw are fixed. It isn't a fair test of the new description.")

                col_keep, col_retry, col_discard = st.columns(3)
                if run.get("kept"):
                    st.success("Suggestion saved. The label's description hasn't been changed.")
                else:
                    if col_keep.button("Save suggestion", type="primary"):
                        record = {
                            "label": label,
                            "old_description": current["description"],
                            "new_description": run["description"],
                            "note": note.strip(),
                            "round": run.get("round", 1),
                            "test_segments": len(queue),
                            "old_right": old_right,
                            "new_right": new_right,
                            "changed": len(changed),
                            "expert_samples": len(expert_checked),
                            "expert_old_matches": sum(r["old"] == r["expert_agrees"] for r in expert_checked),
                            "expert_new_matches": sum(r["new"] == r["expert_agrees"] for r in expert_checked),
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        }
                        try:
                            save_definition_suggestion(record)
                            run["kept"] = True
                            st.rerun()
                        except Exception as e:
                            print(f"save_definition_suggestion failed: {e}")
                            st.error("Couldn't save the suggestion. Please try again.")
                    st.caption("Saving records this suggestion for later. It doesn't change the label.")
                col_retry.button("Try a different description", on_click=try_again, args=(label,))
                col_discard.button("Discard", on_click=discard, args=(label,))
    elif label in approved:
        st.info("You've changed the description since approving it. Approve again to use the new text.")
