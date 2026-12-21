import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from vacancy_hunter.database import SeenStore, content_hash
from vacancy_hunter.filter_audit import filter_audit


def test_audit_uses_latest_active_vote_and_saved_hits(tmp_path):
    path = tmp_path / "audit.db"
    assert "Пока нет" in filter_audit(path)
    assert not path.exists()
    store = SeenStore(path)

    def vote(key, verdict):
        return store.add_feedback_event(
            content_hash=content_hash("telegram", key), verdict=verdict, reason=None,
            source="telegram", channel_name="", company="", salary_ceiling=None,
            title=key, created_at="2026-01-01",
        )

    for key, words in [("one", ["llm", "llm"]), ("two", ["llm", "docker"]), ("three", ["llm"]), ("four", [])]:
        store.remember_card(
            {"url": key, "source": "telegram", "title": key, "matched_whitelist_words": words}, None
        )
    vote("one", "junk")
    vote("one", "favorite")
    store.mark_feedback_undone(vote("one", "junk"), "2026-01-02")
    vote("two", "junk")
    before = path.read_bytes()
    text = filter_audit(path)
    assert "оценено: 2" in text and "Без совпадений: 1" in text
    assert "ИИ/LLM (chromadb, langchain, langgraph, llm, rag): 3 · 1 / 1 · 50% · 2" in text
    assert "docker: 1 · 0 / 1 · 0% · 0" in text
    assert path.read_bytes() == before


def test_synonyms_and_forms_count_as_one_word(tmp_path):
    from vacancy_hunter.filter_audit import word_group

    assert word_group("GPT") == word_group("llm") == word_group("ИИ") == "ИИ/LLM"
    assert word_group("Telegram-бот") == word_group("боты") == word_group("bot") == "боты"
    assert word_group("Postgres") == "postgresql"
    path = tmp_path / "syn.db"
    store = SeenStore(path)
    for key, words in [("a", ["llm", "rag"]), ("b", ["llm", "docker"]), ("c", ["gpt"])]:
        store.remember_card({"url": key, "source": "telegram", "title": key, "matched_whitelist_words": words}, None)
    text = filter_audit(path)
    line = next(line for line in text.splitlines() if line.startswith("ИИ/LLM"))
    assert line.endswith(": 3 · 0 / 0 · — · 2") and "gpt" in line


def test_audit_tab_shows_whole_table_without_paging(tmp_path, monkeypatch):
    from vacancy_hunter import panels

    path = tmp_path / "tab.db"
    store = SeenStore(path)
    for index in range(40):
        store.remember_card(
            {"url": f"u{index}", "source": "telegram", "title": f"t{index}", "matched_whitelist_words": [f"w{index}"]},
            None,
        )
    monkeypatch.setattr(panels, "default_db_path", lambda: path)
    reply = panels.stats_reply(store, "audit", datetime(2026, 1, 3, tzinfo=timezone.utc))
    assert "w39" in reply.text and "w0" in reply.text
    assert "Далее" not in reply.text and "/filter_audit" not in reply.text


def test_tab_callbacks_reject_non_owner(monkeypatch):
    import bot

    monkeypatch.setattr(bot, "_owner_id", lambda: "1")
    query = AsyncMock()
    query.from_user.id = 2
    query.data = "tab:s:audit"
    asyncio.run(bot.tab_card(query))
    query.answer.assert_awaited_once()
    assert query.answer.await_args.kwargs.get("show_alert") is True
