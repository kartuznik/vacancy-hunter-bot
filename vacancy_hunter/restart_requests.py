"""Перезапуск ботов из Telegram через внешнего сторожа.

Бот только записывает запрос файлом в data/restart_requests/; сторож при ближайшей проверке
забирает файл (атомарное переименование, поэтому запрос выполняется один раз), перезапускает
бота и оставляет data/restart_notice.json. Бот после запуска сообщает владельцу, что снова
работает, и удаляет этот файл. Тот же формат читает сторож и второй бот.

Кнопка «Статус» читает data/hunters_status.json (сторож пишет его в оба бота при каждой
проверке) и heartbeat.json обоих ботов.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

REQUESTS_DIR = "restart_requests"
NOTICE_FILE = "restart_notice.json"
STATUS_FILE = "hunters_status.json"
HEARTBEAT_FILE = "heartbeat.json"
RESTART_PREFIX = "rst:"
STATUS_CODE = "s"
TARGETS = {"v": "vacancy", "o": "order", "b": "both"}
TARGET_NAMES = {"vacancy": "бота вакансий", "order": "бота заказов", "both": "обоих ботов"}
BOT_NAMES = {"vacancy": "Бот вакансий", "order": "Бот заказов"}
BUTTONS = (
    ("v", "🔄 Перезапустить бота вакансий"),
    ("o", "🔄 Перезапустить бота заказов"),
    ("b", "🔄 Перезапустить оба"),
    (STATUS_CODE, "📟 Статус"),
)
MSK = timezone(timedelta(hours=3))
# Сторож проверяет раз в 5 минут; старше этого статус считается устаревшим.
STATUS_STALE = timedelta(minutes=15)
VACANCY_HEARTBEAT_LIMIT = timedelta(minutes=5)
ORDER_HEARTBEAT_MIN = timedelta(minutes=5)
MENU_TEXT = (
    "Какого бота перезапустить? Перезапуск выполнит сторож при ближайшей проверке "
    "(раз в 5 минут), после запуска бот пришлёт сообщение. «📟 Статус» покажет, работают ли оба бота."
)


def pending_targets(data_dir: Path) -> set[str]:
    targets = set()
    for path in (data_dir / REQUESTS_DIR).glob("*.json"):
        try:
            targets.add(str(json.loads(path.read_text(encoding="utf-8")).get("target")))
        except (OSError, ValueError, AttributeError):
            continue
    return targets


def request_restart(data_dir: Path, code: str, *, via: str, now: datetime | None = None) -> str:
    """Writes one request file for the watchdog; returns the answer for the owner."""
    target = TARGETS.get(code)
    if target is None:
        return "Неизвестная кнопка."
    name = TARGET_NAMES[target]
    waiting = pending_targets(data_dir)
    if target in waiting or "both" in waiting:
        return f"Запрос на перезапуск {name} уже принят, сторож выполнит его при ближайшей проверке."
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    request_id = f"{moment:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    folder = data_dir / REQUESTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"id": request_id, "target": target, "via": via, "requested_at": moment.isoformat(timespec="seconds")}
    temporary = folder / f"{request_id}.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, folder / f"{request_id}.json")
    return (
        f"Запрос принят: перезапуск {name} выполнит сторож при ближайшей проверке (раз в 5 минут). "
        "Когда бот снова запустится, он пришлёт сообщение."
    )


def read_notice(data_dir: Path) -> dict | None:
    try:
        data = json.loads((data_dir / NOTICE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_notice(data_dir: Path) -> None:
    try:
        (data_dir / NOTICE_FILE).unlink()
    except OSError:
        pass


def notice_text(bot_key: str, notice: dict) -> str:
    reason = str(notice.get("reason") or "перезапуск сторожем")
    return f"✅ {BOT_NAMES.get(bot_key, 'Бот')} снова запущен (причина перезапуска: {reason})."


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _ts(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _msk(moment: datetime) -> str:
    return moment.astimezone(MSK).strftime("%d.%m %H:%M")


def _ago(delta: timedelta) -> str:
    return f"{max(0, int(delta.total_seconds() // 60))} мин назад"


def _heartbeat_limit(key: str, heartbeat: dict) -> timedelta:
    if key == "vacancy":
        return VACANCY_HEARTBEAT_LIMIT
    loop = int(heartbeat.get("loop_interval_seconds") or 0)
    return max(ORDER_HEARTBEAT_MIN, timedelta(seconds=2 * loop + 60))


def _running_line(key: str, self_key: str, info: dict, heartbeat: dict | None, now: datetime) -> str:
    if key == self_key:
        return "работает (отвечает на эту кнопку)"
    updated = _ts((heartbeat or {}).get("updated_at"))
    if updated is not None:
        age = now - updated
        if age <= _heartbeat_limit(key, heartbeat or {}):
            return f"работает (отметка жизни {_ago(age)})"
        return f"не отвечает: последняя отметка жизни {_msk(updated)} МСК ({_ago(age)})"
    if info.get("running"):
        return "работает (по последней проверке сторожа)"
    if info:
        return "не работает (по последней проверке сторожа)"
    return "нет данных"


def supervisor_line(data_dir: Path, key: str) -> str:
    """Строка для /health: есть ли у бота обёртка-супервизор по последней проверке сторожа."""
    status = _read(data_dir / STATUS_FILE) or {}
    bots = status.get("bots") if isinstance(status.get("bots"), dict) else {}
    info = bots.get(key) if isinstance(bots.get(key), dict) else {}
    if not info:
        return "⚠️ Супервизор — нет данных: сторож ещё не записал статус."
    if not info.get("running"):
        return "⚠️ Супервизор — бот не работает по последней проверке сторожа."
    if info.get("supervised") is True:
        return "✅ Супервизор — работает."
    if info.get("supervised") is False:
        return "⚠️ Супервизор — нет: если бот упадёт, его поднимет только сторож (до 5 минут)."
    return "⚠️ Супервизор — нет данных о состоянии."


def status_text(data_dir: Path, self_key: str, *, now: datetime | None = None) -> str:
    """Both bots: running, start time (МСК), commit, the watchdog's last restart and its reason."""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    status = _read(data_dir / STATUS_FILE) or {}
    checked = _ts(status.get("checked_at"))
    bots = status.get("bots") if isinstance(status.get("bots"), dict) else {}
    lines = [f"📟 Статус хантеров на {_msk(moment)} МСК", ""]
    for key in ("vacancy", "order"):
        info = bots.get(key) if isinstance(bots.get(key), dict) else {}
        own_dir = data_dir if key == self_key else (Path(info["data_dir"]) if info.get("data_dir") else None)
        heartbeat = _read(own_dir / HEARTBEAT_FILE) if own_dir else None
        lines.append(f"{BOT_NAMES[key]}: {_running_line(key, self_key, info, heartbeat, moment)}")
        started = _ts(info.get("started_at"))
        lines.append(f"• запущен: {_msk(started)} МСК" if started else "• время запуска: нет данных")
        if info.get("running") and info.get("supervised") is False:
            lines.append("• ⚠️ работает без супервизора: если бот упадёт, его поднимет только сторож (до 5 минут)")
        commit = info.get("commit") if isinstance(info.get("commit"), dict) else None
        if commit and commit.get("hash"):
            text = f"• коммит: {commit['hash']}"
            if commit.get("branch"):
                text += f" (ветка {commit['branch']})"
            if commit.get("note"):
                text += f" — {commit['note']}"
            lines.append(text)
        else:
            lines.append("• коммит: не удалось определить")
        last = info.get("last_restart") if isinstance(info.get("last_restart"), dict) else None
        when = _ts((last or {}).get("at"))
        if when:
            lines.append(f"• последний перезапуск сторожем: {_msk(when)} МСК, причина: {last.get('reason') or 'не указана'}")
        else:
            lines.append("• последний перезапуск сторожем: не было за последние 3 дня")
        lines.append("")
    if checked is None:
        lines.append("Сторож ещё не записал статус: время запуска, коммит и перезапуски появятся после его проверки (раз в 5 минут).")
    elif moment - checked > STATUS_STALE:
        lines.append(f"⚠️ Сторож не проверял ботов с {_msk(checked)} МСК ({_ago(moment - checked)}): данные могут быть устаревшими.")
    else:
        lines.append(f"Последняя проверка сторожа: {_msk(checked)} МСК.")
    return "\n".join(lines)
