# LLM Cards

A desktop app that adds LLM-written explanations to multiple-choice Anki decks.

It reads notes out of `.apkg` files, sends each question to a model through
the [Poe API](https://creator.poe.com/docs/external-applications/openai-compatible-api),
and writes the answers back into new `*_LLM_feedback.apkg` decks that you can
import into Anki.

## Setup

You need Python 3.10 or newer with Tk (the python.org installers include it).

```bash
git clone https://github.com/emptywaterbottle/LLM_cards_for_upload.git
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

```bash
python anki_poe_pipeline_gui.py
```

1. Choose one or more input `.apkg` files and an output folder.
2. Load models, pick one, and edit the prompt if you like.
3. Run. Responses are cached in a `*.poe_cache.sqlite3` file next to your
   output, so running again with the same model and prompt only sends the
   questions that have no saved answer yet. Stop lets requests already in
   flight finish and saves them.
4. Import the resulting `*_LLM_feedback.apkg` files into Anki.

## Settings

The app remembers its last-used paths, model and prompt in a `settings.json`
under your OS settings folder (`~/Library/Application Support` on macOS,
`%APPDATA%` on Windows, `~/.config` on Linux). Your API key is not stored there.

## Data

This repo contains no decks, CSVs, caches or course content. The `.gitignore`
keeps `*.apkg`, `*.csv`, `*.sqlite3`, `.env` and similar files out of git, so
you can run the app inside the repo folder without committing your own data.
