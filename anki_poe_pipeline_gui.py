"""
Anki APKG -> Poe LLM review -> new APKG pipeline, in one GUI.

This combines the three earlier scripts into a single window:

    1. anki_export_to_csv.py          (read notes out of .apkg files)
    2. poe_csv_reviewer_gui.py         (send each question to Poe)
    3. apkg_llm_feedback_builder.py    (write the answers back into
                                        new *_LLM_feedback.apkg files)

The earlier scripts are left untouched; this file has its own copy of
the logic it needs, so it runs on its own.

Resuming after a timeout, crash, or Stop
----------------------------------------
Every successful Poe response is committed to a SQLite cache file the
moment it arrives. The cache key is (model + prompt + question text),
the same scheme the old Poe reviewer used, so:

    * Run again with the same model, prompt and cache file and only the
      questions that have no saved answer are sent to Poe.
    * You can point the cache at an old *.poe_cache.sqlite3 file from
      the previous reviewer to reuse answers you already paid for.
    * Stop lets requests already in flight finish and saves them; only
      requests that had not started yet are cancelled.

Requirements:
    python -m pip install requests
"""

from __future__ import annotations

import csv
import hashlib
import html
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import (
    CancelledError,
    Future,
    ThreadPoolExecutor,
    as_completed,
)
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

import requests
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


# ============================================================
# APKG -> ROWS (from anki_export_to_csv.py)
# ============================================================

# ---------------------------------------------------------------------
# Expected Anki fields, kept in the desired CSV output order.
# ---------------------------------------------------------------------
ANKI_FIELDS = [
    "ID",
    "Stats",
    "Front Image",
    "Description",
    "Question",
    "Feedback",
    "Back Image",
    "Notes",
    "URL",
    "Tags",
    "Answers",
    "optionA",
    "optionB",
    "optionC",
    "optionD",
    "optionE",
    "optionF",
    "optionG",
    "optionH",
    "optionI",
    "optionJ",
    "optionK",
    "optionL",
    "optionM",
    "optionN",
    "optionO",
    "optionP",
    "optionQ",
    "optionR",
    "optionS",
    "optionT",
    "optionU",
    "optionV",
    "optionW",
    "optionX",
    "optionY",
    "optionZ",
]

OPTION_FIELDS = [
    "optionA",
    "optionB",
    "optionC",
    "optionD",
    "optionE",
    "optionF",
    "optionG",
    "optionH",
    "optionI",
    "optionJ",
    "optionK",
    "optionL",
    "optionM",
    "optionN",
    "optionO",
    "optionP",
    "optionQ",
    "optionR",
    "optionS",
    "optionT",
    "optionU",
    "optionV",
    "optionW",
    "optionX",
    "optionY",
    "optionZ",
]

# Extra metadata columns added by the exporter.
#
# Feedback Key is the preferred identifier to use when importing
# responses from Poe or another system.
#
# Note ID is intentionally exported as text, such as:
#     NID-1788731234567
#
# This prevents spreadsheet software from converting it to scientific
# notation or rounding it.
METADATA_FIELDS = [
    "Feedback Key",
    "APKG Title",
    "Source APKG File",
    "Deck Name",
    "Note ID",
    "Note Type",
]

# ID_readable is deliberately placed as the final CSV column.
OUTPUT_FIELDS = METADATA_FIELDS + ANKI_FIELDS + ["ID_readable"]


# ---------------------------------------------------------------------
# HTML cleaner
# ---------------------------------------------------------------------
class HTMLToReadableTextParser(HTMLParser):
    """
    Converts HTML stored in Anki fields into clean, readable plain text.
    """

    BLOCK_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "dl",
        "dt",
        "dd",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)

        self.parts: list[str] = []
        self.in_table_row = False
        self.row_has_cell = False
        self.skip_content_depth = 0

    def add_newline(self) -> None:
        if not self.parts:
            return

        if not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.lower()

        if tag in {"script", "style"}:
            self.skip_content_depth += 1
            return

        if self.skip_content_depth > 0:
            return

        if tag == "br":
            self.add_newline()
            return

        if tag == "tr":
            self.add_newline()
            self.in_table_row = True
            self.row_has_cell = False
            return

        if tag in {"td", "th"}:
            if self.in_table_row and self.row_has_cell:
                self.parts.append(" | ")

            self.row_has_cell = True
            return

        if tag in self.BLOCK_TAGS:
            self.add_newline()
            return

        if tag == "img":
            attributes = dict(attrs)
            alt_text = attributes.get("alt")

            if alt_text:
                self.parts.append(f"[Image: {alt_text}]")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()

        if tag in {"script", "style"}:
            if self.skip_content_depth > 0:
                self.skip_content_depth -= 1
            return

        if self.skip_content_depth > 0:
            return

        if tag == "tr":
            self.add_newline()
            self.in_table_row = False
            self.row_has_cell = False
            return

        if tag in self.BLOCK_TAGS:
            self.add_newline()

    def handle_data(self, data: str) -> None:
        if self.skip_content_depth == 0:
            self.parts.append(data)

    def get_clean_text(self) -> str:
        raw_text = "".join(self.parts)
        raw_text = html.unescape(raw_text)
        raw_text = raw_text.replace("\xa0", " ")

        raw_text = re.sub(r"[ \t]+\n", "\n", raw_text)
        raw_text = re.sub(r"[ \t]{2,}", " ", raw_text)
        raw_text = re.sub(r"\n{3,}", "\n\n", raw_text)

        cleaned_lines: list[str] = []

        for line in raw_text.splitlines():
            line = re.sub(r"[ \t]{2,}", " ", line).strip()

            if line:
                cleaned_lines.append(line)
            elif cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")

        while cleaned_lines and cleaned_lines[0] == "":
            cleaned_lines.pop(0)

        while cleaned_lines and cleaned_lines[-1] == "":
            cleaned_lines.pop()

        return "\n".join(cleaned_lines)


def make_html_readable(value: Any) -> str:
    """
    Converts an HTML field into readable plain text.
    """
    if value is None:
        return ""

    text = str(value)

    if not text.strip():
        return ""

    parser = HTMLToReadableTextParser()

    try:
        parser.feed(text)
        parser.close()

        return parser.get_clean_text()

    except Exception:
        fallback = re.sub(r"<[^>]+>", " ", text)
        fallback = html.unescape(fallback)

        return re.sub(r"\s+", " ", fallback).strip()


# ---------------------------------------------------------------------
# CSV-safe identifiers
# ---------------------------------------------------------------------
def make_note_id_token(note_id: int | str) -> str:
    """
    Makes the numeric Anki note ID safe for CSV, Excel, Google Sheets,
    and other spreadsheet/LLM round trips.

    Example:
        1788731234567

    becomes:
        NID-1788731234567

    Because this contains letters and a hyphen, it cannot be interpreted
    as a numeric value or turned into scientific notation.
    """
    return f"NID-{note_id}"


def build_feedback_key(apkg_filename: str, note_id: int | str) -> str:
    """
    Builds a stable text-safe key for matching a returned feedback row
    to the correct note.

    This key is based on:
        - Original APKG filename
        - Original internal Anki note ID

    Example output:
        FBK-7F4A11C9C79E8D6B6D62E5F9

    Use this column as the PRIMARY lookup key in your feedback importer.
    """
    identity = f"{apkg_filename}\x1f{note_id}"

    digest = hashlib.sha256(
        identity.encode("utf-8")
    ).hexdigest().upper()[:24]

    return f"FBK-{digest}"


# ---------------------------------------------------------------------
# ID_readable builder
# ---------------------------------------------------------------------
def build_id_readable(row: dict[str, str]) -> str:
    """
    Builds the ID_readable column.

    The original ID field content is preserved.

    If ID contains an opening bracket "[":
        - Everything before the first "[" is preserved.
        - The Question field and answer options are inserted after that.
        - "Answer: " is inserted immediately before the first "[".
        - Everything from "[" onward is preserved.
    """

    # Clean and preserve the entire original ID content.
    readable_id = make_html_readable(row.get("ID", "")).strip()

    # Use the actual input field called "Question".
    readable_question = make_html_readable(row.get("Question", "")).strip()

    # Build the lettered answer-option lines.
    readable_options: list[str] = []

    for index, option_field in enumerate(OPTION_FIELDS):
        option_value = make_html_readable(row.get(option_field, "")).strip()

        if option_value:
            option_letter = chr(ord("A") + index)
            readable_options.append(f"{option_letter}. {option_value}")

    options_text = "\n".join(readable_options)

    # Locate the first "[" in the readable ID content.
    first_bracket_position = readable_id.find("[")

    # If "[" is found, preserve all content before it and all content
    # from it onward. Insert Question/options/Answer between them.
    if first_bracket_position != -1:
        id_before_answer = readable_id[:first_bracket_position].rstrip()
        id_answer_section = readable_id[first_bracket_position:].lstrip()

        parts: list[str] = []

        # Preserve all previous ID content before the "[".
        if id_before_answer:
            parts.append(id_before_answer)

        # Insert the Question field.
        if readable_question:
            parts.append(readable_question)

        # Insert answer options.
        if options_text:
            parts.append(options_text)

        # Insert Answer: immediately before the original "[" section.
        if id_answer_section:
            parts.append(f"Answer: {id_answer_section}")

        return "\n\n".join(parts)

    # If no "[" exists in the ID field, preserve all of ID and still
    # append the Question and options in a readable format.
    parts_without_bracket: list[str] = []

    if readable_id:
        parts_without_bracket.append(readable_id)

    if readable_question:
        parts_without_bracket.append(readable_question)

    if options_text:
        parts_without_bracket.append(options_text)

    return "\n\n".join(parts_without_bracket)


# ---------------------------------------------------------------------
# APKG / Anki extraction helpers
# ---------------------------------------------------------------------
def normalize_field_name(name: str) -> str:
    """
    Allows matching variations such as:

        optionA
        Option A
        option_a
        OPTION A
    """
    return "".join(character.lower() for character in name if character.isalnum())


EXPECTED_FIELD_LOOKUP = {
    normalize_field_name(field_name): field_name
    for field_name in ANKI_FIELDS
}


def safe_text(value: Any) -> str:
    if value is None:
        return ""

    return str(value)


def get_collection_member_name(zip_file: zipfile.ZipFile) -> str:
    names = zip_file.namelist()

    if "collection.anki2" in names:
        return "collection.anki2"

    for name in names:
        if name.endswith("/collection.anki2"):
            return name

    raise ValueError(
        "This APKG does not contain collection.anki2. "
        "Export a legacy-compatible APKG from Anki and try again."
    )


def extract_collection_database(apkg_path: Path, temp_dir: Path) -> Path:
    with zipfile.ZipFile(apkg_path, "r") as zip_file:
        collection_member = get_collection_member_name(zip_file)
        destination = temp_dir / "collection.anki2"

        with zip_file.open(collection_member) as source:
            with destination.open("wb") as target:
                shutil.copyfileobj(source, target)

        return destination


def load_models_and_decks(
    connection: sqlite3.Connection,
) -> tuple[dict[str, Any], dict[str, Any]]:
    row = connection.execute(
        "SELECT models, decks FROM col LIMIT 1"
    ).fetchone()

    if row is None:
        return {}, {}

    models_json, decks_json = row

    try:
        models = json.loads(models_json) if models_json else {}
    except json.JSONDecodeError:
        models = {}

    try:
        decks = json.loads(decks_json) if decks_json else {}
    except json.JSONDecodeError:
        decks = {}

    return models, decks


def field_names_for_model(models: dict[str, Any], model_id: int) -> list[str]:
    model = models.get(str(model_id))

    if not model:
        return []

    return [
        safe_text(field.get("name", ""))
        for field in model.get("flds", [])
    ]


def model_name_for_model(models: dict[str, Any], model_id: int) -> str:
    model = models.get(str(model_id), {})

    return safe_text(model.get("name", ""))


def deck_name_for_note(
    connection: sqlite3.Connection,
    decks: dict[str, Any],
    note_id: int,
) -> str:
    deck_ids = connection.execute(
        """
        SELECT DISTINCT did
        FROM cards
        WHERE nid = ?
        ORDER BY did
        """,
        (note_id,),
    ).fetchall()

    deck_names: list[str] = []

    for (deck_id,) in deck_ids:
        deck = decks.get(str(deck_id), {})
        deck_name = safe_text(deck.get("name", ""))

        if deck_name and deck_name not in deck_names:
            deck_names.append(deck_name)

    return "; ".join(deck_names)


def build_note_row(
    *,
    apkg_path: Path,
    connection: sqlite3.Connection,
    models: dict[str, Any],
    decks: dict[str, Any],
    note_id: int,
    model_id: int,
    tags: str,
    fields_raw: str,
) -> dict[str, str]:
    row = {
        column: ""
        for column in OUTPUT_FIELDS
    }

    # -----------------------------------------------------------------
    # Metadata fields
    # -----------------------------------------------------------------
    # Feedback Key should be used as the primary lookup key when
    # importing Poe feedback back into APKG files.
    row["Feedback Key"] = build_feedback_key(
        apkg_filename=apkg_path.name,
        note_id=note_id,
    )

    row["APKG Title"] = apkg_path.stem
    row["Source APKG File"] = apkg_path.name
    row["Deck Name"] = deck_name_for_note(connection, decks, note_id)

    # Never export the raw numeric note ID by itself.
    # The NID- prefix prevents scientific notation and rounding.
    row["Note ID"] = make_note_id_token(note_id)

    row["Note Type"] = model_name_for_model(models, model_id)

    # Anki stores individual note fields using ASCII Unit Separator (0x1F).
    anki_field_names = field_names_for_model(models, model_id)
    anki_field_values = safe_text(fields_raw).split("\x1f")

    # Match Anki fields with the standardized CSV columns.
    for source_name, source_value in zip(anki_field_names, anki_field_values):
        normalized_name = normalize_field_name(source_name)
        output_name = EXPECTED_FIELD_LOOKUP.get(normalized_name)

        if output_name:
            row[output_name] = safe_text(source_value)

    # If there is no Tags field, use Anki's note tags.
    if not row["Tags"].strip():
        row["Tags"] = safe_text(tags).strip()

    # Create the final readable ID content.
    row["ID_readable"] = build_id_readable(row)

    return row


def extract_rows_from_apkg(apkg_path: Path) -> list[dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix="apkg_csv_") as temporary_folder:
        temp_dir = Path(temporary_folder)

        database_path = extract_collection_database(
            apkg_path=apkg_path,
            temp_dir=temp_dir,
        )

        connection = sqlite3.connect(database_path)

        try:
            models, decks = load_models_and_decks(connection)

            notes = connection.execute(
                """
                SELECT id, mid, tags, flds
                FROM notes
                ORDER BY id
                """
            ).fetchall()

            rows: list[dict[str, str]] = []

            for note_id, model_id, tags, fields_raw in notes:
                row = build_note_row(
                    apkg_path=apkg_path,
                    connection=connection,
                    models=models,
                    decks=decks,
                    note_id=note_id,
                    model_id=model_id,
                    tags=tags,
                    fields_raw=fields_raw,
                )

                rows.append(row)

            return rows

        finally:
            connection.close()


# ============================================================
# POE API (from poe_csv_reviewer_gui.py)
# ============================================================

POE_CHAT_COMPLETIONS_URL = "https://api.poe.com/v1/chat/completions"
POE_MODELS_URL = "https://api.poe.com/v1/models"

DEFAULT_MODELS = [
    # OpenAI
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.4-nano",
    "gpt-5.4-pro",
    "gpt-5.3-codex",
    "gpt-5.2",
    "gpt-5.2-pro",
    "gpt-5",
    "gpt-5-mini",
    "gpt-5-nano",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4.1-nano",
    "gpt-4o",
    "gpt-4o-mini",
    "o4-mini",
    "o3",
    "o3-mini",
    "o3-pro",

    # Anthropic
    "claude-opus-4.8",
    "claude-opus-4.7",
    "claude-opus-4.6",
    "claude-sonnet-4.6",
    "claude-sonnet-4.5",
    "claude-haiku-4.5",

    # Google
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-pro",
    "gemini-3.1-flash-lite",
    "gemini-3-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",

    # xAI
    "grok-4.6",
    "grok-4.5",
    "grok-4.3",
    "grok-4.20-multi-agent",

    # Other models
    "kimi-k3",
    "kimi-k3-el",
    "deepseek-v4-pro",
    "deepseek-v4-flash",
    "deepseek-v3.2",
    "deepseek-v3",
    "deepseek-v3.1",
    "qwen3.8-max-el",
    "qwen3.8-flash-el",
    "qwen3.7-max-el",
    "qwen3.7-flash-el",
    "glm-5.3-el",
    "glm-5.3-flash-el",
    "minimax-m3",
    "minimax-m2.7",
    "muse-glimmer-30b-el",
    "gemma-4-31b",
    "gemma-4-26b-a4b-el",
]

DEFAULT_PROMPT = """You are reviewing a medical multiple-choice question and its proposed answer.

Using the question below, determine whether the proposed answer is correct.

Your response MUST begin with exactly one of these words:

Agree

or

Disagree

After that first word, explain:

1. Why the proposed answer is correct or incorrect.
2. How to solve the question step by step.
3. The key clinical and scientific background needed to understand it.
4. Why important alternative diagnoses or answer choices are less likely.

Write for a pre-clerk medical student: clear, educational, clinically accurate, and not overly advanced.

Question and proposed answer:
{ID_READABLE}
"""


# ============================================================
# CACHE DATABASE
# ============================================================

def cache_path_for_output_file(output_csv_path: Path) -> Path:
    """Place SQLite cache beside the output CSV."""
    return output_csv_path.with_suffix(".poe_cache.sqlite3")


def open_cache_database(cache_path: Path) -> sqlite3.Connection:
    """Open or create the local cache database."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(cache_path)

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS poe_response_cache (
            cache_key TEXT PRIMARY KEY,
            model_name TEXT NOT NULL,
            prompt_template TEXT NOT NULL,
            id_readable TEXT NOT NULL,
            response_text TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    connection.commit()
    return connection


def create_cache_key(
    model_name: str,
    prompt_template: str,
    id_readable: str,
) -> str:
    """Create a stable cache key for one question/model/prompt."""
    text_to_hash = (
        f"MODEL:\n{model_name}\n\n"
        f"PROMPT:\n{prompt_template}\n\n"
        f"ID_READABLE:\n{id_readable}"
    )

    return hashlib.sha256(
        text_to_hash.encode("utf-8")
    ).hexdigest()


def get_cached_response(
    connection: sqlite3.Connection,
    cache_key: str,
) -> str | None:
    """Return a previously successful response, if it exists."""
    row = connection.execute(
        """
        SELECT response_text
        FROM poe_response_cache
        WHERE cache_key = ?
        """,
        (cache_key,),
    ).fetchone()

    return None if row is None else str(row[0])


def save_cached_response(
    connection: sqlite3.Connection,
    cache_key: str,
    model_name: str,
    prompt_template: str,
    id_readable: str,
    response_text: str,
) -> None:
    """Save one successful response immediately."""
    connection.execute(
        """
        INSERT OR REPLACE INTO poe_response_cache (
            cache_key,
            model_name,
            prompt_template,
            id_readable,
            response_text
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            cache_key,
            model_name,
            prompt_template,
            id_readable,
            response_text,
        ),
    )

    connection.commit()


def response_starts_with_disagree(response_text: str) -> bool:
    """
    Return True only when the first meaningful word is 'Disagree'.

    This accepts:
        Disagree
        disagree
        DISAGREE:
        Disagree -

    It does NOT include failed responses or responses where the word
    appears later in the explanation.
    """
    cleaned_text = response_text.lstrip("\ufeff \t\r\n")

    first_word_match = re.match(
        r"^([A-Za-z]+)",
        cleaned_text,
    )

    if not first_word_match:
        return False

    return first_word_match.group(1).casefold() == "disagree"


# ============================================================
# POE API HELPERS
# ============================================================

def useful_error_message(response_body: str) -> str:
    """Extract a readable error message from a Poe API response."""
    try:
        data = json.loads(response_body)

        if isinstance(data, dict):
            error_value = data.get("error")

            if isinstance(error_value, dict):
                message = error_value.get("message")

                if message:
                    return str(message)

            if isinstance(error_value, str):
                return error_value

            if data.get("message"):
                return str(data["message"])

    except json.JSONDecodeError:
        pass

    return response_body.strip()[:700] or "Unknown API error."


def extract_text_content(content: Any) -> str:
    """Convert normal or list-form API message content into plain text."""
    if isinstance(content, str):
        return content.strip()

    if isinstance(content, list):
        pieces: list[str] = []

        for piece in content:
            if isinstance(piece, dict):
                text = piece.get("text", "")

                if text:
                    pieces.append(str(text))

            elif piece is not None:
                pieces.append(str(piece))

        return "".join(pieces).strip()

    if content is None:
        return ""

    return str(content).strip()


def poe_chat_completion(
    api_key: str,
    model_name: str,
    prompt: str,
    timeout_seconds: int = 120,
    max_retries: int = 4,
) -> str:
    """
    Send one request to Poe.

    Retries common temporary issues such as rate limits, server
    errors, and connection interruptions.
    """
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "user",
                "content": prompt,
            }
        ],
        "temperature": 0.2,
        "max_tokens": 1600,
        "stream": False,
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    retryable_status_codes = {
        408,
        409,
        425,
        429,
        500,
        502,
        503,
        504,
    }

    last_error = "Unknown API error."

    for attempt_number in range(1, max_retries + 1):
        try:
            response = requests.post(
                POE_CHAT_COMPLETIONS_URL,
                headers=headers,
                json=payload,
                timeout=(20, timeout_seconds),
            )

            if response.status_code >= 400:
                last_error = (
                    f"HTTP {response.status_code}: "
                    f"{useful_error_message(response.text)}"
                )

                if (
                    response.status_code not in retryable_status_codes
                    or attempt_number == max_retries
                ):
                    raise RuntimeError(last_error)

                time.sleep(min(2 ** attempt_number, 15))
                continue

            try:
                data = response.json()
            except ValueError as error:
                last_error = (
                    "Poe returned invalid JSON: "
                    f"{response.text[:500]}"
                )

                if attempt_number == max_retries:
                    raise RuntimeError(last_error) from error

                time.sleep(min(2 ** attempt_number, 15))
                continue

            choices = data.get("choices", [])

            if not choices:
                raise RuntimeError(
                    "Poe returned a successful response but no choices."
                )

            first_choice = choices[0]

            if not isinstance(first_choice, dict):
                raise RuntimeError(
                    "Poe returned an invalid choice format."
                )

            message = first_choice.get("message", {})

            if not isinstance(message, dict):
                raise RuntimeError(
                    "Poe returned an invalid message format."
                )

            content = extract_text_content(message.get("content", ""))

            if not content:
                raise RuntimeError("Poe returned an empty answer.")

            return content

        except requests.exceptions.SSLError as error:
            last_error = (
                "SSL certificate error while connecting to Poe. "
                "Try running:\n\n"
                "python -m pip install --upgrade requests certifi\n\n"
                f"Technical detail: {error}"
            )

            if attempt_number == max_retries:
                raise RuntimeError(last_error) from error

        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as error:
            last_error = f"Network or timeout error: {error}"

            if attempt_number == max_retries:
                raise RuntimeError(last_error) from error

        except requests.exceptions.RequestException as error:
            last_error = f"HTTP request error: {error}"

            if attempt_number == max_retries:
                raise RuntimeError(last_error) from error

        time.sleep(min(2 ** attempt_number, 15))

    raise RuntimeError(last_error)


def get_poe_models(api_key: str) -> list[str]:
    """Retrieve currently available Poe models."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }

    try:
        response = requests.get(
            POE_MODELS_URL,
            headers=headers,
            timeout=(20, 45),
        )

    except requests.exceptions.SSLError as error:
        raise RuntimeError(
            "SSL certificate error while connecting to Poe. "
            "Try running:\n\n"
            "python -m pip install --upgrade requests certifi\n\n"
            f"Technical detail: {error}"
        ) from error

    except requests.exceptions.RequestException as error:
        raise RuntimeError(
            f"Network error while loading Poe models: {error}"
        ) from error

    if response.status_code >= 400:
        raise RuntimeError(
            f"HTTP {response.status_code}: "
            f"{useful_error_message(response.text)}"
        )

    try:
        data = response.json()
    except ValueError as error:
        raise RuntimeError(
            "Poe returned invalid JSON while loading models."
        ) from error

    model_data = data.get("data", [])
    models: list[str] = []

    for item in model_data:
        if isinstance(item, dict):
            model_id = item.get("id")

            if model_id:
                models.append(str(model_id))

        elif isinstance(item, str):
            models.append(item)

    models = sorted(set(models), key=str.lower)

    if not models:
        raise RuntimeError(
            "Poe returned no models. Check the API key and account access."
        )

    return models


# ============================================================
# QUESTION PROCESSING HELPERS
# ============================================================

def create_final_prompt(
    prompt_template: str,
    id_readable: str,
) -> str:
    """Insert the current question into the saved prompt."""
    return prompt_template.replace("{ID_READABLE}", id_readable)


def process_one_question(
    api_key: str,
    model_name: str,
    prompt_template: str,
    id_readable: str,
) -> str:
    """Process one unique question through Poe."""
    final_prompt = create_final_prompt(prompt_template, id_readable)

    return poe_chat_completion(
        api_key=api_key,
        model_name=model_name,
        prompt=final_prompt,
    )



# ============================================================
# APKG LLM FEEDBACK BUILDER (from apkg_llm_feedback_builder.py)
# ============================================================

# ============================================================
# LLM FEEDBACK SETTINGS
# ============================================================

LLM_FEEDBACK_FIELD_NAME = "LLM_feedback"
LLM_FEEDBACK_TAG = "LLM_feedback"
LLM_FEEDBACK_DECK_SUFFIX = " LLM_feedback"
LLM_FEEDBACK_MODEL_SUFFIX = " LLM_feedback"
LLM_FEEDBACK_TEMPLATE_MARKER = "llm-feedback-section"


# The copied note type must get the SAME id in every output APKG and on
# every run. Anki matches note types on import by id, so a fresh random
# id per package made each imported deck add another
# "<name> LLM_feedback" note type. The id is derived from the original
# note type's id, so every deck built from e.g. "MC Calgary" shares one
# "MC Calgary LLM_feedback" note type.
LLM_FEEDBACK_MODEL_ID_NAMESPACE = "anki-poe-pipeline/llm-feedback-note-type/v1"


def stable_llm_feedback_guid(original_guid: str, original_note_id: int) -> str:
    """
    A GUID that differs from the original note's (so the copy never
    overwrites your original card) but is the same on every run, so
    re-importing a rebuilt deck updates the LLM_feedback notes instead of
    adding duplicates.
    """
    source = original_guid or f"nid:{original_note_id}"
    return "llmfb-" + hashlib.sha256(
        f"{LLM_FEEDBACK_MODEL_ID_NAMESPACE}:guid:{source}".encode("utf-8")
    ).hexdigest()[:20]


def stable_llm_feedback_model_id(original_model_id: int) -> int:
    digest = hashlib.sha256(
        f"{LLM_FEEDBACK_MODEL_ID_NAMESPACE}:{original_model_id}".encode("utf-8")
    ).hexdigest()

    # Keep it in the same millisecond-timestamp range Anki itself uses.
    return 1_000_000_000_000 + int(digest[:15], 16) % 1_000_000_000_000


def clone_json_value(value: Any) -> Any:
    """Create a deep JSON-compatible copy."""
    return json.loads(
        json.dumps(
            value,
            ensure_ascii=False,
        )
    )


class FreshIdFactory:
    """
    Generate fresh Anki-style numeric IDs.

    IDs are based on the current Unix time in milliseconds and increase
    one-by-one. Before modifying an APKG, the factory is moved above the
    largest existing ID found in that package.

    One factory is used for the whole program run, so output APKG files
    created during the same run receive different IDs.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

        # Small random offset reduces the chance of collision if the
        # tool is launched twice in the exact same millisecond.
        self._next_id = (
            int(time.time() * 1000)
            + secrets.randbelow(1000)
        )

    def reserve_after(self, existing_id: int) -> None:
        """Ensure future generated IDs are larger than existing_id."""
        with self._lock:
            self._next_id = max(
                self._next_id,
                int(existing_id) + 1,
            )

    def new_id(self) -> int:
        """Return a new numeric ID."""
        with self._lock:
            result = self._next_id
            self._next_id += 1

        return result


def output_apkg_path(
    source_apkg_path: Path,
    output_folder: Path,
) -> Path:
    """
    Example:
        original.apkg -> original_LLM_feedback.apkg
    """
    return output_folder / (
        f"{source_apkg_path.stem}_LLM_feedback.apkg"
    )


def extract_apkg_to_folder(
    apkg_path: Path,
    extraction_folder: Path,
) -> None:
    """Extract the original APKG package without changing media."""
    try:
        with zipfile.ZipFile(
            apkg_path,
            "r",
        ) as zip_file:
            zip_file.extractall(extraction_folder)

    except zipfile.BadZipFile as error:
        raise ValueError(
            f"{apkg_path.name} is not a valid APKG/ZIP file."
        ) from error


def find_collection_database(
    extracted_folder: Path,
) -> Path:
    """
    Locate collection.anki2 inside extracted APKG content.

    This program intentionally requires collection.anki2 because it
    modifies the legacy Anki col.models and col.decks JSON structures.
    """
    possible_databases = list(
        extracted_folder.rglob("collection.anki2")
    )

    if possible_databases:
        return possible_databases[0]

    if list(
        extracted_folder.rglob("collection.anki21")
    ):
        raise ValueError(
            "This APKG uses collection.anki21 rather than "
            "collection.anki2.\n\n"
            "Please export the deck from Anki in a legacy-compatible "
            "format containing collection.anki2, then run this tool "
            "again."
        )

    raise ValueError(
        "Could not find collection.anki2 inside this APKG."
    )


def rebuild_apkg_from_folder(
    extracted_folder: Path,
    output_path: Path,
) -> None:
    """Repackage all original APKG contents into a new APKG file."""
    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_output = output_path.with_suffix(
        ".temporary.apkg"
    )

    if temporary_output.exists():
        temporary_output.unlink()

    with zipfile.ZipFile(
        temporary_output,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as zip_file:
        for file_path in sorted(
            extracted_folder.rglob("*"),
            key=lambda item: str(item).lower(),
        ):
            if file_path.is_file():
                archive_name = file_path.relative_to(
                    extracted_folder
                ).as_posix()

                zip_file.write(
                    file_path,
                    arcname=archive_name,
                )

    temporary_output.replace(output_path)


# ============================================================
# ANKI DATABASE HELPERS
# ============================================================

def load_models(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    """Load legacy Anki models JSON from the col table."""
    row = connection.execute(
        "SELECT models FROM col LIMIT 1"
    ).fetchone()

    if row is None:
        raise ValueError(
            "The Anki collection has no col table data."
        )

    try:
        models = json.loads(row[0])

    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError(
            "Could not read Anki note models from collection.anki2."
        ) from error

    if not isinstance(models, dict):
        raise ValueError(
            "The Anki models data is invalid."
        )

    return models


def save_models(
    connection: sqlite3.Connection,
    models: dict[str, Any],
) -> None:
    """Save modified models JSON back to the Anki collection."""
    serialized_models = json.dumps(
        models,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    connection.execute(
        "UPDATE col SET models = ?",
        (serialized_models,),
    )


def load_decks(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    """Load legacy Anki decks JSON from the col table."""
    row = connection.execute(
        "SELECT decks FROM col LIMIT 1"
    ).fetchone()

    if row is None:
        raise ValueError(
            "The Anki collection has no col table data."
        )

    try:
        decks = json.loads(row[0])

    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError(
            "Could not read Anki deck information from "
            "collection.anki2."
        ) from error

    if not isinstance(decks, dict):
        raise ValueError(
            "The Anki decks data is invalid."
        )

    return decks


def save_decks(
    connection: sqlite3.Connection,
    decks: dict[str, Any],
) -> None:
    """Save modified decks JSON back to the Anki collection."""
    serialized_decks = json.dumps(
        decks,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    connection.execute(
        "UPDATE col SET decks = ?",
        (serialized_decks,),
    )


def get_model_field_names(
    model: dict[str, Any],
) -> list[str]:
    """Return Anki field names in field order."""
    fields = model.get("flds", [])

    if not isinstance(fields, list):
        return []

    field_names: list[str] = []

    for field in fields:
        if isinstance(field, dict):
            field_names.append(
                safe_text(field.get("name", ""))
            )

    return field_names


def find_field_index(
    field_names: list[str],
    desired_field_name: str,
) -> int | None:
    """Case-insensitive field name lookup."""
    desired = desired_field_name.casefold()

    for index, field_name in enumerate(field_names):
        if field_name.casefold() == desired:
            return index

    return None


def create_llm_feedback_field_definition(
    field_order: int,
) -> dict[str, Any]:
    """Create an Anki field definition."""
    return {
        "name": LLM_FEEDBACK_FIELD_NAME,
        "ord": field_order,
        "sticky": False,
        "rtl": False,
        "font": "Arial",
        "size": 20,
        "media": [],
    }


def add_llm_feedback_css(
    model: dict[str, Any],
) -> None:
    """
    Add CSS for the LLM feedback display.

    The feedback section is deliberately black with white text,
    including in Anki's normal/light mode.
    """
    css = safe_text(model.get("css", ""))

    if LLM_FEEDBACK_TEMPLATE_MARKER in css:
        return

    css_addition = f"""

/* {LLM_FEEDBACK_TEMPLATE_MARKER} */
.llm-feedback-section {{
    margin-top: 20px;
    padding: 16px;
    border-radius: 8px;
    border: 1px solid #6b7280;
    background-color: #000000;
    color: #ffffff;
    line-height: 1.55;
    text-align: left;
    white-space: normal;
}}

.llm-feedback-section h3 {{
    margin-top: 0;
    margin-bottom: 10px;
    color: #ffffff;
    font-size: 1.15em;
}}

.llm-feedback-section div,
.llm-feedback-section span,
.llm-feedback-section p,
.llm-feedback-section li,
.llm-feedback-section strong,
.llm-feedback-section em {{
    color: #ffffff;
}}

.nightMode .llm-feedback-section {{
    background-color: #000000;
    border-color: #9ca3af;
    color: #ffffff;
}}

.nightMode .llm-feedback-section h3 {{
    color: #ffffff;
}}
"""

    model["css"] = css + css_addition


def llm_feedback_template_html() -> str:
    """HTML inserted into Anki's answer template."""
    field = LLM_FEEDBACK_FIELD_NAME

    return (
        f"<!-- {LLM_FEEDBACK_TEMPLATE_MARKER} -->\n"
        + "{{#"
        + field
        + "}}\n"
        + '<div class="llm-feedback-section">\n'
        + "    <h3>LLM Feedback</h3>\n"
        + "    <div>{{"
        + field
        + "}}</div>\n"
        + "</div>\n"
        + "{{/"
        + field
        + "}}\n"
    )


def add_llm_feedback_to_templates(
    model: dict[str, Any],
) -> None:
    """
    Add LLM feedback display to each card template's back side.

    If {{Feedback}} is found, add the LLM section directly below it.
    Otherwise, append it to the end of the back template.
    """
    templates = model.get("tmpls", [])

    if not isinstance(templates, list):
        return

    section_html = llm_feedback_template_html()

    feedback_placeholder_pattern = re.compile(
        r"{{\s*Feedback\s*}}",
        flags=re.IGNORECASE,
    )

    for template in templates:
        if not isinstance(template, dict):
            continue

        answer_format = safe_text(
            template.get("afmt", "")
        )

        if LLM_FEEDBACK_TEMPLATE_MARKER in answer_format:
            continue

        feedback_match = feedback_placeholder_pattern.search(
            answer_format
        )

        if feedback_match:
            insertion_position = feedback_match.end()

            template["afmt"] = (
                answer_format[:insertion_position]
                + section_html
                + answer_format[insertion_position:]
            )

        else:
            template["afmt"] = (
                answer_format
                + "\n"
                + section_html
            )


# The MC Calgary card template keeps "Disable Blur" / "Enable
# Multi-Answer" in the review window's localStorage. Anki desktop serves
# cards from a local address whose port changes every time Anki starts,
# and localStorage is tied to that address, so the choice is forgotten on
# restart. Baking the default into the copied note type makes it stick
# on every launch and every device. Set to None to leave a toggle as-is.
TEMPLATE_TOGGLE_DEFAULTS: dict[str, bool | None] = {
    "ToggleBlur": True,   # True = blur disabled by default
    "ToggleMC": None,
}


def apply_saved_toggle_defaults(model: dict[str, Any]) -> None:
    templates = model.get("tmpls", [])

    if not isinstance(templates, list):
        return

    for template in templates:
        if not isinstance(template, dict):
            continue

        for key, default in TEMPLATE_TOGGLE_DEFAULTS.items():
            if default is None:
                continue

            for side in ("qfmt", "afmt"):
                template[side] = re.sub(
                    r"loadSetting\(\s*(['\"])" + re.escape(key)
                    + r"\1\s*,\s*(?:true|false)\s*\)",
                    f"loadSetting('{key}', {'true' if default else 'false'})",
                    safe_text(template.get(side, "")),
                )


def ensure_model_has_llm_feedback_field(
    model: dict[str, Any],
) -> tuple[int, bool]:
    """
    Ensure the model has LLM_feedback.

    Returns:
        field_index,
        field_was_added
    """
    field_names = get_model_field_names(model)

    existing_index = find_field_index(
        field_names,
        LLM_FEEDBACK_FIELD_NAME,
    )

    if existing_index is not None:
        add_llm_feedback_css(model)
        add_llm_feedback_to_templates(model)
        return existing_index, False

    fields = model.get("flds", [])

    if not isinstance(fields, list):
        fields = []
        model["flds"] = fields

    new_field_index = len(fields)

    fields.append(
        create_llm_feedback_field_definition(
            field_order=new_field_index
        )
    )

    add_llm_feedback_css(model)
    add_llm_feedback_to_templates(model)

    return new_field_index, True


_MD_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_MD_HR = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_MD_BULLET = re.compile(r"^(\s*)[-*+•]\s+(.*)$")
_MD_ORDERED = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_MD_TABLE_SEPARATOR = re.compile(
    r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$|^\s*\|\s*:?-+:?\s*\|\s*$"
)

TABLE_STYLE = "border-collapse:collapse;margin:8px 0;width:100%"
TABLE_CELL_STYLE = "border:1px solid #6b7280;padding:4px 8px;vertical-align:top"
TABLE_HEADER_STYLE = TABLE_CELL_STYLE + ";background-color:#1f2937;font-weight:bold"


def split_table_row(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    cells = re.split(r"(?<!\\)\|", row)
    return [cell.strip().replace("\\|", "|") for cell in cells]


def markdown_table_to_html(header: str, separator: str, rows: list[str]) -> str:
    """Turn one Markdown pipe table (already HTML-escaped) into an HTML table."""
    aligns: list[str] = []
    for cell in split_table_row(separator):
        if cell.startswith(":") and cell.endswith(":"):
            aligns.append("center")
        elif cell.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")

    header_cells = split_table_row(header)
    body_cells = [split_table_row(row) for row in rows]
    width = max([len(header_cells)] + [len(cells) for cells in body_cells])

    def render(cells: list[str], tag: str, style: str) -> str:
        cells = (cells + [""] * width)[:width]
        return "<tr>" + "".join(
            f'<{tag} style="{style};text-align:'
            f'{aligns[i] if i < len(aligns) else "left"}">'
            f"{markdown_inline_to_html(cell)}</{tag}>"
            for i, cell in enumerate(cells)
        ) + "</tr>"

    body = "".join(render(cells, "td", TABLE_CELL_STYLE) for cells in body_cells)
    return (
        f'<table style="{TABLE_STYLE}">'
        f"<thead>{render(header_cells, 'th', TABLE_HEADER_STYLE)}</thead>"
        f"<tbody>{body}</tbody></table>"
    )


def markdown_inline_to_html(text: str) -> str:
    """Bold, italics and inline code for one already-escaped line."""
    code_spans: list[str] = []

    def keep_code(match: re.Match) -> str:
        code_spans.append(f"<code>{match.group(1)}</code>")
        return f"\x00{len(code_spans) - 1}\x00"

    text = re.sub(r"`([^`]+)`", keep_code, text)
    text = re.sub(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", r"<b><i>\1</i></b>", text)
    text = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<b>\1</b>", text)
    # Any ** left over has no partner (usually an answer cut off mid-word).
    text = text.replace("**", "")
    text = re.sub(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)", r"<i>\1</i>", text)

    return re.sub(
        r"\x00(\d+)\x00", lambda match: code_spans[int(match.group(1))], text
    )


def text_to_anki_html(text: str) -> str:
    """
    Convert a Poe answer (usually Markdown) into HTML for an Anki field.

    The text is HTML-escaped first so Poe output cannot break the card,
    then the common Markdown the models produce is turned into real
    formatting: **bold**, *italics*, # headings, bullet and numbered
    lists (including nested ones), --- rules and paragraph breaks.
    Anything else stays as plain text with its line breaks.
    """
    lines = (
        html.escape(text.strip()).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    )

    output: list[str] = []
    # Open lists as (indent, tag); an <li> stays open until its next
    # sibling or the end of its list so nested lists sit inside it.
    open_lists: list[tuple[int, str]] = []
    pending_break = False

    def close_lists(to_depth: int = 0) -> None:
        while len(open_lists) > to_depth:
            _indent, tag = open_lists.pop()
            output.append(f"</li></{tag}>")

    index = 0
    while index < len(lines):
        raw_line = lines[index]
        index += 1
        line = raw_line.rstrip()

        # A pipe table: a row with | followed by a --- separator row.
        if (
            "|" in line
            and index < len(lines)
            and _MD_TABLE_SEPARATOR.match(lines[index])
        ):
            separator = lines[index]
            index += 1
            rows: list[str] = []
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(lines[index])
                index += 1

            close_lists()
            if output and not output[-1].endswith(("<hr>", "</ul>", "</ol>", "</div>", "</table>")):
                output.append("<br>")
            output.append(markdown_table_to_html(line, separator, rows))
            pending_break = False
            continue

        if not line.strip():
            pending_break = True
            continue

        bullet = _MD_BULLET.match(line)
        ordered = None if bullet else _MD_ORDERED.match(line)

        if (bullet or ordered) and not _MD_HR.match(line):
            if bullet:
                indent, tag, item = len(bullet.group(1).expandtabs(4)), "ul", bullet.group(2)
            else:
                indent, tag, item = len(ordered.group(1).expandtabs(4)), "ol", ordered.group(3)

            while open_lists and open_lists[-1][0] > indent:
                close_lists(len(open_lists) - 1)

            if open_lists and open_lists[-1][0] == indent and open_lists[-1][1] != tag:
                close_lists(len(open_lists) - 1)

            if open_lists and open_lists[-1][0] == indent:
                output.append("</li><li>")
            else:
                if not open_lists and output and pending_break:
                    output.append("<br>")
                start = ""
                if ordered and ordered.group(2) != "1":
                    start = f' start="{int(ordered.group(2))}"'
                output.append(f"<{tag}{start}><li>")
                open_lists.append((indent, tag))

            output.append(markdown_inline_to_html(item))
            pending_break = False
            continue

        # A line indented under a list item continues that item.
        if open_lists and raw_line[:1].isspace() and not pending_break:
            output.append("<br>" + markdown_inline_to_html(line.strip()))
            continue

        close_lists()

        if _MD_HR.match(line):
            output.append("<hr>")
            pending_break = False
            continue

        heading = _MD_HEADING.match(line.strip())
        if output and not output[-1].endswith(("<hr>", "</ul>", "</ol>", "</div>", "</table>")):
            output.append("<br><br>" if pending_break or heading else "<br>")
        pending_break = False

        if heading:
            level = len(heading.group(1))
            size = {1: "1.25em", 2: "1.15em", 3: "1.05em"}.get(level, "1em")
            output.append(
                f'<div style="font-weight:bold;font-size:{size};margin-top:6px">'
                f"{markdown_inline_to_html(heading.group(2))}</div>"
            )
        else:
            output.append(markdown_inline_to_html(line.strip()))

    close_lists()
    return "".join(output)


def ensure_field_count(
    field_values: list[str],
    required_count: int,
) -> list[str]:
    """Ensure a note has enough field slots for its model."""
    values = list(field_values)

    while len(values) < required_count:
        values.append("")

    return values


def add_llm_feedback_tag(
    existing_tags: str,
) -> str:
    """Add the LLM_feedback tag to a note."""
    tags = safe_text(existing_tags).strip().split()

    tag_already_exists = any(
        tag.casefold() == LLM_FEEDBACK_TAG.casefold()
        for tag in tags
    )

    if not tag_already_exists:
        tags.append(LLM_FEEDBACK_TAG)

    return " " + " ".join(tags) + " "


# ============================================================
# DECK / NOTE TYPE COPYING
# ============================================================

def deck_name_with_llm_feedback(
    deck_name: str,
) -> str:
    """
    Add LLM_feedback to every level of a hierarchical deck name.

    Example:
        Biology::Chapter 1
    becomes:
        Biology LLM_feedback::Chapter 1 LLM_feedback
    """
    deck_name = safe_text(deck_name).strip()

    if not deck_name:
        return deck_name

    parts = deck_name.split("::")
    renamed_parts: list[str] = []

    for part in parts:
        cleaned_part = part.strip()

        if cleaned_part.casefold().endswith(
            LLM_FEEDBACK_DECK_SUFFIX.casefold()
        ):
            renamed_parts.append(cleaned_part)

        else:
            renamed_parts.append(
                cleaned_part + LLM_FEEDBACK_DECK_SUFFIX
            )

    return "::".join(renamed_parts)


def model_name_with_llm_feedback(
    model_name: str,
) -> str:
    """Give copied note types a separate name."""
    model_name = safe_text(model_name).strip()

    if not model_name:
        model_name = "Unnamed Note Type"

    if model_name.casefold().endswith(
        LLM_FEEDBACK_MODEL_SUFFIX.casefold()
    ):
        return model_name

    return model_name + LLM_FEEDBACK_MODEL_SUFFIX


def maximum_existing_id(
    connection: sqlite3.Connection,
    models: dict[str, Any],
    decks: dict[str, Any],
) -> int:
    """
    Find the largest existing numeric ID in the package.

    New IDs are generated above this number, which prevents collisions
    inside the output APKG itself.
    """
    maximum_id = 0

    for table_name in [
        "notes",
        "cards",
        "revlog",
    ]:
        row = connection.execute(
            f"SELECT MAX(id) FROM {table_name}"
        ).fetchone()

        if row and row[0] is not None:
            maximum_id = max(
                maximum_id,
                int(row[0]),
            )

    for object_id in list(models.keys()) + list(decks.keys()):
        try:
            maximum_id = max(
                maximum_id,
                int(object_id),
            )

        except (TypeError, ValueError):
            pass

    return maximum_id


def copy_models_with_new_ids(
    models: dict[str, Any],
    feedback_model_ids: set[int],
    fresh_ids: FreshIdFactory,
) -> tuple[
    dict[str, Any],
    dict[int, int],
    dict[int, tuple[int, bool, int]],
]:
    """
    Create separate copied note types.

    Returns:
        copied_models,
        old_model_id -> new_model_id,
        old_model_id -> (
            feedback_field_index,
            field_was_added,
            total_field_count,
        )
    """
    copied_models: dict[str, Any] = {}
    model_id_map: dict[int, int] = {}
    feedback_model_info: dict[
        int,
        tuple[int, bool, int],
    ] = {}

    used_model_names: set[str] = set()

    for old_model_id_text, original_model in models.items():
        if not isinstance(original_model, dict):
            continue

        try:
            old_model_id = int(old_model_id_text)

        except ValueError:
            continue

        copied_model = clone_json_value(original_model)

        new_model_id = stable_llm_feedback_model_id(old_model_id)

        if str(new_model_id) in models:
            raise ValueError(
                f"Note type id {new_model_id} already exists in this APKG; "
                "cannot create the LLM_feedback copy of "
                f"'{safe_text(original_model.get('name', ''))}'."
            )
        model_id_map[old_model_id] = new_model_id

        desired_name = model_name_with_llm_feedback(
            safe_text(copied_model.get("name", ""))
        )

        unique_name = desired_name
        counter = 2

        while unique_name.casefold() in used_model_names:
            unique_name = (
                f"{desired_name} ({counter})"
            )
            counter += 1

        used_model_names.add(unique_name.casefold())

        copied_model["id"] = new_model_id
        copied_model["name"] = unique_name
        copied_model["mod"] = int(time.time())
        copied_model["usn"] = -1

        if old_model_id in feedback_model_ids:
            (
                field_index,
                field_was_added,
            ) = ensure_model_has_llm_feedback_field(
                copied_model
            )

            apply_saved_toggle_defaults(copied_model)

            total_field_count = len(
                get_model_field_names(copied_model)
            )

            feedback_model_info[old_model_id] = (
                field_index,
                field_was_added,
                total_field_count,
            )

        copied_models[str(new_model_id)] = copied_model

    return (
        copied_models,
        model_id_map,
        feedback_model_info,
    )


def copy_decks_with_new_ids(
    decks: dict[str, Any],
    fresh_ids: FreshIdFactory,
) -> tuple[dict[str, Any], dict[int, int], int]:
    """
    Create separate copied decks with fresh IDs and renamed titles.

    Returns:
        copied_decks,
        old_deck_id -> new_deck_id,
        count_of_renamed_decks
    """
    copied_decks: dict[str, Any] = {}
    deck_id_map: dict[int, int] = {}
    renamed_count = 0
    used_deck_names: set[str] = set()

    for old_deck_id_text, original_deck in decks.items():
        if not isinstance(original_deck, dict):
            continue

        try:
            old_deck_id = int(old_deck_id_text)

        except ValueError:
            continue

        copied_deck = clone_json_value(original_deck)

        new_deck_id = fresh_ids.new_id()
        deck_id_map[old_deck_id] = new_deck_id

        original_name = safe_text(
            copied_deck.get("name", "")
        ).strip()

        desired_name = deck_name_with_llm_feedback(
            original_name
        )

        unique_name = desired_name
        counter = 2

        while unique_name.casefold() in used_deck_names:
            unique_name = (
                f"{desired_name} ({counter})"
            )
            counter += 1

        used_deck_names.add(unique_name.casefold())

        copied_deck["id"] = new_deck_id
        copied_deck["name"] = unique_name
        copied_deck["mod"] = int(time.time())
        copied_deck["usn"] = -1

        copied_decks[str(new_deck_id)] = copied_deck

        if original_name != unique_name:
            renamed_count += 1

    return copied_decks, deck_id_map, renamed_count


# ============================================================
# NOTE / CARD / REVIEW LOG COPYING
# ============================================================

def copy_notes_with_new_ids_and_guids(
    connection: sqlite3.Connection,
    model_id_map: dict[int, int],
    feedback_model_info: dict[
        int,
        tuple[int, bool, int],
    ],
    feedback_by_note_id: dict[int, str],
    fresh_ids: FreshIdFactory,
) -> tuple[dict[int, int], int]:
    """
    Replace every note with a newly identified copy.

    Important:
    - Note IDs are replaced.
    - GUIDs are replaced.
    - Note type IDs are replaced.

    Replacing GUIDs ensures Anki treats the output notes as separate,
    new notes instead of updates to notes already in the collection.
    """
    note_rows = connection.execute(
        """
        SELECT id, mid, flds, tags, guid
        FROM notes
        """
    ).fetchall()

    note_id_map: dict[int, int] = {}
    updated_feedback_count = 0
    timestamp = int(time.time())

    for note_id, old_model_id, fields_raw, tags_raw, old_guid in note_rows:
        old_note_id = int(note_id)
        old_model_id_int = int(old_model_id)

        new_note_id = fresh_ids.new_id()
        new_model_id = model_id_map.get(
            old_model_id_int,
            old_model_id_int,
        )

        note_id_map[old_note_id] = new_note_id

        field_values = safe_text(fields_raw).split("\x1f")
        tags = safe_text(tags_raw)

        model_feedback_details = feedback_model_info.get(
            old_model_id_int
        )

        if model_feedback_details is not None:
            (
                feedback_field_index,
                field_was_added,
                model_field_count,
            ) = model_feedback_details

            original_field_values = list(field_values)

            field_values = ensure_field_count(
                field_values,
                model_field_count,
            )

            if old_note_id in feedback_by_note_id:
                field_values[feedback_field_index] = (
                    text_to_anki_html(
                        feedback_by_note_id[old_note_id]
                    )
                )

                tags = add_llm_feedback_tag(tags)
                updated_feedback_count += 1

            elif field_was_added:
                field_values[feedback_field_index] = ""

            # Keep this line for clarity: if no actual field change was
            # needed, the note is still copied because its IDs/GUID change.
            _ = original_field_values

        connection.execute(
            """
            UPDATE notes
            SET
                id = ?,
                guid = ?,
                mid = ?,
                flds = ?,
                tags = ?,
                mod = ?,
                usn = -1
            WHERE id = ?
            """,
            (
                new_note_id,
                stable_llm_feedback_guid(safe_text(old_guid), old_note_id),
                new_model_id,
                "\x1f".join(field_values),
                tags,
                timestamp,
                old_note_id,
            ),
        )

    return note_id_map, updated_feedback_count


def copy_cards_with_new_ids(
    connection: sqlite3.Connection,
    note_id_map: dict[int, int],
    deck_id_map: dict[int, int],
    fresh_ids: FreshIdFactory,
) -> dict[int, int]:
    """
    Replace every card with a copied card that has:
    - a fresh card ID,
    - its new copied Note ID,
    - its new copied Deck ID.
    """
    card_rows = connection.execute(
        """
        SELECT id, nid, did, odid
        FROM cards
        """
    ).fetchall()

    card_id_map: dict[int, int] = {}
    timestamp = int(time.time())

    for card_id, old_note_id, old_deck_id, old_original_deck_id in card_rows:
        old_card_id = int(card_id)
        old_note_id_int = int(old_note_id)
        old_deck_id_int = int(old_deck_id)
        old_original_deck_id_int = int(old_original_deck_id)

        new_card_id = fresh_ids.new_id()
        new_note_id = note_id_map.get(
            old_note_id_int,
            old_note_id_int,
        )

        new_deck_id = deck_id_map.get(
            old_deck_id_int,
            old_deck_id_int,
        )

        if old_original_deck_id_int:
            new_original_deck_id = deck_id_map.get(
                old_original_deck_id_int,
                old_original_deck_id_int,
            )
        else:
            new_original_deck_id = 0

        card_id_map[old_card_id] = new_card_id

        connection.execute(
            """
            UPDATE cards
            SET
                id = ?,
                nid = ?,
                did = ?,
                odid = ?,
                mod = ?,
                usn = -1
            WHERE id = ?
            """,
            (
                new_card_id,
                new_note_id,
                new_deck_id,
                new_original_deck_id,
                timestamp,
                old_card_id,
            ),
        )

    return card_id_map


def copy_review_log_with_new_ids(
    connection: sqlite3.Connection,
    card_id_map: dict[int, int],
    fresh_ids: FreshIdFactory,
) -> None:
    """
    Remap review log records to the fresh copied Card IDs.

    Review history is preserved in the output APKG where it belongs to
    a card included in the package.
    """
    review_rows = connection.execute(
        """
        SELECT id, cid
        FROM revlog
        """
    ).fetchall()

    for review_id, old_card_id in review_rows:
        old_review_id = int(review_id)
        old_card_id_int = int(old_card_id)

        new_card_id = card_id_map.get(old_card_id_int)

        if new_card_id is None:
            connection.execute(
                """
                DELETE FROM revlog
                WHERE id = ?
                """,
                (old_review_id,),
            )
            continue

        connection.execute(
            """
            UPDATE revlog
            SET
                id = ?,
                cid = ?,
                usn = -1
            WHERE id = ?
            """,
            (
                fresh_ids.new_id(),
                new_card_id,
                old_review_id,
            ),
        )


def clear_graves(
    connection: sqlite3.Connection,
) -> None:
    """
    Remove deletion history from the copied deck.

    Graves are sync/deletion records, not active notes or cards. They
    should not be carried into a newly independent duplicate deck.
    """
    connection.execute("DELETE FROM graves")


def set_collection_modified_timestamp(
    connection: sqlite3.Connection,
) -> None:
    """Update collection timestamps where supported."""
    timestamp_seconds = int(time.time())
    timestamp_milliseconds = int(time.time() * 1000)

    column_rows = connection.execute(
        "PRAGMA table_info(col)"
    ).fetchall()

    column_names = {
        safe_text(row[1])
        for row in column_rows
    }

    updates: list[str] = []
    parameters: list[Any] = []

    if "mod" in column_names:
        updates.append("mod = ?")
        parameters.append(timestamp_seconds)

    if "scm" in column_names:
        updates.append("scm = ?")
        parameters.append(timestamp_milliseconds)

    if updates:
        connection.execute(
            f"UPDATE col SET {', '.join(updates)}",
            tuple(parameters),
        )


def validate_modified_database(
    connection: sqlite3.Connection,
) -> None:
    """
    Validate basic SQLite and Anki note/card relationships before the
    APKG is rebuilt.
    """
    integrity_row = connection.execute(
        "PRAGMA integrity_check"
    ).fetchone()

    if not integrity_row or integrity_row[0] != "ok":
        result = (
            integrity_row[0]
            if integrity_row
            else "No integrity-check result returned."
        )

        raise ValueError(
            f"SQLite integrity check failed: {result}"
        )

    missing_card_notes = connection.execute(
        """
        SELECT COUNT(*)
        FROM cards
        LEFT JOIN notes ON cards.nid = notes.id
        WHERE notes.id IS NULL
        """
    ).fetchone()[0]

    if missing_card_notes:
        raise ValueError(
            f"Validation failed: {missing_card_notes} card(s) "
            "reference missing note(s)."
        )


# ============================================================
# MAIN APKG MODIFICATION
# ============================================================

def modify_apkg_with_feedback(
    source_apkg_path: Path,
    output_path: Path,
    feedback_by_note_id: dict[int, str],
    fresh_ids: FreshIdFactory,
) -> tuple[int, int, list[str]]:
    """
    Create a fully separate APKG copy with LLM feedback.

    The output deck is intentionally NOT an update to the original:
    - all notes get fresh IDs and GUIDs;
    - all cards get fresh IDs;
    - all deck IDs get fresh IDs and new LLM_feedback names;
    - all note types get fresh IDs and new LLM_feedback names;
    - review logs are remapped to the copied cards.

    Returns:
        number_of_notes_with_feedback,
        number_of_decks_renamed,
        warnings
    """
    warnings: list[str] = []

    with tempfile.TemporaryDirectory(
        prefix="apkg_llm_feedback_"
    ) as temporary_folder:
        temp_root = Path(temporary_folder)
        extracted_folder = temp_root / "extracted"

        extracted_folder.mkdir(
            parents=True,
            exist_ok=True,
        )

        extract_apkg_to_folder(
            apkg_path=source_apkg_path,
            extraction_folder=extracted_folder,
        )

        database_path = find_collection_database(
            extracted_folder
        )

        connection = sqlite3.connect(database_path)

        try:
            models = load_models(connection)
            decks = load_decks(connection)

            fresh_ids.reserve_after(
                maximum_existing_id(
                    connection,
                    models,
                    decks,
                )
            )

            requested_note_ids = sorted(
                feedback_by_note_id.keys()
            )

            placeholders = ",".join(
                "?"
                for _ in requested_note_ids
            )

            requested_note_rows = connection.execute(
                f"""
                SELECT id, mid
                FROM notes
                WHERE id IN ({placeholders})
                """,
                tuple(requested_note_ids),
            ).fetchall()

            found_note_ids = {
                int(note_id)
                for note_id, _model_id in requested_note_rows
            }

            missing_note_ids = sorted(
                set(requested_note_ids) - found_note_ids
            )

            for missing_note_id in missing_note_ids:
                warnings.append(
                    f"{source_apkg_path.name}: Note ID "
                    f"{missing_note_id} was not found in the "
                    "original APKG."
                )

            feedback_model_ids = {
                int(model_id)
                for _note_id, model_id in requested_note_rows
            }

            (
                copied_models,
                model_id_map,
                feedback_model_info,
            ) = copy_models_with_new_ids(
                models=models,
                feedback_model_ids=feedback_model_ids,
                fresh_ids=fresh_ids,
            )

            (
                copied_decks,
                deck_id_map,
                renamed_deck_count,
            ) = copy_decks_with_new_ids(
                decks=decks,
                fresh_ids=fresh_ids,
            )

            (
                note_id_map,
                updated_feedback_count,
            ) = copy_notes_with_new_ids_and_guids(
                connection=connection,
                model_id_map=model_id_map,
                feedback_model_info=feedback_model_info,
                feedback_by_note_id=feedback_by_note_id,
                fresh_ids=fresh_ids,
            )

            card_id_map = copy_cards_with_new_ids(
                connection=connection,
                note_id_map=note_id_map,
                deck_id_map=deck_id_map,
                fresh_ids=fresh_ids,
            )

            copy_review_log_with_new_ids(
                connection=connection,
                card_id_map=card_id_map,
                fresh_ids=fresh_ids,
            )

            clear_graves(connection)

            save_models(connection, copied_models)
            save_decks(connection, copied_decks)

            set_collection_modified_timestamp(connection)
            validate_modified_database(connection)

            connection.commit()

        finally:
            connection.close()

        rebuild_apkg_from_folder(
            extracted_folder=extracted_folder,
            output_path=output_path,
        )

    return (
        updated_feedback_count,
        renamed_deck_count,
        warnings,
    )


# ============================================================
# SCROLLABLE TKINTER FRAME
# ============================================================

class ScrollableFrame(ttk.Frame):
    """Simple vertically scrollable frame."""

    def __init__(
        self,
        parent: tk.Widget,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(parent, *args, **kwargs)

        self.canvas = tk.Canvas(
            self,
            highlightthickness=0,
            borderwidth=0,
        )

        self.scrollbar = ttk.Scrollbar(
            self,
            orient="vertical",
            command=self.canvas.yview,
        )

        self.content = ttk.Frame(self.canvas)

        self.content_window = self.canvas.create_window(
            (0, 0),
            window=self.content,
            anchor="nw",
        )

        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.content.bind("<Configure>", self._on_content_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind_all("<Button-4>", self._on_mousewheel_linux)
        self.canvas.bind_all("<Button-5>", self._on_mousewheel_linux)

    def _on_content_configure(self, _event: tk.Event) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(
            self.content_window,
            width=event.width,
        )

    def _on_mousewheel(self, event: tk.Event) -> None:
        if event.delta:
            self.canvas.yview_scroll(
                int(-1 * (event.delta / 120)),
                "units",
            )

    def _on_mousewheel_linux(self, event: tk.Event) -> None:
        if event.num == 4:
            self.canvas.yview_scroll(-1, "units")
        elif event.num == 5:
            self.canvas.yview_scroll(1, "units")



# ============================================================
# COMBINED PIPELINE
# ============================================================

RESPONSE_COLUMN = "Poe_Response"
WORK_FOLDER_NAME = "pipeline_files"
DEFAULT_CACHE_FILE_NAME = "poe_responses.poe_cache.sqlite3"
NOT_SENT_PREFIX = "[NOT SENT"
FAILED_PREFIX = "[FAILED"

# Write the progress CSVs at most this often while Poe is answering.
# The SQLite cache is the real safety net and is written on every answer.
CSV_CHECKPOINT_EVERY_ANSWERS = 20
CSV_CHECKPOINT_EVERY_SECONDS = 15.0


def pipeline_settings_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home())))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(
            os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
        )

    return base / "Anki_Poe_Pipeline"


PIPELINE_SETTINGS_FILE = pipeline_settings_dir() / "settings.json"


def read_json_file(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_pipeline_settings() -> dict[str, Any]:
    """
    Load this app's settings. On first launch, carry over the prompt,
    model and folders saved by the three older scripts.
    """
    if PIPELINE_SETTINGS_FILE.exists():
        return read_json_file(PIPELINE_SETTINGS_FILE)

    seeded: dict[str, Any] = {}
    base = pipeline_settings_dir().parent

    old_reviewer = read_json_file(base / "Poe_CSV_Reviewer" / "settings.json")
    for key in [
        "model_mode",
        "model_name",
        "custom_bot_name",
        "worker_count",
        "prompt_text",
    ]:
        if key in old_reviewer:
            seeded[key] = old_reviewer[key]

    old_exporter = read_json_file(
        base / "APKG_to_CSV_Exporter" / "settings.json"
    )
    if old_exporter.get("source_folder"):
        seeded["source_folder"] = old_exporter["source_folder"]
    if "include_subfolders" in old_exporter:
        seeded["include_subfolders"] = (
            str(old_exporter["include_subfolders"]).lower() == "true"
        )

    old_builder = read_json_file(
        base / "APKG_LLM_Feedback_Builder" / "settings.json"
    )
    if old_builder.get("output_folder"):
        seeded["output_folder"] = old_builder["output_folder"]

    return seeded


def save_pipeline_settings(settings: dict[str, Any]) -> None:
    try:
        PIPELINE_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = PIPELINE_SETTINGS_FILE.with_suffix(".temporary.json")
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(settings, file, indent=2)
        temporary.replace(PIPELINE_SETTINGS_FILE)
    except OSError:
        pass


def write_csv_atomic(
    output_path: Path,
    rows: list[dict[str, str]],
    columns: list[str],
) -> None:
    """Write a CSV through a temporary file so a crash never leaves half a file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = output_path.with_suffix(".temporary.csv")

    with temporary_path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    temporary_path.replace(output_path)


def note_id_from_token(token: str) -> int | None:
    text = safe_text(token).strip()

    if text.upper().startswith("NID-"):
        text = text[4:].strip()

    if text.endswith(".0"):
        text = text[:-2]

    return int(text) if text.isdigit() else None


def run_pipeline(
    *,
    apkg_paths: list[Path],
    output_folder: Path,
    cache_path: Path,
    api_key: str,
    model_name: str,
    prompt_template: str,
    worker_count: int,
    timeout_seconds: int,
    send_to_poe: bool,
    stop_event: threading.Event,
    register_futures: Callable[[list[Future]], None],
    emit: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """
    Run all three steps. Safe to call repeatedly: answers already in the
    cache are reused, never re-sent.
    """

    def log(text: str) -> None:
        emit({"type": "log", "message": text})

    def progress(step: str, current: int, total: int, message: str) -> None:
        emit(
            {
                "type": "progress",
                "step": step,
                "current": current,
                "total": total,
                "message": message,
            }
        )

    warnings: list[str] = []
    work_folder = output_folder / WORK_FOLDER_NAME
    work_folder.mkdir(parents=True, exist_ok=True)

    # --------------------------------------------------------
    # Step 1: read notes out of the source APKG files
    # --------------------------------------------------------
    all_rows: list[dict[str, str]] = []
    row_sources: list[Path] = []
    total_files = len(apkg_paths)

    for index, apkg_path in enumerate(apkg_paths):
        if stop_event.is_set():
            break

        progress(
            "1/3 Reading APKG files",
            index,
            total_files,
            f"Reading {apkg_path.name}",
        )

        try:
            rows = extract_rows_from_apkg(apkg_path)
        except zipfile.BadZipFile:
            warnings.append(f"{apkg_path.name}: not a valid ZIP/APKG file.")
            continue
        except sqlite3.DatabaseError as error:
            warnings.append(
                f"{apkg_path.name}: could not read the Anki database ({error})."
            )
            continue
        except Exception as error:
            warnings.append(f"{apkg_path.name}: {error}")
            continue

        all_rows.extend(rows)
        row_sources.extend([apkg_path] * len(rows))
        log(f"Read {len(rows):,} note(s) from {apkg_path.name}")

    if stop_event.is_set():
        return {"stopped": True, "warnings": warnings}

    if not all_rows:
        raise ValueError(
            "No notes could be read from the selected APKG files.\n\n"
            + "\n".join(f"• {warning}" for warning in warnings[:20])
        )

    export_csv_path = work_folder / "anki_apkg_export.csv"
    write_csv_atomic(export_csv_path, all_rows, OUTPUT_FIELDS)
    progress(
        "1/3 Reading APKG files",
        total_files,
        total_files,
        f"Read {len(all_rows):,} note(s) from {total_files:,} file(s).",
    )
    log(f"Saved note export: {export_csv_path}")

    # --------------------------------------------------------
    # Step 2: Poe review, with every answer saved immediately
    # --------------------------------------------------------
    review_columns = list(OUTPUT_FIELDS) + [RESPONSE_COLUMN]
    review_csv_path = work_folder / "poe_review.csv"
    disagree_csv_path = work_folder / "poe_review_disagree.csv"

    total_rows = len(all_rows)
    responses: list[str] = [""] * total_rows
    succeeded: list[bool] = [False] * total_rows

    def checkpoint_csvs() -> int:
        review_rows = []
        for row, response in zip(all_rows, responses):
            review_row = dict(row)
            review_row[RESPONSE_COLUMN] = response
            review_rows.append(review_row)

        disagree_rows = [
            row
            for row, ok in zip(review_rows, succeeded)
            if ok and response_starts_with_disagree(row[RESPONSE_COLUMN])
        ]

        write_csv_atomic(review_csv_path, review_rows, review_columns)
        write_csv_atomic(disagree_csv_path, disagree_rows, review_columns)
        return len(disagree_rows)

    cache_connection = open_cache_database(cache_path)

    try:
        jobs_by_key: dict[str, dict[str, Any]] = {}
        cached_rows = 0
        blank_rows = 0

        for row_index, row in enumerate(all_rows):
            id_readable = row.get("ID_readable", "").strip()

            if not id_readable:
                responses[row_index] = f"{FAILED_PREFIX}] ID_readable is blank."
                blank_rows += 1
                continue

            cache_key = create_cache_key(
                model_name=model_name,
                prompt_template=prompt_template,
                id_readable=id_readable,
            )

            cached_response = get_cached_response(cache_connection, cache_key)

            if cached_response is not None:
                responses[row_index] = cached_response
                succeeded[row_index] = True
                cached_rows += 1
                continue

            job = jobs_by_key.setdefault(
                cache_key,
                {
                    "cache_key": cache_key,
                    "id_readable": id_readable,
                    "row_indexes": [],
                },
            )
            job["row_indexes"].append(row_index)

        jobs = list(jobs_by_key.values())

        log(
            f"Notes: {total_rows:,}. Already answered (saved in cache): "
            f"{cached_rows:,}. Still needed: "
            f"{total_rows - cached_rows - blank_rows:,} note(s) as "
            f"{len(jobs):,} unique Poe request(s). Blank questions: "
            f"{blank_rows:,}."
        )
        log(f"Response cache: {cache_path}")

        completed_rows = cached_rows + blank_rows
        failed_requests = 0
        new_answers = 0
        not_sent_rows = 0

        progress(
            "2/3 Poe review",
            completed_rows,
            total_rows,
            f"{completed_rows:,}/{total_rows:,} notes have an answer or were skipped.",
        )

        if jobs and not send_to_poe:
            for job in jobs:
                for row_index in job["row_indexes"]:
                    responses[row_index] = (
                        f"{NOT_SENT_PREFIX}] No saved answer yet; "
                        "built without calling Poe."
                    )
                    not_sent_rows += 1
            log(
                f"Cache-only build: {not_sent_rows:,} note(s) have no saved "
                "answer yet and were not sent to Poe."
            )

        elif jobs:
            executor = ThreadPoolExecutor(max_workers=worker_count)
            future_to_job: dict[Future, dict[str, Any]] = {}

            try:
                for job in jobs:
                    future = executor.submit(
                        poe_chat_completion,
                        api_key=api_key,
                        model_name=model_name,
                        prompt=create_final_prompt(
                            prompt_template, job["id_readable"]
                        ),
                        timeout_seconds=timeout_seconds,
                    )
                    future_to_job[future] = job

                register_futures(list(future_to_job))

                # If Stop was pressed while we were submitting, cancel now.
                if stop_event.is_set():
                    for future in future_to_job:
                        future.cancel()

                completed_jobs = 0
                answers_since_checkpoint = 0
                last_checkpoint = time.monotonic()

                for future in as_completed(future_to_job):
                    job = future_to_job[future]
                    row_indexes = job["row_indexes"]
                    completed_jobs += 1

                    try:
                        response_text = future.result()

                    except CancelledError:
                        for row_index in row_indexes:
                            responses[row_index] = (
                                f"{NOT_SENT_PREFIX} - stopped] "
                                "Will be sent on the next run."
                            )
                        not_sent_rows += len(row_indexes)
                        continue

                    except Exception as error:
                        for row_index in row_indexes:
                            responses[row_index] = (
                                f"{FAILED_PREFIX} - will retry next run] {error}"
                            )
                        failed_requests += 1
                        completed_rows += len(row_indexes)
                        log(f"Request failed: {error}")

                    else:
                        # Commit to disk before anything else so a crash
                        # right after this line still keeps the answer.
                        save_cached_response(
                            connection=cache_connection,
                            cache_key=job["cache_key"],
                            model_name=model_name,
                            prompt_template=prompt_template,
                            id_readable=job["id_readable"],
                            response_text=response_text,
                        )

                        for row_index in row_indexes:
                            responses[row_index] = response_text
                            succeeded[row_index] = True

                        new_answers += 1
                        answers_since_checkpoint += 1
                        completed_rows += len(row_indexes)

                    now = time.monotonic()
                    if (
                        answers_since_checkpoint >= CSV_CHECKPOINT_EVERY_ANSWERS
                        or now - last_checkpoint >= CSV_CHECKPOINT_EVERY_SECONDS
                    ):
                        checkpoint_csvs()
                        answers_since_checkpoint = 0
                        last_checkpoint = now

                    progress(
                        "2/3 Poe review",
                        completed_rows,
                        total_rows,
                        (
                            f"Requests done: {completed_jobs:,}/{len(jobs):,}. "
                            f"New answers saved: {new_answers:,}. "
                            f"Failed: {failed_requests:,}."
                            + ("  Stopping after in-flight requests..."
                               if stop_event.is_set() else "")
                        ),
                    )

            finally:
                executor.shutdown(wait=False, cancel_futures=True)

        disagree_count = checkpoint_csvs()
        log(f"Saved review CSV: {review_csv_path}")
        log(f"Saved disagree-only CSV ({disagree_count:,} rows): {disagree_csv_path}")

    finally:
        cache_connection.close()

    failed_rows = sum(
        1 for response in responses if response.startswith(FAILED_PREFIX)
    )

    summary: dict[str, Any] = {
        "stopped": stop_event.is_set(),
        "total_rows": total_rows,
        "cached_rows": cached_rows,
        "new_answers": new_answers,
        "failed_rows": failed_rows,
        "not_sent_rows": not_sent_rows,
        "disagree_count": disagree_count,
        "review_csv_path": review_csv_path,
        "cache_path": cache_path,
        "output_paths": [],
        "notes_with_feedback": 0,
        "warnings": warnings,
    }

    if stop_event.is_set():
        log(
            "Stopped before building APKGs. Every answer received so far is "
            "saved; press Run again to continue where it left off."
        )
        return summary

    # --------------------------------------------------------
    # Step 3: build the new *_LLM_feedback.apkg files
    # --------------------------------------------------------
    feedback_by_path: dict[Path, dict[int, str]] = {}

    for row, source_path, response, ok in zip(
        all_rows, row_sources, responses, succeeded
    ):
        if not ok:
            continue

        note_id = note_id_from_token(row.get("Note ID", ""))
        if note_id is None:
            warnings.append(
                f"{source_path.name}: could not read Note ID "
                f"'{row.get('Note ID', '')}'."
            )
            continue

        feedback_by_path.setdefault(source_path, {})[note_id] = response

    fresh_ids = FreshIdFactory()
    paths_to_build = [path for path in apkg_paths if path in feedback_by_path]

    for path in apkg_paths:
        if path not in feedback_by_path and path in row_sources:
            warnings.append(
                f"{path.name}: no notes have an answer yet, so no new APKG "
                "was built for it."
            )

    for index, source_path in enumerate(paths_to_build):
        destination = output_apkg_path(source_path, output_folder)

        progress(
            "3/3 Building new APKG files",
            index,
            len(paths_to_build),
            f"Building {destination.name}",
        )

        try:
            updated_count, _renamed, package_warnings = modify_apkg_with_feedback(
                source_apkg_path=source_path,
                output_path=destination,
                feedback_by_note_id=feedback_by_path[source_path],
                fresh_ids=fresh_ids,
            )
        except Exception as error:
            warnings.append(f"{source_path.name}: {error}")
            continue

        warnings.extend(package_warnings)
        summary["output_paths"].append(destination)
        summary["notes_with_feedback"] += updated_count
        log(f"Built {destination.name} ({updated_count:,} note(s) with feedback)")

    progress(
        "3/3 Building new APKG files",
        len(paths_to_build),
        max(1, len(paths_to_build)),
        f"Built {len(summary['output_paths']):,} APKG file(s).",
    )

    return summary


# ============================================================
# GUI
# ============================================================

class AnkiPoePipelineApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()

        self.title("Anki APKG → Poe → LLM Feedback APKG")
        self.geometry("1100x900")
        self.minsize(820, 640)

        self.settings = load_pipeline_settings()
        self.message_queue: queue.Queue = queue.Queue()
        self.is_running = False
        self.stop_event = threading.Event()
        self.active_futures: list[Future] = []
        self.apkg_paths: list[Path] = []

        s = self.settings
        self.source_folder_var = tk.StringVar(value=s.get("source_folder", ""))
        self.include_subfolders_var = tk.BooleanVar(
            value=bool(s.get("include_subfolders", False))
        )
        self.api_key_var = tk.StringVar(value=os.environ.get("POE_API_KEY", ""))
        self.show_key_var = tk.BooleanVar(value=False)
        self.model_mode_var = tk.StringVar(value=s.get("model_mode", "dropdown"))
        self.model_var = tk.StringVar(value=s.get("model_name", "gpt-5.4"))
        self.custom_bot_var = tk.StringVar(value=s.get("custom_bot_name", ""))
        self.worker_count_var = tk.StringVar(value=str(s.get("worker_count", "8")))
        self.timeout_var = tk.StringVar(value=str(s.get("timeout_seconds", "120")))
        self.output_folder_var = tk.StringVar(value=s.get("output_folder", ""))
        self.cache_path_var = tk.StringVar(value=s.get("cache_path", ""))
        self.step_var = tk.StringVar(value="Ready.")
        self.status_var = tk.StringVar(
            value="Pick your APKG files, model and prompt, and where to save."
        )

        self.model_values = list(DEFAULT_MODELS)

        self._build_interface()
        self.prompt_text.insert("1.0", s.get("prompt_text", DEFAULT_PROMPT))
        self._update_model_mode()

        for saved in s.get("selected_files", []):
            path = Path(saved)
            if path.is_file() and path not in self.apkg_paths:
                self.apkg_paths.append(path)
        if self.apkg_paths:
            self._refresh_file_list(select_names=set(s.get("selected_files", [])))
        elif Path(self.source_folder_var.get()).expanduser().is_dir():
            self.scan_folder(show_errors=False)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._process_messages)

    # --------------------------------------------------------
    # LAYOUT
    # --------------------------------------------------------
    def _build_interface(self) -> None:
        root = ScrollableFrame(self)
        root.pack(fill="both", expand=True)
        main = root.content
        main.configure(padding=14)
        main.columnconfigure(0, weight=1)
        row = 0

        # 1. Source APKG files
        source = ttk.LabelFrame(main, text="1. Source APKG files", padding=10)
        source.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        source.columnconfigure(0, weight=1)
        row += 1

        folder_row = ttk.Frame(source)
        folder_row.grid(row=0, column=0, sticky="ew")
        folder_row.columnconfigure(1, weight=1)
        ttk.Label(folder_row, text="Folder:").grid(row=0, column=0, padx=(0, 8))
        ttk.Entry(folder_row, textvariable=self.source_folder_var).grid(
            row=0, column=1, sticky="ew"
        )
        ttk.Button(
            folder_row, text="Browse Folder...", command=self.choose_source_folder
        ).grid(row=0, column=2, padx=(8, 0))
        ttk.Button(folder_row, text="Scan", command=self.scan_folder).grid(
            row=0, column=3, padx=(8, 0)
        )
        ttk.Checkbutton(
            source,
            text="Include subfolders",
            variable=self.include_subfolders_var,
        ).grid(row=1, column=0, sticky="w", pady=(6, 4))

        list_frame = ttk.Frame(source)
        list_frame.grid(row=2, column=0, sticky="ew")
        list_frame.columnconfigure(0, weight=1)
        self.file_listbox = tk.Listbox(
            list_frame, selectmode=tk.EXTENDED, height=10, exportselection=False
        )
        self.file_listbox.grid(row=0, column=0, sticky="ew")
        list_scroll = ttk.Scrollbar(
            list_frame, orient="vertical", command=self.file_listbox.yview
        )
        list_scroll.grid(row=0, column=1, sticky="ns")
        self.file_listbox.configure(yscrollcommand=list_scroll.set)
        self.file_listbox.bind("<<ListboxSelect>>", lambda _e: self._update_count())

        buttons = ttk.Frame(source)
        buttons.grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Button(buttons, text="Add Files...", command=self.add_files).pack(
            side="left"
        )
        ttk.Button(buttons, text="Select All", command=self.select_all).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(buttons, text="Clear Selection", command=self.clear_selection).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(buttons, text="Remove From List", command=self.remove_selected).pack(
            side="left", padx=(8, 0)
        )
        self.file_count_label = ttk.Label(buttons, text="")
        self.file_count_label.pack(side="left", padx=(14, 0))

        # 2. Poe API key
        api = ttk.LabelFrame(main, text="2. Poe API key", padding=10)
        api.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        api.columnconfigure(1, weight=1)
        row += 1
        ttk.Label(api, text="API key:").grid(row=0, column=0, padx=(0, 8))
        self.api_key_entry = ttk.Entry(api, textvariable=self.api_key_var, show="•")
        self.api_key_entry.grid(row=0, column=1, sticky="ew")
        ttk.Checkbutton(
            api,
            text="Show",
            variable=self.show_key_var,
            command=lambda: self.api_key_entry.configure(
                show="" if self.show_key_var.get() else "•"
            ),
        ).grid(row=0, column=2, padx=(8, 0))
        ttk.Label(
            api,
            text=(
                "Used only while the app is open; never saved to settings, "
                "CSVs or the cache. Filled in automatically if the "
                "POE_API_KEY environment variable is set."
            ),
            wraplength=900,
        ).grid(row=1, column=1, columnspan=2, sticky="w", pady=(6, 0))

        # 3. Model
        model = ttk.LabelFrame(main, text="3. Poe model or custom bot", padding=10)
        model.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        model.columnconfigure(1, weight=1)
        row += 1
        ttk.Radiobutton(
            model,
            text="Model from the dropdown",
            variable=self.model_mode_var,
            value="dropdown",
            command=self._update_model_mode,
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(model, text="Model:").grid(
            row=1, column=0, sticky="w", padx=(22, 8), pady=(6, 0)
        )
        self.model_combobox = ttk.Combobox(
            model, textvariable=self.model_var, values=self.model_values
        )
        self.model_combobox.grid(row=1, column=1, sticky="ew", pady=(6, 0))
        self.refresh_models_button = ttk.Button(
            model, text="Refresh Available Models", command=self.refresh_models
        )
        self.refresh_models_button.grid(row=1, column=2, padx=(8, 0), pady=(6, 0))
        ttk.Radiobutton(
            model,
            text="Custom public Poe bot/model handle",
            variable=self.model_mode_var,
            value="custom",
            command=self._update_model_mode,
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Label(model, text="Handle:").grid(
            row=3, column=0, sticky="w", padx=(22, 8), pady=(6, 0)
        )
        self.custom_bot_entry = ttk.Entry(model, textvariable=self.custom_bot_var)
        self.custom_bot_entry.grid(row=3, column=1, sticky="ew", pady=(6, 0))

        # 4. Prompt
        prompt = ttk.LabelFrame(main, text="4. Prompt (saved between sessions)", padding=10)
        prompt.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        prompt.columnconfigure(0, weight=1)
        row += 1
        ttk.Label(
            prompt,
            text=(
                "Put {ID_READABLE} where the question and proposed answer "
                "should go. Changing the prompt or model means questions are "
                "treated as new and sent again."
            ),
            wraplength=900,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self.prompt_text = tk.Text(prompt, height=14, wrap="word", undo=True)
        self.prompt_text.grid(row=1, column=0, sticky="ew")
        prompt_scroll = ttk.Scrollbar(
            prompt, orient="vertical", command=self.prompt_text.yview
        )
        prompt_scroll.grid(row=1, column=1, sticky="ns")
        self.prompt_text.configure(yscrollcommand=prompt_scroll.set)
        ttk.Button(
            prompt, text="Reset to Default Prompt", command=self.reset_prompt
        ).grid(row=2, column=0, sticky="w", pady=(6, 0))

        # 5. Request settings
        requests_frame = ttk.LabelFrame(main, text="5. Request settings", padding=10)
        requests_frame.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        row += 1
        ttk.Label(requests_frame, text="Parallel requests:").grid(row=0, column=0)
        tk.Spinbox(
            requests_frame, from_=1, to=30, width=6, textvariable=self.worker_count_var
        ).grid(row=0, column=1, padx=(8, 20))
        ttk.Label(requests_frame, text="Timeout per request (seconds):").grid(
            row=0, column=2
        )
        tk.Spinbox(
            requests_frame, from_=30, to=900, increment=30, width=6,
            textvariable=self.timeout_var,
        ).grid(row=0, column=3, padx=(8, 0))
        ttk.Label(
            requests_frame,
            text=(
                "5 to 10 parallel requests is usually safe. Each request is "
                "retried up to 4 times on timeouts and rate limits."
            ),
            wraplength=900,
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))

        # 6. Destination
        dest = ttk.LabelFrame(main, text="6. Where to save", padding=10)
        dest.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        dest.columnconfigure(1, weight=1)
        row += 1
        ttk.Label(dest, text="New APKG folder:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(dest, textvariable=self.output_folder_var).grid(row=0, column=1, sticky="ew")
        ttk.Button(dest, text="Choose Folder...", command=self.choose_output_folder).grid(
            row=0, column=2, padx=(8, 0)
        )
        ttk.Label(dest, text="Response cache:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(8, 0)
        )
        ttk.Entry(dest, textvariable=self.cache_path_var).grid(
            row=1, column=1, sticky="ew", pady=(8, 0)
        )
        ttk.Button(dest, text="Choose Cache File...", command=self.choose_cache_file).grid(
            row=1, column=2, padx=(8, 0), pady=(8, 0)
        )
        ttk.Label(
            dest,
            text=(
                "New files are named <original>_LLM_feedback.apkg. The review "
                f"CSVs go in a '{WORK_FOLDER_NAME}' subfolder. Leave the cache "
                f"blank to use {DEFAULT_CACHE_FILE_NAME} in the APKG folder, or "
                "pick an existing .poe_cache.sqlite3 from the old reviewer to "
                "reuse answers you already received."
            ),
            wraplength=900,
        ).grid(row=2, column=1, columnspan=2, sticky="w", pady=(6, 0))

        # 7. Run
        run = ttk.LabelFrame(main, text="7. Run", padding=10)
        run.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        run.columnconfigure(0, weight=1)
        row += 1

        run_buttons = ttk.Frame(run)
        run_buttons.grid(row=0, column=0, sticky="w")
        self.run_button = ttk.Button(
            run_buttons, text="Run: Read → Poe → Build APKGs", command=self.start_run
        )
        self.run_button.pack(side="left")
        self.cache_only_button = ttk.Button(
            run_buttons,
            text="Build APKGs From Saved Answers Only",
            command=lambda: self.start_run(send_to_poe=False),
        )
        self.cache_only_button.pack(side="left", padx=(8, 0))
        self.stop_button = ttk.Button(
            run_buttons, text="Stop", command=self.stop_run, state="disabled"
        )
        self.stop_button.pack(side="left", padx=(8, 0))

        ttk.Label(run, textvariable=self.step_var, font=("TkDefaultFont", 11, "bold")).grid(
            row=1, column=0, sticky="w", pady=(10, 2)
        )
        self.progress = ttk.Progressbar(run, mode="determinate")
        self.progress.grid(row=2, column=0, sticky="ew")
        ttk.Label(run, textvariable=self.status_var, wraplength=950, justify="left").grid(
            row=3, column=0, sticky="w", pady=(6, 6)
        )

        log_frame = ttk.Frame(run)
        log_frame.grid(row=4, column=0, sticky="ew")
        log_frame.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=12, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="ew")
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

    # --------------------------------------------------------
    # SOURCE FILES
    # --------------------------------------------------------
    def choose_source_folder(self) -> None:
        folder = filedialog.askdirectory(
            title="Choose Folder Containing APKG Files",
            initialdir=self.source_folder_var.get() or str(Path.home()),
        )
        if folder:
            self.source_folder_var.set(folder)
            self.scan_folder()

    def scan_folder(self, show_errors: bool = True) -> None:
        folder = Path(self.source_folder_var.get()).expanduser()
        if not folder.is_dir():
            if show_errors:
                messagebox.showerror("Folder Not Found", "Choose a valid folder.")
            return

        pattern = "**/*.apkg" if self.include_subfolders_var.get() else "*.apkg"
        self.apkg_paths = sorted(
            (path for path in folder.glob(pattern) if path.is_file()),
            key=lambda path: str(path).lower(),
        )
        self._refresh_file_list()
        self.select_all()
        self.status_var.set(f"Found {len(self.apkg_paths):,} APKG file(s).")

    def add_files(self) -> None:
        files = filedialog.askopenfilenames(
            title="Add APKG Files",
            initialdir=self.source_folder_var.get() or str(Path.home()),
            filetypes=[("Anki packages", "*.apkg"), ("All files", "*.*")],
        )
        if not files:
            return
        selected = {str(path) for path in self.selected_apkg_paths()}
        for name in files:
            path = Path(name)
            if path not in self.apkg_paths:
                self.apkg_paths.append(path)
            selected.add(str(path))
        self._refresh_file_list(select_names=selected)

    def remove_selected(self) -> None:
        remove = set(self.file_listbox.curselection())
        self.apkg_paths = [
            path for index, path in enumerate(self.apkg_paths) if index not in remove
        ]
        self._refresh_file_list()

    def _refresh_file_list(self, select_names: set[str] | None = None) -> None:
        self.file_listbox.delete(0, tk.END)
        base = Path(self.source_folder_var.get()).expanduser()
        for index, path in enumerate(self.apkg_paths):
            try:
                label = str(path.relative_to(base))
            except ValueError:
                label = str(path)
            self.file_listbox.insert(tk.END, label)
            if select_names and str(path) in select_names:
                self.file_listbox.select_set(index)
        self._update_count()

    def _update_count(self) -> None:
        self.file_count_label.configure(
            text=(
                f"{len(self.file_listbox.curselection()):,} of "
                f"{len(self.apkg_paths):,} selected"
            )
        )

    def select_all(self) -> None:
        self.file_listbox.select_set(0, tk.END)
        self._update_count()

    def clear_selection(self) -> None:
        self.file_listbox.selection_clear(0, tk.END)
        self._update_count()

    def selected_apkg_paths(self) -> list[Path]:
        return [self.apkg_paths[index] for index in self.file_listbox.curselection()]

    # --------------------------------------------------------
    # MODEL / PROMPT / DESTINATION
    # --------------------------------------------------------
    def _update_model_mode(self) -> None:
        custom = self.model_mode_var.get() == "custom"
        self.model_combobox.configure(state="disabled" if custom else "normal")
        self.refresh_models_button.configure(state="disabled" if custom else "normal")
        self.custom_bot_entry.configure(state="normal" if custom else "disabled")

    def selected_model_name(self) -> str:
        if self.model_mode_var.get() == "custom":
            return self.custom_bot_var.get().strip()
        return self.model_var.get().strip()

    def refresh_models(self) -> None:
        api_key = self.api_key_var.get().strip()
        if not api_key:
            messagebox.showwarning(
                "Poe API Key Required", "Enter your Poe API key first."
            )
            return
        self.refresh_models_button.configure(state="disabled")
        self.status_var.set("Loading available Poe models...")

        def worker() -> None:
            try:
                self.message_queue.put(
                    {"type": "models_loaded", "models": get_poe_models(api_key)}
                )
            except Exception as error:
                self.message_queue.put({"type": "models_error", "error": str(error)})

        threading.Thread(target=worker, daemon=True).start()

    def reset_prompt(self) -> None:
        if messagebox.askyesno("Reset Prompt", "Replace the prompt with the default?"):
            self.prompt_text.delete("1.0", tk.END)
            self.prompt_text.insert("1.0", DEFAULT_PROMPT)

    def choose_output_folder(self) -> None:
        folder = filedialog.askdirectory(
            title="Choose Where to Save the New APKG Files",
            initialdir=self.output_folder_var.get()
            or self.source_folder_var.get()
            or str(Path.home()),
        )
        if folder:
            self.output_folder_var.set(folder)

    def choose_cache_file(self) -> None:
        current = self.cache_path_var.get().strip() or self.output_folder_var.get().strip()
        initial_dir = (
            str(Path(current).expanduser().parent)
            if current and Path(current).suffix
            else (current or str(Path.home()))
        )
        path = filedialog.asksaveasfilename(
            title="Choose or Create a Response Cache File",
            initialdir=initial_dir,
            initialfile=DEFAULT_CACHE_FILE_NAME,
            defaultextension=".sqlite3",
            confirmoverwrite=False,
            filetypes=[("Poe cache", "*.sqlite3"), ("All files", "*.*")],
        )
        if path:
            self.cache_path_var.set(path)

    def resolved_cache_path(self, output_folder: Path) -> Path:
        text = self.cache_path_var.get().strip()
        return Path(text).expanduser() if text else output_folder / DEFAULT_CACHE_FILE_NAME

    # --------------------------------------------------------
    # SETTINGS
    # --------------------------------------------------------
    def _save_settings(self) -> None:
        save_pipeline_settings(
            {
                "source_folder": self.source_folder_var.get().strip(),
                "include_subfolders": bool(self.include_subfolders_var.get()),
                "selected_files": [str(path) for path in self.selected_apkg_paths()],
                "model_mode": self.model_mode_var.get(),
                "model_name": self.model_var.get().strip(),
                "custom_bot_name": self.custom_bot_var.get().strip(),
                "worker_count": self.worker_count_var.get().strip(),
                "timeout_seconds": self.timeout_var.get().strip(),
                "prompt_text": self.prompt_text.get("1.0", "end-1c"),
                "output_folder": self.output_folder_var.get().strip(),
                "cache_path": self.cache_path_var.get().strip(),
            }
        )

    def _on_close(self) -> None:
        if self.is_running:
            if not messagebox.askyesno(
                "Run In Progress",
                "A run is in progress. Answers already received are saved, "
                "but requests still in flight will be lost and resent next "
                "time.\n\nClose anyway?",
            ):
                return
            self.stop_run()
        self._save_settings()
        self.destroy()

    # --------------------------------------------------------
    # RUN
    # --------------------------------------------------------
    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, f"[{stamp}] {message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def start_run(self, send_to_poe: bool = True) -> None:
        if self.is_running:
            return

        apkg_paths = self.selected_apkg_paths()
        api_key = self.api_key_var.get().strip()
        model_name = self.selected_model_name()
        prompt_template = self.prompt_text.get("1.0", "end-1c").strip()
        output_text = self.output_folder_var.get().strip()

        if not apkg_paths:
            messagebox.showerror("No APKG Files", "Select at least one APKG file.")
            return

        names = [path.name for path in apkg_paths]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            messagebox.showerror(
                "Duplicate File Names",
                "These selected files share a name, so their output APKGs "
                "would overwrite each other:\n\n"
                + "\n".join(f"• {name}" for name in duplicates),
            )
            return

        if send_to_poe and not api_key:
            messagebox.showerror("Missing API Key", "Enter your Poe API key.")
            return
        if not model_name:
            messagebox.showerror("Missing Model", "Select or type a Poe model.")
            return
        if "{ID_READABLE}" not in prompt_template:
            messagebox.showerror(
                "Prompt Placeholder Missing", "Your prompt must contain {ID_READABLE}."
            )
            return
        if not output_text:
            self.choose_output_folder()
            output_text = self.output_folder_var.get().strip()
            if not output_text:
                return

        try:
            worker_count = int(self.worker_count_var.get())
            if not 1 <= worker_count <= 30:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Invalid Value", "Parallel requests must be a whole number from 1 to 30."
            )
            return

        try:
            timeout_seconds = int(self.timeout_var.get())
            if not 10 <= timeout_seconds <= 3600:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Invalid Value", "Timeout must be a whole number of seconds (10 to 3600)."
            )
            return

        output_folder = Path(output_text).expanduser()
        cache_path = self.resolved_cache_path(output_folder)

        source_folders = {path.parent.resolve() for path in apkg_paths}
        if output_folder.resolve() in source_folders:
            if not messagebox.askyesno(
                "Same Folder",
                "The new APKG folder is the same as a source folder. Output "
                "files get an _LLM_feedback suffix so originals are not "
                "overwritten, but they will show up the next time you scan "
                "this folder.\n\nContinue?",
            ):
                return

        self._save_settings()

        self.is_running = True
        self.stop_event = threading.Event()
        self.active_futures = []
        self.run_button.configure(state="disabled")
        self.cache_only_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress.configure(value=0, maximum=1)
        self.log(
            f"Starting with {len(apkg_paths):,} APKG file(s), model "
            f"'{model_name}'"
            + ("" if send_to_poe else " (saved answers only, no Poe calls)")
            + "."
        )

        def register_futures(futures: list[Future]) -> None:
            self.active_futures = futures

        def worker() -> None:
            try:
                summary = run_pipeline(
                    apkg_paths=apkg_paths,
                    output_folder=output_folder,
                    cache_path=cache_path,
                    api_key=api_key,
                    model_name=model_name,
                    prompt_template=prompt_template,
                    worker_count=worker_count,
                    timeout_seconds=timeout_seconds,
                    send_to_poe=send_to_poe,
                    stop_event=self.stop_event,
                    register_futures=register_futures,
                    emit=self.message_queue.put,
                )
                self.message_queue.put(
                    {"type": "complete", "summary": summary, "output_folder": output_folder}
                )
            except Exception as error:
                self.message_queue.put({"type": "fatal_error", "error": str(error)})

        threading.Thread(target=worker, daemon=True).start()

    def stop_run(self) -> None:
        if not self.is_running:
            return
        self.stop_event.set()
        cancelled = sum(1 for future in self.active_futures if future.cancel())
        self.stop_button.configure(state="disabled")
        self.log(
            f"Stop requested: cancelled {cancelled:,} queued request(s). "
            "Waiting for in-flight requests to finish and be saved..."
        )

    def _finish_run(self) -> None:
        self.is_running = False
        self.active_futures = []
        self.run_button.configure(state="normal")
        self.cache_only_button.configure(state="normal")
        self.stop_button.configure(state="disabled")

    def _process_messages(self) -> None:
        try:
            while True:
                message = self.message_queue.get_nowait()
                kind = message["type"]

                if kind == "log":
                    self.log(message["message"])

                elif kind == "progress":
                    self.step_var.set(message["step"])
                    self.progress.configure(
                        maximum=max(1, message["total"]), value=message["current"]
                    )
                    self.status_var.set(message["message"])

                elif kind == "models_loaded":
                    models = message["models"]
                    self.model_values = models
                    self.model_combobox.configure(values=models)
                    if self.model_var.get().strip() not in models and models:
                        self.model_var.set(models[0])
                    self._update_model_mode()
                    self.status_var.set(f"Loaded {len(models):,} Poe models/bots.")

                elif kind == "models_error":
                    self._update_model_mode()
                    self.status_var.set("Could not refresh Poe models.")
                    messagebox.showerror("Could Not Load Models", message["error"])

                elif kind == "complete":
                    self._finish_run()
                    self._show_summary(message["summary"], message["output_folder"])

                elif kind == "fatal_error":
                    self._finish_run()
                    self.step_var.set("Stopped because of an error.")
                    self.status_var.set(
                        "Any answers received before the error are saved in the "
                        "cache. Fix the problem and press Run again."
                    )
                    self.log(f"ERROR: {message['error']}")
                    messagebox.showerror("Run Failed", message["error"])

        except queue.Empty:
            pass

        self.after(100, self._process_messages)

    def _show_summary(self, summary: dict[str, Any], output_folder: Path) -> None:
        warnings = summary.get("warnings", [])
        for warning in warnings:
            self.log(f"Warning: {warning}")

        if summary.get("stopped") and "total_rows" not in summary:
            self.step_var.set("Stopped.")
            self.status_var.set("Stopped before any questions were sent.")
            return

        lines = [
            f"Notes: {summary['total_rows']:,}",
            f"Reused saved answers: {summary['cached_rows']:,}",
            f"New answers from Poe: {summary['new_answers']:,}",
            f"Disagree answers: {summary['disagree_count']:,}",
            f"Failed (will retry next run): {summary['failed_rows']:,}",
            f"Not sent yet: {summary['not_sent_rows']:,}",
        ]

        if summary.get("stopped"):
            self.step_var.set("Stopped. Answers so far are saved.")
            self.status_var.set("Press Run again to continue where it left off.")
            messagebox.showinfo(
                "Stopped",
                "\n".join(lines)
                + "\n\nNo APKGs were built. Press Run again to send only the "
                "remaining questions.",
            )
            return

        outputs = summary["output_paths"]
        lines.append(f"Notes with feedback in new APKGs: {summary['notes_with_feedback']:,}")
        lines.append(f"New APKG files: {len(outputs):,} in\n{output_folder}")
        lines.append(f"\nReview CSV: {summary['review_csv_path']}")
        lines.append(f"Response cache: {summary['cache_path']}")

        self.step_var.set("Done.")
        self.status_var.set(
            f"Built {len(outputs):,} APKG file(s). "
            f"{summary['failed_rows'] + summary['not_sent_rows']:,} note(s) still "
            "without an answer."
        )

        text = "\n".join(lines)
        if summary["failed_rows"] or summary["not_sent_rows"] or warnings:
            if summary["failed_rows"]:
                text += (
                    "\n\nSome requests failed. Run again with the same model, "
                    "prompt and cache: saved answers are not resent, only the "
                    "missing ones."
                )
            if warnings:
                text += f"\n\n{len(warnings):,} warning(s); see the log."
            messagebox.showwarning("Finished With Some Gaps", text)
        else:
            messagebox.showinfo("Finished", text)


if __name__ == "__main__":
    app = AnkiPoePipelineApp()
    app.mainloop()
