from __future__ import annotations

import csv
import hashlib
import html
import json
import os
import queue
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox, ttk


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
# Settings storage
# ---------------------------------------------------------------------
def app_settings_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))

    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"

    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))

    folder = base / "APKG_to_CSV_Exporter"
    folder.mkdir(parents=True, exist_ok=True)

    return folder


SETTINGS_FILE = app_settings_dir() / "settings.json"


def load_settings() -> dict[str, str]:
    if not SETTINGS_FILE.exists():
        return {}

    try:
        with SETTINGS_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)

        return data if isinstance(data, dict) else {}

    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(settings: dict[str, str]) -> None:
    try:
        with SETTINGS_FILE.open("w", encoding="utf-8") as file:
            json.dump(settings, file, indent=2)

    except OSError:
        pass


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


def export_apkgs_to_csv(
    apkg_paths: list[Path],
    output_path: Path,
    progress_callback,
) -> tuple[int, list[str]]:
    all_rows: list[dict[str, str]] = []
    errors: list[str] = []
    total_files = len(apkg_paths)

    for index, apkg_path in enumerate(apkg_paths, start=1):
        progress_callback(
            index - 1,
            total_files,
            f"Reading: {apkg_path.name}",
        )

        try:
            rows = extract_rows_from_apkg(apkg_path)
            all_rows.extend(rows)

        except zipfile.BadZipFile:
            errors.append(
                f"{apkg_path.name}: Not a valid ZIP/APKG file."
            )

        except sqlite3.DatabaseError as error:
            errors.append(
                f"{apkg_path.name}: Could not read the Anki database ({error})."
            )

        except Exception as error:
            errors.append(f"{apkg_path.name}: {error}")

    progress_callback(
        total_files,
        total_files,
        "Writing CSV...",
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open(
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as csv_file:
        writer = csv.DictWriter(
            csv_file,
            fieldnames=OUTPUT_FIELDS,
            extrasaction="ignore",
        )

        writer.writeheader()
        writer.writerows(all_rows)

    return len(all_rows), errors


# ---------------------------------------------------------------------
# Tkinter application
# ---------------------------------------------------------------------
class APKGToCSVApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()

        self.title("APKG to CSV Exporter")
        self.geometry("950x650")
        self.minsize(780, 520)

        self.settings = load_settings()
        self.message_queue: queue.Queue = queue.Queue()
        self.scanned_files: list[Path] = []

        self.source_folder_var = tk.StringVar(
            value=self.settings.get("source_folder", "")
        )

        self.output_file_var = tk.StringVar(
            value=self.settings.get("output_file", "")
        )

        self.include_subfolders_var = tk.BooleanVar(
            value=self.settings.get("include_subfolders", "false") == "true"
        )

        self.status_var = tk.StringVar(
            value="Choose a folder, scan for APKG files, then export."
        )

        self.build_interface()

        self.after(100, self.process_message_queue)

        saved_folder = Path(self.source_folder_var.get())

        if saved_folder.is_dir():
            self.scan_folder()

    def build_interface(self) -> None:
        main = ttk.Frame(self, padding=14)
        main.pack(fill="both", expand=True)

        ttk.Label(
            main,
            text="1. Source folder containing .apkg files",
        ).grid(row=0, column=0, sticky="w")

        source_row = ttk.Frame(main)
        source_row.grid(row=1, column=0, sticky="ew", pady=(4, 12))
        source_row.columnconfigure(0, weight=1)

        ttk.Entry(
            source_row,
            textvariable=self.source_folder_var,
        ).grid(row=0, column=0, sticky="ew")

        ttk.Button(
            source_row,
            text="Browse Folder...",
            command=self.choose_source_folder,
        ).grid(row=0, column=1, padx=(8, 0))

        ttk.Checkbutton(
            main,
            text="Include subfolders",
            variable=self.include_subfolders_var,
        ).grid(row=2, column=0, sticky="w")

        ttk.Button(
            main,
            text="Scan for APKG Files",
            command=self.scan_folder,
        ).grid(row=3, column=0, sticky="w", pady=(6, 12))

        ttk.Label(
            main,
            text="2. Select APKG files to include",
        ).grid(row=4, column=0, sticky="w")

        list_frame = ttk.Frame(main)
        list_frame.grid(row=5, column=0, sticky="nsew", pady=(4, 8))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)

        self.file_listbox = tk.Listbox(
            list_frame,
            selectmode=tk.EXTENDED,
            height=14,
        )

        self.file_listbox.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(
            list_frame,
            orient="vertical",
            command=self.file_listbox.yview,
        )

        scrollbar.grid(row=0, column=1, sticky="ns")
        self.file_listbox.configure(yscrollcommand=scrollbar.set)

        file_buttons = ttk.Frame(main)
        file_buttons.grid(row=6, column=0, sticky="w", pady=(0, 12))

        ttk.Button(
            file_buttons,
            text="Select All",
            command=self.select_all_files,
        ).pack(side="left")

        ttk.Button(
            file_buttons,
            text="Clear Selection",
            command=self.clear_file_selection,
        ).pack(side="left", padx=(8, 0))

        ttk.Label(
            main,
            text="3. Output CSV file",
        ).grid(row=7, column=0, sticky="w")

        output_row = ttk.Frame(main)
        output_row.grid(row=8, column=0, sticky="ew", pady=(4, 12))
        output_row.columnconfigure(0, weight=1)

        ttk.Entry(
            output_row,
            textvariable=self.output_file_var,
        ).grid(row=0, column=0, sticky="ew")

        ttk.Button(
            output_row,
            text="Choose CSV Location...",
            command=self.choose_output_file,
        ).grid(row=0, column=1, padx=(8, 0))

        self.progress = ttk.Progressbar(
            main,
            mode="determinate",
        )

        self.progress.grid(row=9, column=0, sticky="ew", pady=(4, 6))

        ttk.Label(
            main,
            textvariable=self.status_var,
            wraplength=850,
        ).grid(row=10, column=0, sticky="w")

        self.export_button = ttk.Button(
            main,
            text="Export Selected APKG Files to CSV",
            command=self.start_export,
        )

        self.export_button.grid(row=11, column=0, sticky="w", pady=(10, 0))

        main.columnconfigure(0, weight=1)
        main.rowconfigure(5, weight=1)

    def choose_source_folder(self) -> None:
        initial_directory = self.source_folder_var.get() or str(Path.home())

        folder = filedialog.askdirectory(
            title="Choose Folder Containing APKG Files",
            initialdir=initial_directory,
        )

        if folder:
            self.source_folder_var.set(folder)
            self.scan_folder()

    def choose_output_file(self) -> None:
        current_output = self.output_file_var.get()

        if current_output:
            initial_directory = str(Path(current_output).parent)
            initial_file = Path(current_output).name

        else:
            initial_directory = self.settings.get(
                "output_folder",
                self.source_folder_var.get() or str(Path.home()),
            )

            initial_file = "anki_apkg_export.csv"

        output_file = filedialog.asksaveasfilename(
            title="Save Exported CSV As",
            initialdir=initial_directory,
            initialfile=initial_file,
            defaultextension=".csv",
            filetypes=[
                ("CSV files", "*.csv"),
            ],
        )

        if output_file:
            self.output_file_var.set(output_file)

    def scan_folder(self) -> None:
        folder = Path(self.source_folder_var.get()).expanduser()

        if not folder.is_dir():
            messagebox.showerror(
                "Folder Not Found",
                "Choose a valid folder containing APKG files.",
            )
            return

        pattern = "**/*.apkg" if self.include_subfolders_var.get() else "*.apkg"

        apkg_files = sorted(
            (
                path
                for path in folder.glob(pattern)
                if path.is_file()
            ),
            key=lambda path: path.name.lower(),
        )

        self.file_listbox.delete(0, tk.END)

        for path in apkg_files:
            try:
                display_name = str(path.relative_to(folder))
            except ValueError:
                display_name = str(path)

            self.file_listbox.insert(tk.END, display_name)

        self.scanned_files = apkg_files

        if apkg_files:
            self.select_all_files()

            self.status_var.set(
                f"Found {len(apkg_files)} APKG file(s). All are selected."
            )

        else:
            self.status_var.set(
                "No .apkg files were found in that folder."
            )

    def select_all_files(self) -> None:
        self.file_listbox.select_set(0, tk.END)

    def clear_file_selection(self) -> None:
        self.file_listbox.selection_clear(0, tk.END)

    def selected_apkg_paths(self) -> list[Path]:
        selected_indices = self.file_listbox.curselection()

        return [
            self.scanned_files[index]
            for index in selected_indices
        ]

    def start_export(self) -> None:
        apkg_paths = self.selected_apkg_paths()

        if not apkg_paths:
            messagebox.showwarning(
                "No Files Selected",
                "Select at least one APKG file to export.",
            )
            return

        output_text = self.output_file_var.get().strip()

        if not output_text:
            self.choose_output_file()
            output_text = self.output_file_var.get().strip()

            if not output_text:
                return

        output_path = Path(output_text).expanduser()

        save_settings(
            {
                "source_folder": self.source_folder_var.get(),
                "output_file": str(output_path),
                "output_folder": str(output_path.parent),
                "include_subfolders": str(
                    self.include_subfolders_var.get()
                ).lower(),
            }
        )

        self.export_button.configure(state="disabled")

        self.progress.configure(
            maximum=len(apkg_paths),
            value=0,
        )

        self.status_var.set("Starting export...")

        worker = threading.Thread(
            target=self.export_worker,
            args=(apkg_paths, output_path),
            daemon=True,
        )

        worker.start()

    def export_worker(
        self,
        apkg_paths: list[Path],
        output_path: Path,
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
            row_count, errors = export_apkgs_to_csv(
                apkg_paths=apkg_paths,
                output_path=output_path,
                progress_callback=progress_callback,
            )

            self.message_queue.put(
                {
                    "type": "complete",
                    "row_count": row_count,
                    "errors": errors,
                    "output_path": output_path,
                }
            )

        except Exception as error:
            self.message_queue.put(
                {
                    "type": "fatal_error",
                    "error": str(error),
                }
            )

    def process_message_queue(self) -> None:
        try:
            while True:
                message = self.message_queue.get_nowait()
                message_type = message["type"]

                if message_type == "progress":
                    self.progress.configure(
                        maximum=max(message["total"], 1),
                        value=message["current"],
                    )

                    self.status_var.set(message["message"])

                elif message_type == "complete":
                    self.progress.configure(
                        value=self.progress.cget("maximum")
                    )

                    self.export_button.configure(state="normal")

                    row_count = message["row_count"]
                    errors = message["errors"]
                    output_path = message["output_path"]

                    self.status_var.set(
                        f"Finished: exported {row_count:,} note(s) to {output_path}"
                    )

                    if errors:
                        preview = "\n".join(
                            f"• {error}"
                            for error in errors[:10]
                        )

                        extra_errors = ""

                        if len(errors) > 10:
                            extra_errors = (
                                f"\n\nPlus {len(errors) - 10} additional error(s)."
                            )

                        messagebox.showwarning(
                            "Export Completed with Warnings",
                            f"Exported {row_count:,} note(s) to:\n"
                            f"{output_path}\n\n"
                            f"Some packages could not be processed:\n"
                            f"{preview}{extra_errors}",
                        )

                    else:
                        messagebox.showinfo(
                            "Export Complete",
                            f"Exported {row_count:,} note(s) to:\n{output_path}",
                        )

                elif message_type == "fatal_error":
                    self.export_button.configure(state="normal")
                    self.status_var.set("Export failed.")

                    messagebox.showerror(
                        "Export Failed",
                        message["error"],
                    )

        except queue.Empty:
            pass

        self.after(100, self.process_message_queue)


if __name__ == "__main__":
    app = APKGToCSVApp()
    app.mainloop()