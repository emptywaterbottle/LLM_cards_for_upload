# LLM Cards

Tools for adding LLM-written explanations to multiple-choice Anki decks.

The main app reads notes out of `.apkg` files, sends each question to a model
through the [Poe API](https://creator.poe.com/docs/external-applications/openai-compatible-api),
and writes the answers back into new `*_LLM_feedback.apkg` decks that you can
import into Anki.

## What's here

| File | What it does |
|---|---|
| `anki_poe_pipeline_gui.py` | **Main app.** One window for the whole pipeline: APKG to Poe review to new APKG. Caches every response in SQLite so you can resume after a crash or Stop. |
| `anki_export_to_csv.py` | Older standalone step 1: export notes from `.apkg` files to CSV. |
| `poe_csv_reviewer_gui.py` | Older standalone step 2: send each CSV row to Poe and save the responses. |
| `apkg_llm_feedback_builder.py` | Older standalone step 3: write CSV responses back into new `.apkg` files. |
| `tools/build_mc_decks.py` | Command-line builder for decks you write yourself in plain text (no API calls). |
| `examples/sample_content.txt` | Example of the plain-text card format used by `build_mc_decks.py`. |

The three older scripts still work on their own, but `anki_poe_pipeline_gui.py`
has its own copy of all their logic and is the one to use.

## Setup

You need Python 3.10 or newer with Tk (the python.org installers include it).

```bash
git clone <this repo>
cd LLM_cards_for_upload
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### API key

The app reads your Poe key from the `POE_API_KEY` environment variable, or you
can paste it into the API key box in the window. The key is not saved to disk.

```bash
cp .env.example .env             # then edit .env
set -a; source .env; set +a      # load it into this shell
```

Or simply `export POE_API_KEY=...` before launching.

## Usage

### Full pipeline (GUI)

```bash
python anki_poe_pipeline_gui.py
```

1. Choose one or more input `.apkg` files and an output folder.
2. Load models, pick one, and edit the prompt if you like.
3. Run. Responses are cached in a `*.poe_cache.sqlite3` file next to your
   output, so running again with the same model and prompt only sends the
   questions that have no saved answer yet.
4. Import the resulting `*_LLM_feedback.apkg` files into Anki.

### Build decks from your own text files

Write cards in the format shown in `examples/sample_content.txt`, one deck per
`.txt` file, then:

```bash
python tools/build_mc_decks.py anki_poe_pipeline_gui.py TEMPLATE.apkg CONTENT_DIR OUT_DIR \
    --parent-deck "My Deck" --guid-prefix md- --base-id 1700000000000
```

`TEMPLATE.apkg` is any exported deck that uses the "MC Calgary" multiple-choice
note type; its notes are discarded and only the note type and deck settings are
reused. Answer options are shuffled with a seed based on the question so
rebuilds are stable; add `KEEP: yes` to a card to keep its original order.
Use a different `--guid-prefix` and `--base-id` for each deck set so they do
not collide in Anki.

## Settings

Each GUI remembers its last-used paths, model and prompt in a `settings.json`
under your OS settings folder (`~/Library/Application Support` on macOS,
`%APPDATA%` on Windows, `~/.config` on Linux). Your API key is not stored there.

## Data

Nothing in this repo contains decks, CSVs, caches or course content. The
`.gitignore` keeps `*.apkg`, `*.csv`, `*.sqlite3`, `.env` and similar files out
of git, so you can run the tools inside the repo folder without committing your
own data.
