"""Восемь команд vacancy-бота, вкладки /stats и /filters, /channels, устаревшие кнопки, раскладка клавиатур.

Без сети и .env: БД во временном каталоге, Telegram заменён заглушкой.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import bot
from vacancy_hunter import panels
from vacancy_hunter.database import SeenStore, content_hash
from vacancy_hunter.keyboard_layout import check_rows
from vacancy_hunter.restart_requests import supervisor_line

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
EXPECTED_COMMANDS = ["search", "saved", "stats", "filters", "channels", "health", "restart", "help"]
REMOVED_COMMANDS = (
    "letter", "export", "feedback_reset", "download", "history", "parked", "parked_clear", "blacklist",
    "exclude_company", "exclude_channel", "rejections", "grade_misses", "feedback", "filter_audit",
    "feedback_history", "suggestions", "reason_rules", "overrides", "override_reset", "settings",
    "add_channel", "remove_channel", "list_channels",
)


@pytest.fixture(autouse=True)
def _no_real_audit_db(monkeypatch, tmp_path):
    """Вкладка «Аудит» читает базу карточек по умолчанию; в тестах подменяем путь на отсутствующий файл."""
    monkeypatch.setattr(panels, "default_db_path", lambda: tmp_path / "absent-audit.db")


def _store(tmp_path: Path) -> SeenStore:
    return SeenStore(tmp_path / "seen.db")


def _labels(markup) -> list[list[str]]:
    return [[button.text for button in row] for row in markup.inline_keyboard]


def _assert_keyboard_ok(markup) -> None:
    assert check_rows(_labels(markup)) == []
    for row in markup.inline_keyboard:
        for button in row:
            assert len(button.callback_data.encode("utf-8")) <= 64, button.callback_data


def _seed_digest(store: SeenStore) -> None:
    run_id = store.start_run()
    card = {
        "source": "telegram", "url": "https://t.me/job_python/1", "title": "Python Developer", "score": 80,
        "matched_whitelist_words": ["fastapi"],
    }
    store.remember_card(card, run_id)
    store.remember("telegram", card["url"], card["title"], card["score"], run_id=run_id)
    store.finish_run(
        run_id,
        collected_by_source={"telegram": 1},
        passed=1,
        filtered=0,
        new_count=1,
        duplicates_count=0,
        digest_file="digest_2026-12-21_1200.md",
    )


# --- Меню и справка -----------------------------------------------------------------------------


def test_menu_has_exactly_the_eight_commands():
    assert [command.command for command in bot.COMMANDS] == EXPECTED_COMMANDS


REMOVED_HANDLERS = (
    "download_command", "history_command", "export_command", "add_channel_command", "remove_channel_command",
    "list_channels_command", "feedback_command", "filter_audit_command", "feedback_history_command",
    "suggestions_command", "overrides_command", "override_reset_command", "settings_handler",
    "feedback_reset_command", "parked_command", "parked_clear_command", "blacklist_command",
    "exclude_company_command", "exclude_channel_command", "rejections_command", "grade_misses_command",
    "letter_command", "reason_rules_handler",
)


def test_removed_commands_have_no_handler_and_no_help_line():
    for handler in REMOVED_HANDLERS:
        assert not hasattr(bot, handler), handler
    for name in REMOVED_COMMANDS:
        assert f"/{name}" not in bot.HELP_TEXT, name
        assert name not in EXPECTED_COMMANDS


def test_help_lists_only_current_commands():
    for command in EXPECTED_COMMANDS:
        assert f"/{command}" in bot.HELP_TEXT, command


def test_start_telegram_registers_menu_in_both_scopes(monkeypatch):
    calls: list[tuple[str, list[str]]] = []

    class FakeBot:
        async def set_my_commands(self, commands, scope=None):
            calls.append((type(scope).__name__, [command.command for command in commands]))

    async def no_sleep(_seconds):
        return None

    asyncio.run(bot.start_telegram(FakeBot(), sleep=no_sleep))
    assert [scope for scope, _names in calls] == ["BotCommandScopeDefault", "BotCommandScopeAllPrivateChats"]
    assert all(names == EXPECTED_COMMANDS for _scope, names in calls)


def test_stale_fbx_button_answers_with_hint():
    query = AsyncMock()
    query.data = "fbx:yes"
    asyncio.run(bot.stale_card(query))
    query.answer.assert_awaited_once()
    assert "устарела" in query.answer.await_args.args[0]
    assert query.answer.await_args.kwargs.get("show_alert") is True


# --- /stats -------------------------------------------------------------------------------------


def test_stats_tabs_switch_and_name_the_active_tab(tmp_path):
    store = _store(tmp_path)
    _seed_digest(store)
    for tab, title in (
        ("runs", "🏃 Прогоны"),
        ("votes", "👍 Оценки"),
        ("hist", "📜 История оценок"),
        ("rejects", "🚫 Отказы"),
        ("audit", "🔎 Аудит"),
    ):
        reply = panels.stats_reply(store, tab, NOW)
        assert reply.text.startswith(f"📊 Статистика · {title}"), tab
        labels = [label for row in _labels(reply.markup) for label in row]
        for _key, tab_label in panels.STATS_TABS:
            assert tab_label in labels, (tab, tab_label)
        _assert_keyboard_ok(reply.markup)


def test_runs_tab_has_digest_download_and_today_buttons(tmp_path):
    store = _store(tmp_path)
    _seed_digest(store)
    reply = panels.stats_reply(store, "runs", NOW)
    callbacks = [button.callback_data for row in reply.markup.inline_keyboard for button in row]
    assert "dl:digest_2026-12-21_1200.md" in callbacks
    assert "tab:dl:last" in callbacks and "tab:today" in callbacks
    assert "Найдено по источникам" in reply.text


def test_today_summary_counts_runs_and_votes(tmp_path):
    store = _store(tmp_path)
    _seed_digest(store)
    store.add_feedback_event(
        content_hash=content_hash("telegram", "https://t.me/job_python/1"), verdict="junk", reason=None,
        source="telegram", channel_name="", company="", salary_ceiling=None, title="Python Developer",
        created_at=NOW.isoformat(),
    )
    text = panels.today_text(store, NOW)
    assert text.startswith("За сегодня (21.12):") and "Прогонов:" in text
    assert "Оценок: 1 (релевантно 0, мусор 1, избранное 0)" in text


def _fill_audit_words(store: SeenStore, count: int) -> None:
    for index in range(count):
        store.remember_card(
            {"source": "telegram", "url": f"https://t.me/job_python/{index}", "title": f"Vacancy {index}",
             "score": 50, "matched_whitelist_words": [f"word{index}"]},
            None,
        )


def test_long_tab_text_is_trimmed_with_full_button(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _fill_audit_words(store, 400)
    monkeypatch.setattr(panels, "default_db_path", lambda: store.path)
    reply = panels.stats_reply(store, "audit", NOW)
    callbacks = [button.callback_data for row in reply.markup.inline_keyboard for button in row]
    assert "tab:full:s:audit" in callbacks
    assert len(reply.text) <= 4096


# --- /filters -----------------------------------------------------------------------------------


def test_filters_tabs_switch_and_name_the_active_tab(tmp_path):
    store = _store(tmp_path)
    for tab, title in (
        ("sugg", "💡 Предложения"),
        ("rules", "⚙️ Правила"),
        ("blacklist", "⛔ Блэклист"),
        ("parked", "🅿️ Парковка"),
    ):
        reply = panels.filters_reply(store, tab, NOW)
        assert reply.text.startswith(f"🧰 Фильтры · {title}"), tab
        labels = [label for row in _labels(reply.markup) for label in row]
        for _key, tab_label in panels.FILTERS_TABS:
            assert tab_label in labels, (tab, tab_label)
        _assert_keyboard_ok(reply.markup)


def test_blacklist_tab_removes_pattern_by_button(tmp_path):
    store = _store(tmp_path)
    store.blacklist_add("Acme Corp")
    reply = panels.filters_reply(store, "blacklist", NOW)
    remove = [b.callback_data for row in reply.markup.inline_keyboard for b in row if b.callback_data.startswith("tab:bd:")]
    assert remove == [f"tab:bd:{panels.digest_hash('Acme Corp')}"]
    after = panels.tab_dispatch(store, remove[0], now=NOW)
    assert "Удалено из блэклиста: Acme Corp" in after.toast
    assert store.blacklist_patterns() == []


def test_parked_clear_asks_first_then_clears(tmp_path):
    store = _store(tmp_path)
    store.park(
        [{
            "source": "telegram", "source_type": "telegram", "channel_name": "job_python", "company": "",
            "url": "https://t.me/a/1", "title": "Parked", "description": "Python", "salary": "",
            "published_at": None, "score": 12, "matched_whitelist_words": [],
        }],
        7,
    )
    asked = panels.tab_dispatch(store, "tab:pc:a", now=NOW)
    assert asked.text.startswith("Очистить парковку?")
    assert [b.callback_data for row in asked.markup.inline_keyboard for b in row] == ["tab:pc:y", "tab:pc:n"]
    assert store.parked_list() != []
    declined = panels.tab_dispatch(store, "tab:pc:n", now=NOW)
    assert declined.toast == "Отменено."
    assert store.parked_list() != []
    done = panels.tab_dispatch(store, "tab:pc:y", now=NOW)
    assert done.toast.startswith("Парковка очищена")
    assert store.parked_list() == []


def test_rules_tab_removes_rule_by_button(tmp_path):
    store = _store(tmp_path)
    suggestion_id = store.insert_reason_suggestion(
        reason="r", kind="office", term="релокация", payload="{}", evidence="[]", created_at=NOW.isoformat()
    )
    store.add_reason_rule("office", "релокация", suggestion_id, NOW.isoformat())
    reply = panels.filters_reply(store, "rules", NOW)
    assert "не удалёнка — «релокация»" in reply.text
    reply_after = panels.tab_dispatch(store, "tab:rr:1", now=NOW)
    assert reply_after.toast.startswith("Правило убрано")
    assert store.reason_rule_rows() == []


def test_full_text_button_sends_rest_as_extra_messages(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _fill_audit_words(store, 400)
    monkeypatch.setattr(panels, "default_db_path", lambda: store.path)
    reply = panels.tab_dispatch(store, "tab:full:s:audit", now=NOW)
    assert reply.toast == "Полный текст отправлен."
    assert reply.extra and all(len(chunk) <= 3500 for chunk in reply.extra)


def test_unknown_tab_button_reports_stale_without_crash(tmp_path):
    store = _store(tmp_path)
    assert panels.tab_dispatch(store, "tab:zz", now=NOW).toast == "Кнопка устарела."
    assert panels.channel_dispatch(store, "chn:zz", now=NOW).toast == "Кнопка устарела."


# --- /channels ----------------------------------------------------------------------------------


def test_channels_list_add_and_remove_with_confirm(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))

    message = AsyncMock()
    message.text = "/channels add news_python"
    asyncio.run(bot.channels_command(message))
    assert "Добавлено: 1" in message.answer.await_args.args[0]

    listing = AsyncMock()
    listing.text = "/channels"
    asyncio.run(bot.channels_command(listing))
    keyboard = listing.answer.await_args.kwargs["reply_markup"]
    remove = [b.callback_data for row in keyboard.inline_keyboard for b in row if b.callback_data.startswith("chn:r:")]
    assert remove, "список каналов должен давать кнопку удаления"
    _assert_keyboard_ok(keyboard)

    query = AsyncMock()
    query.data = remove[0]
    query.message = AsyncMock()
    monkeypatch.setattr(bot, "_is_owner_query", lambda _q: True)
    asyncio.run(bot.channel_card(query))
    confirm = query.message.edit_text.await_args.kwargs["reply_markup"]
    yes = [b.callback_data for row in confirm.inline_keyboard for b in row if b.callback_data.startswith("chn:y:")]
    assert yes and len(yes[0].encode()) <= 64

    query.data = yes[0]
    asyncio.run(bot.channel_card(query))
    assert "отключён" in query.message.edit_text.await_args.args[0]
    assert store.active_channels() == []


def test_channels_add_without_names_asks_for_them(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))
    message = AsyncMock()
    message.text = "/channels add"
    asyncio.run(bot.channels_command(message))
    assert "Укажите имена: /channels add" in message.answer.await_args.args[0]


# --- /filters как команда с аргументами ----------------------------------------------------------


def test_filters_blacklist_argument_adds_pattern(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))
    message = AsyncMock()
    message.text = "/filters blacklist add Acme Corp"
    asyncio.run(bot.filters_command(message))
    assert message.answer.await_args.args[0] == "Добавлено в блэклист: Acme Corp"
    assert store.blacklist_patterns() == ["Acme Corp"]


def test_filters_senior_argument_sets_threshold(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))
    message = AsyncMock()
    message.text = "/filters senior 5"
    asyncio.run(bot.filters_command(message))
    assert message.answer.await_args.args[0].startswith("senior_years: ")


def test_filters_without_arguments_opens_suggestions_tab(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))
    message = AsyncMock()
    message.text = "/filters"
    asyncio.run(bot.filters_command(message))
    assert message.answer.await_args.args[0].startswith("🧰 Фильтры · 💡 Предложения")


def test_tab_callback_edits_open_message_in_place(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_is_owner_query", lambda _q: True)
    query = AsyncMock()
    query.data = "tab:f:blacklist"
    query.message = AsyncMock()
    asyncio.run(bot.tab_card(query))
    query.message.edit_text.assert_awaited_once()
    assert query.message.edit_text.await_args.args[0].startswith("🧰 Фильтры · ⛔ Блэклист")


# --- /health и супервизор ------------------------------------------------------------------------


def test_health_keyboard_has_refresh_button_that_fits():
    markup = bot.health_keyboard()
    assert _labels(markup) == [["🔄 Обновить"]]
    assert markup.inline_keyboard[0][0].callback_data == "hlt:r"


def _write_status(folder: Path, bots: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "hunters_status.json").write_text(
        json.dumps({"checked_at": NOW.isoformat(), "bots": bots}, ensure_ascii=False), encoding="utf-8"
    )


def test_supervisor_line_reports_missing_wrapper(tmp_path):
    _write_status(tmp_path, {"vacancy": {"running": True, "supervised": False}})
    assert supervisor_line(tmp_path, "vacancy").startswith("⚠️ Супервизор — нет")


def test_supervisor_line_reports_running_wrapper(tmp_path):
    _write_status(tmp_path, {"vacancy": {"running": True, "supervised": True}})
    assert supervisor_line(tmp_path, "vacancy") == "✅ Супервизор — работает."


def test_supervisor_line_without_status_file(tmp_path):
    assert "нет данных" in supervisor_line(tmp_path, "vacancy")


def test_supervisor_line_when_bot_not_running(tmp_path):
    _write_status(tmp_path, {"vacancy": {"running": False, "supervised": False}})
    assert "не работает" in supervisor_line(tmp_path, "vacancy")


# --- Раскладка всех клавиатур vacancy-бота ------------------------------------------------------


def test_every_panel_keyboard_fits_phone_layout(tmp_path):
    store = _store(tmp_path)
    _seed_digest(store)
    store.blacklist_add("Acme Corp")
    store.add_channel("news_python")
    for scope, tabs in (("stats", panels.STATS_TABS), ("filters", panels.FILTERS_TABS)):
        for key, _label in tabs:
            reply = panels.stats_reply(store, key, NOW) if scope == "stats" else panels.filters_reply(store, key, NOW)
            _assert_keyboard_ok(reply.markup)
    _assert_keyboard_ok(panels.channels_reply(store, NOW).markup)
    _assert_keyboard_ok(bot.health_keyboard())
    _assert_keyboard_ok(bot.card_actions_keyboard("a" * 12))
    _assert_keyboard_ok(bot.multi_reason_keyboard("a" * 12, 0))
