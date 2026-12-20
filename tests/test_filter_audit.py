import asyncio
from unittest.mock import AsyncMock, Mock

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
    detail = filter_audit(path, "LLM")
    assert "👍 one" in detail and "— three" in detail and "two" not in detail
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
    assert "— a" in filter_audit(path, "rag") and "— c" in filter_audit(path, "нейросети")


def test_audit_command_checks_owner_before_reading(monkeypatch):
    import bot

    message = AsyncMock()
    message.text = "/filter_audit llm"
    audit = Mock(return_value="report")
    monkeypatch.setattr(bot, "filter_audit", audit)
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=True))
    asyncio.run(bot.filter_audit_command(message))
    audit.assert_not_called()
    monkeypatch.setattr(bot, "_deny", AsyncMock(return_value=False))
    asyncio.run(bot.filter_audit_command(message))
    audit.assert_called_once_with(bot.default_db_path(), "llm")
    message.answer.assert_awaited_once()
