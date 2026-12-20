"""Neutral card warnings. They never filter a vacancy, they only ask the owner to look closer."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone

from vacancy_hunter.database import SeenStore

LOOKBACK_DAYS = 90
STALE_DAYS = 60
MIN_DESCRIPTION_CHARS = 400
SIMILARITY = 0.9
SHINGLE_WORDS = 3
TEMPLATE_POSTS = 3
TEMPLATE_LINE_CHARS = 160
_URL = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+", re.I)
_HASHTAG = re.compile(r"#[\w-]+")
_WORD = re.compile(r"[a-zа-я0-9+#]+")
_LEGAL = re.compile(r"\b(?:ооо|ао|пао|зао|ип|llc|ltd|inc|gmbh)\b")


def annotate_warnings(items: list[dict], store: SeenStore | None, *, now: datetime | None = None) -> None:
    moment = now or datetime.now(timezone.utc)
    for item in items:
        item["warnings"] = []
    archive = _archive(store, moment)
    templates = _channel_templates([*archive, *items])
    prepared = [(_shingles(card, templates), card) for card in archive]
    batch = [(_shingles(item, templates), item) for item in items]
    for index, item in enumerate(items):
        warnings = item["warnings"]
        own, _ = batch[index]
        similar = _similar(item, own, prepared + [pair for j, pair in enumerate(batch) if j != index])
        if similar is not None:
            ratio, other = similar
            warnings.append(
                f"Описание на {ratio:.0%} совпадает с вакансией другой компании: "
                f"«{_short(other.get('title'))}» ({_short(other.get('company'), 40)}{_day(other)}). "
                "Стоит уточнить работодателя."
            )
        dates = _repost_dates(item, archive)
        if len(dates) >= 2:
            shown = ", ".join(f"{day:%d.%m}" for day in sorted(dates)[-4:])
            warnings.append(
                f"Эта должность у компании публиковалась {_plural(len(dates), 'раз', 'раза', 'раз')} "
                f"за {LOOKBACK_DAYS} дней ({shown}). "
                "Возможно, вакансию долго не закрывают."
            )
        age = _age_days(item.get("published_at"), moment)
        if age is not None and age > STALE_DAYS:
            warnings.append(f"Объявлению {_plural(age, 'день', 'дня', 'дней')}. Стоит проверить, актуально ли оно.")


def _archive(store: SeenStore | None, now: datetime) -> list[dict]:
    if store is None:
        return []
    since = (now - timedelta(days=LOOKBACK_DAYS)).isoformat()
    try:
        with store._connect() as conn:
            rows = conn.execute("SELECT * FROM vacancy_cards WHERE seen_at >= ?", (since,)).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def _lines(text: str) -> list[str]:
    result = []
    for raw in (text or "").splitlines():
        line = " ".join(_HASHTAG.sub(" ", _URL.sub(" ", raw.casefold().replace("ё", "е"))).split())
        if line:
            result.append(line)
    return result


def _channel_templates(cards: list[dict]) -> dict[str, set[str]]:
    """Lines repeated across several posts of one channel: signatures, navigation, ads."""
    per_channel: dict[str, Counter[str]] = {}
    for card in cards:
        channel = str(card.get("channel_name") or "").casefold()
        if not channel:
            continue
        lines = {line for line in _lines(str(card.get("description") or "")) if len(line) <= TEMPLATE_LINE_CHARS}
        per_channel.setdefault(channel, Counter()).update(lines)
    return {
        channel: {line for line, count in counter.items() if count >= TEMPLATE_POSTS}
        for channel, counter in per_channel.items()
    }


def _shingles(card: dict, templates: dict[str, set[str]]) -> frozenset[str]:
    skip = templates.get(str(card.get("channel_name") or "").casefold(), set())
    kept = [line for line in _lines(str(card.get("description") or "")) if line not in skip]
    text = "\n".join(kept)
    if len(text) < MIN_DESCRIPTION_CHARS:
        return frozenset()
    words = _WORD.findall(text)
    return frozenset(" ".join(words[i : i + SHINGLE_WORDS]) for i in range(len(words) - SHINGLE_WORDS + 1))


def _similar(item: dict, own: frozenset[str], others: list[tuple[frozenset[str], dict]]):
    company = company_key(item.get("company"))
    if not own or not company:
        return None
    best = None
    for shingles, other in others:
        other_company = company_key(other.get("company"))
        if not shingles or not other_company or other_company == company:
            continue
        if other.get("url") and other.get("url") == item.get("url"):
            continue
        ratio = len(own & shingles) / len(own | shingles)
        if ratio >= SIMILARITY and (best is None or ratio > best[0]):
            best = (ratio, other)
    return best


def company_key(value) -> str:
    text = _LEGAL.sub(" ", str(value or "").casefold().replace("ё", "е"))
    return " ".join(_WORD.findall(text))


def title_key(value) -> str:
    return " ".join(_WORD.findall(str(value or "").casefold().replace("ё", "е")))


def _repost_dates(item: dict, archive: list[dict]) -> set:
    company = company_key(item.get("company"))
    title = title_key(item.get("title"))
    if not company or not title:
        return set()
    dates = set()
    own_day = _date(item.get("published_at"))
    if own_day is not None:
        dates.add(own_day)
    for card in archive:
        if card.get("url") == item.get("url"):
            continue
        if company_key(card.get("company")) != company or title_key(card.get("title")) != title:
            continue
        day = _date(card.get("published_at")) or _date(card.get("seen_at"))
        if day is not None:
            dates.add(day)
    return dates


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _date(value):
    parsed = _parse(value)
    return parsed.date() if parsed else None


def _age_days(value, now: datetime) -> int | None:
    parsed = _parse(value)
    if parsed is None:
        return None
    current = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return (current - parsed).days


def _day(card: dict) -> str:
    day = _date(card.get("published_at")) or _date(card.get("seen_at"))
    return f", {day:%d.%m}" if day else ""


def _plural(number: int, one: str, few: str, many: str) -> str:
    tail = number % 100
    if 11 <= tail <= 14:
        word = many
    elif tail % 10 == 1:
        word = one
    elif 2 <= tail % 10 <= 4:
        word = few
    else:
        word = many
    return f"{number} {word}"


def _short(value, limit: int = 70) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
