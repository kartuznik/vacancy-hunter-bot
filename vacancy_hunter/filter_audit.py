"""Audit saved whitelist hits without opening a writable store."""

from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from config import WHITELIST

# Synonyms and spellings of one skill count as one word, so a card found by
# "llm" and "gpt" is still a card only the AI group found.
SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("боты", "бот", "bot", "telegram-бот", "телеграм-бот", "чат-бот", "chatbot", "aiogram", "telegram bot"),
    ("ИИ/LLM", "llm", "ии", "ai", "gpt", "chatgpt", "openai", "нейросеть", "langchain", "langgraph", "rag",
     "chromadb", "ai-агент", "ии-агент"),
    ("postgresql", "postgres", "постгрес", "постгресql"),
    ("docker", "докер"),
    ("django", "джанго"),
    ("fastapi", "fast api"),
    ("redis", "редис"),
)
_ENDINGS = ("ами", "ями", "ов", "ев", "ей", "ам", "ям", "ах", "ях", "ом", "ем", "ой", "ы", "и", "а", "я", "у", "ю", "е", "ь")


def normalize_word(word: str) -> str:
    text = word.casefold().replace("ё", "е")
    text = re.sub(r"[\s_\-]+", "", text)
    if re.fullmatch(r"[а-я]+", text) and len(text) >= 4:
        for ending in _ENDINGS:
            if text.endswith(ending) and len(text) - len(ending) >= 3:
                return text[: -len(ending)]
    return text


_GROUP_OF = {normalize_word(member): group[0] for group in SYNONYM_GROUPS for member in group[1:]}


def word_group(word: str) -> str:
    key = normalize_word(word)
    return _GROUP_OF.get(key, word.casefold())


def filter_audit(path: Path, argument: str = "") -> str:
    if not path.is_file():
        return "Пока нет сохранённых карточек."
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """
            WITH latest AS (
                SELECT content_hash, MAX(id) AS id FROM feedback_events
                WHERE undone_at IS NULL GROUP BY content_hash
            )
            SELECT c.title, c.matched_words, f.verdict
            FROM vacancy_cards c LEFT JOIN latest l USING (content_hash)
            LEFT JOIN feedback_events f ON f.id = l.id
            ORDER BY c.seen_at DESC
            """
        ).fetchall()
    if not rows:
        return "Пока нет сохранённых карточек."

    counts = defaultdict(Counter, {word_group(w): Counter() for w in WHITELIST})
    members = defaultdict(set)
    for w in WHITELIST:
        members[word_group(w)].add(w.casefold())
    unique = defaultdict(list)
    rated = missing = invalid = 0
    for title, raw, verdict in rows:
        try:
            hits = json.loads(raw or "[]")
        except json.JSONDecodeError:
            hits = None
        if not isinstance(hits, list) or not all(isinstance(w, str) for w in hits):
            invalid += 1
            continue
        groups = set()
        for word in hits:
            group = word_group(word)
            groups.add(group)
            members[group].add(word.casefold())
        if not groups:
            missing += 1
        mark = {"favorite": "👍", "relevant": "👍", "junk": "👎"}.get(verdict, "—")
        rated += mark != "—"
        for group in groups:
            counts[group][mark] += 1
            if len(groups) == 1:
                unique[group].append(f"{mark} {' '.join(title.split())[:100]}")

    def label(group: str) -> str:
        names = sorted(members[group] - {group.casefold()})
        return f"{group} ({', '.join(names)})" if names and (len(names) > 1 or names[0] != group) else group

    groups = sorted(counts, key=lambda w: (-sum(counts[w].values()), w))
    if argument and not argument.isdecimal():
        wanted = word_group(argument)
        term = next((g for g in groups if g.casefold() == wanted.casefold()), None)
        if term is None:
            return "Нет такого слова. Список: /filter_audit"
        titles = unique[term]
        return "\n".join([f"Только «{label(term)}»: {len(titles)}. Последние до 15:", *titles[:15]])

    page = int(argument) if argument and len(argument) <= 5 else 1
    pages = (len(groups) + 29) // 30
    if not 1 <= page <= pages:
        return f"Страница от 1 до {pages}: /filter_audit 1"
    lines = [
        f"Белый список при отборе • карточек за всё время: {len(rows) - invalid}, оценено: {rated}.",
        f"Без совпадений: {missing}. Повреждённых пропущено: {invalid}.",
        "Слово или группа синонимов: всего · 👍 / 👎 · доля 👍 среди оценок · нашла только эта группа",
        "Синонимы и формы слова считаются одним словом. Последняя активная оценка, ⭐ считается 👍.",
    ]
    for group in groups[30 * (page - 1) : 30 * page]:
        good, junk = counts[group]["👍"], counts[group]["👎"]
        rate = f"{good / (good + junk):.0%}" if good + junk else "—"
        lines.append(f"{label(group)}: {sum(counts[group].values())} · {good} / {junk} · {rate} · {len(unique[group])}")
    lines.append(f"Стр. {page}/{pages}. Заголовки: /filter_audit слово")
    if page < pages:
        lines.append(f"Далее: /filter_audit {page + 1}")
    return "\n".join(lines)
