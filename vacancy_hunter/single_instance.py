"""Один экземпляр процесса на lock-файл: блокировка байта 0 средствами ОС."""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO

try:
    import msvcrt
except ImportError:  # pragma: no cover - не Windows
    msvcrt = None
    import fcntl

ALREADY_RUNNING_EXIT = 3
BROKEN_DATABASE_EXIT = 4
BOT_LOCK_NAME = "bot.lock"
SEARCH_LOCK_NAME = "search.lock"


def _try_lock(handle: IO[str]) -> bool:
    handle.seek(0)
    try:
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0)
    except OSError:
        return False
    return True


def _unlock(handle: IO[str]) -> None:
    handle.seek(0)
    if msvcrt is not None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.lockf(handle, fcntl.LOCK_UN, 1, 0)


def acquire(path: Path | str) -> IO[str] | None:
    """Вернёт открытый файл с блокировкой или None, если файл держит другой процесс.

    Файл нужно держать открытым всё время работы: блокировка снимается при его закрытии
    или при завершении процесса, в том числе аварийном.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = open(target, "a+", encoding="utf-8")
    if not _try_lock(handle):
        handle.close()
        return None
    # Байт 0 заблокирован, поэтому pid пишем после него: на Windows заблокированный
    # диапазон недоступен для записи даже владельцу через другой дескриптор.
    handle.seek(0)
    handle.truncate(1)
    handle.seek(1)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def release(handle: IO[str] | None) -> None:
    if handle is None or handle.closed:
        return
    try:
        _unlock(handle)
    except OSError:
        pass
    handle.close()


def is_locked(path: Path | str) -> bool:
    target = Path(path)
    if not target.exists():
        return False
    try:
        handle = open(target, "a+", encoding="utf-8")
    except OSError:
        return True
    try:
        if not _try_lock(handle):
            return True
        _unlock(handle)
        return False
    finally:
        handle.close()


def lock_pid(path: Path | str) -> int | None:
    # Байт 0 держит владелец блокировки, читать его из другого процесса Windows не даёт.
    try:
        with open(path, "rb") as handle:
            handle.seek(1)
            text = handle.read(64).decode("utf-8", errors="replace")
    except OSError:
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits else None
