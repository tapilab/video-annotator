# Video Annotator UI (Streamlit)

Streamlit site for uploading videos, searching segments, and managing, evaluating, and refining labels.

## Prereqs
- Python 3.11+
- A working `SearchSegments` Function URL (includes `?code=...`)

---

## Local run (development)

### 1) Create venv + install deps
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
````

### 2) Configure environment

Create `ui/.env` (do not commit):

```env
SEARCH_FN_URL=https://<your-function-app>.azurewebsites.net/api/SearchSegments?code=...
MANAGE_LABELS_URL=https://<your-function-app>.azurewebsites.net/api/ManageLabels?code=...
EVAL_LABELS_URL=https://<your-function-app>.azurewebsites.net/api/EvalLabels?code=...
JUDGE_SEGMENTS_URL=https://<your-function-app>.azurewebsites.net/api/JudgeSegments?code=...
REWRITE_DEFINITION_URL=https://<your-function-app>.azurewebsites.net/api/RewriteDefinition?code=...
STAGE_MEDIA_URL=https://<your-function-app>.azurewebsites.net/api/StageMedia?code=...
TRANSCRIBE_URL=https://<your-function-app>.azurewebsites.net/api/TranscribeHttp?code=...
EMBED_INDEX_URL=https://<your-function-app>.azurewebsites.net/api/EmbedAndIndex?code=...
LABEL_OVERRIDE_URL=https://<your-function-app>.azurewebsites.net/api/LabelOverride?code=...
RELABEL_VIDEOS_URL=https://<your-function-app>.azurewebsites.net/api/RelabelVideos?code=...
SEARCH_ENDPOINT=https://<your-search-service>.search.windows.net
SEARCH_ADMIN_KEY=<your-search-admin-key>
AZURE_STORAGE_ACCOUNT=<your-storage-account>
AZURE_STORAGE_KEY=<your-storage-key>
```

### 3) Run Streamlit (IMPORTANT: use python -m)

```bash
python -m streamlit run ui_search.py
```

Open the URL Streamlit prints (usually [http://localhost:8501](http://localhost:8501)).

---

## Definition refinement

Upload the expert reviews (.csv or .xlsx), then select a label in the results and explain what
needs to change. **Generate new definitions** creates three editable
alternatives while keeping the label name and examples. **Test all definitions** compares the
current definition and all three candidates on the same fresh passages. Review each passage once;
the model predictions remain hidden until the reviews are complete.

The results show the original accuracy followed by three candidate cards in a row. Each card contains
the tested definition, accuracy with the percentage-point change from the original, and counts of
passages fixed and regressed. Choose a candidate and click **Apply selected definition** to review
the current and proposed definitions. Click **Overwrite definition** to update the live label and
start re-labeling, or **Cancel** to return to the comparison. After the overwrite is confirmed,
click **Recheck expert reviews** when you want to compare the spreadsheet against the updated labels.
If someone edits the label before you confirm, review the latest definition and test a fresh round.

Select **Test all definitions** to start a fresh round after changing the expert file, the label, or
the candidates. **Retry missing checks** keeps the current passages and completed answers as long as
the label hasn't been edited.

Offline regression tests, from the repository root with both backend and UI requirements installed:

```bash
python -m unittest discover -s tests -p 'test_refinement_*.py'
```

---

## Development workflow

* Edit `ui_search.py` and Streamlit will auto-reload.
* If you change dependencies, update `requirements.txt` and re-run:

  ```bash
  pip install -r requirements.txt
  ```

### Known dependency note (Plotly)

Streamlit imports Plotly theming even if you don’t use charts, so `requirements.txt` pins Plotly to a compatible version (`plotly==5.24.1`).

---

## Deploy to Azure Container Apps

Publish the Functions app before deploying the UI. `TEXT_MODEL` (default `gpt-5-mini`) also sets the
model for regular labeling.

### One-time: create/update the container app

From the `ui/` directory:

```bash
RG="video-annotator-robot"
LOC="eastus"
APP="video-annotator-ui"

az containerapp up \
  --name "$APP" \
  --resource-group "$RG" \
  --location "$LOC" \
  --source .
```

### Set env vars (server-side; keeps function key out of the browser)

```bash
az containerapp update \
  -g "$RG" -n "$APP" \
  --set-env-vars \
    SEARCH_FN_URL="https://<your-function-app>.azurewebsites.net/api/SearchSegments?code=..." \
    MANAGE_LABELS_URL="https://<your-function-app>.azurewebsites.net/api/ManageLabels?code=..." \
    EVAL_LABELS_URL="https://<your-function-app>.azurewebsites.net/api/EvalLabels?code=..." \
    JUDGE_SEGMENTS_URL="https://<your-function-app>.azurewebsites.net/api/JudgeSegments?code=..." \
    REWRITE_DEFINITION_URL="https://<your-function-app>.azurewebsites.net/api/RewriteDefinition?code=..." \
    STAGE_MEDIA_URL="https://<your-function-app>.azurewebsites.net/api/StageMedia?code=..." \
    TRANSCRIBE_URL="https://<your-function-app>.azurewebsites.net/api/TranscribeHttp?code=..." \
    EMBED_INDEX_URL="https://<your-function-app>.azurewebsites.net/api/EmbedAndIndex?code=..." \
    LABEL_OVERRIDE_URL="https://<your-function-app>.azurewebsites.net/api/LabelOverride?code=..." \
    RELABEL_VIDEOS_URL="https://<your-function-app>.azurewebsites.net/api/RelabelVideos?code=..." \
    SEARCH_ENDPOINT="https://<your-search-service>.search.windows.net" \
    SEARCH_ADMIN_KEY="<your-search-admin-key>" \
    AZURE_STORAGE_ACCOUNT="<your-storage-account>" \
    AZURE_STORAGE_KEY="<your-storage-key>"
```

### Scale to zero (optional)

```bash
az containerapp update -g "$RG" -n "$APP" --min-replicas 0 --max-replicas 1
```

### Get the public URL

```bash
az containerapp show -g "$RG" -n "$APP" --query properties.configuration.ingress.fqdn -o tsv
```

### View logs

```bash
az containerapp logs show -g "$RG" -n "$APP" --follow
```

---

## Troubleshooting

### `streamlit run ...` uses the wrong Python

If you see imports from `/usr/local/...` instead of your venv, always run:

```bash
python -m streamlit run ui_search.py
```


live site: 
https://video-annotator-ui.grayglacier-6a0411f0.eastus.azurecontainerapps.io/
