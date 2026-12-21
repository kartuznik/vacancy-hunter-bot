"""Единый текст дайджеста для файла и Telegram."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape

from config import FRESH_MAX_MINUTES
from vacancy_hunter.database import HASH_PREFIX_CHARS, content_hash

FAVORITE_PREFIX = "fav:"
LABEL_PREFIX = "lbl:"
DOWNLOAD_PREFIX = "dl:"
EMPTY_DIGEST_MARKER = "Новых вакансий нет."
FRESH_MARK = "🆕 свежая"
SOURCES_DOWN_TEXT = "⚠️ Источники недоступны: все источники вернули 0 вакансий."
SOURCE_TITLES = {"hh": "HH.ru", "habr": "Habr", "telegram": "Telegram", "rvc": "RVC"}
STATUS_TEXT = {
    "ok": "ок",
    "partial": "частично, были ошибки",
    "empty": "пустой ответ без ошибок",
    "error": "сбой",
}

SECTION_ORDER: tuple[tuple[str, str], ...] = (
    ("hh", "🟢 HH.ru"),
    ("habr", "🔵 Habr Career"),
    ("telegram", "🟣 Telegram"),
    ("rvc", "🟠 RVC"),
)


@dataclass(frozen=True)
class DigestStats:
    collected_hh: int
    collected_habr: int
    collected_telegram: int
    rejected: int
    passed: int
    new_count: int
    top: tuple[dict, ...]
    duplicates: int = 0
    collected_rvc: int = 0
    parked: int = 0
    source_status: tuple[tuple[str, str, str], ...] = ()

    @property
    def collected_total(self) -> int:
        return self.collected_hh + self.collected_habr + self.collected_telegram + self.collected_rvc

    @property
    def sources_down(self) -> bool:
        return bool(self.source_status) and self.collected_total == 0

    def status_note(self, source: str) -> str:
        for name, status, error in self.source_status:
            if name == source:
                if status == "ok":
                    return ""
                text = STATUS_TEXT.get(status, status)
                return f" ({text}: {error})" if error and status in ("error", "partial") else f" ({text})"
        return ""


def sources_down_lines(stats: DigestStats) -> list[str]:
    """Сбой и пустой ответ различаются: по каждому источнику свой статус."""
    if not stats.sources_down:
        return []
    failed = [name for name, status, _error in stats.source_status if status == "error"]
    empty = [name for name, status, _error in stats.source_status if status != "error"]
    lines = [SOURCES_DOWN_TEXT]
    if failed:
        lines.append("Сбой: " + ", ".join(SOURCE_TITLES.get(name, name) for name in failed) + ".")
    if empty:
        lines.append(
            "Ответили без ошибок, но пусто: "
            + ", ".join(SOURCE_TITLES.get(name, name) for name in empty)
            + ". Проверьте, не изменилась ли разметка страниц."
        )
    return lines


def relevance_label(score: int) -> str:
    if score > 100:
        return "🔥 HIGH"
    if score >= 50:
        return "⚡ MEDIUM"
    return "📄 LOW"


def build_stats(
    collected: dict[str, list],
    rejected: int,
    passed: list[dict],
    new_items: list[dict],
    duplicates: list[dict] | None = None,
    *,
    parked: int = 0,
    source_status: dict[str, dict] | None = None,
) -> DigestStats:
    ranked = sorted(passed, key=_sort_key)
    statuses = tuple(
        (name, str(info.get("status") or ""), str(info.get("error") or ""))
        for name, info in (source_status or {}).items()
    )
    return DigestStats(
        collected_hh=len(collected.get("hh") or []),
        collected_habr=len(collected.get("habr") or []),
        collected_telegram=len(collected.get("telegram") or []),
        rejected=rejected,
        passed=len(passed),
        new_count=len(new_items),
        top=tuple(ranked[:3]),
        duplicates=len(duplicates or []),
        collected_rvc=len(collected.get("rvc") or []),
        parked=parked,
        source_status=statuses,
    )


def duplicate_note(item: dict, *, now: datetime | None = None) -> str:
    channel, seen_at = item.get("duplicate_of") or ("", None)
    if seen_at is None:
        return f"↩️ Уже видели в канале {channel} в этом прогоне"
    try:
        seen = datetime.fromisoformat(seen_at)
    except ValueError:
        return f"↩️ Уже видели в канале {channel}"
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    hours = int((current - seen).total_seconds() // 3600)
    if hours < 1:
        return f"↩️ Уже видели в канале {channel} меньше часа назад"
    return f"↩️ Уже видели в канале {channel} {hours} ч назад"


def render_markdown(
    items: list[dict],
    stats: DigestStats,
    *,
    day: str,
    duplicates: list[dict] | None = None,
) -> str:
    lines = [f"# Дайджест вакансий {day}", ""]
    alert = sources_down_lines(stats)
    if alert:
        lines.extend([*alert, ""])
    if not items:
        lines.extend([EMPTY_DIGEST_MARKER, ""])
    for title, source, payload in _sections(items):
        lines.extend([f"## {title}", ""])
        if source == "telegram":
            for channel, rows in payload:
                lines.extend([f"### {channel}", ""])
                for item in rows:
                    lines.extend(_markdown_card(item, "####"))
        else:
            for item in payload:
                lines.extend(_markdown_card(item, "###"))
    if duplicates:
        lines.extend(["## ↩️ Повторы", ""])
        for item in sorted(duplicates, key=_sort_key):
            title = " ".join((item.get("title") or "").split())
            lines.append(f"- {title} — {item.get('url')}. {duplicate_note(item)}")
        lines.append("")
    lines.extend(_markdown_summary(stats))
    return "\n".join(lines).rstrip() + "\n"


def telegram_blocks(
    items: list[dict],
    stats: DigestStats,
    duplicates: list[dict] | None = None,
) -> list[str]:
    blocks: list[str] = []
    for title, source, payload in _sections(items):
        blocks.append(f"<b>{escape(title)}</b>")
        if source == "telegram":
            for channel, rows in payload:
                blocks.append(f"<b>{escape(channel)}</b>")
                blocks.extend(_telegram_card(item) for item in rows)
        else:
            blocks.extend(_telegram_card(item) for item in payload)
    blocks.extend(telegram_tail_blocks(stats, duplicates))
    return blocks


def telegram_card_messages(items: list[dict]) -> list[tuple[str, dict]]:
    """Одно сообщение на карточку; заголовки раздела и канала входят в первую карточку."""
    return [(text, markup) for text, markup, _item in telegram_card_entries(items)]


def telegram_card_entries(items: list[dict]) -> list[tuple[str, dict, dict]]:
    """Как telegram_card_messages, но с вакансией: её отмечают виденной после отправки."""
    messages: list[tuple[str, dict, dict]] = []
    for title, source, payload in _sections(items):
        header = f"<b>{escape(title)}</b>"
        groups = payload if source == "telegram" else [(None, payload)]
        for channel, rows in groups:
            if channel is not None:
                header = f"{header}\n<b>{escape(channel)}</b>" if header else f"<b>{escape(channel)}</b>"
            for item in rows:
                card = _telegram_card(item)
                text = f"{header}\n\n{card}" if header else card
                messages.append((text, card_keyboard(item), item))
                header = ""
    return messages


def render_rest_markdown(items: list[dict], *, day: str) -> str:
    """Файл с остальными подходящими вакансиями, которые не вошли в топ карточек."""
    lines = [f"# Остальные подходящие вакансии {day}", "", f"Всего: {len(items)}", ""]
    for title, source, payload in _sections(items):
        lines.extend([f"## {title}", ""])
        if source == "telegram":
            for channel, rows in payload:
                lines.extend([f"### {channel}", ""])
                for item in rows:
                    lines.extend(_markdown_card(item, "####"))
        else:
            for item in payload:
                lines.extend(_markdown_card(item, "###"))
    return "\n".join(lines).rstrip() + "\n"


def sources_down_message(stats: DigestStats) -> str:
    return "\n".join(escape(line) for line in sources_down_lines(stats))


def telegram_tail_blocks(stats: DigestStats, duplicates: list[dict] | None = None) -> list[str]:
    blocks: list[str] = []
    if duplicates:
        lines = ["<b>↩️ Повторы</b>"]
        for item in sorted(duplicates, key=_sort_key):
            title = escape(" ".join((item.get("title") or "").split()))
            lines.append(f"{title} — {escape(item.get('url') or '')}\n{escape(duplicate_note(item))}")
        blocks.append("\n".join(lines))
    blocks.append(_telegram_summary(stats))
    return blocks


def rating_rows(prefix: str) -> list[list[dict]]:
    """Кнопки под карточкой: 2 в ряд, избранное отдельной строкой (узкое облачко не режет подписи)."""
    return [
        [
            {"text": "👍 Релевантно", "callback_data": f"{LABEL_PREFIX}r:{prefix}"},
            {"text": "👎 Мусор", "callback_data": f"{LABEL_PREFIX}j:{prefix}"},
        ],
        [{"text": "⭐ В избранное", "callback_data": f"{FAVORITE_PREFIX}{prefix}"}],
    ]


def card_keyboard(item: dict) -> dict:
    prefix = content_hash(item["source"], item["url"])[:HASH_PREFIX_CHARS]
    return {"inline_keyboard": rating_rows(prefix)}


def _sections(items: list[dict]) -> list[tuple]:
    grouped: dict[str, list[dict]] = {key: [] for key, _title in SECTION_ORDER}
    for item in items:
        for source in (item.get("source_type"), item.get("source")):
            if source in grouped:
                grouped[source].append(item)
                break
    sections = []
    for source, title in SECTION_ORDER:
        rows = sorted(grouped[source], key=_fresh_key)
        if not rows:
            continue
        if source == "telegram":
            by_channel: dict[str, list[dict]] = {}
            for item in rows:
                channel = (item.get("channel_name") or "").strip() or "без канала"
                by_channel.setdefault(channel, []).append(item)
            channels = [
                (channel, sorted(channel_rows, key=_fresh_key))
                for channel, channel_rows in sorted(by_channel.items(), key=lambda pair: pair[0].casefold())
            ]
            sections.append((title, source, channels))
        else:
            sections.append((title, source, rows))
    return sections


def _markdown_card(item: dict, heading: str) -> list[str]:
    title = " ".join((item.get("title") or "").split())
    label = _card_label(item)
    excerpt = ((item.get("description") or "").strip())[:500]
    return [
        f"{heading} {label} {title}",
        "",
        f"- Оценка: {item.get('score')}",
        f"- Зарплата: {salary_display(item)}",
        f"- Возраст: {age_display(item)}",
        f"- Ссылка: {item.get('url')}",
        f"- {_matches(item)}",
        *(f"- ⚠️ {warning}" for warning in _warnings(item)),
        "",
        excerpt or "Описание отсутствует.",
        "",
    ]


def _telegram_card(item: dict) -> str:
    title = escape(" ".join((item.get("title") or "").split()))
    label = escape(_card_label(item))
    salary = escape(salary_display(item))
    age = escape(age_display(item))
    link = escape(item.get("url") or "")
    matches = escape(_matches(item))
    text = f"{label} <b>{title}</b>\nЗарплата: {salary} · Возраст: {age}\nСсылка: {link}\n{matches}"
    for warning in _warnings(item):
        text += f"\n⚠️ {escape(warning)}"
    return text


def _warnings(item: dict) -> list[str]:
    cleaned = (str(warning).strip().lstrip("⚠\ufe0f ").strip() for warning in item.get("warnings") or ())
    return [warning for warning in cleaned if warning]


def salary_display(item: dict) -> str:
    salary = " ".join(str(item.get("salary") or "").split())
    if not salary:
        return "не указана"
    return f"{salary} (из текста)" if item.get("salary_from_text") else salary


def age_hours(item: dict, *, now: datetime | None = None) -> int | None:
    published = _published(item)
    if published is None:
        return None
    current = now or _now()
    return max(0, int((current - published).total_seconds() // 3600))


def is_fresh(item: dict, *, now: datetime | None = None) -> bool:
    published = _published(item)
    if published is None:
        return False
    return ((now or _now()) - published).total_seconds() < FRESH_MAX_MINUTES * 60


def age_display(item: dict, *, now: datetime | None = None) -> str:
    hours = age_hours(item, now=now)
    return "неизвестен" if hours is None else f"{hours} ч"


def _card_label(item: dict) -> str:
    label = relevance_label(int(item.get("score") or 0))
    return f"{FRESH_MARK} · {label}" if is_fresh(item) else label


def _published(item: dict) -> datetime | None:
    value = item.get("published_at")
    if isinstance(value, str) and value:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _markdown_summary(stats: DigestStats) -> list[str]:
    lines = [
        "## Сводка",
        "",
        f"- Всего собрано: {stats.collected_total}",
        f"- Отсеяно фильтром: {stats.rejected}",
        f"- Прошло фильтр: {stats.passed}",
        f"- Новых: {stats.new_count}",
        f"- Дубликаты из других каналов: {stats.duplicates}",
        f"- На парковке: {stats.parked}",
        f"- HH.ru — {stats.collected_hh}{stats.status_note('hh')}",
        f"- Habr — {stats.collected_habr}{stats.status_note('habr')}",
        f"- Telegram — {stats.collected_telegram}{stats.status_note('telegram')}",
        f"- RVC — {stats.collected_rvc}{stats.status_note('rvc')}",
        "",
        "### Топ-3 по скору",
        "",
    ]
    if not stats.top:
        lines.append("Нет вакансий, прошедших фильтр.")
        lines.append("")
        return lines
    for index, item in enumerate(stats.top, start=1):
        title = " ".join((item.get("title") or "").split())
        label = relevance_label(int(item.get("score") or 0))
        source = item.get("source_type") or item.get("source") or ""
        lines.append(f"{index}. {label} {title} — {item.get('score')} ({source})")
    lines.append("")
    return lines


def _telegram_summary(stats: DigestStats) -> str:
    alert = [escape(line) for line in sources_down_lines(stats)]
    lines = [
        *alert,
        "<b>Сводка</b>",
        f"Всего собрано: {stats.collected_total}",
        f"Отсеяно фильтром: {stats.rejected}",
        f"Прошло фильтр: {stats.passed}",
        f"Новых: {stats.new_count}",
        f"Дубликаты из других каналов: {stats.duplicates}",
        f"На парковке: {stats.parked}",
        f"HH.ru — {stats.collected_hh}{escape(stats.status_note('hh'))}",
        f"Habr — {stats.collected_habr}{escape(stats.status_note('habr'))}",
        f"Telegram — {stats.collected_telegram}{escape(stats.status_note('telegram'))}",
        f"RVC — {stats.collected_rvc}{escape(stats.status_note('rvc'))}",
        "",
        "<b>Топ-3 по скору</b>",
    ]
    if not stats.top:
        lines.append("Нет вакансий, прошедших фильтр.")
        return "\n".join(lines)
    for index, item in enumerate(stats.top, start=1):
        title = escape(" ".join((item.get("title") or "").split()))
        label = escape(relevance_label(int(item.get("score") or 0)))
        source = escape(str(item.get("source_type") or item.get("source") or ""))
        lines.append(f"{index}. {label} {title} — {item.get('score')} ({source})")
    return "\n".join(lines)


def _matches(item: dict) -> str:
    words = item.get("matched_whitelist_words") or ()
    return "Совпадения: " + ", ".join(str(word) for word in words)


def _sort_key(item: dict) -> tuple:
    return (-int(item.get("score") or 0), str(item.get("title") or ""))


def _fresh_key(item: dict) -> tuple:
    published = _published(item)
    stamp = -published.timestamp() if published is not None else 0.0
    return (published is None, stamp, *_sort_key(item))
