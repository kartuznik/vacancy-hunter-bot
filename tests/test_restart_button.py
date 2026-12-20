"""/restart в боте вакансий: кнопки, запрос для сторожа, доступ только владельцу. Без сети."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot as bot_module
from bot import COMMANDS, announce_restart, restart_keyboard, restart_reply
from vacancy_hunter.filter_and_score import score_text
from vacancy_hunter.restart_requests import NOTICE_FILE, REQUESTS_DIR, pending_targets


def _requests(data_dir: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in (data_dir / REQUESTS_DIR).glob("*.json")]


def test_restart_menu_has_restart_and_status_buttons():
    rows = [[button.text for button in row] for row in restart_keyboard().inline_keyboard]
    assert rows == [
        ["🔄 Перезапустить бота вакансий"], ["🔄 Перезапустить бота заказов"], ["🔄 Перезапустить оба"], ["📟 Статус"],
    ]
    data = [row[0].callback_data for row in restart_keyboard().inline_keyboard]
    assert data == ["rst:v", "rst:o", "rst:b", "rst:s"]
    assert "restart" in {command.command for command in COMMANDS}


def test_owner_tap_writes_one_request_for_watchdog(tmp_path):
    text = restart_reply("o", owner=True, data_dir=tmp_path)
    assert text.startswith("Запрос принят: перезапуск бота заказов выполнит сторож при ближайшей проверке")
    saved = _requests(tmp_path)
    assert len(saved) == 1 and saved[0]["target"] == "order" and saved[0]["via"] == "vacancy"
    assert pending_targets(tmp_path) == {"order"}


def test_repeated_tap_does_not_queue_second_request(tmp_path):
    restart_reply("v", owner=True, data_dir=tmp_path)
    again = restart_reply("v", owner=True, data_dir=tmp_path)
    assert "уже принят" in again
    restart_reply("b", owner=True, data_dir=tmp_path)
    assert "уже принят" in restart_reply("o", owner=True, data_dir=tmp_path)
    assert sorted(item["target"] for item in _requests(tmp_path)) == ["both", "vacancy"]


def test_done_request_allows_a_new_one(tmp_path):
    restart_reply("v", owner=True, data_dir=tmp_path)
    for path in (tmp_path / REQUESTS_DIR).glob("*.json"):
        path.rename(path.with_suffix(".done"))
    assert restart_reply("v", owner=True, data_dir=tmp_path).startswith("Запрос принят")


def test_stranger_cannot_request_restart(tmp_path):
    assert restart_reply("b", owner=False, data_dir=tmp_path) == "Доступно только владельцу."
    assert not (tmp_path / REQUESTS_DIR).exists()
    assert restart_reply("x", owner=True, data_dir=tmp_path) == "Неизвестная кнопка."


def test_restart_command_is_owner_only(monkeypatch):
    answers: list[tuple[str, object]] = []

    class FakeMessage:
        def __init__(self, chat_id: int) -> None:
            self.chat = SimpleNamespace(id=chat_id)
            self.text = "/restart"

        async def answer(self, text, reply_markup=None, **kwargs):
            answers.append((text, reply_markup))

    monkeypatch.setattr(bot_module, "_owner_id", lambda: "100")
    asyncio.run(bot_module.restart_command(FakeMessage(200)))
    assert answers == [("Команда доступна только владельцу.", None)]
    answers.clear()
    asyncio.run(bot_module.restart_command(FakeMessage(100)))
    assert answers[0][0].startswith("Какого бота перезапустить?")
    assert answers[0][1] is not None


def test_bot_reports_start_after_watchdog_restart(tmp_path):
    sent: list[tuple[str, str]] = []

    class FakeBot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    (tmp_path / NOTICE_FILE).write_text(json.dumps({"reason": "код обновлён"}), encoding="utf-8")
    assert asyncio.run(announce_restart(FakeBot(), "100", tmp_path)) is True
    assert sent == [("100", "✅ Бот вакансий снова запущен (причина перезапуска: код обновлён).")]
    assert not (tmp_path / NOTICE_FILE).exists()
    assert asyncio.run(announce_restart(FakeBot(), "100", tmp_path)) is False
    assert len(sent) == 1


def test_base_filter_keeps_office_with_english_remote_markers():
    base = "Python-разработчик, fastapi, django. Офис в Москве"
    for marker in ("remote", "remotely", "work from home", "WFH", "удалённая работа"):
        assert score_text(f"{base}, {marker}.") is not None, marker
    reasons: list[str] = []
    assert score_text(base + ".", rejection_reasons=reasons) is None
    assert reasons == ["location"]
