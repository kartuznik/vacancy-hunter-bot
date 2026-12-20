"""Typed blacklist, exclusion preview, grade misses, weekly rejections, links, warnings. Offline."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

from bs4 import BeautifulSoup

from vacancy_hunter.core import blacklist_match, evaluate
from vacancy_hunter.database import SeenStore, content_hash
from vacancy_hunter.feedback import apply_exclusion, exclusion_preview, grade_misses
from vacancy_hunter.filter_and_score import position_grade, score_text
from vacancy_hunter.rejection_history import record_rejections
from vacancy_hunter.tg_scraper import _parse_message, clean_vacancy_url, vacancy_link
from vacancy_hunter.warnings import annotate_warnings
from vacancy_hunter.weekly_report import due_week, send_if_due, weekly_rejections_text

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
BODY = "Python-разработчик удалённо. Ищем бэкенд на FastAPI, PostgreSQL, Docker. Зарплата от 200 000 ₽."


def _card(store, url, *, company="", channel="job_python", title="Python-разработчик", description=BODY,
          source="telegram", seen_at=None, published_at=None):
    store.remember_card(
        {"source": source, "url": url, "title": title, "description": description, "channel_name": channel,
         "company": company, "score": 50, "published_at": published_at, "matched_whitelist_words": ["fastapi"]},
        None,
    )
    if seen_at is not None:
        with store._connect() as conn:
            conn.execute("UPDATE vacancy_cards SET seen_at = ? WHERE url = ?", (seen_at.isoformat(), url))


# --- 2б typed blacklist and exclusion -----------------------------------------------------------

def test_typed_patterns_check_only_their_field():
    item = {"channel_name": "loция_jobs", "company": "Лоция"}
    assert blacklist_match(item, ["company:Лоция"]) == "company:Лоция"
    assert blacklist_match({"channel_name": "лоция", "company": "Acme"}, ["company:Лоция"]) is None
    assert blacklist_match({"channel_name": "spam_jobs", "company": "Лоция"}, ["channel:лоция"]) is None
    assert blacklist_match({"channel_name": "Best_SPAM_jobs", "company": ""}, ["channel:spam_jobs"]) == "channel:spam_jobs"
    assert blacklist_match({"channel_name": "лоция", "company": ""}, ["Лоция"]) == "Лоция"
    assert blacklist_match({"channel_name": "", "company": "Лоция"}, ["company:  лоция "]) == "company:  лоция "


def test_exclusion_preview_counts_reparsed_telegram_cards_and_waits(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    lotsia = "Лоция ищет Python-разработчика\nУдалённо, FastAPI, Docker, PostgreSQL. Опыт от 2 лет."
    _card(store, "https://t.me/job_python/1", company="", description=lotsia)
    _card(store, "https://t.me/job_python/2", company="Лоция", description=lotsia + " ")
    _card(store, "https://t.me/job_python/3", company="Acme", channel="lotsia_news")
    view = exclusion_preview(store, "company", "Лоция")
    assert view["ok"] and view["pattern"] == "company:Лоция" and view["count"] == 2
    assert "затронет карточек: 2" in view["text"] and "Канал не учитывается" in view["text"]
    assert store.blacklist_patterns() == []
    assert apply_exclusion(store, view["pattern"]).startswith("Применено")
    assert store.blacklist_patterns() == ["company:Лоция"]
    assert exclusion_preview(store, "company", "лоция")["ok"] is False
    assert exclusion_preview(store, "company", "IT")["ok"] is False
    channel = exclusion_preview(store, "channel", "@lotsia_news")
    assert channel["pattern"] == "channel:lotsia_news" and channel["count"] == 1


def test_exclude_command_previews_then_applies_only_on_confirm(tmp_path, monkeypatch):
    import bot

    store = SeenStore(tmp_path / "s.db")
    _card(store, "https://t.me/job_python/1", company="Лоция")
    monkeypatch.setattr(bot, "SeenStore", lambda: store)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))
    message = AsyncMock()
    message.text = "/exclude_company Лоция"
    asyncio.run(bot.exclude_company_command(message))
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    apply_data = keyboard.inline_keyboard[0][0].callback_data
    assert len(apply_data.encode()) <= 64 and store.blacklist_patterns() == []
    query = AsyncMock()
    query.data = apply_data
    monkeypatch.setattr(bot, "_is_owner_query", lambda _q: True)
    asyncio.run(bot.exclude_card(query))
    assert store.blacklist_patterns() == ["company:Лоция"]
    query.data = apply_data
    asyncio.run(bot.exclude_card(query))
    assert "устарел" in query.answer.await_args.args[0]


# --- 2в grade misses ----------------------------------------------------------------------------

def test_grade_misses_lists_only_cards_the_filter_lets_through(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    caught = "https://t.me/job_python/1"
    missed = "https://t.me/job_python/2"
    _card(store, caught, title="Senior Python-разработчик")
    _card(store, missed, title="Python-разработчик", description=BODY + "\nНужен опыт от 4 лет и менторство.")
    for url, title in ((caught, "Senior Python-разработчик"), (missed, "Python-разработчик")):
        store.add_feedback_event(content_hash=content_hash("telegram", url), verdict="junk", reason="g",
                                 source="telegram", channel_name="job_python", company="", salary_ceiling=None,
                                 title=title, created_at=NOW.isoformat())
    text = grade_misses(store, now=NOW)
    assert "ловятся фильтром: 1, пропускаются: 1" in text
    assert "от 4 лет" in text and "Senior Python" not in text.split("Пропущенные")[1]


# --- 2г weekly report and retention -------------------------------------------------------------

def test_weekly_report_counts_distinct_posts_and_retention(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    item = {"url": "u1", "title": "React dev", "company": "Acme", "description": "x" * 50,
            "rejection_reason": "blocked_term:react"}
    other = {"url": "u2", "title": "Senior", "company": "", "description": "y", "rejection_reason": "grade:senior"}
    old = NOW - timedelta(days=100)
    record_rejections(store, 1, {"telegram": [dict(item, url="old")]}, now=old)
    record_rejections(store, 2, {"telegram": [item, other]}, now=NOW - timedelta(days=40))
    record_rejections(store, 3, {"telegram": [item], "habr": [other]}, now=NOW - timedelta(days=1))
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM vacancy_rejections WHERE url = 'old'").fetchone()[0] == 0
        texts = {row[0] for row in conn.execute("SELECT description FROM rejection_texts")}
        assert texts == {"x" * 50, "y"}
    record_rejections(store, 4, {}, now=NOW + timedelta(days=31))
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM rejection_texts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM vacancy_rejections WHERE text_id = 0").fetchone()[0] == 4
    text = weekly_rejections_text(store, NOW)
    assert "Отклонено разных объявлений: 2, прогонов с отказами: 1" in text
    assert "стоп-слово — 1 (react 1)" in text and "грейд — 1 (senior 1)" in text
    assert "Telegram — 1" in text and "Habr — 1" in text and "Acme — 1" in text
    assert "Тексты отказов хранятся 30 дней, строки журнала — 90" in text


def test_weekly_loop_sends_once_per_iso_week(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    bot = Mock()
    bot.send_message = AsyncMock()
    monday_early = datetime(2026, 12, 21, 5, 0, tzinfo=timezone.utc)
    assert due_week(store, NOW) is None
    assert asyncio.run(send_if_due(bot, ["1"], lambda: store, NOW)) is False
    assert asyncio.run(send_if_due(bot, ["1"], lambda: store, monday_early)) is False
    monday = monday_early.replace(hour=8)
    assert asyncio.run(send_if_due(bot, ["1"], lambda: store, monday)) is True
    assert asyncio.run(send_if_due(bot, ["1"], lambda: store, monday + timedelta(days=2))) is False
    assert bot.send_message.await_count == 1
    failing = Mock()
    failing.send_message = AsyncMock(side_effect=RuntimeError("offline"))
    later = monday + timedelta(days=7)
    try:
        asyncio.run(send_if_due(failing, ["1"], lambda: store, later))
    except RuntimeError:
        pass
    assert due_week(store, later) is not None


# --- 3в link to the vacancy itself --------------------------------------------------------------

def test_vacancy_link_prefers_boards_and_drops_tracking():
    links = [
        ("https://t.me/pydevjob", "Библиотека"),
        ("https://acme.ru/", "Acme"),
        ("https://spb.hh.ru/vacancy/123456?from=share&hhtmFrom=x", "hh"),
        ("https://acme.ru/careers/python?utm_source=tg&id=7", "Откликнуться"),
    ]
    assert vacancy_link(links) == "https://hh.ru/vacancy/123456"
    assert vacancy_link(links[:2] + links[3:]) == "https://acme.ru/careers/python?id=7"
    assert vacancy_link(links[:2]) == ""
    assert vacancy_link([("https://t.me/some_bot?start=job", "Откликнуться")]) == ""
    assert clean_vacancy_url("https://www.career.habr.com/vacancies/1000/#top") == "https://career.habr.com/vacancies/1000"


def test_parsed_post_carries_vacancy_url():
    html = (
        '<div class="tgme_widget_message" data-post="pydevjob/1"><div class="tgme_widget_message_text">'
        "Acme ищет Python-разработчика<br>Удалённо, FastAPI, Docker и PostgreSQL, большой текст поста для проверки."
        '<a href="https://getmatch.ru/vacancies/42?utm_medium=tg">Откликнуться</a></div>'
        '<a class="tgme_widget_message_date" href="https://t.me/pydevjob/1"><time datetime="2026-12-20T10:00:00+00:00"></time></a></div>'
    )
    message = BeautifulSoup(html, "html.parser").select_one("div.tgme_widget_message")
    item = _parse_message("pydevjob", message)
    assert item["vacancy_url"] == "https://getmatch.ru/vacancies/42" and item["url"] == "https://t.me/pydevjob/1"


# --- 3г/3д warnings -----------------------------------------------------------------------------

LONG = (
    "Мы строим платформу обработки платежей для малого бизнеса и ищем инженера в команду ядра. "
    "Задачи: проектирование сервисов на Python и FastAPI, интеграции с банками, очереди на RabbitMQ, "
    "наблюдаемость и разбор инцидентов, ревью кода коллег и участие в планировании спринтов. "
    "Мы предлагаем удалённую работу, гибкий график, оплачиваемое обучение и современное оборудование. "
    "Будет плюсом опыт с Kubernetes, ClickHouse и асинхронным программированием в продакшене."
)
FOOTER = "Навигация: База знаний • Задачи • Собеседования #python #remote https://t.me/pydevjob"


def test_similar_long_description_of_other_company_is_flagged_not_dropped(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    _card(store, "https://t.me/a/1", company="Альфа", description=LONG, seen_at=NOW - timedelta(days=5))
    _card(store, "https://t.me/a/2", company="Альфа", description="Другое\n" + FOOTER, seen_at=NOW)
    items = [
        {"url": "https://t.me/b/1", "company": "Бета", "channel_name": "b", "title": "Python", "description": LONG},
        {"url": "https://t.me/b/2", "company": "", "channel_name": "b", "title": "Python", "description": LONG},
    ]
    annotate_warnings(items, store, now=NOW)
    assert len(items) == 2
    assert "совпадает с вакансией другой компании" in items[0]["warnings"][0] and "Альфа" in items[0]["warnings"][0]
    assert items[1]["warnings"] == []
    words = " ".join(text for item in items for text in item["warnings"]).casefold()
    assert "фейк" not in words and "поддель" not in words
    same = [{"url": "https://t.me/b/3", "company": "ООО Альфа", "channel_name": "b", "title": "P", "description": LONG}]
    annotate_warnings(same, store, now=NOW)
    assert same[0]["warnings"] == []
    short = [{"url": "https://t.me/b/4", "company": "Гамма", "channel_name": "b", "title": "P", "description": LONG[:300]}]
    annotate_warnings(short, store, now=NOW)
    assert short[0]["warnings"] == []


def test_channel_template_lines_do_not_make_posts_similar(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    template = "\n".join([FOOTER] + [f"Шаблонная строка канала номер {n} про вакансии и подписку" for n in range(12)])
    for n in range(3):
        _card(store, f"https://t.me/c/{n}", company=f"Co{n}", channel="c", description=f"Пост {n}\n{template}")
    items = [{"url": "https://t.me/c/9", "company": "Other", "channel_name": "c", "title": "X",
              "description": f"Совсем другой текст\n{template}"}]
    annotate_warnings(items, store, now=NOW)
    assert items[0]["warnings"] == []


def test_repost_and_stale_warnings(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    _card(store, "https://t.me/a/1", company="ООО Ромашка", title="Python-разработчик",
          published_at=(NOW - timedelta(days=30)).isoformat(), seen_at=NOW - timedelta(days=30))
    items = [
        {"url": "https://t.me/a/2", "company": "Ромашка", "title": "Python-разработчик", "description": "",
         "published_at": NOW - timedelta(days=1)},
        {"url": "https://t.me/a/3", "company": "Другая", "title": "Python", "description": "",
         "published_at": NOW - timedelta(days=75)},
    ]
    annotate_warnings(items, store, now=NOW)
    assert "публиковалась 2 раза" in items[0]["warnings"][0]
    assert items[1]["warnings"] == ["Объявлению 75 дней. Стоит проверить, актуально ли оно."]


# --- 5в selection: second stack, LLM roles, word forms, strict Senior ---------------------------

def _eval(title, description):
    reasons = []
    verdict, _ = evaluate({"url": "u", "source": "telegram", "title": title, "description": description},
                          rejection_reasons=reasons)
    return verdict, reasons[0] if reasons else ""


def test_python_react_title_is_soft_minus_not_block():
    text = "Удалённо. Backend на Python, FastAPI, PostgreSQL, Docker; немного React."
    assert _eval("Acme ищет Python/React-разработчика для ИИ-инструментов", text)[0] != "reject"
    assert _eval("React-разработчик", text) == ("reject", "blocked_term:react")
    assert _eval("React/Python-разработчик", text) == ("reject", "blocked_term:react")
    assert _eval("Python-разработчик", "Стек React и Vue.\n" + text) == ("reject", "blocked_term:react")
    scored = score_text("Python/React-разработчик\n" + text)
    assert "react" in scored.soft_hits


def test_ml_role_passes_only_with_llm_integration():
    llm = "Ищем специалиста. Удалённо. Python, LLM, RAG, LangChain, FastAPI."
    assert _eval("Data Scientist (NLP, LLM)", llm)[0] != "reject"
    assert _eval("Data Scientist", "Ищем специалиста. Удалённо. Python, pandas, sklearn, Docker.") == (
        "reject", "blocked_term:data scientist")


def test_russian_word_forms_count_as_vacancy_markers():
    text = "Удалённо. Python, FastAPI, Docker, PostgreSQL."
    assert _eval("Timeweb Cloud ищет Python-разработчика для облака", text)[0] == "pass"


def test_senior_stated_on_its_own_line_is_rejected():
    body = "Senior. Удалённо из любой страны. Зарплата не указана.\nPython, FastAPI, Docker."
    assert position_grade("Timeweb Cloud ищет Python-разработчика", body) == "senior"
    assert _eval("Timeweb Cloud ищет Python-разработчика", body) == ("reject", "grade:senior")
    assert position_grade("YoloPrice ищет ведущего Python-разработчика", "") == "senior"
    assert position_grade("Старший Backend-разработчик", "") == "senior"
    assert position_grade("Python-разработчик", "Будет плюсом опыт ведущего специалиста.") is None
