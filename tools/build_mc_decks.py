"""
Build multiple-choice Anki decks with LLM feedback from plain-text content files.

Each *.txt file in CONTENT_DIR holds multiple-choice cards (see
examples/sample_content.txt for the format).
The script builds a plain "MC Calgary" source deck from a template APKG
(the original note type, id 1607345344), then runs the pipeline's own
modify_apkg_with_feedback() so the output matches the GUI's LLM_feedback
decks exactly: shared "MC Calgary LLM_feedback" note type (id 1842698020440),
Markdown -> HTML feedback, blur disabled by default, stable GUIDs.

Usage:
    python tools/build_mc_decks.py anki_poe_pipeline_gui.py TEMPLATE.apkg CONTENT_DIR OUT_DIR \
        [--parent-deck "My Deck"] [--guid-prefix md-] [--base-id 1700000000000]

TEMPLATE.apkg must be an exported deck that uses the "MC Calgary" note type.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import importlib.util
import json
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path

INSTRUCTION = "Select the most appropriate answer:"
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def load_pipeline(path: Path):
    # The GUI imports tkinter at module level; the build needs none of it.
    for name in ("tkinter", "tkinter.filedialog", "tkinter.messagebox", "tkinter.ttk"):
        sys.modules.setdefault(name, types.ModuleType(name))
    tk = sys.modules["tkinter"]
    tk.Tk = type("Tk", (), {})
    tk.Event = object
    tk.filedialog = sys.modules["tkinter.filedialog"]
    tk.messagebox = sys.modules["tkinter.messagebox"]
    ttk = sys.modules["tkinter.ttk"]
    ttk.Frame = type("Frame", (), {})
    tk.ttk = ttk
    spec = importlib.util.spec_from_file_location("pipeline_gui", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_content(path: Path) -> tuple[str, list[dict]]:
    text = path.read_text(encoding="utf-8")
    header, _, body = text.partition("\n===\n")
    title = re.search(r"^DECK:\s*(.+)$", header, re.M).group(1).strip()
    cards = []
    for block in body.split("\n===\n"):
        block = block.strip()
        if not block:
            continue
        head, _, llm = block.partition("\nLLM:\n")
        card = {"options": {}, "llm": llm.strip()}
        for line in head.split("\n"):
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if key == "Q":
                card["q"] = value
            elif key in ("A", "B", "C", "D", "E"):
                card["options"][key] = value
            elif key == "ANS":
                card["ans"] = value
            elif key == "FB":
                card["fb"] = value
            elif key == "KEEP":
                card["keep"] = True
            elif line.strip():
                raise ValueError(f"{path.name}: bad line {line!r}")
        missing = [k for k in ("q", "ans", "fb") if k not in card]
        if missing or not card["llm"] or card["ans"] not in card["options"]:
            raise ValueError(f"{path.name}: incomplete card {head[:80]!r}")
        if not card.get("keep"):
            shuffle_options(card)
        cards.append(card)
    return title, cards


BULLET = re.compile(r"^- \*\*([A-E](?:(?:, | and )[A-E])*)\.\*\*(.*)$")
WHY = re.compile(r"\*\*Why ([A-E]) is correct:\*\*")


def shuffle_options(card: dict) -> None:
    """
    Shuffle answer positions (seeded by the question, so rebuilds are
    stable) and rewrite the letter references in the explanation.
    """
    letters = sorted(card["options"])
    order = letters[:]
    random.Random(card["q"]).shuffle(order)
    # old letter -> new letter
    mapping = {old: new for new, old in zip(letters, order)}
    card["options"] = {mapping[old]: text for old, text in card["options"].items()}
    card["ans"] = mapping[card["ans"]]

    def join(items: list[str]) -> str:
        return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]

    out: list[str] = []
    block: list[tuple[str, str]] = []

    def flush() -> None:
        block.sort()
        out.extend(f"- **{label}.**{rest}" for label, rest in ((l[1], r) for l, r in block))
        block.clear()

    for line in card["llm"].split("\n"):
        match = BULLET.match(line)
        if match:
            new = sorted(mapping[x] for x in re.findall(r"[A-E]", match.group(1)))
            block.append(((new[0], join(new)), match.group(2)))
            continue
        flush()
        out.append(WHY.sub(lambda m: f"**Why {mapping[m.group(1)]} is correct:**", line))
    flush()
    card["llm"] = "\n".join(out)


def strip_html(value: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


def field_checksum(value: str) -> int:
    return int(hashlib.sha1(strip_html(value).encode("utf-8")).hexdigest()[:8], 16)


def note_fields(card: dict, tag_path: str) -> list[str]:
    stem = html.escape(card["q"])
    answer_text = html.escape(card["options"][card["ans"]])
    description = f'<div class="block group">\n<p>{stem}</p>\n</div>\n'
    feedback = (
        f"<p>\n <strong>\n  {answer_text}\n </strong>\n</p>\n"
        f"<p>\n {html.escape(card['fb'])}\n</p>"
    )
    answer_repr = repr([card["ans"], card["options"][card["ans"]]])
    id_field = INSTRUCTION + description + html.escape(answer_repr, quote=False) + feedback
    options = [html.escape(card["options"].get(letter, "")) for letter in LETTERS]
    return [
        id_field, "", "", description, INSTRUCTION, feedback, "", "", "",
        tag_path, card["ans"], *options,
    ]


def build_source_apkg(pipeline, template: Path, out_path: Path, deck_name: str,
                      cards: list[dict], base_id: int, guid_prefix: str) -> dict[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "x"
        pipeline.extract_apkg_to_folder(apkg_path=template, extraction_folder=folder)
        db = pipeline.find_collection_database(folder)
        con = sqlite3.connect(db)
        try:
            con.execute("DELETE FROM notes")
            con.execute("DELETE FROM cards")
            con.execute("DELETE FROM revlog")
            con.execute("DELETE FROM graves")
            models = json.loads(con.execute("SELECT models FROM col").fetchone()[0])
            model_id = next(int(k) for k, m in models.items() if m["name"] == "MC Calgary")
            decks = json.loads(con.execute("SELECT decks FROM col").fetchone()[0])
            deck_id = next(int(k) for k in decks if k != "1")
            decks[str(deck_id)]["name"] = deck_name
            con.execute("UPDATE col SET decks = ?", (json.dumps(decks),))
            now = int(time.time())
            feedback: dict[int, str] = {}
            for n, card in enumerate(cards):
                note_id = base_id + 2 * n
                fields = note_fields(card, deck_name)
                guid = guid_prefix + hashlib.sha1(f"{deck_name}|{card['q']}".encode()).hexdigest()[:14]
                con.execute(
                    "INSERT INTO notes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (note_id, guid, model_id, now, -1, "", "\x1f".join(fields),
                     fields[0], field_checksum(fields[0]), 0, ""),
                )
                con.execute(
                    "INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (note_id + 1, note_id, deck_id, 0, now, -1, 0, 0, n + 1,
                     0, 0, 0, 0, 0, 0, 0, 0, ""),
                )
                feedback[note_id] = card["llm"]
            con.commit()
        finally:
            con.close()
        pipeline.rebuild_apkg_from_folder(extracted_folder=folder, output_path=out_path)
    return feedback


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pipeline", type=Path, help="path to anki_poe_pipeline_gui.py")
    parser.add_argument("template", type=Path, help="template .apkg using the MC note type")
    parser.add_argument("content_dir", type=Path, help="folder of *.txt content files")
    parser.add_argument("out_dir", type=Path, help="folder for the *_LLM_feedback.apkg output")
    parser.add_argument("--parent-deck", default="MC Decks", help="parent deck name (default: %(default)s)")
    parser.add_argument("--guid-prefix", default="mc-", help="prefix for note GUIDs; keep it unique per deck set")
    parser.add_argument("--base-id", type=int, default=1_700_000_000_000, help="first note id; keep ranges distinct per deck set")
    args = parser.parse_args()
    pipeline_path, template, content_dir, out_dir = args.pipeline, args.template, args.content_dir, args.out_dir
    parent_deck = args.parent_deck
    pipeline = load_pipeline(pipeline_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    fresh_ids = pipeline.FreshIdFactory()
    base_id = args.base_id
    total = 0
    for content in sorted(content_dir.glob("*.txt")):
        title, cards = parse_content(content)
        deck_name = f"{parent_deck}::{title}"
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / f"{parent_deck}__{title}.apkg"
            feedback = build_source_apkg(pipeline, template, source, deck_name, cards, base_id, args.guid_prefix)
            base_id += 10_000
            output = out_dir / f"{parent_deck}__{title}_LLM_feedback.apkg"
            count, _renamed, warnings = pipeline.modify_apkg_with_feedback(
                source_apkg_path=source, output_path=output,
                feedback_by_note_id=feedback, fresh_ids=fresh_ids,
            )
        for warning in warnings:
            print("WARNING:", warning)
        print(f"{output.name}: {count} cards")
        total += count
    print("Total cards:", total)


if __name__ == "__main__":
    main()
