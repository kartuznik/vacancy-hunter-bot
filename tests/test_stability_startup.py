"""Старт без Telegram, второй экземпляр, пустой файл базы, heartbeat."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramNetworkError

import bot
import hunter
from vacancy_hunter import single_instance
from vacancy_hunter.database import DatabaseFileError, SeenStore, check_database_file
from vacancy_hunter.heartbeat import write_heartbeat


class FlakyBot:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def set_my_commands(self, commands, scope=None):
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise TelegramNetworkError(method=None, message="Request timeout error")
        return True

    async def get_me(self):
        return {"ok": True}


def test_start_without_telegram_waits_with_growing_pause():
    flaky = FlakyBot(failures=8)
    sleeps: list[float] = []

    async def record(seconds):
        sleeps.append(seconds)

    asyncio.run(bot.start_telegram(flaky, sleep=record))
    assert sleeps == [5, 10, 20, 40, 80, 160, 300, 300]
    assert bot.telegram_state["ok"] is True
    assert flaky.calls == 10


def test_run_survives_telegram_outage_and_starts_polling(monkeypatch):
    bot.telegram_state["ok"] = False
    flaky = FlakyBot(failures=2)
    polled: list[object] = []
    beats: list[bool] = []

    async def fake_polling(instance, **kwargs):
        polled.append(instance)

    class Session:
        async def close(self):
            return None

    flaky.session = Session()
    monkeypatch.setattr(bot, "Bot", lambda token: flaky)
    monkeypatch.setattr(bot, "get_settings", lambda: type("S", (), {"telegram_bot_token": "t", "chat_id": ""})())
    monkeypatch.setattr(bot, "backfill_runs_from_digests", lambda store: 0)
    monkeypatch.setattr(bot, "SeenStore", lambda: None)
    monkeypatch.setattr(bot, "STARTUP_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(bot.dispatcher, "start_polling", fake_polling)
    monkeypatch.setattr(bot, "write_heartbeat", lambda telegram_ok: beats.append(telegram_ok))
    asyncio.run(bot._run())
    assert polled == [flaky]
    assert flaky.calls == 4
    assert beats and beats[0] is False


def test_polling_network_failure_is_retried(monkeypatch):
    attempts: list[int] = []

    async def polling(instance, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise TelegramNetworkError(method=None, message="offline")

    sleeps: list[float] = []

    async def record(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bot.dispatcher, "start_polling", polling)
    asyncio.run(bot.poll_forever(object(), sleep=record))
    assert len(attempts) == 3 and sleeps == [5, 10]


def test_heartbeat_file_has_pid_time_and_telegram_flag(tmp_path, monkeypatch):
    target = tmp_path / "heartbeat.json"
    monkeypatch.setattr(bot, "write_heartbeat", lambda telegram_ok: write_heartbeat(target, telegram_ok=telegram_ok))
    bot.telegram_state["ok"] = True

    async def no_sleep(_seconds):
        return None

    asyncio.run(bot.heartbeat_loop(FlakyBot(0), cycles=1, sleep=no_sleep))
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert set(payload) == {"pid", "updated_at", "telegram_ok"}
    assert payload["telegram_ok"] is True and payload["updated_at"].endswith("+00:00")


HOLDER = textwrap.dedent(
    """
    import os, sys
    sys.path.insert(0, sys.argv[2])
    from vacancy_hunter.single_instance import acquire
    handle = acquire(sys.argv[1])
    print(f"locked {os.getpid()}" if handle else "busy", flush=True)
    sys.stdin.readline()
    """
)


def _holder(lock: Path) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock), str(Path(bot.__file__).resolve().parent)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    status, _, pid = process.stdout.readline().strip().partition(" ")
    assert status == "locked"
    process.real_pid = int(pid)
    return process


def _stop(process: subprocess.Popen) -> None:
    process.stdin.write("\n")
    process.stdin.flush()
    process.wait(timeout=20)


def test_second_copy_is_refused_while_first_holds_lock(tmp_path, monkeypatch):
    data = tmp_path / "data"
    lock = data / single_instance.SEARCH_LOCK_NAME
    holder = _holder(lock)
    try:
        assert single_instance.is_locked(lock)
        assert single_instance.acquire(lock) is None
        assert single_instance.lock_pid(lock) == holder.real_pid
        monkeypatch.setattr(hunter, "default_db_path", lambda: data / "seen.db")
        monkeypatch.setattr(hunter, "setup_logging", lambda name: None)
        monkeypatch.setattr(sys, "argv", ["hunter.py"])
        monkeypatch.setattr(hunter, "run_search", lambda **kwargs: pytest.fail("вторая копия не должна искать"))
        with pytest.raises(SystemExit) as stopped:
            hunter.main()
        assert stopped.value.code == single_instance.ALREADY_RUNNING_EXIT
    finally:
        _stop(holder)
    assert not single_instance.is_locked(lock)
    handle = single_instance.acquire(lock)
    assert handle is not None
    single_instance.release(handle)


def test_lock_released_when_process_dies(tmp_path):
    lock = tmp_path / single_instance.BOT_LOCK_NAME
    holder = _holder(lock)
    holder.kill()
    holder.wait(timeout=20)
    assert not single_instance.is_locked(lock)


def test_bot_second_copy_exits_with_code_3(tmp_path, monkeypatch):
    data = tmp_path / "data"
    holder = _holder(data / single_instance.BOT_LOCK_NAME)
    try:
        monkeypatch.setattr(bot, "default_db_path", lambda: data / "seen.db")
        monkeypatch.setattr(bot, "setup_logging", lambda name: None)
        monkeypatch.setattr(bot, "_run", lambda: pytest.fail("вторая копия не должна стартовать"))
        with pytest.raises(SystemExit) as stopped:
            bot.main()
        assert stopped.value.code == 3
    finally:
        _stop(holder)


def test_empty_database_file_is_not_recreated(tmp_path, monkeypatch):
    empty = tmp_path / "data" / "seen.db"
    empty.parent.mkdir()
    empty.write_bytes(b"")
    with pytest.raises(DatabaseFileError, match="пустой"):
        SeenStore(empty)
    assert empty.stat().st_size == 0
    monkeypatch.setattr(hunter, "default_db_path", lambda: empty)
    monkeypatch.setattr(hunter, "setup_logging", lambda name: None)
    monkeypatch.setattr(sys, "argv", ["hunter.py"])
    with pytest.raises(SystemExit) as stopped:
        hunter.main()
    assert stopped.value.code == single_instance.BROKEN_DATABASE_EXIT
    monkeypatch.setattr(bot, "default_db_path", lambda: empty)
    monkeypatch.setattr(bot, "setup_logging", lambda name: None)
    with pytest.raises(SystemExit) as stopped:
        bot.main()
    assert stopped.value.code == 4
    assert empty.stat().st_size == 0


def test_garbage_and_corrupt_database_files_are_refused(tmp_path):
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database at all" * 10)
    with pytest.raises(DatabaseFileError, match="не похож на SQLite"):
        SeenStore(garbage)
    good = tmp_path / "good.db"
    SeenStore(good)
    check_database_file(good, deep=True)
    broken = tmp_path / "broken.db"
    data = bytearray(good.read_bytes())
    data[100:] = b"\xff" * (len(data) - 100)
    broken.write_bytes(bytes(data))
    with pytest.raises(DatabaseFileError):
        check_database_file(broken, deep=True)
    fresh = tmp_path / "new" / "fresh.db"
    SeenStore(fresh)
    assert fresh.stat().st_size > 0
