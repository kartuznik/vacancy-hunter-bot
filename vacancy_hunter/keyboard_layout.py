"""Правила раскладки inline-кнопок на телефоне и разбиение длинного текста.

Файл одинаковый в обоих ботах (как restart_requests.py): правки делаются в обоих репозиториях.
Ширина оценочная: кириллица и латиница — 1, эмодзи и широкие символы — 2.
"""

from __future__ import annotations

import unicodedata

MAX_PER_ROW = 2
MAX_ROW_WIDTH = 30
MAX_CALLBACK_BYTES = 64
MESSAGE_LIMIT = 4096
TAB_TEXT_LIMIT = 3500


def text_width(text: str) -> int:
    width = 0
    for char in text:
        if char in "\ufe0f\u200d":
            continue
        wide = ord(char) >= 0x2600 or unicodedata.east_asian_width(char) in ("W", "F")
        width += 2 if wide else 1
    return width


def row_width(labels: list[str]) -> int:
    """Telegram gives every button of a row the width of the widest label in that row."""
    if not labels:
        return 0
    return len(labels) * max(text_width(label) for label in labels)


def check_rows(rows: list[list[str]]) -> list[str]:
    """Нарушения раскладки; пустой список значит, что клавиатура помещается на телефоне."""
    problems: list[str] = []
    for index, labels in enumerate(rows):
        if len(labels) > MAX_PER_ROW:
            problems.append(f"ряд {index}: {len(labels)} кнопки в ряд, больше {MAX_PER_ROW}")
        if row_width(labels) > MAX_ROW_WIDTH:
            problems.append(f"ряд {index}: ширина {row_width(labels)}, больше {MAX_ROW_WIDTH}")
    return problems


def split_text(text: str, limit: int = TAB_TEXT_LIMIT) -> list[str]:
    """Режет текст по строкам, чтобы каждый кусок укладывался в limit символов."""
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest or not parts:
        parts.append(rest)
    return parts


def head_and_rest(text: str, limit: int = TAB_TEXT_LIMIT) -> tuple[str, str]:
    """Первый кусок для вкладки и остаток, который уйдёт по кнопке «📄 Полностью»."""
    parts = split_text(text, limit)
    return parts[0], "\n".join(parts[1:])
