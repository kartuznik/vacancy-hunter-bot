"""Кнопки отметки примеров отбора и файл отметок. С Telegram модуль не общается."""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

MARK_PREFIX = "selmark:"
VERDICTS = {"ok": "подходит", "no": "не подходит"}
MARKS_ENV = "SELECTION_MARKS_FILE"
_EXAMPLE_ID = re.compile(r"^[A-Z]\d{1,3}$")
_ROW = re.compile(r"^\|\s*([A-Z]\d{1,3})\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|$")
_HEADER = "# Отметки примеров отбора\n\n| Пример | Отметка | Время |\n|---|---|---|\n"
_lock = threading.Lock()


def marks_path() -> Path:
    raw = os.environ.get(MARKS_ENV, "").strip()
    return Path(raw) if raw else Path.home() / "Desktop" / "hunters-selection-marks.md"


def mark_keyboard(example_id: str, chosen: str | None = None) -> InlineKeyboardMarkup:
    def text(code: str, label: str) -> str:
        return f"• {label} •" if code == chosen else label

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=text("ok", "✅ Подходит"), callback_data=f"{MARK_PREFIX}{example_id}:ok"),
                InlineKeyboardButton(text=text("no", "❌ Не подходит"), callback_data=f"{MARK_PREFIX}{example_id}:no"),
            ]
        ]
    )


def parse_mark(data: str) -> tuple[str, str] | None:
    if not data.startswith(MARK_PREFIX):
        return None
    example_id, _, code = data[len(MARK_PREFIX) :].partition(":")
    if not _EXAMPLE_ID.fullmatch(example_id) or code not in VERDICTS:
        return None
    return example_id, code


def read_marks(path: Path | None = None) -> dict[str, tuple[str, str]]:
    path = path or marks_path()
    marks: dict[str, tuple[str, str]] = {}
    if not path.is_file():
        return marks
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _ROW.match(line.strip())
        if match:
            marks[match.group(1)] = (match.group(2), match.group(3))
    return marks


def record_mark(example_id: str, code: str, *, path: Path | None = None, now: datetime | None = None) -> Path:
    path = path or marks_path()
    stamp = (now or datetime.now()).strftime("%d.%m.%Y %H:%M:%S")
    with _lock:
        marks = read_marks(path)
        marks[example_id] = (VERDICTS[code], stamp)
        rows = [f"| {key} | {verdict} | {when} |" for key, (verdict, when) in sorted(marks.items(), key=_natural)]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_HEADER + "\n".join(rows) + "\n", encoding="utf-8")
        tmp.replace(path)
    return path


def handle_mark(data: str, *, path: Path | None = None) -> tuple[str, InlineKeyboardMarkup] | None:
    parsed = parse_mark(data)
    if parsed is None:
        return None
    example_id, code = parsed
    record_mark(example_id, code, path=path)
    return f"Пример {example_id}: {VERDICTS[code]}", mark_keyboard(example_id, code)


def _natural(item: tuple[str, tuple[str, str]]) -> tuple[str, int]:
    key = item[0]
    return key[0], int(key[1:])
