# How the system works

This guide covers everything behind the website: the backend functions, the
Azure services they use and where data is stored. For the pages themselves, see
[the website guide](../ui/README.md).

## The big picture

```mermaid
flowchart LR
    UI[Website] -->|HTTP requests| Fns
    subgraph Fns[Backend functions]
        direction TB
        V["Videos<br/>StageMedia · TranscribeHttp<br/>EmbedAndIndex · SearchSegments"]
        L["Labels<br/>ManageLabels · RelabelVideos<br/>LabelSegments · LabelOverride"]
        Q["Label quality<br/>EvalLabels · JudgeSegments<br/>RewriteDefinition"]
    end
    Fns --> Speech[Azure Speech]
    Fns --> Storage[Azure Storage]
    Fns --> Search[Azure AI Search]
    Fns --> Embed[Azure OpenAI<br/>embeddings]
    Fns --> Proxy[Shared AI proxy<br/>text model]
    UI -.->|a few direct reads| Search
    UI -.-> Storage
```

The website asks the backend functions to do almost everything. The functions
do the work using Azure services. The dotted lines are the exceptions, where
[ui/utils.py](../ui/utils.py) reads the search index and storage directly.

## Azure services

Everything lives in the Azure resource group `video-annotator-robot`.

| Service | What we use it for | Backend settings |
| --- | --- | --- |
| Azure Functions | Runs the backend functions. The function app is called `video-annotator-function`. | |
| Azure Speech | Turns speech into text with timestamps. A job is submitted, then checked later until it finishes. | `SPEECH_KEY`, `SPEECH_REGION` or `SPEECH_ENDPOINT` |
| Azure Storage | Holds files (Azure calls them *blobs*, grouped into *containers*), the queue of labeling jobs and the table of manual corrections | `AZURE_STORAGE_ACCOUNT`, `AZURE_STORAGE_KEY` |
| Azure OpenAI | Makes *embeddings*: lists of numbers that represent a passage's meaning. Vector and hybrid search compare these. | `EMBEDDINGS_ENDPOINT`, `EMBEDDINGS_KEY`, `EMBEDDINGS_DEPLOYMENT` |
| Shared AI proxy | The text model that applies labels, scores evaluations and rewrites definitions. It's a separate function app outside this repo that forwards requests to OpenAI. The model defaults to `gpt-5-mini` and can be changed with `TEXT_MODEL`. | `PROXY_BASE_URL`, `FUNCTION_HOST_KEY` |
| Azure AI Search | The search engine. Its index, `segments`, holds one document per passage. | `SEARCH_ENDPOINT`, `SEARCH_ADMIN_KEY`, `SEARCH_QUERY_KEY`, `SEARCH_INDEX` |
| Azure Container Apps | Hosts the website. See [deploying the website](../ui/README.md#deploy). | |
| Application Insights | Keeps the backend functions' logs | |

Every function URL ends in `?code=<key>`. Requests without the right key are
refused. The functions reach the Azure services using the keys in their
settings, which are listed in [the development guide](development.md#backend-settings).

## Where data is stored

| What | Where | Written by | Read by |
| --- | --- | --- | --- |
| Uploaded and Box audio | Storage container `speech-input` | `StageMedia` | Azure Speech, through a link that works for 24 hours |
| Pending uploads | `uploads/pending.json` | Upload page adds entries, and Manage Videos removes them | Manage Videos page |
| Transcripts, split into passages (segment files) | `segments/<video_id>.json` | `TranscribeHttp` | `EmbedAndIndex`, labeling runs |
| Searchable passages | Search index `segments` | `EmbedAndIndex`, `LabelSegments`, `LabelOverride` | `SearchSegments`, the website's video list |
| Label definitions | `labels/label_library.json` | `ManageLabels`, and the end of each labeling run | All the label functions |
| Labeling progress | `labels/labeling_status.json`, plus working folders in `labels/` | Labeling runs | `ManageLabels`. See [labeling](labeling.md). |
| Labeling jobs | Storage queue `label-jobs` | Labeling runs | `LabelSegments` |
| Manual corrections | Storage table `LabelOverrides` | `LabelOverride` | `LabelOverride`, `LabelSegments` |
| Definition refinement reviews | `labels/refinement_reviews.json` | Definition Refinement page | Same page |

A path like `segments/<video_id>.json` means the file `<video_id>.json` in the
storage container `segments`.

## Following one video from upload to search

Say someone uploads a file and gets the video ID `demo`.

### 1. Copy the audio into storage

The Upload page sends the file to [StageMedia](../StageMedia/__init__.py), which
saves it in `speech-input` and returns a link Azure Speech can read. Box links
go through the same step: `StageMedia` downloads the file from Box first. A
direct link to a media file skips this step, because Azure Speech can read it
as is.

### 2. Start transcription

The page sends that link to [TranscribeHttp](../TranscribeHttp/__init__.py),
which submits a job to Azure Speech and answers right away with HTTP 202 and a
job URL.

```json
{"job_url": "https://example.invalid/jobs/123"}
```

The page saves the job URL, along with where the video came from, under `demo`
in `uploads/pending.json`. Then it's done.

### 3. Check on the job and save the passages

On Manage Videos, **Check Pending Uploads** sends the job URL back to
`TranscribeHttp`.

```json
{"job_url": "https://example.invalid/jobs/123", "video_id": "demo"}
```

`TranscribeHttp` answers with a `status`. `NotStarted` or `Running` means check
again later, and `Failed` includes the error. On `Succeeded` it downloads the
transcript, splits it into 30-second passages with
[shared/segmenter.py](../shared/segmenter.py) and saves them as a segment file.

```json
{
  "video_id": "demo",
  "segment_ms": 30000,
  "num_segments": 2,
  "segments": [
    {"segment_id": "0000", "start_ms": 0, "end_ms": 30000, "text": "She read a book."},
    {"segment_id": "0001", "start_ms": 30000, "end_ms": 60000, "text": "Then the class discussed it."}
  ]
}
```

The response includes the file's path as `segments_blob`, here
`segments/demo.json`.

Azure Speech deletes finished jobs after 24 hours. Check pending uploads
within a day of the job finishing, or the transcript can't be collected.

### 4. Make the passages searchable

The page sends `segments_blob`, the original link, the source type and the video
name to [EmbedAndIndex](../EmbedAndIndex/__init__.py). It gets an embedding for
each passage that has text, in groups of 16, and writes one search document per
passage. Sending the same video again overwrites its documents instead of
adding copies. Once this works, the page removes `demo` from the pending list.

### 5. Search

The Search page sends the query, mode, filters and page number to
[SearchSegments](../SearchSegments/__init__.py). It turns the filters into a
search-index filter in `_build_filter`, runs the search and returns each
passage with its text, times, labels and source.

### Things to know about passages

- **Passages are fixed 30-second windows** starting at 0:00. A spoken line that
  crosses a boundary appears in both passages, so neighboring results can repeat
  text.
- **Each passage's search key is `<video_id>_<segment_id>`**, for example
  `demo_0000`. Keep the leading zeros. Video IDs can contain underscores, so
  read the separate `video_id` and `segment_id` fields instead of splitting the
  key.
- **Changing the window length changes which text has which ID.** Manual
  corrections and saved AI answers are tied to passage IDs, so they would no
  longer line up.

## Search document fields

[scripts/create_index.sh](../scripts/create_index.sh) defines the index.

| Field | Holds | Written by |
| --- | --- | --- |
| `segment_key` | The unique ID, `<video_id>_<segment_id>` | `EmbedAndIndex` |
| `video_id`, `segment_id`, `video_name` | Which video and passage | `EmbedAndIndex` |
| `start_ms`, `end_ms` | Where the passage starts and ends, in milliseconds | `EmbedAndIndex` |
| `text` | The passage text, searched by keyword | `EmbedAndIndex` |
| `embedding` | The passage's embedding, used by vector search | `EmbedAndIndex` |
| `source_url`, `source_type`, `processed_at` | Where the video came from, and when it was added | `EmbedAndIndex` |
| `pred_labels` | The labels shown on the passage and used by label filters | `LabelSegments`, `LabelOverride` |
| `pred_label_details` | The AI's decision and reason for each label, as JSON text | `LabelSegments` |
| `manual_label_details` | Manual corrections and their reasons, as JSON text | `LabelSegments`, `LabelOverride` |

The index also defines `pred_confidence`, `pred_rationale` and
`guideline_version`. Nothing writes to them.

## How labels get into search

A labeling run asks the AI about every passage and writes the answers into
`pred_label_details`. It then works out `pred_labels`, the list people see:
the labels the AI applied, minus any a reviewer removed, plus any a reviewer
added.

Say the AI labels `demo_0000` as **Reading** and a reviewer then removes that
label in Search.

| Field | After the correction |
| --- | --- |
| `pred_labels` | No longer includes Reading, so label filters skip this passage |
| `pred_label_details` | Unchanged. The AI's decision and reason are kept. |
| `manual_label_details` | Records the removal and the reviewer's reason |

[Labeling](labeling.md) explains runs and corrections in full.

## The backend functions

Each function has its own folder. `__init__.py` holds the code, starting at
`main()`, and `function.json` says what starts the function. Ten functions
start when they get an HTTP request. `LabelSegments` starts when a job arrives
in the labeling queue. [host.json](../host.json) sets limits for all of them,
including a 3-hour time limit and up to 5 attempts per queue job.

| Function | Called from | What it does |
| --- | --- | --- |
| [StageMedia](../StageMedia/__init__.py) | Upload | Copies an uploaded file or Box file into storage |
| [TranscribeHttp](../TranscribeHttp/__init__.py) | Upload, Manage Videos, Box importer | Starts transcription jobs, checks on them and saves the passages |
| [EmbedAndIndex](../EmbedAndIndex/__init__.py) | Manage Videos, Box importer | Adds a video's passages to search |
| [SearchSegments](../SearchSegments/__init__.py) | Search, Definition Refinement | Searches passages with filters |
| [ManageLabels](../ManageLabels/__init__.py) | Search, Label Management, Definition Refinement | Lists, adds, edits and deactivates labels. Starts labeling runs and reports their progress. |
| [RelabelVideos](../RelabelVideos/__init__.py) | Label Management, Manage Videos | Starts labeling for one video, or for every video that has never been labeled |
| [LabelSegments](../LabelSegments/__init__.py) | The labeling queue | Labels one video per job |
| [LabelOverride](../LabelOverride/__init__.py) | Search | Records a manual correction on one passage |
| [EvalLabels](../EvalLabels/__init__.py) | Label Evaluation | Scores the AI against a set of known answers |
| [JudgeSegments](../JudgeSegments/__init__.py) | Definition Refinement | Asks the AI about up to 10 passages for one label, optionally with a different description |
| [RewriteDefinition](../RewriteDefinition/__init__.py) | Definition Refinement | Writes three alternative descriptions for a label |

Code used by more than one function is in [shared/](../shared/). The main files
are `speech_batch.py` and `segmenter.py` for transcription, `gpt_labeling.py`
for AI label calls, `labeling_queue.py` for labeling runs and
`label_overrides.py` for manual corrections.

The Box batch importer runs the same steps as the Upload and Manage Videos pages,
but from your own computer. See [Box batch import](development.md#box-batch-import).
