# VANTAGE-AI · Video ANnotation, TAGging & Exploration

**Project goal:** build a qualitative, AI-assisted application that applies an
expert-defined codebook of labels to online public health videos, with people
checking and correcting the AI's work.

In practice, the **codebook** is the set of labels that researchers define, each
a short description of a topic such as "Vaccine skepticism". The AI does the
repetitive part: it reads every passage of every video and decides which
labels apply. People stay in charge of the results. They write and refine the
label definitions, correct the AI on individual passages and measure how often
it agrees with experts.

To make that possible, VANTAGE-AI turns the speech in each recording into
text, splits that text into 30-second passages and makes them searchable.
Every search result links back to its place in the recording, and results can
be filtered by label.

## The three parts

| Part | What it is | Where the code is |
| --- | --- | --- |
| Website | The pages people use, built with [Streamlit](https://streamlit.io), a Python library for making web pages | [ui/](ui/) |
| Backend functions | Small Python programs that run in Microsoft Azure. Each handles one job, such as searching or saving a label. The website sends them requests over HTTP. | One folder each at the top level, such as [SearchSegments/](SearchSegments/). Shared code is in [shared/](shared/). |
| Azure services | Paid services the functions use: speech-to-text, a search engine, AI models and file storage | Not in this repo. The functions reach them using keys stored in their settings. |

## Get a working checkout

Start with the offline tests. They replace every Azure service with a fake
version, so they need no keys and cost nothing. Use Python 3.11 or newer and
run these commands from the project folder on macOS or Linux.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r ui/requirements.txt
python -m unittest discover -s tests
```

Look for `OK` at the end. Some tests trigger errors on purpose to check how the
app handles failures, so error messages above `OK` are expected.

## Run the app

The website needs the web addresses (URLs) of the backend functions, plus a few
keys. Ask the person who manages the project's Azure account for the values listed
in [ui/.env.example](ui/.env.example). Then copy the template and fill in
`ui/.env`.

```bash
cp -n ui/.env.example ui/.env
```

`ui/.env` is ignored by Git. Keep keys, private links, transcripts and review
files out of Git and out of anything you share, such as screenshots or logs.
Once the settings are filled in, start the app.

```bash
cd ui
python -m streamlit run ui_search.py
```

Open the address Streamlit prints, usually <http://localhost:8501>. Try
**Search** with a word you know appears in a recording. You should see the
passage, its timestamp and a link to the source.

**Running the website on your laptop doesn't give you a private copy of the
data.** The URLs in `ui/.env` point at real Azure services. Unless you've been
told otherwise, assume they're the same ones the live site uses. Searching and
browsing are safe. Uploading videos, adding or editing labels, re-running
labels and definition refinement all change shared data, and most of them
cost money because they call paid AI or speech services. Label Evaluation
makes paid AI calls but leaves stored labels unchanged.

## The pages

| Page | What it's for |
| --- | --- |
| **Search** | Find passages by text, filter by video or label, and correct the labels on a passage |
| **Upload** | Submit a file, a link (Box or a direct media link) or a CSV of links for transcription |
| **Manage Videos** | Finish pending uploads, and browse, re-label, delete or export videos |
| **Label Management** | Create, edit and deactivate labels, and follow labeling progress |
| **Label Evaluation** | Score the AI's labels against a CSV of known answers |
| **Definition Refinement** | Compare the AI with expert reviews and test reworded label descriptions |
| **System Diagnostics** | Check which settings the website has |


[The website guide](ui/README.md) covers each page in more detail.

## The docs

Read them in this order.

| Guide | What's in it |
| --- | --- |
| [The website](ui/README.md) | What each page does, which file it's in and which backend function it calls. Also how to deploy the website. |
| [How the system works](docs/architecture.md) | The Azure services, the backend functions, where data is stored and how one video goes from upload to search |
| [Labeling](docs/labeling.md) | How labeling runs work, manual corrections, evaluation, definition refinement and how to recover a run that stopped |
| [Development](docs/development.md) | Where to make a change, tests, settings, running and deploying the backend, scripts and troubleshooting |
