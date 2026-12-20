"""Перезапуск ботов из Telegram через внешнего сторожа.

Бот только записывает запрос файлом в data/restart_requests/; сторож при ближайшей проверке
забирает файл (атомарное переименование, поэтому запрос выполняется один раз), перезапускает
бота и оставляет data/restart_notice.json. Бот после запуска сообщает владельцу, что снова
работает, и удаляет этот файл. Тот же формат читает сторож и второй бот.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

REQUESTS_DIR = "restart_requests"
NOTICE_FILE = "restart_notice.json"
RESTART_PREFIX = "rst:"
TARGETS = {"v": "vacancy", "o": "order", "b": "both"}
TARGET_NAMES = {"vacancy": "бота вакансий", "order": "бота заказов", "both": "обоих ботов"}
BOT_NAMES = {"vacancy": "Бот вакансий", "order": "Бот заказов"}
BUTTONS = (
    ("v", "🔄 Перезапустить бота вакансий"),
    ("o", "🔄 Перезапустить бота заказов"),
    ("b", "🔄 Перезапустить оба"),
)
MENU_TEXT = (
    "Какого бота перезапустить? Перезапуск выполнит сторож при ближайшей проверке "
    "(раз в 5 минут), после запуска бот пришлёт сообщение."
)


def pending_targets(data_dir: Path) -> set[str]:
    targets = set()
    for path in (data_dir / REQUESTS_DIR).glob("*.json"):
        try:
            targets.add(str(json.loads(path.read_text(encoding="utf-8")).get("target")))
        except (OSError, ValueError, AttributeError):
            continue
    return targets


def request_restart(data_dir: Path, code: str, *, via: str, now: datetime | None = None) -> str:
    """Writes one request file for the watchdog; returns the answer for the owner."""
    target = TARGETS.get(code)
    if target is None:
        return "Неизвестная кнопка."
    name = TARGET_NAMES[target]
    waiting = pending_targets(data_dir)
    if target in waiting or "both" in waiting:
        return f"Запрос на перезапуск {name} уже принят, сторож выполнит его при ближайшей проверке."
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    request_id = f"{moment:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    folder = data_dir / REQUESTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"id": request_id, "target": target, "via": via, "requested_at": moment.isoformat(timespec="seconds")}
    temporary = folder / f"{request_id}.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, folder / f"{request_id}.json")
    return (
        f"Запрос принят: перезапуск {name} выполнит сторож при ближайшей проверке (раз в 5 минут). "
        "Когда бот снова запустится, он пришлёт сообщение."
    )


def read_notice(data_dir: Path) -> dict | None:
    try:
        data = json.loads((data_dir / NOTICE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_notice(data_dir: Path) -> None:
    try:
        (data_dir / NOTICE_FILE).unlink()
    except OSError:
        pass


def notice_text(bot_key: str, notice: dict) -> str:
    reason = str(notice.get("reason") or "перезапуск сторожем")
    return f"✅ {BOT_NAMES.get(bot_key, 'Бот')} снова запущен (причина перезапуска: {reason})."
