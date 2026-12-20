# Development

This guide is for changing the code: where things are, how to test them, which
settings the backend needs, how to run and deploy it, and what to check when
something breaks. Website settings and deployment are in
[the website guide](../ui/README.md).

## Where to make a change

| Task | Start here |
| --- | --- |
| Add a page | Put it in [ui/app_pages/](../ui/app_pages/) and add it to the list at the bottom of [ui_search.py](../ui/ui_search.py) |
| Change what uploads accept | [Upload](../ui/app_pages/1_Upload.py), `detect_url_type` in [utils.py](../ui/utils.py) and [StageMedia](../StageMedia/__init__.py) |
| Change how speech becomes passages | [speech_batch.py](../shared/speech_batch.py) and [segmenter.py](../shared/segmenter.py). See [things to know about passages](architecture.md#things-to-know-about-passages) first. |
| Change search filters | `call_search_api` in [ui_search.py](../ui/ui_search.py), then `_build_filter` in [SearchSegments](../SearchSegments/__init__.py) |
| Change how labels are edited | [Label Management](../ui/app_pages/3_Label_Management.py) and [ManageLabels](../ManageLabels/__init__.py) |
| Change the AI model or prompt | [models.py](../shared/models.py) and `_call_gpt` in [gpt_labeling.py](../shared/gpt_labeling.py). Read [when saved answers are reused](labeling.md#when-saved-answers-are-reused) first. |
| Change how labeling runs and retries work | [labeling_queue.py](../shared/labeling_queue.py) and [LabelSegments](../LabelSegments/__init__.py) |
| Change manual corrections | [LabelOverride](../LabelOverride/__init__.py) and [label_overrides.py](../shared/label_overrides.py) |
| Change evaluation or refinement | [EvalLabels](../EvalLabels/__init__.py), [Definition Refinement](../ui/app_pages/6_Definition_Refinement.py), [JudgeSegments](../JudgeSegments/__init__.py) and [RewriteDefinition](../RewriteDefinition/__init__.py) |
| Add a field to search | [create_index.sh](../scripts/create_index.sh) defines the index. Add the field there and in the live index, then write it in the function that fills it. |

Packages for the website go in [ui/requirements.txt](../ui/requirements.txt).
Packages for the backend go in [requirements.txt](../requirements.txt).

Editing a backend function on your laptop doesn't change what the website does,
because the website calls the deployed functions. To try a backend change, use
the tests below, or [run the backend locally](#running-the-backend-locally)
and point the matching URLs in `ui/.env` at it.

## Tests

Run all tests from the project folder.

```bash
python -m unittest discover -s tests
```

These tests replace Azure and the AI service with fakes, so they're free and
need no keys. To run just the tests closest to your change:

| Command | What it covers |
| --- | --- |
| `python -m unittest discover -s tests -p 'test_ui_pages.py'` | Opens every page and checks the requests it would send |
| `python -m unittest discover -s tests -p 'test_label_run.py'` | Whole labeling runs with failures injected: crashes, timeouts, storage errors. Checks that retries never pay twice for the same answer. |
| `python -m unittest discover -s tests -p 'test_labeling_model.py'` | AI calls: which model is used, timeouts, waiting and retrying after rate limits, and when to give up |
| `python -m unittest discover -s tests -p 'test_refinement_*.py'` | Definition Refinement: sampling test passages, scoring, drafts, label changes during a test, two reviewers saving at once |

Not everything in `tests/` is offline. [test_transcribe.py](../tests/test_transcribe.py),
when run directly, and the `.sh` scripts send real requests to Azure. Read them
before running them.

<details>
<summary>Example: adding a search filter</summary>

1. Add the filter to the request in `ui/ui_search.py`. Changing it should send
   the user back to page one of the results.
2. In `SearchSegments`, read the new field and add it to `_build_filter`. Check
   that the field is `filterable` in the [index definition](../scripts/create_index.sh).
   Requests without the new field should keep working.
3. In `test_ui_pages.py`, check that the page sends the new field. That test
   fakes its search results, so test the filter logic in `SearchSegments`
   separately.
4. Once the change is deployed, search for a passage you know, with the filter
   on and off, and compare.

</details>

## Backend settings

The backend functions read these settings. In Azure they're set on the function
app. Locally they go in `local.settings.json`, which is ignored by Git.

| Setting | Default | Used for |
| --- | --- | --- |
| `AZURE_STORAGE_ACCOUNT`, `AZURE_STORAGE_KEY` | | Files, the labeling queue and the corrections table, in almost every function |
| `AzureWebJobsStorage`, `FUNCTIONS_WORKER_RUNTIME` | | Needed by Azure Functions itself. `LabelSegments` listens to the queue through `AzureWebJobsStorage`. |
| `SPEECH_KEY`, `SPEECH_REGION` or `SPEECH_ENDPOINT` | region `eastus` | Azure Speech, in `TranscribeHttp` |
| `SPEECH_API_VERSION` | `2024-11-15` | Azure Speech |
| `EMBEDDINGS_ENDPOINT`, `EMBEDDINGS_KEY`, `EMBEDDINGS_DEPLOYMENT` | | Embeddings, in `EmbedAndIndex` and `SearchSegments` |
| `EMBEDDINGS_API_VERSION` | `2024-10-21` | Embeddings |
| `SEARCH_ENDPOINT`, `SEARCH_ADMIN_KEY` | | Writing to search, in `EmbedAndIndex`, `LabelSegments`, `LabelOverride` and labeling runs |
| `SEARCH_QUERY_KEY` | | Read-only search, in `SearchSegments` |
| `SEARCH_INDEX` | `segments` | The index name. It must match the website's `SEARCH_INDEX_NAME`. |
| `PROXY_BASE_URL`, `FUNCTION_HOST_KEY` | | The shared AI proxy, for every AI label call and for `RewriteDefinition` |
| `TEXT_MODEL`, `BATCH_SIZE`, `GPT_WORKERS`, `GPT_TIMEOUT` | see [labeling](labeling.md#how-many-ai-calls-a-run-makes) | AI calls |
| `LABEL_QUEUE_NAME` | `label-jobs` | The labeling queue |
| `SEGMENTS_CONTAINER`, `INPUT_CONTAINER`, `LABELS_CONTAINER` | `segments`, `speech-input`, `labels` | Storage containers |

## Running the backend locally

You need [Azure Functions Core Tools](https://learn.microsoft.com/azure/azure-functions/functions-run-local)
version 4 and a `local.settings.json` in the project folder with the settings
above. Ask the Azure owner for the values. Then, from the project folder:

```bash
func start
```

The functions are then at `http://localhost:7071/api/<FunctionName>`. Local
functions don't check the `?code=` key.

**Your local backend uses the same storage, search index and queue as the live
site.** Anything it writes is real. Starting it also starts a local
`LabelSegments` worker, which takes labeling jobs from the shared queue
alongside the deployed one. If a run is going, some of its videos will be
labeled by your local code. Check the status on Label Management before running
`func start`.

To call a function by hand, send it JSON. This starts a real transcription
job, which costs money.

```bash
curl -sS -X POST "http://localhost:7071/api/TranscribeHttp" \
  -H "Content-Type: application/json" \
  -d '{"media_url": "https://<account>.blob.core.windows.net/<container>/<file>.m4a?<sas>", "video_id": "demo"}'
```

[How the system works](architecture.md#following-one-video-from-upload-to-search)
shows what each step sends and returns. To get a readable link for a file
already in storage, set `blob_name` in [make_sas.py](../scripts/make_sas.py)
and run `PYTHONPATH=.:tests python scripts/make_sas.py`.

## Deploying

Publish the backend from the project folder.

```bash
func azure functionapp publish video-annotator-function
```

This uploads every function at once. [.funcignore](../.funcignore) leaves out
the website, tests, scripts and local settings. New settings must be added to
the function app in the Azure portal, or by running `az functionapp config
appsettings set`, before code that needs them goes live.

If a website change depends on a backend change, publish the backend first,
then [deploy the website](../ui/README.md#deploy). Avoid publishing during a
labeling run, because restarting the workers can lose answers they haven't
saved yet.

## Logs

```bash
az webapp log tail -g video-annotator-robot -n video-annotator-function
```

For one specific request, open the function in the Azure portal and look at
its invocations. They show the logs, the HTTP status and the response together.
Website logs are covered in [the website guide](../ui/README.md#deploy).

## Box batch import

For importing a whole Box folder, two scripts do what the Upload and Manage
Videos pages do, but from your own computer.

1. [scripts/box_shared_folder_manifest.py](../scripts/box_shared_folder_manifest.py)
   lists the `.m4a` files in a shared Box folder and writes `videos.jsonl`, one
   line per file with a video ID, a download link and the file name. It signs in
   with the Box settings in the project folder's `.env`, through
   [box_auth.py](../scripts/box_auth.py). **It changes each file's Box sharing to
   "anyone with the link"**, so check that the recordings may be shared that way.
2. [import_videos.py](../import_videos.py) reads `videos.jsonl`, sends each file
   to `TranscribeHttp`, checks on the jobs every 15 seconds and sends finished
   ones to `EmbedAndIndex`. It needs `TRANSCRIBE_URL` and `EMBED_INDEX_URL` in the
   project folder's `.env`.

The importer saves its progress in `pipeline_state.json`. If it stops, run it
again and it picks up the jobs marked `submitted` or `running`. It skips
`failed` jobs, so read their errors before resubmitting them.

Two quirks to know about:

- When checking on a job, the importer doesn't send the video ID, so
  `TranscribeHttp` makes one up. The saved transcript can end up under a
  different ID from the one in `videos.jsonl`. Use the `segments_blob` path in
  `pipeline_state.json` to find it.
- It submits every new file at once. `MAX_ACTIVE` only limits how many it
  checks on in each pass.

`videos.jsonl` and `pipeline_state.json` contain open Box links, so they're in
`.gitignore`. Don't share them.

## Other scripts

Run these from the project folder. They use the real services.

| Script | What it does |
| --- | --- |
| [create_index.sh](../scripts/create_index.sh) | Creates the search index. Only needed when setting up from scratch. |
| [sync_manual_labels.py](../scripts/sync_manual_labels.py) | Copies manual correction reasons from the `LabelOverrides` table into search. It writes only with `--apply`. Run it when nobody is editing labels. |
| [compare_label_samples.py](../scripts/compare_label_samples.py) | Runs the AI on an expert review spreadsheet from the command line and scores the agreement. `--dry-run` checks the file without AI calls. |
| [make_sas.py](../scripts/make_sas.py) | Prints a temporary readable link for a file in storage |

The Python scripts read their settings from `local.settings.json`, except the
Box scripts, which use `.env`.

## Troubleshooting

| Problem | First check |
| --- | --- |
| A page is empty but shows no error | Its setting in `ui/.env` may be missing or pointing at the wrong place. Some lookups fail silently. **System Diagnostics** only checks whether six settings are filled in. |
| Search works but the video list is empty | The video list reads search directly through [utils.py](../ui/utils.py). Check `SEARCH_ENDPOINT`, `SEARCH_ADMIN_KEY` and `SEARCH_INDEX_NAME`. |
| An upload never shows up in search | Click **Manage Videos → Check Pending Uploads**, and look for an indexing error. Finished speech jobs are deleted after 24 hours. |
| A new label or video isn't in the filters | Search caches its lists for two minutes. Wait, or restart Streamlit. |
| Labeling stopped partway | Follow [recovering a labeling run](labeling.md#recovering-a-labeling-run). |
| A deleted video keeps appearing in labeling logs | Delete removes passages from search but leaves `segments/<video_id>.json`, so runs still pick it up and then skip it |

Some limits will matter if the collection grows. The video list shows at most
1,000 videos. **Delete** removes at most 1,000 passages per video, or about 8
hours of recording. The video list also reads every passage in the index to
find the videos, so it slows down as the index grows.