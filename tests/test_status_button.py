"""Кнопка «Статус» в боте вакансий: оба бота, время запуска по Москве, коммит, перезапуск сторожем; только владелец."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot as bot_module
from bot import restart_reply
from vacancy_hunter.restart_requests import REQUESTS_DIR, STATUS_FILE, status_text

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)


def _status(vacancy_dir: Path, order_dir: Path, *, checked: datetime = NOW - timedelta(minutes=2)) -> None:
    payload = {
        "checked_at": checked.isoformat(),
        "bots": {
            "vacancy": {
                "data_dir": str(vacancy_dir), "running": True, "status": "ok",
                "started_at": "2026-12-20T14:35:00+00:00",
                "commit": {"hash": "abc1234", "branch": "feature/x", "note": ""},
                "last_restart": {"at": "2026-12-20T14:35:00+00:00", "reason": "код обновлён"},
            },
            "order": {
                "data_dir": str(order_dir), "running": True, "status": "ok",
                "started_at": "2026-12-20T14:36:00+00:00",
                "commit": {"hash": "def5678", "branch": "feature/x", "note": "есть правки кода вне коммита"},
                "last_restart": None,
            },
        },
    }
    for folder in (vacancy_dir, order_dir):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / STATUS_FILE).write_text(json.dumps(payload), encoding="utf-8")


def _beat(folder: Path, moment: datetime, **extra) -> None:
    (folder / "heartbeat.json").write_text(json.dumps({"updated_at": moment.isoformat(), **extra}), encoding="utf-8")


def test_status_shows_both_bots(tmp_path):
    vacancy, order = tmp_path / "vacancy", tmp_path / "order"
    _status(vacancy, order)
    _beat(order, NOW - timedelta(minutes=1), loop_interval_seconds=180)
    text = status_text(vacancy, "vacancy", now=NOW)
    assert text.startswith("📟 Статус хантеров на 20.12 18:00 МСК")
    assert "Бот вакансий: работает (отвечает на эту кнопку)" in text
    assert "• запущен: 20.12 17:35 МСК" in text
    assert "• коммит: abc1234 (ветка feature/x)" in text
    assert "• последний перезапуск сторожем: 20.12 17:35 МСК, причина: код обновлён" in text
    assert "Бот заказов: работает (отметка жизни 1 мин назад)" in text
    assert "• коммит: def5678 (ветка feature/x) — есть правки кода вне коммита" in text
    assert "• последний перезапуск сторожем: не было за последние 3 дня" in text
    assert "Последняя проверка сторожа: 20.12 17:58 МСК." in text
    assert "без супервизора" not in text


def test_status_warns_about_bot_without_supervisor(tmp_path):
    vacancy, order = tmp_path / "vacancy", tmp_path / "order"
    _status(vacancy, order)
    payload = json.loads((vacancy / STATUS_FILE).read_text(encoding="utf-8"))
    payload["bots"]["vacancy"]["supervised"] = False
    payload["bots"]["order"]["supervised"] = True
    (vacancy / STATUS_FILE).write_text(json.dumps(payload), encoding="utf-8")
    text = status_text(vacancy, "vacancy", now=NOW)
    vacancy_part, order_part = text.split("Бот заказов:")
    assert "• ⚠️ работает без супервизора: если бот упадёт, его поднимет только сторож (до 5 минут)" in vacancy_part
    assert "без супервизора" not in order_part


def test_other_bot_with_stale_heartbeat_is_not_running(tmp_path):
    vacancy, order = tmp_path / "vacancy", tmp_path / "order"
    _status(vacancy, order)
    _beat(order, NOW - timedelta(minutes=30), loop_interval_seconds=180)
    text = status_text(vacancy, "vacancy", now=NOW)
    assert "Бот заказов: не отвечает: последняя отметка жизни 20.12 17:30 МСК (30 мин назад)" in text


def test_missing_or_stale_watchdog_status(tmp_path):
    text = status_text(tmp_path, "vacancy", now=NOW)
    assert "Бот вакансий: работает (отвечает на эту кнопку)" in text
    assert "Бот заказов: нет данных" in text
    assert "Сторож ещё не записал статус" in text
    _status(tmp_path, tmp_path / "order", checked=NOW - timedelta(hours=1))
    assert "⚠️ Сторож не проверял ботов с 20.12 17:00 МСК (60 мин назад)" in status_text(tmp_path, "vacancy", now=NOW)


def test_status_button_owner_only(tmp_path):
    _status(tmp_path, tmp_path / "order")
    assert restart_reply("s", owner=False, data_dir=tmp_path) == "Доступно только владельцу."
    assert restart_reply("s", owner=True, data_dir=tmp_path).startswith("📟 Статус хантеров")
    assert not (tmp_path / REQUESTS_DIR).exists()


def test_status_tap_sends_message_to_owner_and_alert_to_stranger(monkeypatch, tmp_path):
    sent: list[str] = []
    answers: list[tuple[str, bool]] = []

    class FakeQuery:
        def __init__(self, chat_id: int) -> None:
            self.data = "rst:s"
            self.from_user = SimpleNamespace(id=chat_id)
            self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), answer=self._send)

        async def _send(self, text, **kwargs):
            sent.append(text)

        async def answer(self, text=None, show_alert=False, **kwargs):
            answers.append((text, show_alert))

    monkeypatch.setattr(bot_module, "default_db_path", lambda: tmp_path / "seen_vacancies.db")
    monkeypatch.setattr(bot_module, "_owner_id", lambda: "100")
    asyncio.run(bot_module.restart_card(FakeQuery(200)))
    assert sent == [] and answers == [("Доступно только владельцу.", True)]
    answers.clear()
    asyncio.run(bot_module.restart_card(FakeQuery(100)))
    assert len(sent) == 1 and sent[0].startswith("📟 Статус хантеров")
    assert answers == [(None, False)]
