"""
6_Definition_Refinement.py - Compare model labels with expert reviews and pick labels to refine
"""

import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv

from utils import get_label_counts

load_dotenv()
JUDGE_SEGMENTS_URL = os.environ.get("JUDGE_SEGMENTS_URL", "")
APP_TITLE = "VANTAGE-AI: Video ANnotation, TAGging & Exploration"
BATCH_SIZE = 10  # most segments JudgeSegments accepts per request
WORKERS = 5
AGREE_VALUES = {"true", "1", "yes", "y", "x"}


@st.cache_data(ttl=300, show_spinner=False)
def cached_label_counts() -> Dict[str, int]:
    return get_label_counts()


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
