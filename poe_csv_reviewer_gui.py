from __future__ import annotations

import csv
import hashlib
import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


# ============================================================
# POE API SETTINGS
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
# SETTINGS STORAGE
# ============================================================

def application_settings_folder() -> Path:
    """Return a local folder for non-sensitive app settings."""
    if sys.platform == "win32":
        base_folder = Path(os.environ.get("APPDATA", str(Path.home())))
    elif sys.platform == "darwin":
        base_folder = Path.home() / "Library" / "Application Support"
    else:
        base_folder = Path(
            os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
        )

    folder = base_folder / "Poe_CSV_Reviewer"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


SETTINGS_FILE = application_settings_folder() / "settings.json"


def load_settings() -> dict[str, Any]:
    """Load non-sensitive saved settings. API keys are never saved."""
    if not SETTINGS_FILE.exists():
        return {}

    try:
        with SETTINGS_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(settings: dict[str, Any]) -> None:
    """Save non-sensitive persistent settings."""
    try:
        with SETTINGS_FILE.open("w", encoding="utf-8") as file:
            json.dump(settings, file, indent=2)
    except OSError:
        pass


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


# ============================================================
# CSV HELPERS
# ============================================================

def read_input_csv(
    input_path: Path,
) -> tuple[list[str], list[dict[str, str]]]:
    """
    Read the input CSV.

    Required column:
        ID_readable

    All source columns are retained in the output CSV.
    """
    with input_path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as file:
        reader = csv.DictReader(file)

        if not reader.fieldnames:
            raise ValueError("The input CSV has no header row.")

        headers = [
            str(header).strip()
            for header in reader.fieldnames
            if header is not None
        ]

        if not headers:
            raise ValueError("The input CSV has no usable column headers.")

        if "ID_readable" not in headers:
            raise ValueError(
                "The input CSV must contain a column named ID_readable."
            )

        if len(headers) != len(set(headers)):
            raise ValueError(
                "The input CSV has duplicate column names after removing "
                "leading/trailing spaces. Please make every header unique."
            )

        rows: list[dict[str, str]] = []

        for raw_row in reader:
            cleaned_row: dict[str, str] = {}

            for original_key, value in raw_row.items():
                if original_key is None:
                    continue

                cleaned_key = str(original_key).strip()
                cleaned_row[cleaned_key] = "" if value is None else str(value)

            for header in headers:
                cleaned_row.setdefault(header, "")

            rows.append(cleaned_row)

        return headers, rows


def determine_response_column_name(
    input_columns: list[str],
) -> str:
    """
    Use Poe_Response unless that already exists in the source CSV.

    This ensures no original input CSV column is overwritten.
    """
    if "Poe_Response" not in input_columns:
        return "Poe_Response"

    suffix = 1

    while True:
        candidate = f"Poe_Response_AI_{suffix}"

        if candidate not in input_columns:
            return candidate

        suffix += 1


def disagree_output_path_for_output_file(output_path: Path) -> Path:
    """
    Create the second output file path in the same folder.

    Example:
        review.csv -> review_disagree.csv
    """
    return output_path.with_name(
        f"{output_path.stem}_disagree{output_path.suffix}"
    )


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


def get_disagree_rows(
    output_rows: list[dict[str, str]],
    response_column: str,
) -> list[dict[str, str]]:
    """Return only rows whose Poe response begins with Disagree."""
    return [
        row
        for row in output_rows
        if response_starts_with_disagree(
            row.get(response_column, "")
        )
    ]


def write_output_csv(
    output_path: Path,
    output_rows: list[dict[str, str]],
    output_columns: list[str],
) -> None:
    """Safely checkpoint one CSV file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    temporary_path = output_path.with_suffix(".temporary.csv")

    with temporary_path.open(
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=output_columns,
            extrasaction="ignore",
        )

        writer.writeheader()
        writer.writerows(output_rows)

    temporary_path.replace(output_path)


def write_all_output_files(
    output_path: Path,
    disagree_output_path: Path,
    output_rows: list[dict[str, str]],
    output_columns: list[str],
    response_column: str,
) -> int:
    """
    Write both:
    1. Full output CSV.
    2. Disagree-only CSV.

    Returns the number of Disagree rows written.
    """
    write_output_csv(
        output_path=output_path,
        output_rows=output_rows,
        output_columns=output_columns,
    )

    disagree_rows = get_disagree_rows(
        output_rows=output_rows,
        response_column=response_column,
    )

    write_output_csv(
        output_path=disagree_output_path,
        output_rows=disagree_rows,
        output_columns=output_columns,
    )

    return len(disagree_rows)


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
# MAIN APPLICATION
# ============================================================

class PoeCSVReviewerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()

        self.title("Poe CSV Medical Answer Reviewer")
        self.geometry("1080x820")
        self.minsize(760, 600)

        self.settings = load_settings()
        self.message_queue: queue.Queue = queue.Queue()
        self.is_running = False

        # API key remains session-only.
        self.api_key_var = tk.StringVar()

        self.model_mode_var = tk.StringVar(
            value=self.settings.get("model_mode", "dropdown")
        )

        self.model_var = tk.StringVar(
            value=self.settings.get("model_name", "gpt-5.4")
        )

        self.custom_bot_var = tk.StringVar(
            value=self.settings.get("custom_bot_name", "")
        )

        self.input_csv_var = tk.StringVar(
            value=self.settings.get("input_csv", "")
        )

        self.output_csv_var = tk.StringVar(
            value=self.settings.get("output_csv", "")
        )

        self.worker_count_var = tk.StringVar(
            value=str(self.settings.get("worker_count", "8"))
        )

        self.status_var = tk.StringVar(
            value=(
                "Enter your Poe API key, choose a model, then select "
                "your input and output CSV files."
            )
        )

        self.model_values = list(DEFAULT_MODELS)

        self._build_interface()
        self._load_saved_prompt()
        self._update_model_mode()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.after(100, self._process_gui_messages)

    # --------------------------------------------------------
    # INTERFACE
    # --------------------------------------------------------
    def _build_interface(self) -> None:
        self.scrollable_root = ScrollableFrame(self)
        self.scrollable_root.pack(fill="both", expand=True)

        main = self.scrollable_root.content
        main.configure(padding=14)
        main.columnconfigure(0, weight=1)

        # API key section
        api_frame = ttk.LabelFrame(
            main,
            text="1. Poe API Key",
            padding=10,
        )
        api_frame.grid(
            row=0,
            column=0,
            sticky="ew",
            pady=(0, 10),
        )
        api_frame.columnconfigure(1, weight=1)

        ttk.Label(api_frame, text="Poe API Key:").grid(
            row=0,
            column=0,
            sticky="w",
            padx=(0, 8),
        )

        self.api_key_entry = ttk.Entry(
            api_frame,
            textvariable=self.api_key_var,
            show="•",
        )
        self.api_key_entry.grid(
            row=0,
            column=1,
            sticky="ew",
        )

        ttk.Label(
            api_frame,
            text=(
                "Your API key is used only while this app is open. "
                "It is not saved in settings, output files, or the cache database."
            ),
            wraplength=850,
        ).grid(
            row=1,
            column=1,
            sticky="w",
            pady=(7, 0),
        )

        # Model section
        model_frame = ttk.LabelFrame(
            main,
            text="2. Poe Model or Custom Bot",
            padding=10,
        )
        model_frame.grid(
            row=1,
            column=0,
            sticky="ew",
            pady=(0, 10),
        )
        model_frame.columnconfigure(1, weight=1)

        ttk.Radiobutton(
            model_frame,
            text="Use a model from the dropdown",
            variable=self.model_mode_var,
            value="dropdown",
            command=self._update_model_mode,
        ).grid(
            row=0,
            column=0,
            columnspan=3,
            sticky="w",
        )

        ttk.Label(model_frame, text="Model:").grid(
            row=1,
            column=0,
            sticky="w",
            padx=(22, 8),
            pady=(8, 0),
        )

        self.model_combobox = ttk.Combobox(
            model_frame,
            textvariable=self.model_var,
            values=self.model_values,
            state="normal",
        )
        self.model_combobox.grid(
            row=1,
            column=1,
            sticky="ew",
            pady=(8, 0),
        )

        self.refresh_models_button = ttk.Button(
            model_frame,
            text="Refresh Available Models",
            command=self.refresh_models,
        )
        self.refresh_models_button.grid(
            row=1,
            column=2,
            sticky="e",
            padx=(8, 0),
            pady=(8, 0),
        )

        ttk.Label(
            model_frame,
            text=(
                "The dropdown is editable. Refresh Available Models loads "
                "the live model catalog available to your Poe API account."
            ),
            wraplength=820,
        ).grid(
            row=2,
            column=1,
            sticky="w",
            pady=(6, 0),
        )

        ttk.Separator(
            model_frame,
            orient="horizontal",
        ).grid(
            row=3,
            column=0,
            columnspan=3,
            sticky="ew",
            pady=12,
        )

        ttk.Radiobutton(
            model_frame,
            text="Use a custom public Poe bot/model handle",
            variable=self.model_mode_var,
            value="custom",
            command=self._update_model_mode,
        ).grid(
            row=4,
            column=0,
            columnspan=3,
            sticky="w",
        )

        ttk.Label(model_frame, text="Custom handle:").grid(
            row=5,
            column=0,
            sticky="w",
            padx=(22, 8),
            pady=(8, 0),
        )

        self.custom_bot_entry = ttk.Entry(
            model_frame,
            textvariable=self.custom_bot_var,
        )
        self.custom_bot_entry.grid(
            row=5,
            column=1,
            sticky="ew",
            pady=(8, 0),
        )

        ttk.Label(
            model_frame,
            text=(
                "Enter the exact API model or public bot handle. "
                "For example: gpt-5.4, claude-sonnet-4.6, or a valid "
                "custom handle returned by Poe's model endpoint."
            ),
            wraplength=820,
        ).grid(
            row=6,
            column=1,
            sticky="w",
            pady=(6, 0),
        )

        # Prompt section
        prompt_frame = ttk.LabelFrame(
            main,
            text="3. Persistent Prompt",
            padding=10,
        )
        prompt_frame.grid(
            row=2,
            column=0,
            sticky="ew",
            pady=(0, 10),
        )
        prompt_frame.columnconfigure(0, weight=1)

        ttk.Label(
            prompt_frame,
            text=(
                "Your prompt is saved between sessions. Use {ID_READABLE} "
                "where the question content should be inserted."
            ),
            wraplength=850,
        ).grid(
            row=0,
            column=0,
            sticky="w",
            pady=(0, 7),
        )

        prompt_text_container = ttk.Frame(prompt_frame)
        prompt_text_container.grid(
            row=1,
            column=0,
            sticky="ew",
        )
        prompt_text_container.columnconfigure(0, weight=1)

        self.prompt_text = tk.Text(
            prompt_text_container,
            height=16,
            wrap="word",
        )
        self.prompt_text.grid(
            row=0,
            column=0,
            sticky="ew",
        )

        prompt_scrollbar = ttk.Scrollbar(
            prompt_text_container,
            orient="vertical",
            command=self.prompt_text.yview,
        )
        prompt_scrollbar.grid(
            row=0,
            column=1,
            sticky="ns",
        )

        self.prompt_text.configure(
            yscrollcommand=prompt_scrollbar.set
        )

        # CSV section
        csv_frame = ttk.LabelFrame(
            main,
            text="4. CSV Files",
            padding=10,
        )
        csv_frame.grid(
            row=3,
            column=0,
            sticky="ew",
            pady=(0, 10),
        )
        csv_frame.columnconfigure(1, weight=1)

        ttk.Label(csv_frame, text="Input CSV:").grid(
            row=0,
            column=0,
            sticky="w",
            padx=(0, 8),
        )

        ttk.Entry(
            csv_frame,
            textvariable=self.input_csv_var,
        ).grid(
            row=0,
            column=1,
            sticky="ew",
        )

        ttk.Button(
            csv_frame,
            text="Choose Input CSV...",
            command=self.choose_input_csv,
        ).grid(
            row=0,
            column=2,
            padx=(8, 0),
        )

        ttk.Label(csv_frame, text="Output CSV:").grid(
            row=1,
            column=0,
            sticky="w",
            padx=(0, 8),
            pady=(10, 0),
        )

        ttk.Entry(
            csv_frame,
            textvariable=self.output_csv_var,
        ).grid(
            row=1,
            column=1,
            sticky="ew",
            pady=(10, 0),
        )

        ttk.Button(
            csv_frame,
            text="Choose Output CSV...",
            command=self.choose_output_csv,
        ).grid(
            row=1,
            column=2,
            padx=(8, 0),
            pady=(10, 0),
        )

        ttk.Label(
            csv_frame,
            text=(
                "Required input column: ID_readable. Every original input "
                "column will be copied to the main output CSV. A second "
                "CSV ending in _disagree.csv will automatically be created "
                "in the same folder and will contain only Poe responses "
                "starting with Disagree."
            ),
            wraplength=850,
        ).grid(
            row=2,
            column=1,
            sticky="w",
            pady=(9, 0),
        )

        # Parallel processing section
        parallel_frame = ttk.LabelFrame(
            main,
            text="5. Parallel Processing",
            padding=10,
        )
        parallel_frame.grid(
            row=4,
            column=0,
            sticky="ew",
            pady=(0, 10),
        )

        ttk.Label(
            parallel_frame,
            text="Parallel requests:",
        ).grid(
            row=0,
            column=0,
            sticky="w",
        )

        self.worker_spinbox = tk.Spinbox(
            parallel_frame,
            from_=1,
            to=30,
            width=7,
            textvariable=self.worker_count_var,
        )
        self.worker_spinbox.grid(
            row=0,
            column=1,
            sticky="w",
            padx=(8, 10),
        )

        ttk.Label(
            parallel_frame,
            text=(
                "Recommended: 5 to 10. Larger values can increase the "
                "chance of Poe rate-limit errors."
            ),
            wraplength=760,
        ).grid(
            row=0,
            column=2,
            sticky="w",
        )

        # Progress section
        progress_frame = ttk.LabelFrame(
            main,
            text="6. Processing Progress",
            padding=10,
        )
        progress_frame.grid(
            row=5,
            column=0,
            sticky="ew",
            pady=(0, 10),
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
            wraplength=900,
            justify="left",
        ).grid(
            row=1,
            column=0,
            sticky="w",
            pady=(9, 0),
        )

        self.run_button = ttk.Button(
            main,
            text="Run Poe Review on CSV",
            command=self.start_processing,
        )
        self.run_button.grid(
            row=6,
            column=0,
            sticky="w",
            pady=(2, 20),
        )

    # --------------------------------------------------------
    # SETTINGS
    # --------------------------------------------------------
    def _load_saved_prompt(self) -> None:
        saved_prompt = self.settings.get(
            "prompt_text",
            DEFAULT_PROMPT,
        )

        self.prompt_text.delete("1.0", tk.END)
        self.prompt_text.insert("1.0", saved_prompt)

    def _save_gui_settings(self) -> None:
        settings = {
            "model_mode": self.model_mode_var.get(),
            "model_name": self.model_var.get().strip(),
            "custom_bot_name": self.custom_bot_var.get().strip(),
            "input_csv": self.input_csv_var.get().strip(),
            "output_csv": self.output_csv_var.get().strip(),
            "worker_count": self.worker_count_var.get().strip(),
            "prompt_text": self.prompt_text.get("1.0", "end-1c"),
        }

        save_settings(settings)

    def _on_close(self) -> None:
        self._save_gui_settings()
        self.destroy()

    # --------------------------------------------------------
    # MODEL CHOICE
    # --------------------------------------------------------
    def _update_model_mode(self) -> None:
        if self.model_mode_var.get() == "custom":
            self.model_combobox.configure(state="disabled")
            self.refresh_models_button.configure(state="disabled")
            self.custom_bot_entry.configure(state="normal")
        else:
            self.model_combobox.configure(state="normal")
            self.refresh_models_button.configure(state="normal")
            self.custom_bot_entry.configure(state="disabled")

    def selected_model_name(self) -> str:
        if self.model_mode_var.get() == "custom":
            return self.custom_bot_var.get().strip()

        return self.model_var.get().strip()

    # --------------------------------------------------------
    # FILE SELECTION
    # --------------------------------------------------------
    def choose_input_csv(self) -> None:
        existing_path = self.input_csv_var.get().strip()

        if existing_path:
            initial_directory = str(
                Path(existing_path).expanduser().parent
            )
        else:
            initial_directory = str(Path.home())

        selected_file = filedialog.askopenfilename(
            title="Choose Input CSV with ID_readable",
            initialdir=initial_directory,
            filetypes=[
                ("CSV files", "*.csv"),
                ("All files", "*.*"),
            ],
        )

        if not selected_file:
            return

        self.input_csv_var.set(selected_file)

        if not self.output_csv_var.get().strip():
            input_path = Path(selected_file)

            suggested_output = input_path.with_name(
                f"{input_path.stem}_poe_review.csv"
            )

            self.output_csv_var.set(str(suggested_output))

        self._save_gui_settings()

    def choose_output_csv(self) -> None:
        existing_path = self.output_csv_var.get().strip()

        if existing_path:
            path = Path(existing_path).expanduser()
            initial_directory = str(path.parent)
            initial_filename = path.name
        else:
            initial_directory = str(Path.home())
            initial_filename = "poe_review_output.csv"

        selected_file = filedialog.asksaveasfilename(
            title="Choose Output CSV Location",
            initialdir=initial_directory,
            initialfile=initial_filename,
            defaultextension=".csv",
            filetypes=[
                ("CSV files", "*.csv"),
            ],
        )

        if selected_file:
            self.output_csv_var.set(selected_file)
            self._save_gui_settings()

    # --------------------------------------------------------
    # MODEL LIST REFRESH
    # --------------------------------------------------------
    def refresh_models(self) -> None:
        api_key = self.api_key_var.get().strip()

        if not api_key:
            messagebox.showwarning(
                "Poe API Key Required",
                "Enter your Poe API key before refreshing the model list.",
            )
            return

        self.refresh_models_button.configure(state="disabled")
        self.status_var.set("Loading currently available Poe models...")

        thread = threading.Thread(
            target=self._refresh_models_worker,
            args=(api_key,),
            daemon=True,
        )
        thread.start()

    def _refresh_models_worker(self, api_key: str) -> None:
        try:
            models = get_poe_models(api_key)

            self.message_queue.put(
                {
                    "type": "models_loaded",
                    "models": models,
                }
            )

        except Exception as error:
            self.message_queue.put(
                {
                    "type": "models_error",
                    "error": str(error),
                }
            )

    # --------------------------------------------------------
    # START RUN
    # --------------------------------------------------------
    def start_processing(self) -> None:
        if self.is_running:
            return

        api_key = self.api_key_var.get().strip()
        model_name = self.selected_model_name()
        input_csv_text = self.input_csv_var.get().strip()
        output_csv_text = self.output_csv_var.get().strip()

        prompt_template = self.prompt_text.get(
            "1.0",
            "end-1c",
        ).strip()

        if not api_key:
            messagebox.showerror(
                "Missing API Key",
                "Enter your Poe API key.",
            )
            return

        if not model_name:
            messagebox.showerror(
                "Missing Model",
                "Select or type a Poe model/bot name.",
            )
            return

        if not input_csv_text:
            messagebox.showerror(
                "Missing Input CSV",
                "Choose the CSV containing the ID_readable column.",
            )
            return

        if not output_csv_text:
            messagebox.showerror(
                "Missing Output CSV",
                "Choose where the output CSV should be saved.",
            )
            return

        if "{ID_READABLE}" not in prompt_template:
            messagebox.showerror(
                "Prompt Placeholder Missing",
                "Your prompt must contain {ID_READABLE}.",
            )
            return

        try:
            worker_count = int(self.worker_count_var.get())

            if not 1 <= worker_count <= 30:
                raise ValueError

        except ValueError:
            messagebox.showerror(
                "Invalid Parallel Request Count",
                "Parallel requests must be a whole number from 1 to 30.",
            )
            return

        input_path = Path(input_csv_text).expanduser()
        output_path = Path(output_csv_text).expanduser()

        if not input_path.is_file():
            messagebox.showerror(
                "Input CSV Not Found",
                "The input CSV file does not exist.",
            )
            return

        self._save_gui_settings()

        self.is_running = True
        self.run_button.configure(state="disabled")

        self.progress.configure(value=0, maximum=1)

        self.status_var.set(
            "Reading CSV and checking cached answers..."
        )

        thread = threading.Thread(
            target=self._processing_worker,
            args=(
                api_key,
                model_name,
                prompt_template,
                input_path,
                output_path,
                worker_count,
            ),
            daemon=True,
        )
        thread.start()

    # --------------------------------------------------------
    # MAIN PROCESSING THREAD
    # --------------------------------------------------------
    def _processing_worker(
        self,
        api_key: str,
        model_name: str,
        prompt_template: str,
        input_path: Path,
        output_path: Path,
        worker_count: int,
    ) -> None:
        cache_connection: sqlite3.Connection | None = None

        try:
            input_columns, input_rows = read_input_csv(input_path)

            if not input_rows:
                raise ValueError("The input CSV has no data rows.")

            response_column = determine_response_column_name(
                input_columns
            )

            output_columns = list(input_columns) + [response_column]

            # New second CSV path:
            # example: review.csv -> review_disagree.csv
            disagree_output_path = disagree_output_path_for_output_file(
                output_path
            )

            cache_path = cache_path_for_output_file(output_path)
            cache_connection = open_cache_database(cache_path)

            output_rows: list[dict[str, str]] = []

            for input_row in input_rows:
                copied_row = {
                    column: input_row.get(column, "")
                    for column in input_columns
                }

                copied_row[response_column] = ""
                output_rows.append(copied_row)

            total_rows = len(output_rows)

            self.message_queue.put(
                {
                    "type": "progress_setup",
                    "total_rows": total_rows,
                }
            )

            jobs_by_cache_key: dict[str, dict[str, Any]] = {}

            cached_count = 0
            blank_count = 0

            for row_index, output_row in enumerate(output_rows):
                id_readable = output_row.get(
                    "ID_readable",
                    "",
                ).strip()

                if not id_readable:
                    output_row[response_column] = (
                        "[FAILED] ID_readable is blank."
                    )
                    blank_count += 1
                    continue

                cache_key = create_cache_key(
                    model_name=model_name,
                    prompt_template=prompt_template,
                    id_readable=id_readable,
                )

                cached_response = get_cached_response(
                    cache_connection,
                    cache_key,
                )

                if cached_response is not None:
                    output_row[response_column] = cached_response
                    cached_count += 1
                    continue

                if cache_key not in jobs_by_cache_key:
                    jobs_by_cache_key[cache_key] = {
                        "cache_key": cache_key,
                        "id_readable": id_readable,
                        "row_indexes": [],
                    }

                jobs_by_cache_key[cache_key]["row_indexes"].append(
                    row_index
                )

            jobs = list(jobs_by_cache_key.values())

            api_row_count = sum(
                len(job["row_indexes"])
                for job in jobs
            )

            # Write initial versions of BOTH CSV files immediately.
            disagree_count = write_all_output_files(
                output_path=output_path,
                disagree_output_path=disagree_output_path,
                output_rows=output_rows,
                output_columns=output_columns,
                response_column=response_column,
            )

            response_message = (
                f"Rows loaded: {total_rows:,}. "
                f"Cached: {cached_count:,}. "
                f"Blank ID_readable: {blank_count:,}. "
                f"Rows needing Poe: {api_row_count:,}. "
                f"Unique Poe requests: {len(jobs):,}. "
                f"Current Disagree rows: {disagree_count:,}. "
                f"Output response column: {response_column}."
            )

            self.message_queue.put(
                {
                    "type": "status",
                    "message": response_message,
                }
            )

            if not jobs:
                self.message_queue.put(
                    {
                        "type": "complete",
                        "total_rows": total_rows,
                        "successful_rows": cached_count,
                        "failed_rows": blank_count,
                        "disagree_count": disagree_count,
                        "output_path": output_path,
                        "disagree_output_path": disagree_output_path,
                        "cache_path": cache_path,
                        "response_column": response_column,
                    }
                )
                return

            completed_rows = cached_count + blank_count
            successful_rows = cached_count
            failed_rows = blank_count
            completed_jobs = 0
            total_jobs = len(jobs)

            with ThreadPoolExecutor(
                max_workers=worker_count
            ) as executor:
                future_to_job = {
                    executor.submit(
                        process_one_question,
                        api_key,
                        model_name,
                        prompt_template,
                        job["id_readable"],
                    ): job
                    for job in jobs
                }

                for future in as_completed(future_to_job):
                    job = future_to_job[future]

                    row_indexes = job["row_indexes"]
                    matching_row_count = len(row_indexes)
                    completed_jobs += 1

                    try:
                        response_text = future.result()

                        save_cached_response(
                            connection=cache_connection,
                            cache_key=job["cache_key"],
                            model_name=model_name,
                            prompt_template=prompt_template,
                            id_readable=job["id_readable"],
                            response_text=response_text,
                        )

                        for row_index in row_indexes:
                            output_rows[row_index][
                                response_column
                            ] = response_text

                        successful_rows += matching_row_count
                        completed_rows += matching_row_count

                    except Exception as error:
                        error_text = (
                            "[FAILED - will retry next run] "
                            f"{error}"
                        )

                        for row_index in row_indexes:
                            output_rows[row_index][
                                response_column
                            ] = error_text

                        failed_rows += matching_row_count
                        completed_rows += matching_row_count

                    # Save BOTH CSV files after every completed API request.
                    disagree_count = write_all_output_files(
                        output_path=output_path,
                        disagree_output_path=disagree_output_path,
                        output_rows=output_rows,
                        output_columns=output_columns,
                        response_column=response_column,
                    )

                    remaining_jobs = total_jobs - completed_jobs
                    estimated_active = min(worker_count, remaining_jobs)
                    estimated_queued = max(
                        0,
                        remaining_jobs - estimated_active,
                    )

                    self.message_queue.put(
                        {
                            "type": "progress_update",
                            "completed_rows": completed_rows,
                            "total_rows": total_rows,
                            "message": (
                                f"Completed rows: "
                                f"{completed_rows:,}/{total_rows:,}. "
                                f"Unique Poe requests complete: "
                                f"{completed_jobs:,}/{total_jobs:,}. "
                                f"Disagree rows found: "
                                f"{disagree_count:,}. "
                                f"Estimated active: "
                                f"{estimated_active:,}. "
                                f"Queued: {estimated_queued:,}."
                            ),
                        }
                    )

            # Final write of BOTH CSV files.
            disagree_count = write_all_output_files(
                output_path=output_path,
                disagree_output_path=disagree_output_path,
                output_rows=output_rows,
                output_columns=output_columns,
                response_column=response_column,
            )

            self.message_queue.put(
                {
                    "type": "complete",
                    "total_rows": total_rows,
                    "successful_rows": successful_rows,
                    "failed_rows": failed_rows,
                    "disagree_count": disagree_count,
                    "output_path": output_path,
                    "disagree_output_path": disagree_output_path,
                    "cache_path": cache_path,
                    "response_column": response_column,
                }
            )

        except Exception as error:
            self.message_queue.put(
                {
                    "type": "fatal_error",
                    "error": str(error),
                }
            )

        finally:
            if cache_connection is not None:
                cache_connection.close()

    # --------------------------------------------------------
    # GUI MESSAGE HANDLING
    # --------------------------------------------------------
    def _process_gui_messages(self) -> None:
        try:
            while True:
                message = self.message_queue.get_nowait()
                message_type = message["type"]

                if message_type == "models_loaded":
                    models = message["models"]

                    self.model_values = models
                    self.model_combobox.configure(values=models)

                    current_model = self.model_var.get().strip()

                    if current_model not in models and models:
                        self.model_var.set(models[0])

                    if self.model_mode_var.get() == "dropdown":
                        self.refresh_models_button.configure(
                            state="normal"
                        )

                    self.status_var.set(
                        f"Loaded {len(models):,} current Poe models/bots."
                    )

                    self._save_gui_settings()

                elif message_type == "models_error":
                    if self.model_mode_var.get() == "dropdown":
                        self.refresh_models_button.configure(
                            state="normal"
                        )

                    self.status_var.set(
                        "Could not refresh Poe models."
                    )

                    messagebox.showerror(
                        "Could Not Load Poe Models",
                        message["error"],
                    )

                elif message_type == "progress_setup":
                    self.progress.configure(
                        maximum=max(1, message["total_rows"]),
                        value=0,
                    )

                elif message_type == "status":
                    self.status_var.set(message["message"])

                elif message_type == "progress_update":
                    self.progress.configure(
                        maximum=max(1, message["total_rows"]),
                        value=message["completed_rows"],
                    )

                    self.status_var.set(message["message"])

                elif message_type == "complete":
                    self.is_running = False
                    self.run_button.configure(state="normal")

                    total_rows = message["total_rows"]
                    successful_rows = message["successful_rows"]
                    failed_rows = message["failed_rows"]
                    disagree_count = message["disagree_count"]
                    output_path = message["output_path"]
                    disagree_output_path = message["disagree_output_path"]
                    cache_path = message["cache_path"]
                    response_column = message["response_column"]

                    self.progress.configure(
                        maximum=max(1, total_rows),
                        value=total_rows,
                    )

                    self.status_var.set(
                        f"Finished. Successful/cached rows: "
                        f"{successful_rows:,}. "
                        f"Disagree rows: {disagree_count:,}. "
                        f"Failed rows: {failed_rows:,}. "
                        f"Total rows: {total_rows:,}."
                    )

                    completion_text = (
                        f"Main output CSV saved to:\n\n"
                        f"{output_path}\n\n"
                        f"Disagree-only CSV saved to:\n\n"
                        f"{disagree_output_path}\n\n"
                        f"The Disagree-only CSV includes every original "
                        f"input column plus:\n\n"
                        f"{response_column}\n\n"
                        f"It includes only rows where the Poe response "
                        f"starts with the word Disagree.\n\n"
                        f"Disagree rows: {disagree_count:,}\n"
                        f"Successful or cached rows: {successful_rows:,}\n"
                        f"Failed rows: {failed_rows:,}\n"
                        f"Total rows: {total_rows:,}\n\n"
                        f"Cache database:\n"
                        f"{cache_path}"
                    )

                    if failed_rows > 0:
                        completion_text += (
                            "\n\nRun again with the same model, prompt, "
                            "and output location. Cached successes will "
                            "not be sent to Poe again; only failed items "
                            "will be retried."
                        )

                        messagebox.showwarning(
                            "Processing Finished with Some Failures",
                            completion_text,
                        )

                    else:
                        messagebox.showinfo(
                            "Processing Complete",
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

        self.after(100, self._process_gui_messages)


# ============================================================
# RUN APPLICATION
# ============================================================

if __name__ == "__main__":
    app = PoeCSVReviewerApp()
    app.mainloop()