"""Вкладки /stats и /filters, список /channels и их кнопки.

Функции синхронные: bot.py вызывает их через asyncio.to_thread. Тексты — простой текст без HTML.
Кнопки данных: tab:s:<вкладка> и tab:f:<вкладка> (переключение и обновление), tab:full:<s|f>:<вкладка>
(остаток длинного текста), действия внутри вкладок. Все callback_data короче 64 байт.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from vacancy_hunter.core import digest_moment, latest_digest
from vacancy_hunter.database import SeenStore, default_db_path
from vacancy_hunter.feedback import (
    OVERRIDE_KEYS,
    accept_suggestion,
    decline_suggestion,
    feedback_history,
    feedback_report,
    grade_misses,
    overrides_report,
    pending_views,
    reset_override,
    settings_command,
)
from vacancy_hunter.filter_audit import filter_audit
from vacancy_hunter.keyboard_layout import head_and_rest, split_text
from vacancy_hunter.report import DOWNLOAD_PREFIX
from vacancy_hunter.reason_feedback import (
    accept_reason_suggestion,
    decline_reason_suggestion,
    reason_views,
    remove_reason_rule,
    rule_label,
)
from vacancy_hunter.weekly_report import weekly_rejections_text

MSK = timezone(timedelta(hours=3))
HISTORY_LIMIT = 10
CHANNEL_WINDOW = timedelta(days=7)
BLACKLIST_BUTTONS = 12

STATS_SCOPE = "s"
FILTERS_SCOPE = "f"
STATS_TABS = (("runs", "🏃 Прогоны"), ("votes", "👍 Оценки"), ("rejects", "🚫 Отказы"), ("audit", "🔎 Аудит"))
FILTERS_TABS = (
    ("sugg", "💡 Предложения"),
    ("rules", "⚙️ Правила"),
    ("blacklist", "⛔ Блэклист"),
    ("parked", "🅿️ Парковка"),
)
TITLES = {
    STATS_SCOPE: "📊 Статистика",
    FILTERS_SCOPE: "🧰 Фильтры",
}
TAB_NAMES = {key: label for key, label in (*STATS_TABS, *FILTERS_TABS, ("hist", "📜 История оценок"))}
HINT_FILTERS = (
    "Добавить в блэклист: /filters blacklist add текст\n"
    "Исключить компанию или канал (сначала покажу, что отсеется): /filters company имя или /filters channel имя\n"
    "Порог Senior: /filters senior N"
)


@dataclass
class TabReply:
    text: str | None = None
    markup: InlineKeyboardMarkup | None = None
    toast: str = ""
    extra: list[str] = field(default_factory=list)
    document: Path | None = None


def button(text: str, callback: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback)


def digest_hash(value: str) -> str:
    return hashlib.sha1(value.casefold().encode("utf-8")).hexdigest()[:10]


def _nav(scope: str, tabs) -> list[list[InlineKeyboardButton]]:
    """Переключатель вкладок по две в ряд. Активная вкладка видна в заголовке: метка не удлиняет кнопку."""
    buttons = [button(label, f"tab:{scope}:{key}") for key, label in tabs]
    return [buttons[:2], buttons[2:]]


def _compose(scope: str, tab: str, body: str, content: list[list[InlineKeyboardButton]], tabs) -> TabReply:
    """Текст вкладки (с заголовком), кнопки содержимого, «Полностью», «Обновить» и переключатель вкладок."""
    head, rest = head_and_rest(body)
    rows = list(content)
    if rest:
        rows.append([button("📄 Полностью", f"tab:full:{scope}:{tab}")])
    rows.append([button("🔄 Обновить", f"tab:{scope}:{tab}")])
    rows.extend(_nav(scope, tabs))
    title = f"{TITLES[scope]} · {TAB_NAMES.get(tab, tab)}"
    return TabReply(text=f"{title}\n\n{head}", markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _search_totals(store: SeenStore) -> list[str]:
    rows = store.stats_by_source()
    if not rows:
        return ["В базе пока нет вакансий."]
    return ["Найдено по источникам:"] + [
        f"• {source}: {count}, последнее обновление {seen_at or 'нет даты'}" for source, count, seen_at in rows
    ]


def _run_time(run: dict) -> str:
    moment = digest_moment(run["digest_file"] or "")
    if moment is None:
        moment = datetime.fromisoformat(run["started_at"]).astimezone()
    return f"{moment:%d.%m %H:%M}"


def _runs_body(store: SeenStore) -> tuple[str, list[list[InlineKeyboardButton]]]:
    lines = _search_totals(store)
    runs = store.recent_runs(HISTORY_LIMIT)
    rows: list[list[InlineKeyboardButton]] = []
    if not runs:
        lines.append("История прогонов пуста.")
    else:
        lines.append(f"Последние прогоны ({len(runs)}):")
    for run in runs:
        when = _run_time(run)
        if run["finished_at"] is None and run["digest_file"] is None:
            lines.append(f"• {when} — не завершён")
            continue
        lines.append(f"• {when} — собрано {run['collected_total']}, прошло {run['passed']}, новых {run['new_count']}")
        if run["digest_file"]:
            mark = "📄" if run["new_count"] else "▫️"
            rows.append([button(f"{mark} {when} · новых {run['new_count']}", f"{DOWNLOAD_PREFIX}{run['digest_file']}")])
    rows.append([button("📥 Последний дайджест", "tab:dl:last")])
    rows.append([button("📊 За сегодня", "tab:today")])
    return "\n".join(lines), rows


def today_text(store: SeenStore, now: datetime) -> str:
    day = now.astimezone(MSK).date()
    runs = [run for run in store.recent_runs(200) if datetime.fromisoformat(run["started_at"]).astimezone(MSK).date() == day]
    votes = [
        event for event in store.feedback_recent(500)
        if not event["undone_at"] and datetime.fromisoformat(event["created_at"]).astimezone(MSK).date() == day
    ]
    counts = {"relevant": 0, "junk": 0, "favorite": 0}
    for event in votes:
        counts[str(event["verdict"])] = counts.get(str(event["verdict"]), 0) + 1
    return "\n".join([
        f"За сегодня ({day:%d.%m}):",
        f"Прогонов: {len(runs)}, собрано {sum(int(r['collected_total'] or 0) for r in runs)}, "
        f"прошло {sum(int(r['passed'] or 0) for r in runs)}, новых {sum(int(r['new_count'] or 0) for r in runs)}.",
        f"Оценок: {len(votes)} (релевантно {counts['relevant']}, мусор {counts['junk']}, "
        f"избранное {counts['favorite']}).",
    ])


def _votes_body(store: SeenStore, now: datetime) -> tuple[str, list[list[InlineKeyboardButton]]]:
    return feedback_report(store, now=now), [[button("📜 История оценок", f"tab:{STATS_SCOPE}:hist")]]


def _hist_body(store: SeenStore) -> tuple[str, list[list[InlineKeyboardButton]]]:
    text, active = feedback_history(store, HISTORY_LIMIT)
    rows = [[button(f"↩️ #{item}", f"fbu:{item}") for item in active[i : i + 2]] for i in range(0, len(active), 2)]
    rows.append([button("◀️ Назад к оценкам", f"tab:{STATS_SCOPE}:votes")])
    return text, rows


def _audit_body(store: SeenStore, now: datetime) -> tuple[str, list[list[InlineKeyboardButton]]]:
    return f"{filter_audit(default_db_path())}\n\n{grade_misses(store, now=now)}", []


def stats_reply(store: SeenStore, tab: str, now: datetime) -> TabReply:
    if tab == "runs":
        body, content = _runs_body(store)
        return _compose(STATS_SCOPE, tab, body, content, STATS_TABS)
    if tab == "votes":
        body, content = _votes_body(store, now)
        return _compose(STATS_SCOPE, tab, body, content, STATS_TABS)
    if tab == "hist":
        body, content = _hist_body(store)
        return _compose(STATS_SCOPE, "hist", body, content, STATS_TABS)
    if tab == "rejects":
        return _compose(STATS_SCOPE, tab, weekly_rejections_text(store, now), [], STATS_TABS)
    if tab == "audit":
        body, content = _audit_body(store, now)
        return _compose(STATS_SCOPE, tab, body, content, STATS_TABS)
    return stats_reply(store, "runs", now)


def _suggestions_body(store: SeenStore, now: datetime) -> tuple[str, list[list[InlineKeyboardButton]]]:
    entries: list[tuple[str, str, int]] = []  # (text, kind, id)
    for view in pending_views(store, now=now):
        entries.append((view["text"], "f", view["id"]))
    for view in reason_views(store):
        entries.append((view["text"], "r", view["id"]))
    if not entries:
        return "Предложений нет.", []
    blocks = ["✅ — применить, ❌ — отклонить. Применённое действует со следующего поиска."]
    rows: list[list[InlineKeyboardButton]] = []
    for number, (text, kind, suggestion_id) in enumerate(entries, start=1):
        blocks.append(f"{number}. {text}")
        rows.append([button(f"✅ {number}", f"tab:a:{kind}:{suggestion_id}"),
                     button(f"❌ {number}", f"tab:d:{kind}:{suggestion_id}")])
    return "\n\n".join(blocks), rows


def _rules_body(store: SeenStore) -> tuple[str, list[list[InlineKeyboardButton]]]:
    rules = store.reason_rule_rows()
    lines = ["Правила из причин «мусора»:"]
    if rules:
        lines.extend(f"{index}. {rule_label(str(row['kind']), str(row['term']))}" for index, row in enumerate(rules, 1))
    else:
        lines.append("нет")
    rows: list[list[InlineKeyboardButton]] = []
    numbered = [button(f"🗑 {index}", f"tab:rr:{index}") for index in range(1, len(rules) + 1)]
    rows.extend(numbered[i : i + 2] for i in range(0, len(numbered), 2))
    lines.append("")
    lines.append(overrides_report(store))
    for key in OVERRIDE_KEYS:
        if key in store.override_map():
            rows.append([button(f"↩️ {key}", f"tab:ov:{key}")])
    lines.append("")
    lines.append(settings_command(store, ""))
    return "\n".join(lines), rows


def _blacklist_body(store: SeenStore) -> tuple[str, list[list[InlineKeyboardButton]]]:
    patterns = store.blacklist_patterns()
    lines = ["Блэклист:"] if patterns else ["Блэклист пуст."]
    lines.extend(f"• {pattern}" for pattern in patterns)
    lines.append("")
    lines.append(HINT_FILTERS)
    rows = [
        [button(f"🗑 {pattern[:20]}", f"tab:bd:{digest_hash(pattern)}")]
        for pattern in patterns[:BLACKLIST_BUTTONS]
    ]
    return "\n".join(lines), rows


def _parked_body(store: SeenStore, now: datetime) -> tuple[str, list[list[InlineKeyboardButton]]]:
    rows = store.parked_list(now=now)
    if not rows:
        return "Парковка пуста.", []
    lines = [f"Парковка ({len(rows)}):"]
    for row in rows:
        title = " ".join((row["title"] or "").split())
        expires = datetime.fromisoformat(row["expires_at"]).astimezone()
        lines.append(f"• {title} — {row['score']}, до {expires:%d.%m %H:%M}\n{row['url']}")
    return "\n".join(lines), [[button("🧹 Очистить", "tab:pc:a")]]


def filters_reply(store: SeenStore, tab: str, now: datetime) -> TabReply:
    if tab == "sugg":
        body, content = _suggestions_body(store, now)
    elif tab == "rules":
        body, content = _rules_body(store)
    elif tab == "blacklist":
        body, content = _blacklist_body(store)
    elif tab == "parked":
        body, content = _parked_body(store, now)
    else:
        return filters_reply(store, "sugg", now)
    return _compose(FILTERS_SCOPE, tab, body, content, FILTERS_TABS)


def parked_confirm_reply(store: SeenStore) -> TabReply:
    count = len(store.parked_list())
    if count == 0:
        return TabReply(text="Парковка уже пуста.", markup=None)
    text = f"Очистить парковку? Удалится записей: {count}."
    markup = InlineKeyboardMarkup(inline_keyboard=[[button("✅ Да", "tab:pc:y"), button("❌ Нет", "tab:pc:n")]])
    return TabReply(text=text, markup=markup)


def channels_reply(store: SeenStore, now: datetime, *, ask: str | None = None, notice: str = "") -> TabReply:
    rows = store.list_active_with_recent_counts((now - CHANNEL_WINDOW).isoformat())
    if ask is not None:
        name = next((name for name, _count in rows if digest_hash(name) == ask), None)
        if name is None:
            return channels_reply(store, now, notice="Канал уже не в списке.")
        text = f"Отключить канал {name}? Вакансии, уже попавшие в базу, останутся."
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            button("✅ Да", f"chn:y:{digest_hash(name)}"),
            button("❌ Нет", "chn:l"),
        ]])
        return TabReply(text=text, markup=markup)
    lines = [notice] if notice else []
    if not rows:
        lines.append("Активных каналов нет.")
    else:
        lines.append(f"Каналы поиска ({len(rows)}), находки за 7 дней:")
        lines.extend(f"• {name} — {count}" for name, count in rows)
    lines.append("")
    lines.append("Добавить: /channels add имя [имя …]. Отключить: 🗑 под названием канала.")
    content = [[button(f"🗑 {name[:20]}", f"chn:r:{digest_hash(name)}")] for name, _count in rows]
    content.append([button("🔄 Обновить", "chn:l")])
    return TabReply(text="\n".join(lines), markup=InlineKeyboardMarkup(inline_keyboard=content))


def _rerender_filters(store: SeenStore, tab: str, now: datetime, toast: str) -> TabReply:
    reply = filters_reply(store, tab, now)
    reply.toast = toast
    return reply


def _send_rest(scope: str, tab: str, store: SeenStore, now: datetime) -> list[str]:
    if tab in ("runs", "votes", "hist", "rejects", "audit"):
        body = _stats_body(store, tab, now)
    else:
        body = _filters_body(store, tab, now)
    _head, rest = head_and_rest(body)
    return split_text(rest) if rest else []


def _stats_body(store: SeenStore, tab: str, now: datetime) -> str:
    if tab == "runs":
        return _runs_body(store)[0]
    if tab == "votes":
        return _votes_body(store, now)[0]
    if tab == "hist":
        return _hist_body(store)[0]
    if tab == "rejects":
        return weekly_rejections_text(store, now)
    return _audit_body(store, now)[0]


def _filters_body(store: SeenStore, tab: str, now: datetime) -> str:
    if tab == "sugg":
        return _suggestions_body(store, now)[0]
    if tab == "rules":
        return _rules_body(store)[0]
    if tab == "blacklist":
        return _blacklist_body(store)[0]
    return _parked_body(store, now)[0]


def tab_dispatch(store: SeenStore, data: str, *, now: datetime) -> TabReply:
    """Один обработчик для всех tab:-кнопок. Возвращает, что показать и что отправить отдельно."""
    parts = data.split(":")
    if len(parts) < 2:
        return TabReply(toast="Кнопка устарела.")
    kind = parts[1]
    if kind in ("s", "f") and len(parts) == 3:
        if kind == "s":
            return stats_reply(store, parts[2], now)
        return filters_reply(store, parts[2], now)
    if kind == "full" and len(parts) == 4:
        scope, tab = parts[2], parts[3]
        rest = _send_rest(scope, tab, store, now)
        toast = "Полный текст отправлен." if rest else "Текст уже полный."
        reply = stats_reply(store, tab, now) if scope == STATS_SCOPE else filters_reply(store, tab, now)
        reply.toast = toast
        reply.extra = rest
        return reply
    if kind == "dl" and len(parts) == 3 and parts[2] == "last":
        path = latest_digest()
        if path is None:
            return TabReply(toast="Дайджестов с вакансиями пока нет.")
        return TabReply(toast="Отправляю файл.", document=path)
    if kind == "today":
        return TabReply(toast="Сводка за сегодня.", extra=[today_text(store, now)])
    if kind in ("a", "d") and len(parts) == 4 and parts[2] in ("f", "r"):
        suggestion_id = int(parts[3]) if parts[3].isdigit() else -1
        if suggestion_id < 0:
            return _rerender_filters(store, "sugg", now, "Предложение не найдено.")
        if parts[2] == "f":
            text = (accept_suggestion if kind == "a" else decline_suggestion)(store, suggestion_id, now=now)
        else:
            text = (accept_reason_suggestion if kind == "a" else decline_reason_suggestion)(store, suggestion_id, now=now)
        return _rerender_filters(store, "sugg", now, text[:180])
    if kind == "rr" and len(parts) == 3 and parts[2].isdigit():
        text = remove_reason_rule(store, int(parts[2]), now=now)
        return _rerender_filters(store, "rules", now, text[:180])
    if kind == "ov" and len(parts) == 3:
        text = reset_override(store, parts[2], now=now)
        return _rerender_filters(store, "rules", now, text[:180])
    if kind == "bd" and len(parts) == 3:
        pattern = next((item for item in store.blacklist_patterns() if digest_hash(item) == parts[2]), None)
        if pattern is None:
            return _rerender_filters(store, "blacklist", now, "Паттерн уже удалён.")
        store.blacklist_remove(pattern)
        return _rerender_filters(store, "blacklist", now, f"Удалено из блэклиста: {pattern}")
    if kind == "pc" and len(parts) == 3:
        action = parts[2]
        if action == "a":
            return parked_confirm_reply(store)
        if action == "y":
            removed = store.clear_parked()
            return _rerender_filters(store, "parked", now, f"Парковка очищена: {removed}.")
        return _rerender_filters(store, "parked", now, "Отменено.")
    return TabReply(toast="Кнопка устарела.")


def channel_dispatch(store: SeenStore, data: str, *, now: datetime) -> TabReply:
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "l":
        return channels_reply(store, now)
    if action == "r" and len(parts) == 3:
        return channels_reply(store, now, ask=parts[2])
    if action == "n":
        return channels_reply(store, now)
    if action == "y" and len(parts) == 3:
        rows = store.list_active_with_recent_counts((now - CHANNEL_WINDOW).isoformat())
        name = next((name for name, _count in rows if digest_hash(name) == parts[2]), None)
        if name is None:
            return channels_reply(store, now, notice="Канал уже не в списке.")
        status = store.deactivate_channel(name)
        notice = f"Канал {name} отключён." if status == "deactivated" else f"Канал {name}: {status}."
        return channels_reply(store, now, notice=notice)
    return TabReply(toast="Кнопка устарела.")
