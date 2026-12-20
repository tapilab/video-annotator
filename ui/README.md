# The website

This folder holds the website, built with [Streamlit](https://streamlit.io).
Each page is a plain Python script. Every time someone clicks a button or types
in a box, Streamlit runs that page's script again from top to bottom. Values that
need to survive those reruns, such as the current search results, are kept in
`st.session_state`.

For most work the website doesn't touch Azure services itself. It sends HTTP
requests to the backend functions described in
[How the system works](../docs/architecture.md). The exception is
[utils.py](utils.py), which reads the search index and storage directly to
list videos, delete videos, sample passages and track pending uploads.

## Files

| File | What it holds |
| --- | --- |
| [ui_search.py](ui_search.py) | The starting point. It contains the Search page and, at the bottom, the list that registers every page in the menu. |
| [app_pages/](app_pages/) | One script for each of the other pages |
| [utils.py](utils.py) | Shared helpers: settings, the video list, deleting videos, pending uploads, saved refinement reviews and playback links |
| [.env.example](.env.example) | A template for the settings in `ui/.env` |
| [requirements.txt](requirements.txt) | Packages the website needs |
| [Dockerfile](Dockerfile), [deploy.sh](deploy.sh) | How the website is packaged and deployed to Azure |

## The pages

The menu shows them in this order. 

### Search

File: [ui_search.py](ui_search.py). Calls `SearchSegments`, `ManageLabels` (for
the list of labels) and `LabelOverride`.

- **Mode** chooses how segments are searched on your query. *Keyword* does a keyword search.
  *Vector* does a vectorized search, capturing the actual semantic meaning of both the query and segment results. 
  *Hybrid*, the default, combines both.
- **Filter by Video** keeps results from videos whose name or ID contains your text. 
- **Filter by labels** keeps passages with any or all of the labels you
  choose. You can search by labels alone, without typing a query.
- Results come back 10 at a time. Each one shows the passage, its labels, the AI's reason for each label, and the audio of the segment.
- **Edit Labels** adds or removes labels on one passage. A reason is required.
  You can add or remove in one edit, but not both at once. **See AI Labels →
  Reapply** throws away every manual edit on that passage and goes back to the
  AI's decisions. See [manual corrections](../docs/labeling.md#manual-corrections).
- The playback link depends on where the video came from. Box files have a
  **Load audio** button that plays the passage on the page. Direct links open
  the original file from the beginning. Files uploaded from a computer have no
  playback link.

The label list and video list are cached for two minutes, so a new label or
video can take that long to show up in the filters.

### Upload

File: [app_pages/1_Upload.py](app_pages/1_Upload.py). Calls `StageMedia` and
`TranscribeHttp`.

You can submit a file, a URL or a CSV with a column of URLs. A URL must be a
Box link or a direct link to a media file.

**YouTube links don't work.** The page accepts them and the code tries to
download them, but YouTube blocks downloads from cloud servers like ours, so
they fail.

Files and Box links go to `StageMedia` first, which copies the audio into our
storage. Direct links go straight to
`TranscribeHttp`. Either way, the page starts a speech-to-text job, records it
in the pending uploads list and returns without waiting.

Each video gets an ID built from its file name or URL, such as
`vid_interview_3_a1b2c3d4`. Uploading the same file name or URL again gives the
same ID, so the new upload replaces the old one.

### Manage Videos

File: [app_pages/2_Manage_Videos.py](app_pages/2_Manage_Videos.py). Calls
`TranscribeHttp`, `EmbedAndIndex` and `RelabelVideos`.

- **Pending Uploads** lists submitted videos that aren't searchable yet.
  **Check Pending Uploads** asks `TranscribeHttp` about each one. A finished
  transcript is sent to `EmbedAndIndex` and then removed from the list. A
  failed transcription is shown and also removed. If adding a video to search
  fails, the video stays in the list so you can check again.
- **Browse & Manage** lists the videos in search (up to 1,000), grouped by
  source.
  **Re-label** starts labeling for one video. **Delete** removes the video's
  passages from search but leaves its transcript file in storage. **Export to
  CSV** downloads the list.

### Label Management

File: [app_pages/3_Label_Management.py](app_pages/3_Label_Management.py). Calls
`ManageLabels` and `RelabelVideos`.

Here you add, edit and deactivate labels. A label has a name, a description and
up to three examples. Every change starts a labeling run in the background. The
banner at the top shows the run's progress or what went wrong, and offers a
**Retry missing labels** button when needed. **Run all unlabeled videos** labels
videos that have never been labeled. **Re-run all labels** redoes every label
on every video, which is expensive. [Labeling](../docs/labeling.md) explains
how runs work.

### Label Evaluation

File: [app_pages/4_Label_Evaluation.py](app_pages/4_Label_Evaluation.py). Calls
`EvalLabels`.

Upload a CSV of passages with the labels a person expects, and the page reports
how often the AI agrees. It changes nothing in storage or search, but it does
make AI calls. See [evaluation](../docs/labeling.md#label-evaluation).

### Definition Refinement

File: [app_pages/6_Definition_Refinement.py](app_pages/6_Definition_Refinement.py),
the largest page. Calls `JudgeSegments`, `RewriteDefinition`, `ManageLabels` and
`SearchSegments`.

It compares the AI's decisions with an expert's spreadsheet, asks the AI for three
rewordings of a label's description, tests them against the current wording and
can replace the live description with the winner. The step-by-step guide is in
[definition refinement](../docs/labeling.md#definition-refinement).

### System Diagnostics

File: [app_pages/5_System_Diagnostics.py](app_pages/5_System_Diagnostics.py).

Shows whether six of the settings are filled in. It doesn't check whether they
work, and it doesn't check the label settings.

## Settings

The website reads its settings from `ui/.env` when it starts, so restart
Streamlit after changing them. Function URLs must be complete, including the
`?code=...` key at the end.

| Setting | Used by |
| --- | --- |
| `SEARCH_FN_URL` | Search, Definition Refinement |
| `LABEL_OVERRIDE_URL` | Search (label edits) |
| `MANAGE_LABELS_URL` | Search, Label Management, Definition Refinement |
| `RELABEL_VIDEOS_URL` | Label Management, Manage Videos |
| `EVAL_LABELS_URL` | Label Evaluation |
| `JUDGE_SEGMENTS_URL`, `REWRITE_DEFINITION_URL` | Definition Refinement |
| `STAGE_MEDIA_URL`, `TRANSCRIBE_URL` | Upload |
| `TRANSCRIBE_URL`, `EMBED_INDEX_URL` | Manage Videos (pending uploads) |
| `SEARCH_ENDPOINT`, `SEARCH_ADMIN_KEY`, `SEARCH_INDEX_NAME` | Video list, video filter, delete, label counts and sampling, all read straight from search. The index name defaults to `segments`. |
| `AZURE_STORAGE_ACCOUNT`, `AZURE_STORAGE_KEY` | Pending uploads and saved refinement reviews |
| `PENDING_CONTAINER`, `LABELS_CONTAINER` | Storage containers for those files. They default to `uploads` and `labels`. |

If a page shows nothing and no error, check that its setting is filled in and
points where you expect. Some lookups, like the label list, fail silently.

## Run it locally

From the project folder, with the virtual environment active:

```bash
cd ui
python -m streamlit run ui_search.py
```

If Streamlit can't find a package you installed, it's probably running a
different Python. Starting it with `python -m streamlit` from the activated
environment avoids that.

To add a package, put it in [requirements.txt](requirements.txt), which is
separate from the backend's `requirements.txt` in the project folder. Plotly is
pinned to `5.24.1` because Streamlit imports it even though no page draws a chart.

## Deploy

The website runs in Azure Container Apps as `video-annotator-ui`, in the
resource group `video-annotator-robot`. If your change depends on new backend
behavior, [publish the backend](../docs/development.md#deploying) first.

From the project folder, run the deploy script. It builds the
[Dockerfile](Dockerfile) from the `ui/` folder and uploads it.

```bash
./ui/deploy.sh
```

Only files in `ui/` are included, and `ui/.env` is left out on purpose. The
live site gets its settings from environment variables set on the container
app. You only need to set them again when one changes or a new one is added.

```bash
az containerapp update -g video-annotator-robot -n video-annotator-ui \
  --set-env-vars \
    SEARCH_FN_URL="https://<function-app>.azurewebsites.net/api/SearchSegments?code=..." \
    MANAGE_LABELS_URL="..." LABEL_OVERRIDE_URL="..." RELABEL_VIDEOS_URL="..." \
    EVAL_LABELS_URL="..." JUDGE_SEGMENTS_URL="..." REWRITE_DEFINITION_URL="..." \
    STAGE_MEDIA_URL="..." TRANSCRIBE_URL="..." EMBED_INDEX_URL="..." \
    SEARCH_ENDPOINT="https://<search-service>.search.windows.net" SEARCH_ADMIN_KEY="..." \
    AZURE_STORAGE_ACCOUNT="..." AZURE_STORAGE_KEY="..."
```

The Dockerfile still installs ffmpeg and the Azure Speech SDK. The current
website code doesn't use either.

Live site: <https://video-annotator-ui.grayglacier-6a0411f0.eastus.azurecontainerapps.io/>
