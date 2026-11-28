from __future__ import annotations

import csv
import html
import json
import os
import queue
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk


# ============================================================
# REQUIRED CSV COLUMNS
# ============================================================

SOURCE_APKG_COLUMN = "Source APKG File"
NOTE_ID_COLUMN = "Note ID"
POE_RESPONSE_COLUMN = "Poe_Response"


# ============================================================
# LLM FEEDBACK SETTINGS
# ============================================================

LLM_FEEDBACK_FIELD_NAME = "LLM_feedback"
LLM_FEEDBACK_TAG = "LLM_feedback"
LLM_FEEDBACK_DECK_SUFFIX = " LLM_feedback"
LLM_FEEDBACK_MODEL_SUFFIX = " LLM_feedback"
LLM_FEEDBACK_TEMPLATE_MARKER = "llm-feedback-section"


# ============================================================
# SETTINGS STORAGE
# ============================================================

def app_settings_dir() -> Path:
    """Return a platform-appropriate settings folder."""
    if sys.platform == "win32":
        base_folder = Path(
            os.environ.get(
                "APPDATA",
                str(Path.home()),
            )
        )

    elif sys.platform == "darwin":
        base_folder = (
            Path.home()
            / "Library"
            / "Application Support"
        )

    else:
        base_folder = Path(
            os.environ.get(
                "XDG_CONFIG_HOME",
                str(Path.home() / ".config"),
            )
        )

    folder = base_folder / "APKG_LLM_Feedback_Builder"
    folder.mkdir(parents=True, exist_ok=True)

    return folder


SETTINGS_FILE = app_settings_dir() / "settings.json"


def load_settings() -> dict[str, Any]:
    """Load non-sensitive GUI settings."""
    if not SETTINGS_FILE.exists():
        return {}

    try:
        with SETTINGS_FILE.open(
            "r",
            encoding="utf-8",
        ) as file:
            settings = json.load(file)

        if isinstance(settings, dict):
            return settings

    except (OSError, json.JSONDecodeError):
        pass

    return {}


def save_settings(settings: dict[str, Any]) -> None:
    """Save GUI settings."""
    try:
        with SETTINGS_FILE.open(
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                settings,
                file,
                indent=2,
            )

    except OSError:
        pass


# ============================================================
# GENERAL HELPERS
# ============================================================

def safe_text(value: Any) -> str:
    """Convert a value to safe string text."""
    if value is None:
        return ""

    return str(value)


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


# ============================================================
# CSV HELPERS
# ============================================================

def read_review_csv(
    csv_path: Path,
) -> tuple[dict[str, dict[int, str]], list[str]]:
    """
    Read the reviewed CSV and organize responses by source APKG filename.

    Accepted Note ID formats:
        1788734023538
        NID-1788734023538
        nid-1788734023538
        1788734023538.0

    Returns:
        {
            "original.apkg": {
                123456789: "Poe response text...",
                987654321: "Another response...",
            }
        },
        warnings
    """
    feedback_by_apkg: dict[str, dict[int, str]] = {}
    warnings: list[str] = []

    with csv_path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as file:
        reader = csv.DictReader(file)

        if not reader.fieldnames:
            raise ValueError(
                "The CSV does not contain a header row."
            )

        # Normalize actual DictReader field names so headers such as
        # "Poe_Response " work correctly.
        reader.fieldnames = [
            safe_text(header).strip()
            for header in reader.fieldnames
        ]

        headers = reader.fieldnames

        required_columns = [
            SOURCE_APKG_COLUMN,
            NOTE_ID_COLUMN,
            POE_RESPONSE_COLUMN,
        ]

        missing_columns = [
            column
            for column in required_columns
            if column not in headers
        ]

        if missing_columns:
            raise ValueError(
                "The selected CSV is missing required column(s):\n\n"
                + "\n".join(
                    f"• {column}"
                    for column in missing_columns
                )
                + "\n\nFound CSV columns:\n"
                + "\n".join(
                    f"• {header}"
                    for header in headers
                )
                + "\n\nUse the CSV generated by your Poe reviewer."
            )

        for row_number, raw_row in enumerate(
            reader,
            start=2,
        ):
            # A malformed row can contain more CSV values than headers.
            if raw_row is None:
                warnings.append(
                    f"CSV row {row_number}: could not be read."
                )
                continue

            source_apkg_name = safe_text(
                raw_row.get(
                    SOURCE_APKG_COLUMN,
                    "",
                )
            ).strip()

            original_note_id_text = safe_text(
                raw_row.get(
                    NOTE_ID_COLUMN,
                    "",
                )
            ).strip()

            poe_response = safe_text(
                raw_row.get(
                    POE_RESPONSE_COLUMN,
                    "",
                )
            ).strip()

            if not source_apkg_name:
                warnings.append(
                    f"CSV row {row_number}: "
                    "Source APKG File is blank."
                )
                continue

            if not original_note_id_text:
                warnings.append(
                    f"CSV row {row_number}: Note ID is blank."
                )
                continue

            # Accept the newer safe CSV text format:
            # NID-1788734023538
            #
            # Also accept the old raw numeric format:
            # 1788734023538
            note_id_text = original_note_id_text

            if note_id_text.upper().startswith("NID-"):
                note_id_text = note_id_text[4:].strip()

            # Handle a possible spreadsheet conversion:
            # 1788734023538.0
            if note_id_text.endswith(".0"):
                note_id_text = note_id_text[:-2]

            if not note_id_text.isdigit():
                warnings.append(
                    f"CSV row {row_number}: invalid Note ID "
                    f"'{original_note_id_text}'."
                )
                continue

            try:
                note_id = int(note_id_text)

            except (ValueError, TypeError):
                warnings.append(
                    f"CSV row {row_number}: invalid Note ID "
                    f"'{original_note_id_text}'."
                )
                continue

            if not poe_response:
                warnings.append(
                    f"CSV row {row_number}: "
                    "Poe_Response is blank."
                )
                continue

            if poe_response.startswith("[FAILED"):
                warnings.append(
                    f"CSV row {row_number}: skipped failed Poe "
                    f"response for Note ID {note_id}."
                )
                continue

            # The CSV may contain a full path; match APKG files using
            # the filename only.
            source_apkg_name = Path(
                source_apkg_name
            ).name

            if source_apkg_name not in feedback_by_apkg:
                feedback_by_apkg[source_apkg_name] = {}

            existing_response = feedback_by_apkg[
                source_apkg_name
            ].get(note_id)

            if (
                existing_response is not None
                and existing_response != poe_response
            ):
                warnings.append(
                    f"CSV row {row_number}: duplicate Note ID "
                    f"{note_id} for {source_apkg_name}; "
                    "keeping the first Poe_Response."
                )
                continue

            feedback_by_apkg[
                source_apkg_name
            ][note_id] = poe_response

    if not feedback_by_apkg:
        warning_preview = "\n".join(
            f"• {warning}"
            for warning in warnings[:20]
        )

        if len(warnings) > 20:
            warning_preview += (
                f"\n• Plus {len(warnings) - 20:,} "
                "additional skipped row(s)."
            )

        raise ValueError(
            "No usable Poe_Response values were found in the CSV.\n\n"
            "Reasons rows were skipped:\n"
            + (
                warning_preview
                if warning_preview
                else (
                    "No detailed row warnings were produced. Check that "
                    "the CSV has data rows beneath its header row."
                )
            )
        )

    return feedback_by_apkg, warnings
# ============================================================
# APKG FILE HELPERS
# ============================================================

def find_apkg_files(
    source_folder: Path,
    include_subfolders: bool,
) -> dict[str, Path]:
    """
    Find APKG files and map filename -> path.

    Raises an error if duplicate APKG filenames exist because the CSV
    only contains the filename, not a full source path.
    """
    pattern = "**/*.apkg" if include_subfolders else "*.apkg"

    apkg_paths = sorted(
        (
            path
            for path in source_folder.glob(pattern)
            if path.is_file()
        ),
        key=lambda item: str(item).lower(),
    )

    files_by_name: dict[str, Path] = {}
    duplicate_names: list[str] = []

    for apkg_path in apkg_paths:
        file_name = apkg_path.name

        if file_name in files_by_name:
            duplicate_names.append(file_name)
            continue

        files_by_name[file_name] = apkg_path

    if duplicate_names:
        unique_duplicates = sorted(set(duplicate_names))

        raise ValueError(
            "Multiple APKG files have the same filename. The CSV "
            "only stores 'Source APKG File', so each original APKG "
            "filename must be unique.\n\nDuplicates:\n"
            + "\n".join(
                f"• {name}"
                for name in unique_duplicates
            )
        )

    return files_by_name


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


def text_to_anki_html(text: str) -> str:
    """
    Safely convert Poe plain text to HTML for display in Anki.

    HTML is escaped so Poe output cannot accidentally break the card.
    Newlines become visible line breaks.
    """
    escaped_text = html.escape(text.strip())

    escaped_text = escaped_text.replace(
        "\r\n",
        "\n",
    ).replace(
        "\r",
        "\n",
    )

    return escaped_text.replace("\n", "<br>")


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

        new_model_id = fresh_ids.new_id()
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
        SELECT id, mid, flds, tags
        FROM notes
        """
    ).fetchall()

    note_id_map: dict[int, int] = {}
    updated_feedback_count = 0
    timestamp = int(time.time())

    for note_id, old_model_id, fields_raw, tags_raw in note_rows:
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
                uuid.uuid4().hex,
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
# PROCESSING WORKER
# ============================================================

def build_feedback_apkgs(
    csv_path: Path,
    source_folder: Path,
    output_folder: Path,
    include_subfolders: bool,
    progress_callback: Callable[[int, int, str], None],
) -> tuple[
    int,
    int,
    int,
    list[Path],
    list[str],
]:
    """
    Build all independent LLM-feedback APKG files.

    Returns:
        source_package_count,
        updated_note_count,
        renamed_deck_count,
        output_paths,
        warnings_and_errors
    """
    feedback_by_apkg, csv_warnings = read_review_csv(csv_path)

    source_apkgs = find_apkg_files(
        source_folder=source_folder,
        include_subfolders=include_subfolders,
    )

    output_folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    warnings_and_errors = list(csv_warnings)
    output_paths: list[Path] = []

    requested_apkg_names = sorted(
        feedback_by_apkg.keys(),
        key=str.lower,
    )

    missing_apkgs = [
        name
        for name in requested_apkg_names
        if name not in source_apkgs
    ]

    for missing_apkg in missing_apkgs:
        warnings_and_errors.append(
            "Could not find original APKG in the selected source "
            f"folder: {missing_apkg}"
        )

    available_apkg_names = [
        name
        for name in requested_apkg_names
        if name in source_apkgs
    ]

    if not available_apkg_names:
        raise ValueError(
            "None of the APKG filenames listed in the CSV were found "
            "in the selected source folder."
        )

    total_packages = len(available_apkg_names)
    total_updated_notes = 0
    total_renamed_decks = 0

    # One shared ID generator means all output packages created in this
    # run receive different IDs.
    fresh_ids = FreshIdFactory()

    for index, apkg_name in enumerate(
        available_apkg_names,
        start=1,
    ):
        source_apkg_path = source_apkgs[apkg_name]

        destination_path = output_apkg_path(
            source_apkg_path=source_apkg_path,
            output_folder=output_folder,
        )

        progress_callback(
            index - 1,
            total_packages,
            (
                f"Processing {index:,}/{total_packages:,}: "
                f"{source_apkg_path.name}"
            ),
        )

        try:
            (
                updated_count,
                renamed_deck_count,
                package_warnings,
            ) = modify_apkg_with_feedback(
                source_apkg_path=source_apkg_path,
                output_path=destination_path,
                feedback_by_note_id=feedback_by_apkg[apkg_name],
                fresh_ids=fresh_ids,
            )

            total_updated_notes += updated_count
            total_renamed_decks += renamed_deck_count

            output_paths.append(destination_path)
            warnings_and_errors.extend(package_warnings)

        except Exception as error:
            warnings_and_errors.append(
                f"{source_apkg_path.name}: {error}"
            )

        progress_callback(
            index,
            total_packages,
            (
                f"Finished {index:,}/{total_packages:,}: "
                f"{source_apkg_path.name}"
            ),
        )

    return (
        total_packages,
        total_updated_notes,
        total_renamed_decks,
        output_paths,
        warnings_and_errors,
    )


# ============================================================
# TKINTER GUI
# ============================================================

class APKGLLMFeedbackApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()

        self.title("APKG LLM Feedback Builder")
        self.geometry("980x680")
        self.minsize(760, 560)

        self.settings = load_settings()
        self.message_queue: queue.Queue = queue.Queue()
        self.is_running = False

        self.csv_path_var = tk.StringVar(
            value=self.settings.get("csv_path", "")
        )

        self.source_folder_var = tk.StringVar(
            value=self.settings.get("source_folder", "")
        )

        self.output_folder_var = tk.StringVar(
            value=self.settings.get("output_folder", "")
        )

        self.include_subfolders_var = tk.BooleanVar(
            value=bool(
                self.settings.get(
                    "include_subfolders",
                    False,
                )
            )
        )

        self.status_var = tk.StringVar(
            value=(
                "Select the reviewed CSV, original APKG folder, "
                "and output folder."
            )
        )

        self.build_interface()

        self.protocol(
            "WM_DELETE_WINDOW",
            self.on_close,
        )

        self.after(
            100,
            self.process_message_queue,
        )

    # --------------------------------------------------------
    # GUI SETUP
    # --------------------------------------------------------
    def build_interface(self) -> None:
        main = ttk.Frame(
            self,
            padding=16,
        )
        main.pack(
            fill="both",
            expand=True,
        )

        main.columnconfigure(0, weight=1)

        instructions = ttk.LabelFrame(
            main,
            text="What This Tool Does",
            padding=10,
        )
        instructions.grid(
            row=0,
            column=0,
            sticky="ew",
            pady=(0, 12),
        )

        ttk.Label(
            instructions,
            text=(
                "This tool reads your reviewed Poe CSV and creates "
                "independent copies of the original APKG files.\n\n"
                "The output uses new Note IDs, GUIDs, Card IDs, Deck "
                "IDs, and Note Type IDs. Therefore, importing the new "
                "APKG creates a separate LLM_feedback deck instead of "
                "updating your original cards.\n\n"
                "Notes with Poe responses receive an LLM_feedback field "
                "and the LLM_feedback tag. The feedback box is shown on "
                "the back of each card with a black background and white "
                "text.\n\n"
                "Example: original.apkg becomes "
                "original_LLM_feedback.apkg.\n\n"
                "Required CSV columns: Source APKG File, Note ID, "
                "Poe_Response."
            ),
            wraplength=880,
            justify="left",
        ).pack(anchor="w")

        csv_frame = ttk.LabelFrame(
            main,
            text="1. Reviewed CSV",
            padding=10,
        )
        csv_frame.grid(
            row=1,
            column=0,
            sticky="ew",
            pady=(0, 12),
        )
        csv_frame.columnconfigure(0, weight=1)

        ttk.Entry(
            csv_frame,
            textvariable=self.csv_path_var,
        ).grid(
            row=0,
            column=0,
            sticky="ew",
        )

        ttk.Button(
            csv_frame,
            text="Choose CSV...",
            command=self.choose_csv,
        ).grid(
            row=0,
            column=1,
            padx=(8, 0),
        )

        source_frame = ttk.LabelFrame(
            main,
            text="2. Folder Containing Original APKG Files",
            padding=10,
        )
        source_frame.grid(
            row=2,
            column=0,
            sticky="ew",
            pady=(0, 12),
        )
        source_frame.columnconfigure(0, weight=1)

        ttk.Entry(
            source_frame,
            textvariable=self.source_folder_var,
        ).grid(
            row=0,
            column=0,
            sticky="ew",
        )

        ttk.Button(
            source_frame,
            text="Choose Folder...",
            command=self.choose_source_folder,
        ).grid(
            row=0,
            column=1,
            padx=(8, 0),
        )

        ttk.Checkbutton(
            source_frame,
            text="Search subfolders for APKG files",
            variable=self.include_subfolders_var,
        ).grid(
            row=1,
            column=0,
            sticky="w",
            pady=(8, 0),
        )

        ttk.Label(
            source_frame,
            text=(
                "Original APKG files are required so this tool can "
                "preserve media, templates, tags, deck structure, "
                "card scheduling, and review history."
            ),
            wraplength=820,
        ).grid(
            row=2,
            column=0,
            sticky="w",
            pady=(7, 0),
        )

        output_frame = ttk.LabelFrame(
            main,
            text="3. Output Folder for New LLM Feedback APKG Files",
            padding=10,
        )
        output_frame.grid(
            row=3,
            column=0,
            sticky="ew",
            pady=(0, 12),
        )
        output_frame.columnconfigure(0, weight=1)

        ttk.Entry(
            output_frame,
            textvariable=self.output_folder_var,
        ).grid(
            row=0,
            column=0,
            sticky="ew",
        )

        ttk.Button(
            output_frame,
            text="Choose Folder...",
            command=self.choose_output_folder,
        ).grid(
            row=0,
            column=1,
            padx=(8, 0),
        )

        ttk.Label(
            output_frame,
            text=(
                "Your original APKG files are never changed. This tool "
                "writes independent copies to the selected output folder."
            ),
            wraplength=820,
        ).grid(
            row=1,
            column=0,
            sticky="w",
            pady=(7, 0),
        )

        progress_frame = ttk.LabelFrame(
            main,
            text="4. Progress",
            padding=10,
        )
        progress_frame.grid(
            row=4,
            column=0,
            sticky="ew",
            pady=(0, 12),
        )
        progress_frame.columnconfigure(0, weight=1)

        self.progress = ttk.Progressbar(
            progress_frame,
            mode="determinate",
        )
        self.progress.grid(
            row=0,
            column=0,
            sticky="ew",
        )

        ttk.Label(
            progress_frame,
            textvariable=self.status_var,
            wraplength=860,
            justify="left",
        ).grid(
            row=1,
            column=0,
            sticky="w",
            pady=(8, 0),
        )

        self.run_button = ttk.Button(
            main,
            text="Create New Independent APKG Files",
            command=self.start_processing,
        )
        self.run_button.grid(
            row=5,
            column=0,
            sticky="w",
            pady=(2, 0),
        )

    # --------------------------------------------------------
    # SETTINGS
    # --------------------------------------------------------
    def save_gui_settings(self) -> None:
        save_settings(
            {
                "csv_path": self.csv_path_var.get().strip(),
                "source_folder": (
                    self.source_folder_var.get().strip()
                ),
                "output_folder": (
                    self.output_folder_var.get().strip()
                ),
                "include_subfolders": (
                    self.include_subfolders_var.get()
                ),
            }
        )

    def on_close(self) -> None:
        self.save_gui_settings()
        self.destroy()

    # --------------------------------------------------------
    # FILE / FOLDER SELECTION
    # --------------------------------------------------------
    def choose_csv(self) -> None:
        current_path = self.csv_path_var.get().strip()

        if current_path:
            initial_directory = str(
                Path(current_path).expanduser().parent
            )
        else:
            initial_directory = str(Path.home())

        selected_file = filedialog.askopenfilename(
            title="Choose Reviewed CSV File",
            initialdir=initial_directory,
            filetypes=[
                ("CSV files", "*.csv"),
                ("All files", "*.*"),
            ],
        )

        if not selected_file:
            return

        self.csv_path_var.set(selected_file)

        if not self.output_folder_var.get().strip():
            self.output_folder_var.set(
                str(
                    Path(selected_file)
                    .expanduser()
                    .parent
                )
            )

        self.save_gui_settings()

    def choose_source_folder(self) -> None:
        current_folder = self.source_folder_var.get().strip()

        selected_folder = filedialog.askdirectory(
            title="Choose Folder Containing Original APKG Files",
            initialdir=current_folder or str(Path.home()),
        )

        if not selected_folder:
            return

        self.source_folder_var.set(selected_folder)
        self.save_gui_settings()

    def choose_output_folder(self) -> None:
        current_folder = self.output_folder_var.get().strip()

        selected_folder = filedialog.askdirectory(
            title="Choose Output Folder for New APKG Files",
            initialdir=current_folder or str(Path.home()),
        )

        if not selected_folder:
            return

        self.output_folder_var.set(selected_folder)
        self.save_gui_settings()

    # --------------------------------------------------------
    # START PROCESSING
    # --------------------------------------------------------
    def start_processing(self) -> None:
        if self.is_running:
            return

        csv_text = self.csv_path_var.get().strip()
        source_folder_text = (
            self.source_folder_var.get().strip()
        )
        output_folder_text = (
            self.output_folder_var.get().strip()
        )

        if not csv_text:
            messagebox.showerror(
                "CSV Required",
                "Choose the reviewed CSV file first.",
            )
            return

        if not source_folder_text:
            messagebox.showerror(
                "Original APKG Folder Required",
                "Choose the folder containing the original APKG "
                "files.",
            )
            return

        if not output_folder_text:
            messagebox.showerror(
                "Output Folder Required",
                "Choose an output folder for the new APKG files.",
            )
            return

        csv_path = Path(csv_text).expanduser()
        source_folder = Path(
            source_folder_text
        ).expanduser()
        output_folder = Path(
            output_folder_text
        ).expanduser()

        if not csv_path.is_file():
            messagebox.showerror(
                "CSV Not Found",
                "The selected CSV file does not exist.",
            )
            return

        if not source_folder.is_dir():
            messagebox.showerror(
                "Source Folder Not Found",
                "The selected original APKG folder does not exist.",
            )
            return

        try:
            output_folder.mkdir(
                parents=True,
                exist_ok=True,
            )

        except OSError as error:
            messagebox.showerror(
                "Cannot Create Output Folder",
                str(error),
            )
            return

        self.save_gui_settings()

        self.is_running = True
        self.run_button.configure(state="disabled")

        self.progress.configure(
            maximum=1,
            value=0,
        )

        self.status_var.set(
            "Reading CSV and preparing independent APKG files..."
        )

        worker = threading.Thread(
            target=self.processing_worker,
            args=(
                csv_path,
                source_folder,
                output_folder,
                self.include_subfolders_var.get(),
            ),
            daemon=True,
        )

        worker.start()

    def processing_worker(
        self,
        csv_path: Path,
        source_folder: Path,
        output_folder: Path,
        include_subfolders: bool,
    ) -> None:
        def progress_callback(
            current: int,
            total: int,
            message: str,
        ) -> None:
            self.message_queue.put(
                {
                    "type": "progress",
                    "current": current,
                    "total": total,
                    "message": message,
                }
            )

        try:
            (
                package_count,
                updated_note_count,
                renamed_deck_count,
                output_paths,
                warnings_and_errors,
            ) = build_feedback_apkgs(
                csv_path=csv_path,
                source_folder=source_folder,
                output_folder=output_folder,
                include_subfolders=include_subfolders,
                progress_callback=progress_callback,
            )

            self.message_queue.put(
                {
                    "type": "complete",
                    "package_count": package_count,
                    "updated_note_count": updated_note_count,
                    "renamed_deck_count": renamed_deck_count,
                    "output_paths": output_paths,
                    "warnings_and_errors": warnings_and_errors,
                    "output_folder": output_folder,
                }
            )

        except Exception as error:
            self.message_queue.put(
                {
                    "type": "fatal_error",
                    "error": str(error),
                }
            )

    # --------------------------------------------------------
    # GUI MESSAGE QUEUE
    # --------------------------------------------------------
    def process_message_queue(self) -> None:
        try:
            while True:
                message = self.message_queue.get_nowait()
                message_type = message["type"]

                if message_type == "progress":
                    current = message["current"]
                    total = message["total"]

                    self.progress.configure(
                        maximum=max(1, total),
                        value=current,
                    )

                    self.status_var.set(message["message"])

                elif message_type == "complete":
                    self.is_running = False
                    self.run_button.configure(state="normal")

                    package_count = message["package_count"]
                    updated_note_count = message[
                        "updated_note_count"
                    ]
                    renamed_deck_count = message[
                        "renamed_deck_count"
                    ]
                    output_paths = message["output_paths"]
                    warnings_and_errors = message[
                        "warnings_and_errors"
                    ]
                    output_folder = message["output_folder"]

                    self.progress.configure(
                        maximum=max(1, package_count),
                        value=package_count,
                    )

                    self.status_var.set(
                        f"Finished. Created {len(output_paths):,} "
                        "independent APKG file(s) with feedback on "
                        f"{updated_note_count:,} note(s)."
                    )

                    output_preview = "\n".join(
                        f"• {path.name}"
                        for path in output_paths[:12]
                    )

                    if len(output_paths) > 12:
                        output_preview += (
                            f"\n• Plus "
                            f"{len(output_paths) - 12:,} more file(s)"
                        )

                    completion_text = (
                        f"New independent APKG files created: "
                        f"{len(output_paths):,}\n"
                        f"Notes updated with LLM feedback: "
                        f"{updated_note_count:,}\n"
                        f"Notes tagged '{LLM_FEEDBACK_TAG}': "
                        f"{updated_note_count:,}\n"
                        f"Deck titles renamed with LLM_feedback: "
                        f"{renamed_deck_count:,}\n\n"
                        "Every copied note/card/deck/note type was "
                        "assigned a new internal ID. Copied notes were "
                        "also given new GUIDs, so importing these APKG "
                        "files will create separate cards rather than "
                        "update the original cards.\n\n"
                        f"Output folder:\n{output_folder}\n\n"
                        f"Created files:\n{output_preview}"
                    )

                    if warnings_and_errors:
                        warning_preview = "\n".join(
                            f"• {warning}"
                            for warning in warnings_and_errors[:12]
                        )

                        if len(warnings_and_errors) > 12:
                            warning_preview += (
                                "\n• Plus "
                                f"{len(warnings_and_errors) - 12:,} "
                                "additional warning(s)"
                            )

                        completion_text += (
                            "\n\nWarnings / skipped items:\n"
                            f"{warning_preview}"
                        )

                        messagebox.showwarning(
                            "Finished With Warnings",
                            completion_text,
                        )

                    else:
                        messagebox.showinfo(
                            "Independent APKG Files Created",
                            completion_text,
                        )

                elif message_type == "fatal_error":
                    self.is_running = False
                    self.run_button.configure(state="normal")

                    self.status_var.set(
                        "Processing stopped because of an error."
                    )

                    messagebox.showerror(
                        "Processing Error",
                        message["error"],
                    )

        except queue.Empty:
            pass

        self.after(
            100,
            self.process_message_queue,
        )


# ============================================================
# RUN APPLICATION
# ============================================================

if __name__ == "__main__":
    app = APKGLLMFeedbackApp()
    app.mainloop()