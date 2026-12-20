"""Файлы состояния для сторожа: heartbeat бота и итог последнего поиска."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S%z"
LOG_MAX_BYTES = 2_000_000
LOG_BACKUPS = 5


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def write_heartbeat(path: Path | None = None, *, telegram_ok: bool) -> dict:
    payload = {"pid": os.getpid(), "updated_at": utc_now(), "telegram_ok": bool(telegram_ok)}
    write_json_atomic(path or DATA_DIR / "heartbeat.json", payload)
    return payload


def setup_logging(log_name: str, *, data_dir: Path | None = None) -> Path:
    """Консоль плюс UTF-8 файл с ротацией в data/logs; повторный вызов не дублирует обработчики."""
    directory = (data_dir or DATA_DIR) / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / log_name
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(LOG_FORMAT, LOG_DATE_FORMAT)
    if not any(getattr(handler, "_vacancy_console", False) for handler in root.handlers):
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console._vacancy_console = True
        root.addHandler(console)
    resolved = str(path.resolve())
    if not any(getattr(handler, "baseFilename", None) == resolved for handler in root.handlers):
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    return path
