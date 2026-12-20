"""Weekly summary of why vacancies were rejected. Read-only over the rejection journal."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone

from vacancy_hunter.database import SeenStore
from vacancy_hunter.rejection_history import META_RETENTION_DAYS, TEXT_RETENTION_DAYS

logger = logging.getLogger(__name__)

WINDOW_DAYS = 7
SEND_WEEKDAY = 0
SEND_HOUR_UTC = 7
CHECK_SECONDS = 1800
MARK_KEY = "weekly_rejections_week"
TELEGRAM_LIMIT = 3500
REASON_LABELS = {
    "missing_url": "нет ссылки",
    "blacklist": "блэклист",
    "grade": "грейд",
    "salary": "зарплата ниже порога",
    "below_park_floor": "низкий балл",
    "empty_text": "пустой текст",
    "blocked_term": "стоп-слово",
    "location": "офис или город без удалёнки",
    "no_vacancy_marker": "нет признаков вакансии",
    "no_python": "нет Python",
    "no_role_or_whitelist": "нет роли и стека",
}
SOURCE_LABELS = {"hh": "HH.ru", "habr": "Habr", "telegram": "Telegram", "rvc": "RVC"}


def weekly_rejections_text(store: SeenStore, now: datetime | None = None) -> str:
    """Distinct rejected posts of the last 7 days; repeated scans of one post count once."""
    moment = now or datetime.now(timezone.utc)
    since = (moment - timedelta(days=WINDOW_DAYS)).isoformat()
    try:
        with store._connect() as conn:
            rows = conn.execute(
                """
                SELECT r.reason, r.source, r.channel_name, r.company, r.url
                FROM vacancy_rejections r
                JOIN (
                    SELECT source, url, MAX(id) AS id FROM vacancy_rejections
                    WHERE rejected_at >= ? GROUP BY source, url
                ) latest ON latest.id = r.id
                """,
                (since,),
            ).fetchall()
            runs = conn.execute(
                "SELECT COUNT(DISTINCT run_id) FROM vacancy_rejections WHERE rejected_at >= ?", (since,)
            ).fetchone()[0]
    except sqlite3.OperationalError:
        rows, runs = [], 0
    header = f"Причины отказов за {WINDOW_DAYS} дней"
    if not rows:
        return f"{header}\nЖурнал отказов пуст: прогонов с отказами не было или журнал ещё не вёлся."
    families: Counter[str] = Counter()
    details: dict[str, Counter[str]] = {}
    sources: Counter[str] = Counter()
    companies: Counter[str] = Counter()
    for row in rows:
        family, _, detail = str(row["reason"]).partition(":")
        families[family] += 1
        if detail:
            details.setdefault(family, Counter())[detail] += 1
        sources[SOURCE_LABELS.get(str(row["source"]), str(row["source"]))] += 1
        name = " ".join(str(row["company"] or "").split())
        if name:
            companies[name] += 1
    lines = [header, f"Отклонено разных объявлений: {len(rows)}, прогонов с отказами: {runs}.", "", "По причинам:"]
    for family, count in families.most_common():
        line = f"• {REASON_LABELS.get(family, family)} — {count}"
        if family in details:
            top = ", ".join(f"{word} {n}" for word, n in details[family].most_common(5))
            line += f" ({top})"
        lines.append(line)
    lines += ["", "По источникам:"]
    lines += [f"• {name} — {count}" for name, count in sources.most_common()]
    if companies:
        lines += ["", "Чаще всего отклонялись компании:"]
        lines += [f"• {name} — {count}" for name, count in companies.most_common(5)]
    lines += [
        "",
        f"Тексты отказов хранятся {TEXT_RETENTION_DAYS} дней, строки журнала — {META_RETENTION_DAYS}.",
        "Это только отчёт: фильтр не меняется.",
    ]
    return "\n".join(lines)


def week_key(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


def due_week(store: SeenStore, now: datetime) -> str | None:
    """Week to report now, or None. The first call only remembers the current week."""
    key = week_key(now)
    with store._connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS report_marks (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = conn.execute("SELECT value FROM report_marks WHERE name = ?", (MARK_KEY,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO report_marks (name, value) VALUES (?, ?)", (MARK_KEY, key))
            return None
    if row[0] == key:
        return None
    if now.weekday() == SEND_WEEKDAY and now.hour < SEND_HOUR_UTC:
        return None
    return key


def mark_week(store: SeenStore, key: str) -> None:
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO report_marks (name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (MARK_KEY, key),
        )


def split_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > limit:
            chunks.append(current)
            current = line[:limit]
        else:
            current = candidate[:limit]
    if current:
        chunks.append(current)
    return chunks


async def send_if_due(bot, chat_ids, store_factory, now: datetime | None = None) -> bool:
    moment = now or datetime.now(timezone.utc)
    store = store_factory()
    key = await asyncio.to_thread(due_week, store, moment)
    if key is None:
        return False
    text = await asyncio.to_thread(weekly_rejections_text, store, moment)
    for chat_id in chat_ids:
        for chunk in split_text(text):
            await bot.send_message(chat_id, chunk, disable_web_page_preview=True)
    await asyncio.to_thread(mark_week, store, key)
    return True


async def weekly_loop(bot, chat_ids, store_factory) -> None:
    """Once per ISO week, Monday from 10:00 MSK; a failed send is retried on the next check."""
    ids = [chat_ids] if isinstance(chat_ids, (str, int)) else list(chat_ids)
    ids = [chat_id for chat_id in ids if str(chat_id).strip()]
    if not ids:
        return
    while True:
        try:
            await send_if_due(bot, ids, store_factory)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Недельный отчёт об отказах не отправлен, повтор через %s с", CHECK_SECONDS)
        await asyncio.sleep(CHECK_SECONDS)
