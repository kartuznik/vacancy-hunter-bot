"""Отправка: виденной вакансия становится только после успеха, остальное ждёт в очереди."""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vacancy_hunter import core
from vacancy_hunter.database import SeenStore
from vacancy_hunter.report import SOURCES_DOWN_TEXT


class Killed(BaseException):
    """Имитация остановки процесса посреди прохода."""


class FakeSender:
    def __init__(self, fail_after: int | None = None, outcome=None, kill_after: int | None = None,
                 document_ok: bool = True) -> None:
        self.messages: list[tuple[str, dict | None]] = []
        self.documents: list[tuple[str, bytes, str]] = []
        self.fail_after = fail_after
        self.kill_after = kill_after
        self.outcome = outcome or core.SendOutcome(False, error="TelegramNetworkError")
        self.document_ok = document_ok

    def send_message(self, text, markup=None, *, parse_mode="HTML"):
        if self.kill_after is not None and len(self.messages) >= self.kill_after:
            raise Killed()
        if self.fail_after is not None and len(self.messages) >= self.fail_after:
            return self.outcome
        self.messages.append((text, markup))
        return core.SendOutcome(True)

    def send_document(self, filename, content, caption=""):
        if not self.document_ok:
            return core.SendOutcome(False, error="TelegramNetworkError")
        self.documents.append((filename, content, caption))
        return core.SendOutcome(True)

    def card_urls(self) -> list[str]:
        return [text.split("Ссылка: ")[1].split("\n")[0] for text, markup in self.messages if markup is not None]


def _item(index: int, **extra) -> dict:
    return {
        "source": "habr",
        "source_type": "habr",
        "url": f"https://career.example/vacancies/{index}",
        "title": f"Python developer {index:02d}",
        "description": f"Вакансия номер {index}, удалённо, Python, FastAPI",
        "score": 200 - index,
        "channel_name": "",
        "company": f"Company {index}",
        "matched_whitelist_words": ["python"],
        **extra,
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = SeenStore(tmp_path / "data" / "seen.db")
    digests = tmp_path / "digests"
    digests.mkdir()
    batch: dict[str, list[dict]] = {"items": []}
    monkeypatch.setattr(core, "SeenStore", lambda: store)
    monkeypatch.setattr(core, "digests_dir", lambda: digests)
    monkeypatch.setattr(core, "get_settings", lambda: SimpleNamespace(telegram_bot_token="", chat_id=""))
    monkeypatch.setattr(
        core, "gather", lambda: ({"habr": list(batch["items"])}, [dict(item) for item in batch["items"]], 0, [])
    )
    monkeypatch.setattr(core.time, "sleep", lambda _seconds: None)
    return SimpleNamespace(store=store, batch=batch, path=store.path)


def _seen_urls(path) -> list[str]:
    with sqlite3.connect(path) as connection:
        return [row[0] for row in connection.execute("SELECT url FROM seen_vacancies ORDER BY url")]


def test_telegram_down_keeps_everything_queued_and_resends_once(env):
    env.batch["items"] = [_item(index) for index in range(12)]
    down = FakeSender(fail_after=0)
    result = core.run_search(True, sender=down)
    assert result.delivery["sent_cards"] == 0 and result.delivery["queued"] == 12
    assert result.delivery["error"] == "TelegramNetworkError"
    assert _seen_urls(env.path) == []

    env.batch["items"] = []
    up = FakeSender()
    result = core.run_search(True, sender=up)
    assert result.delivery == {**result.delivery, "sent_cards": 10, "sent_in_file": 2, "queued": 0}
    assert len(_seen_urls(env.path)) == 12
    urls = up.card_urls()
    assert len(urls) == len(set(urls)) == 10
    assert "Python developer 10" in up.documents[0][1].decode("utf-8")

    again = FakeSender()
    env.batch["items"] = [_item(index) for index in range(12)]
    result = core.run_search(True, sender=again)
    assert again.card_urls() == [] and again.documents == []
    assert result.delivery["queued"] == 0


def test_long_retry_after_defers_and_short_one_is_waited(env, monkeypatch):
    env.batch["items"] = [_item(index) for index in range(3)]
    sender = FakeSender(fail_after=1, outcome=core.SendOutcome(False, retry_after=120, error="HTTP 429"))
    result = core.run_search(True, sender=sender)
    assert result.delivery["sent_cards"] == 1 and result.delivery["queued"] == 2
    assert env.store.outbox_items() == []
    later = datetime.now(timezone.utc) + timedelta(seconds=180)
    assert len(env.store.outbox_items(now=later)) == 2

    replies = [
        SimpleNamespace(ok=False, status_code=429, json=lambda: {"parameters": {"retry_after": 3}}),
        SimpleNamespace(ok=True, status_code=200, json=lambda: {"ok": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(core.requests, "post", lambda url, **kwargs: replies.pop(0))
    outcome = core.TelegramSender("token", "chat", sleep=sleeps.append).send_message("hi")
    assert outcome.ok and sleeps == [3]

    monkeypatch.setattr(
        core.requests,
        "post",
        lambda url, **kwargs: SimpleNamespace(ok=False, status_code=429, json=lambda: {"parameters": {"retry_after": 90}}),
    )
    outcome = core.TelegramSender("token", "chat", sleep=sleeps.append).send_message("hi")
    assert not outcome.ok and outcome.retry_after == 90 and sleeps == [3]


def test_network_error_text_with_token_is_not_logged(monkeypatch, caplog):
    def boom(url, **kwargs):
        raise core.requests.ConnectionError(f"cannot reach {url}")

    monkeypatch.setattr(core.requests, "post", boom)
    outcome = core.TelegramSender("SECRET-TOKEN", "chat").send_message("hi")
    assert not outcome.ok and outcome.error == "ConnectionError"
    assert "SECRET-TOKEN" not in caplog.text


def test_kill_mid_pass_loses_nothing_and_sends_no_duplicates(env):
    env.batch["items"] = [_item(index) for index in range(12)]
    killer = FakeSender(kill_after=3)
    with pytest.raises(Killed):
        core.run_search(True, sender=killer)
    assert len(_seen_urls(env.path)) == 3
    assert env.store.outbox_count() == 9

    env.batch["items"] = [_item(index) for index in range(12)]
    resumed = FakeSender()
    result = core.run_search(True, sender=resumed)
    assert result.delivery["sent_cards"] == 9 and result.delivery["queued"] == 0
    delivered = killer.card_urls() + resumed.card_urls()
    assert len(delivered) == len(set(delivered)) == 12
    assert len(_seen_urls(env.path)) == 12


def test_top10_cards_plus_file_and_file_failure_keeps_rest(env, monkeypatch):
    warnings_module = types.ModuleType("vacancy_hunter.warnings")

    def annotate_warnings(items, store, *, now=None):
        for item in items:
            item["warnings"] = ["Проверьте: похожий текст у другой компании"] if item["url"].endswith("/0") else []

    warnings_module.annotate_warnings = annotate_warnings
    monkeypatch.setitem(sys.modules, "vacancy_hunter.warnings", warnings_module)
    env.batch["items"] = [_item(index) for index in range(13)]
    sender = FakeSender(document_ok=False)
    result = core.run_search(True, sender=sender)
    assert result.delivery["sent_cards"] == 10 and result.delivery["sent_in_file"] == 0
    assert result.delivery["queued"] == 3
    assert any("⚠️ Проверьте: похожий текст" in text for text, _markup in sender.messages)
    assert len(_seen_urls(env.path)) == 10

    env.batch["items"] = []
    sender = FakeSender()
    result = core.run_search(True, sender=sender)
    assert result.delivery["sent_cards"] == 3 and result.delivery["queued"] == 0

    env.batch["items"] = [_item(index) for index in range(100, 113)]
    sender = FakeSender()
    result = core.run_search(True, sender=sender)
    assert result.delivery["sent_cards"] == 10 and result.delivery["sent_in_file"] == 3
    name, content, caption = sender.documents[0]
    assert name.startswith("vacancies_rest_") and name.endswith(".md")
    assert caption == "Остальные подходящие вакансии: 3"
    assert content.decode("utf-8").count("Python developer 1") == 3
    assert len(_seen_urls(env.path)) == 26
    assert len(result.selected) == 10 and len(result.rest) == 3
    digest = result.digest_path.read_text(encoding="utf-8")
    assert "Python developer 112" in digest


def test_bad_request_card_is_retried_then_given_up(env):
    env.batch["items"] = [_item(1)]
    rejected = core.SendOutcome(False, error="HTTP 400", permanent=True)
    for attempt in range(1, 6):
        sender = FakeSender(fail_after=0, outcome=rejected)
        core.run_search(True, sender=sender)
        env.batch["items"] = []
        expected = 0 if attempt == 5 else 1
        assert env.store.outbox_count() == expected
    assert _seen_urls(env.path) == [_item(1)["url"]]


def test_same_link_from_two_queries_is_one_vacancy_not_duplicate(env):
    env.batch["items"] = [_item(1), _item(1), _item(2)]
    sender = FakeSender()
    core.run_search(True, sender=sender)
    with sqlite3.connect(env.path) as connection:
        rows = connection.execute("SELECT url, is_duplicate FROM seen_vacancies ORDER BY url").fetchall()
    assert rows == [(_item(1)["url"], 0), (_item(2)["url"], 0)]
    assert len(sender.card_urls()) == 2


def test_no_notify_mode_marks_seen_immediately(env):
    env.batch["items"] = [_item(index) for index in range(12)]
    result = core.run_search(False)
    assert result.delivery is None
    assert len(_seen_urls(env.path)) == 10
    assert env.store.outbox_count() == 0


def test_vacancy_url_marks_repost_from_other_channel_as_duplicate(env):
    first = _item(1, source="telegram", source_type="telegram", channel_name="chan_a",
                  vacancy_url="https://company.example/jobs/42")
    env.batch["items"] = [first]
    core.run_search(True, sender=FakeSender())
    repost = _item(2, source="telegram", source_type="telegram", channel_name="chan_b",
                   title="Совсем другой заголовок", description="Другой текст поста",
                   vacancy_url="https://company.example/jobs/42")
    same_run = _item(3, source="telegram", source_type="telegram", channel_name="chan_c",
                     title="Третий заголовок", description="Третий текст", vacancy_url="https://company.example/jobs/77")
    twin = dict(same_run, url="https://career.example/vacancies/4", channel_name="chan_d",
                title="Четвёртый заголовок", description="Четвёртый текст")
    env.batch["items"] = [repost, same_run, twin]
    sender = FakeSender()
    result = core.run_search(True, sender=sender)
    assert result.delivery["sent_cards"] == 1
    with sqlite3.connect(env.path) as connection:
        rows = dict(connection.execute("SELECT url, is_duplicate FROM seen_vacancies"))
    assert rows[repost["url"]] == 1 and rows[twin["url"]] == 1 and rows[same_run["url"]] == 0
    with sqlite3.connect(env.path) as connection:
        stored = connection.execute("SELECT vacancy_url FROM vacancy_cards WHERE url = ?", (first["url"],)).fetchone()
    assert stored[0] == "https://company.example/jobs/42"


def test_all_sources_zero_says_sources_unavailable(tmp_path, monkeypatch):
    store = SeenStore(tmp_path / "data" / "seen.db")
    digests = tmp_path / "digests"
    digests.mkdir()
    settings = SimpleNamespace(telegram_bot_token="", chat_id="", hh_queries=("python",), habr_rss="rss")
    monkeypatch.setattr(core, "SeenStore", lambda: store)
    monkeypatch.setattr(core, "open_store_if_exists", lambda: store)
    monkeypatch.setattr(core, "digests_dir", lambda: digests)
    monkeypatch.setattr(core, "get_settings", lambda: settings)
    monkeypatch.setattr(core.time, "sleep", lambda _seconds: None)

    def hh_down(queries):
        raise core.requests.ConnectionError("offline")

    def telegram_down():
        core.logging.getLogger("vacancy_hunter.tg_scraper").warning("Telegram не ответил после повторов")
        return []

    monkeypatch.setattr(core, "fetch_hh", hh_down)
    monkeypatch.setattr(core, "fetch_telegram", telegram_down)
    monkeypatch.setattr(core, "fetch_habr", lambda url: [])
    monkeypatch.setattr(core, "fetch_rvc", lambda: (_ for _ in ()).throw(TimeoutError("rvc timeout")))
    sender = FakeSender()
    result = core.run_search(True, sender=sender)

    digest = result.digest_path.read_text(encoding="utf-8")
    assert SOURCES_DOWN_TEXT in digest
    assert "Сбой: HH.ru, Telegram, RVC." in digest
    assert "Ответили без ошибок, но пусто: Habr." in digest
    assert "- HH.ru — 0 (сбой: ConnectionError: offline)" in digest
    assert result.delivery["alert_sent"] is True
    assert SOURCES_DOWN_TEXT in sender.messages[0][0]
    last = json.loads((store.path.parent / "search_last.json").read_text(encoding="utf-8"))
    assert last["status"] == "sources_down"
    assert last["collected"]["habr"] == {"count": 0, "status": "empty", "error": ""}
    assert last["collected"]["telegram"]["status"] == "error"
    run = store.recent_runs(1)[0]
    assert json.loads(run["source_status"])["rvc"]["status"] == "error"


def test_safe_distinguishes_failure_from_empty_answer():
    assert core.safe("x", lambda: []).status == "empty"
    assert core.safe("x", lambda: [{"id": 1}]).status == "ok"
    failed = core.safe("x", lambda: (_ for _ in ()).throw(ValueError("bad")))
    assert failed.status == "error" and failed.error == "ValueError: bad"

    def partial():
        core.logger.warning("канал недоступен")
        return [{"id": 1}]

    assert core.safe("x", partial) == core.SourceResult([{"id": 1}], "partial", "канал недоступен")
