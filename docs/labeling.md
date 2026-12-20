# Labeling

A **label** is one entry in the project's codebook: a name, a description of
what it covers and up to three example passages. For example, **Reading**
might be described as "someone reads written material aloud." The AI reads the
description and examples and decides, for each passage, whether the label
applies.

This guide explains how that happens, how people correct and improve it, and
what to do when a labeling run stops partway.

| I want to… | Use |
| --- | --- |
| Add, edit or deactivate a label | **Label Management** |
| Label videos that were added recently | **Label Management → Run all unlabeled videos** |
| Fix the labels on one passage | **Search → Edit Labels** |
| Finish a run that stopped partway | **Label Management → Retry missing labels** |
| Check the AI against answers I already know | **Label Evaluation** |
| Test a better description for a label | **Definition Refinement** |

## What a label looks like

Labels are stored in `labels/label_library.json`.

```json
{
  "label_id": "3f2c…",
  "name": "Reading",
  "description": "Someone reads written material aloud.",
  "examples": ["teacher reads a passage from the textbook to the class"],
  "is_active": true,
  "applied": true,
  "incomplete": false
}
```

- `label_id` never changes, even if the label is renamed. Manual corrections
  point to this ID.
- `is_active` is false once a label is deactivated. Deactivated labels are
  kept in the file but ignored everywhere else.
- `applied` is true once a labeling run has finished this version of the label
  on every video. Editing the label sets it back to false.
- `incomplete` is true if the last run left some passages without an answer.
  `missing_checks` then says how many.

## How a labeling run works

A **labeling run** asks the AI about some labels on some videos and writes the
answers into search. Runs happen in the background, and only one runs at a time.

**What starts a run**

- Adding, editing or deactivating a label. That label is redone on every video.
  Deactivating, or renaming, also removes the old name from every passage.
- **Re-run all labels**, which redoes every active label on every video.
- **Run all unlabeled videos**, or **Re-label** for a single video on Manage
  Videos. These apply every active label, but only to those videos.
- **Retry missing labels**, which asks only for what's missing.

If a run is already going, the new work waits. The label stays "waiting to be
labeled," and a run for it starts automatically when the current one finishes.

**What happens during a run**

1. [shared/labeling_queue.py](../shared/labeling_queue.py) records the run in
   `labels/labeling_status.json` and gives it an ID, the `round_id`. Then it puts
   one job per video on the `label-jobs` queue.
2. [LabelSegments](../LabelSegments/__init__.py) takes jobs off the queue,
   several at once. For each video, it checks that the passages are in search
   and loads any answers saved by an earlier attempt.
3. It asks the AI about the rest, one label at a time, 10 passages per call,
   with up to 5 calls running at once. Each answer is saved to storage as soon as
   it arrives, so a crash doesn't throw away work that was already paid for.
4. It combines the answers with any manual corrections and writes the result
   to search.
5. It marks the video done. Whichever worker finishes the last video closes the
   run: it marks the labels `applied` (or `incomplete`), deletes the run's
   working files and starts any run that was waiting.

If a video fails partway, the queue hands it out again, up to 5 times, and
only the missing answers are requested.

## Manual corrections

In Search, **Edit Labels** adds or removes a label on one passage, with a
required reason. [LabelOverride](../LabelOverride/__init__.py) saves the
correction in the `LabelOverrides` table and updates the passage in search
right away, without asking the AI.

- The AI's original decision is kept in `pred_label_details`. Only the visible
  list, `pred_labels`, changes. See
  [how labels get into search](architecture.md#how-labels-get-into-search).
- Every later labeling run applies the correction again, so the AI can't undo
  it. Corrections follow the label's ID, so renaming the label doesn't break
  them.
- If the label is deactivated, its corrections are ignored.
- **See AI Labels → Reapply** deletes **every** manual correction on that
  passage and goes back to the AI's decisions.

## Label Evaluation

Label Evaluation checks the AI against answers you already know. Upload a CSV
with a `text` column and a `labels` column. Separate several labels with
commas, and put quotes around the list.

```csv
text,labels
She read a book to the class.,"Reading,Teaching"
```

[EvalLabels](../EvalLabels/__init__.py) asks the AI about every active label
on every row, in the same way a labeling run does, then compares the answers
with yours. Nothing is saved, but every row costs AI calls.

- **Precision**: of the labels the AI applied, the share that were right
- **Recall**: of the labels that should have been applied, the share the AI found
- **F1**: one score that balances the two

Before trusting the scores, check the warnings. Labels in your CSV that aren't
in the library are ignored. Labels whose AI calls failed are listed, and their
scores are unreliable. The backend stops after about 3.5 minutes, so split a
large CSV into smaller ones if labels come back as failed.

## Definition Refinement

Definition Refinement helps you find a better description for a label that
the AI keeps getting wrong, before you change the live label.

1. **Get expert reviews.** Open **Create a review spreadsheet**, choose labels
   and how many passages per label, and download the file. It contains
   passages the AI labeled, so it shows where the AI applies a label wrongly.
   It can't show passages the AI missed.
2. **Upload the reviews.** An expert fills in `Agree` with Yes or No. **A
   blank counts as No, so remove rows nobody reviewed.** Upload the `.csv` or
   `.xlsx` file. It needs the columns `Segment Text`, `Label` and `Agree`, and
   can include `Comments`. The page asks the AI about every row, which costs AI
   calls, and shows how often the AI agrees with the expert for each label,
   worst first.
3. **Write new descriptions.** Select a label, read the disagreements and
   describe what's wrong with the current description. **Generate definitions**
   asks [RewriteDefinition](../RewriteDefinition/__init__.py) for three
   alternatives. You can edit them. The page warns you if a draft copies
   wording from the expert's passages.
4. **Test them.** **Test all definitions** picks up to 10 passages that have
   the label, and up to 10 without it that come up when searching for the
   label's name. It skips passages you've already seen. The AI judges every passage with the current description and
   all three new ones. You then answer "Applies" or "Doesn't apply" for each
   passage, without seeing the AI's answers. Your answers are saved to
   `labels/refinement_reviews.json`.
5. **Compare.** The page shows each description's accuracy on those passages,
   how many passages each one fixed or got newly wrong, and how well each one
   matches the expert's reviews. The scores describe this sample only, not the
   whole collection.
6. **Apply.** **Apply selected definition** shows a before-and-after preview.
   **Overwrite definition** saves the new description, which starts a
   labeling run for that label on every video. If someone else edited the label
   since you tested, the overwrite is refused. Refresh and test again.

If the expert file, the label, the AI model or your drafts change partway
through, the page asks you to start a fresh test. Otherwise you'd be comparing
results made under different conditions.

## Recovering a labeling run

Label Management shows a banner whenever something needs attention.

| Banner | What it means | What to do |
| --- | --- | --- |
| Labeling in progress — X/Y videos labeled | A run is going | Wait, then refresh |
| Waiting to be labeled: … | A change hasn't been run yet | Refresh in a moment. If it stays, click **Start labeling**. |
| Labeling didn't finish for: … | Some passages have no answer for these labels | Fix the cause if you know it, then click **Retry missing labels** |
| Labeling is incomplete for N video(s) | A single-video or unlabeled-videos run left gaps | Click **Retry missing labels**. Library-wide labels run first, so you may need to retry again afterward. |
| N segments in M videos aren't in search | Those passages couldn't be labeled because they aren't searchable | Add them to search first by sending the video's segment file to `EmbedAndIndex` again, then retry |
| Some results may be missing from an earlier run | An older run didn't record which passages were missing | Open **Edit Label** for that label and click **Update** to redo it |

**Re-run all labels** also fixes these problems, but it pays to redo every
label on every video. Try a retry first.

<details>
<summary>If progress stops completely</summary>

The current run's ID and status come from `GET ManageLabels`, under
`labeling_status`.

- **`queued` is false.** The run was cut off while its jobs were being sent.
  Ten minutes after it started, it counts as stalled and a retry can replace it.
- **`queued` is true.** All jobs were sent, and there's no time limit, so a
  slow run isn't replaced automatically. Check the `LabelSegments` logs for the
  run ID. A job that fails 5 times is moved to the `label-jobs-poison` queue.
  After fixing the cause, move those messages back to `label-jobs` without
  changing them.
- **The run says complete but results are missing.** Look at
  `failed_labels`, `unindexed_segments` and `targeted_retries` in the status.
  Those list what's still missing.

</details>

## Details for maintainers

### How many AI calls a run makes

For each video, a run makes one call per label for every 10 passages. A video
with 23 passages and 2 labels takes 3 × 2 = 6 calls, plus any retries. A call
that times out is still charged.

| Backend setting | Default | What it controls |
| --- | --- | --- |
| `TEXT_MODEL` | `gpt-5-mini` | The model for labeling, evaluation and refinement |
| `BATCH_SIZE` | 10 | Passages per call |
| `GPT_WORKERS` | 5 | Calls running at once for one video |
| `GPT_TIMEOUT` | 180 seconds | Time allowed for one call during a labeling run |

[shared/gpt_labeling.py](../shared/gpt_labeling.py) holds the prompt and the
retry rules. A call that answers only some passages is retried for the rest.
It tries up to 6 times, but gives up sooner after 2 timeouts, 3 unusable
answers or a request the AI service rejects.

### When saved answers are reused

Answers are saved under `labels/answers/` and reused only when the label's
name, description and examples, the model and the video's passage text are all
unchanged. **The prompt isn't part of that check.** If you change the prompt
in `gpt_labeling.py`, even **Re-run all labels** can reuse answers saved by
an incomplete run. Results can then mix answers from the old and new prompts.
Saved answers for a label are deleted once it has finished on every video.

### If saving answers fails

The worker stops making new calls for that video and tries to save again. If
that keeps failing, it writes a backup to `labels/recovery/<video file>`, and
the next attempt restores it first. As a last resort, it writes the answers
straight to search. Avoid deploying during a run, because a restarted worker
can lose answers it hasn't saved yet. Keep `MAX_DEQUEUE_COUNT` in
[LabelSegments](../LabelSegments/__init__.py) equal to `maxDequeueCount` in
[host.json](../host.json).

### How the website asks for a retry

**Retry missing labels** sends this to `POST ManageLabels`, using the
`round_id` it last saw (or an empty string if there has never been a run).

```json
{"only_missing": true, "retry_round": "current-round-id"}
```

HTTP 409 means the run changed since the page loaded, so refresh. HTTP 503
means the status couldn't be read. **Re-run all labels** uses
`PATCH` with `{"rerun_all": true}`. Any other PATCH is refused, so nothing can
reset every label by accident.
