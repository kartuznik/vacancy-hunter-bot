"""Долгоживущий бот с командным меню и самодиагностикой."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import get_settings
from vacancy_hunter.core import (
    SEND_PAUSE_SECONDS,
    backfill_runs_from_digests,
    chunk_messages,
    digest_by_name,
    digest_moment,
    is_empty_digest,
    run_search,
)
from vacancy_hunter.database import (
    DatabaseFileError,
    SeenStore,
    check_database_file,
    default_db_path,
    normalize_channel,
)
from vacancy_hunter.heartbeat import setup_logging, write_heartbeat
from vacancy_hunter.single_instance import (
    ALREADY_RUNNING_EXIT,
    BOT_LOCK_NAME,
    BROKEN_DATABASE_EXIT,
    SEARCH_LOCK_NAME,
    acquire,
    release,
)
from vacancy_hunter.feedback import (
    accept_suggestion,
    apply_exclusion,
    assign_reason,
    assign_reasons,
    decline_suggestion,
    exclusion_preview,
    record_verdict,
    settings_command,
    undo_event,
    undo_latest_junk,
)
from vacancy_hunter.panels import (
    TabReply,
    channel_dispatch,
    channels_reply,
    filters_reply,
    stats_reply,
    tab_dispatch,
)
from vacancy_hunter.reason_feedback import (
    accept_reason_suggestion,
    decline_reason_suggestion,
    reason_views,
    refresh_reason_suggestions,
)
from vacancy_hunter.restart_requests import BUTTONS as RESTART_BUTTONS
from vacancy_hunter.restart_requests import (
    MENU_TEXT as RESTART_MENU_TEXT,
    RESTART_PREFIX,
    STATUS_CODE,
    clear_notice,
    notice_text,
    read_notice,
    request_restart,
    status_text,
    supervisor_line,
)
from vacancy_hunter.health import build_health_report
from vacancy_hunter.keyboard_layout import split_text
from vacancy_hunter.report import DOWNLOAD_PREFIX, FAVORITE_PREFIX, LABEL_PREFIX, rating_rows, relevance_label
from vacancy_hunter.selection_marks import MARK_PREFIX, handle_mark

logger = logging.getLogger(__name__)

STARTED_AT = time.monotonic()
NEUTRAL_TEXT = "Это частный бот."
OWNER_ONLY_TEXT = "Команда доступна только владельцу."
LABEL_CODES = {"r": ("relevant", "Отмечено: релевантно"), "j": ("junk", "Отмечено: мусор")}
REASON_PREFIX = "rsn:"
# Выбор нескольких причин: rs2:t:<маска>:<код>:<карточка>, rs2:ok:<маска>:<карточка>, rs2:u:<карточка>.
MULTI_REASON_PREFIX = "rs2:"
REASON_SUGGEST_PREFIX = "rsg:"
# Порядок задаёт бит причины в маске; новые коды добавлять только в конец.
REASON_ORDER = ("g", "e", "r", "c", "x", "f", "s", "t", "d", "v", "h", "n")
REASON_BUTTONS = {
    "g": "🎓 Не тот грейд",
    "e": "📉 Мало опыта",
    "r": "🏠 Не удалёнка",
    "c": "🏢 Спам-компания",
    "x": "⚠️ Подозрительно",
    "f": "🚫 Не та сфера",
    "s": "💸 Низкая ЗП",
    "t": "🧰 Не мой стек",
    "d": "🔁 Дубль",
    "v": "📰 Не вакансия",
    "h": "🏫 Нужно высшее",
    "n": "🤐 Без причины",
}
# Ряды кнопок без заголовков групп. Пара — только если обе подписи помещаются в половину ширины облачка
# (проверяет keyboard_layout.check_rows); остальные причины идут одиночными рядами.
REASON_LAYOUT = (("g", "e"), ("r", "f"), ("s", "d"), ("t", "v"), ("h", "n"), ("c",), ("x",))
SUGGEST_PREFIX = "sg:"
UNDO_PREFIX = "fbu:"
STALE_PREFIXES = ("fbx:",)
STALE_TEXT = "Кнопка устарела, откройте /filters или /stats."

COMMANDS = (
    BotCommand(command="search", description="Запустить поиск вакансий"),
    BotCommand(command="saved", description="Избранные вакансии"),
    BotCommand(command="stats", description="Статистика: прогоны, оценки, отказы, аудит"),
    BotCommand(command="filters", description="Фильтры и обучение: предложения, правила, блэклист, парковка"),
    BotCommand(command="channels", description="Каналы поиска: список, добавить, отключить"),
    BotCommand(command="health", description="Самодиагностика системы и супервизора"),
    BotCommand(command="restart", description="Перезапуск и статус ботов"),
    BotCommand(command="help", description="Справка по командам"),
)

HELP_TEXT = (
    "Команды:\n"
    "/search — запустить поиск вакансий\n"
    "/saved — избранные вакансии\n"
    "/stats — статистика: прогоны, оценки, отказы, аудит (вкладки внутри сообщения)\n"
    "/filters — предложения, правила, блэклист, парковка (вкладки внутри сообщения)\n"
    "/filters company имя | channel имя — исключить компанию или канал, сначала покажет, что отсеется\n"
    "/filters blacklist add|remove текст — блэклист; /filters senior N — порог лет для Senior\n"
    "/channels — каналы поиска; /channels add имя [имя …] — добавить\n"
    "/health — самодиагностика системы и супервизора\n"
    "/restart — перезапуск бота вакансий, бота заказов или обоих, и «📟 Статус»\n"
    "/help — эта справка\n"
    "\n"
    "Под карточкой: 👍 Релевантно, 👎 Мусор, ⭐ В избранное.\n"
    "После 👎 можно отметить несколько причин и нажать «Готово». Причины только записываются: "
    "после 3 отметок одной причины бот предложит правило, фильтр меняется только после «✅ Применить»."
)

dispatcher = Dispatcher()
busy_chats: set[int] = set()


def digest_keyboard(digest_file: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 Скачать этот дайджест", callback_data=f"{DOWNLOAD_PREFIX}{digest_file}")]
        ]
    )


def _owner_id() -> str:
    return get_settings().chat_id.strip()


def _is_owner(message: Message) -> bool:
    owner = _owner_id()
    return bool(owner) and str(message.chat.id) == owner


def _is_owner_query(query: CallbackQuery) -> bool:
    owner = _owner_id()
    return bool(owner) and str(query.from_user.id) == owner


async def _deny(message: Message) -> bool:
    if _is_owner(message):
        return False
    await message.answer(OWNER_ONLY_TEXT)
    return True


@dispatcher.message(CommandStart())
async def start(message: Message) -> None:
    if not _is_owner(message):
        await message.answer(NEUTRAL_TEXT)
        return
    await message.answer("Vacancy hunter. Список команд: /help")


@dispatcher.message(Command("help"))
async def help_command(message: Message) -> None:
    if not _is_owner(message):
        await message.answer(NEUTRAL_TEXT)
        return
    await message.answer(HELP_TEXT)


@dispatcher.message(Command("search"))
async def search_command(message: Message) -> None:
    if await _deny(message):
        return
    chat_id = message.chat.id
    if chat_id in busy_chats:
        await message.answer("Поиск уже идёт.")
        return
    busy_chats.add(chat_id)
    try:
        lock = await asyncio.to_thread(acquire, default_db_path().parent / SEARCH_LOCK_NAME)
        if lock is None:
            await message.answer("Поиск уже идёт: сейчас работает плановый прогон. Новые вакансии придут от него.")
            return
        try:
            await message.answer("Ищу вакансии.")
            result = await asyncio.to_thread(run_search, True, chat_id=str(chat_id), download_button=True)
        except Exception:
            logger.exception("Ручной поиск не выполнен")
            await message.answer("Поиск завершился с ошибкой. Подробности в журнале сервиса.")
            return
        finally:
            release(lock)
    finally:
        busy_chats.discard(chat_id)
    delivery = result.delivery or {}
    if delivery.get("error"):
        await message.answer(
            f"Часть вакансий не отправилась ({delivery['error']}), в очереди: {delivery.get('queued', 0)}. "
            "Они придут при следующем поиске."
        )
        return
    if not delivery.get("sent_cards") and not delivery.get("sent_in_file") and not delivery.get("alert_sent"):
        await message.answer(
            "Новых вакансий нет. Файл дайджеста записан.", reply_markup=digest_keyboard(result.digest_path.name)
        )


async def answer_with_retry(message: Message, text: str, **kwargs) -> None:
    try:
        await message.answer(text, **kwargs)
    except TelegramRetryAfter as exc:
        logger.warning("Telegram ответил 429, повтор через %s с", exc.retry_after)
        await asyncio.sleep(exc.retry_after)
        await message.answer(text, **kwargs)


@dispatcher.callback_query(F.data.startswith(DOWNLOAD_PREFIX))
async def download_digest(query: CallbackQuery) -> None:
    if not _is_owner_query(query) or query.message is None:
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    name = (query.data or "")[len(DOWNLOAD_PREFIX) :]
    path = digest_by_name(name)
    if path is None:
        await query.answer("Файл дайджеста не найден.", show_alert=True)
        return
    await query.answer()
    text, send_file = await asyncio.to_thread(digest_tap_text, path)
    if text:
        await query.message.answer(text, parse_mode="HTML", disable_web_page_preview=True)
    if send_file:
        await query.message.answer_document(FSInputFile(path))


def digest_tap_text(path, store: SeenStore | None = None) -> tuple[str, bool]:
    store = store or SeenStore()
    run = store.run_by_digest(path.name)
    moment = digest_moment(path.name)
    when = f"{moment:%d.%m %H:%M}" if moment else path.name
    if is_empty_digest(path):
        if run is None:
            return f"Прогон {when} пустой.", False
        text = (
            f"Прогон {when} пустой: собрано {run['collected_total']}, "
            f"прошло {run['passed']}, новых {run['new_count']}."
        )
        return text, False
    if run is None:
        return "", True
    cards = store.top_cards(int(run["run_id"]))
    if not cards:
        return f"Прогон {when}: карточки этого прогона в базе не сохранялись, вот файл.", True
    lines = [f"<b>Топ-3 прогона {escape(when)}</b>"]
    for index, card in enumerate(cards, start=1):
        title = escape(" ".join((card["title"] or "").split()))
        label = escape(relevance_label(int(card["score"] or 0)))
        lines.append(f"{index}. {label} {title} — {card['score']}\n{escape(card['url'])}")
    return "\n".join(lines), True


@dispatcher.callback_query(F.data.startswith(FAVORITE_PREFIX))
async def favorite_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    prefix = (query.data or "")[len(FAVORITE_PREFIX) :]
    await query.answer(await asyncio.to_thread(favorite_reply, prefix))


def favorite_reply(prefix: str, store: SeenStore | None = None) -> str:
    store = store or SeenStore()
    digest = store.resolve_hash(prefix)
    if digest is None:
        return "Карточка не найдена в базе."
    saved = store.save_vacancy(digest)
    record_verdict(store, digest, "favorite")
    return "Добавлено в избранное" if saved else "Уже в избранном"


@dispatcher.callback_query(F.data.startswith(LABEL_PREFIX))
async def label_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    payload = (query.data or "")[len(LABEL_PREFIX) :]
    reply = await asyncio.to_thread(label_reply, payload)
    await query.answer(reply)
    code, _, prefix = payload.partition(":")
    if code == "j" and reply == "Отмечено: мусор":
        await _edit_markup(query, multi_reason_keyboard(prefix, 0))


def label_reply(payload: str, store: SeenStore | None = None) -> str:
    code, _, prefix = payload.partition(":")
    if code not in LABEL_CODES:
        return "Неизвестная метка."
    store = store or SeenStore()
    digest = store.resolve_hash(prefix)
    if digest is None:
        return "Карточка не найдена в базе."
    label, reply = LABEL_CODES[code]
    store.set_label(digest, label)
    record_verdict(store, digest, label)
    return reply


@dispatcher.message(Command("saved"))
async def saved_command(message: Message) -> None:
    if await _deny(message):
        return
    chunks = await asyncio.to_thread(saved_messages)
    for index, chunk in enumerate(chunks):
        if index:
            await asyncio.sleep(SEND_PAUSE_SECONDS)
        await answer_with_retry(message, chunk, parse_mode="HTML", disable_web_page_preview=True)


def saved_messages(store: SeenStore | None = None) -> list[str]:
    store = store or SeenStore()
    rows = store.saved_list()
    if not rows:
        return ["Избранное пусто. Нажмите ⭐ под карточкой, чтобы сохранить вакансию."]
    blocks = [f"<b>⭐ Избранное ({len(rows)})</b>"]
    for row in rows:
        title = escape(" ".join((row["title"] or "без названия").split()))
        saved_at = datetime.fromisoformat(row["saved_at"]).astimezone()
        blocks.append(
            f"<b>{title}</b> — {row['score']}\n{escape(row['url'] or '')}\nдобавлено {saved_at:%d.%m.%Y %H:%M}"
        )
    return chunk_messages(blocks)


@dispatcher.message(Command("channels"))
async def channels_command(message: Message) -> None:
    if await _deny(message):
        return
    argument = _command_argument(message.text)
    notice = ""
    if argument.split(maxsplit=1)[:1] == ["add"]:
        names = argument.split()[1:]
        if names:
            notice = await asyncio.to_thread(format_add_channels_report, names)
        else:
            notice = "Укажите имена: /channels add канал1 канал2"
    reply = await asyncio.to_thread(channels_reply, SeenStore(), datetime.now(timezone.utc), notice=notice)
    await message.answer(reply.text or "", reply_markup=reply.markup)


@dispatcher.callback_query(F.data.startswith("chn:"))
async def channel_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query) or query.message is None:
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    reply = await asyncio.to_thread(channel_dispatch, SeenStore(), query.data or "", now=datetime.now(timezone.utc))
    await query.answer(reply.toast or None)
    await _apply_tab_reply(query, reply)


def format_add_channels_report(raw_tokens: list[str], store: SeenStore | None = None) -> str:
    store = store or SeenStore()
    added = 0
    skipped = 0
    invalid = 0
    lines: list[str] = []
    for raw in raw_tokens:
        status = store.add_channel(raw)
        name = normalize_channel(raw)
        if status == "added":
            added += 1
            lines.append(f"{name} — добавлен")
        elif status == "reactivated":
            added += 1
            lines.append(f"{name} — снова активен")
        elif status == "exists":
            skipped += 1
            lines.append(f"{name} — пропущен: уже активен")
        else:
            invalid += 1
            lines.append(f"{raw.strip()} — невалидно")
    lines.append(f"Добавлено: {added}. Пропущено: {skipped}. Невалидно: {invalid}.")
    return "\n".join(lines)


def _command_argument(text: str | None) -> str:
    parts = (text or "").split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


@dispatcher.callback_query(F.data.startswith(REASON_PREFIX))
async def reason_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    payload = (query.data or "")[len(REASON_PREFIX) :]
    text, keyboard = await asyncio.to_thread(reason_reply, payload)
    await query.answer(text)
    if keyboard is not None:
        await _edit_markup(query, keyboard)


def reason_reply(payload: str, store: SeenStore | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    code, _, prefix = payload.partition(":")
    store = store or SeenStore()
    if code == "u":
        text = undo_latest_junk(store, prefix)
    else:
        text = assign_reason(store, prefix, code)
    if text.startswith("Карточка") or text.startswith("Неизвестная") or text.startswith("Оценку не"):
        return text, None
    return text, card_actions_keyboard(prefix)


def reason_mask(codes) -> int:
    return sum(1 << REASON_ORDER.index(code) for code in set(codes) if code in REASON_ORDER)


def mask_codes(mask: int) -> list[str]:
    return [code for index, code in enumerate(REASON_ORDER) if mask & (1 << index)]


def multi_reason_keyboard(prefix: str, mask: int) -> InlineKeyboardMarkup:
    """Reasons in fixed rows; a tap toggles ✅, «Готово» saves all selected."""
    selected = set(mask_codes(mask))

    def button(code: str) -> InlineKeyboardButton:
        text = REASON_BUTTONS[code]
        if code in selected:
            text = "✅ " + text.split(" ", 1)[1]
        return InlineKeyboardButton(text=text, callback_data=f"{MULTI_REASON_PREFIX}t:{mask:x}:{code}:{prefix}")

    rows: list[list[InlineKeyboardButton]] = [[button(code) for code in line] for line in REASON_LAYOUT]
    done = f"✔️ Готово ({len(selected)})" if selected else "✔️ Готово"
    rows.append([InlineKeyboardButton(text=done, callback_data=f"{MULTI_REASON_PREFIX}ok:{mask:x}:{prefix}")])
    rows.append([InlineKeyboardButton(text="↩️ Отменить оценку", callback_data=f"{MULTI_REASON_PREFIX}u:{prefix}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def multi_reason_reply(
    payload: str, store: SeenStore | None = None
) -> tuple[str, InlineKeyboardMarkup | None, list[dict]]:
    """(answer, new keyboard or None, new suggestions) for a rs2: callback payload."""
    action, _, rest = payload.partition(":")
    if action == "i":
        return "Выберите причины ниже и нажмите «Готово».", None, []
    if action == "u":
        text = undo_latest_junk(store or SeenStore(), rest)
        return text, (card_actions_keyboard(rest) if text == "Оценка отменена." else None), []
    raw_mask, _, rest = rest.partition(":")
    try:
        mask = int(raw_mask, 16)
    except ValueError:
        return "Кнопка устарела.", None, []
    if action == "t":
        code, _, prefix = rest.partition(":")
        if code not in REASON_ORDER or not prefix:
            return "Неизвестная причина.", None, []
        mask ^= 1 << REASON_ORDER.index(code)
        name = REASON_BUTTONS[code].split(" ", 1)[1]
        state = "отмечено" if mask & (1 << REASON_ORDER.index(code)) else "снято"
        return f"{name}: {state}", multi_reason_keyboard(prefix, mask), []
    if action == "ok":
        prefix = rest
        if not mask:
            return "Выберите хотя бы одну причину.", None, []
        store = store or SeenStore()
        text = assign_reasons(store, prefix, mask_codes(mask))
        if not text.startswith("Причины сохранены"):
            return text, None, []
        created = refresh_reason_suggestions(store)
        return text, card_actions_keyboard(prefix), created
    return "Кнопка устарела.", None, []


@dispatcher.callback_query(F.data.startswith(MULTI_REASON_PREFIX))
async def multi_reason_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    payload = (query.data or "")[len(MULTI_REASON_PREFIX) :]
    text, keyboard, created = await asyncio.to_thread(multi_reason_reply, payload)
    await query.answer(text[:200])
    if keyboard is not None:
        await _edit_markup(query, keyboard)
    if created and query.message is not None:
        views = await asyncio.to_thread(reason_views, SeenStore())
        new_ids = {item["id"] for item in created}
        for view in views:
            if view["id"] in new_ids:
                await answer_with_retry(query.message, view["text"], reply_markup=reason_suggestion_keyboard(view["id"]))
                await asyncio.sleep(SEND_PAUSE_SECONDS)


def reason_suggestion_keyboard(suggestion_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Применить", callback_data=f"{REASON_SUGGEST_PREFIX}a:{suggestion_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"{REASON_SUGGEST_PREFIX}d:{suggestion_id}"),
            ]
        ]
    )


@dispatcher.callback_query(F.data.startswith(REASON_SUGGEST_PREFIX))
async def reason_suggestion_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    action, _, raw = (query.data or "")[len(REASON_SUGGEST_PREFIX) :].partition(":")
    if action not in {"a", "d"} or not raw.isdigit():
        await query.answer("Предложение не найдено.")
        return
    handler = accept_reason_suggestion if action == "a" else decline_reason_suggestion
    text = await asyncio.to_thread(handler, SeenStore(), int(raw))
    await query.answer(text[:200])
    if query.message is not None:
        try:
            await query.message.edit_text(text)
        except TelegramBadRequest:
            logger.info("Сообщение предложения не обновилось")


def restart_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=f"{RESTART_PREFIX}{code}")] for code, text in RESTART_BUTTONS
        ]
    )


def restart_reply(payload: str, *, owner: bool, data_dir: Path | None = None) -> str:
    """Answer for a rst: button; only the owner's tap writes a request for the watchdog."""
    if not owner:
        return "Доступно только владельцу."
    folder = data_dir or default_db_path().parent
    if payload == STATUS_CODE:
        return status_text(folder, "vacancy")
    return request_restart(folder, payload, via="vacancy")


@dispatcher.message(Command("restart"))
async def restart_command(message: Message) -> None:
    if await _deny(message):
        return
    await message.answer(RESTART_MENU_TEXT, reply_markup=restart_keyboard())


@dispatcher.callback_query(F.data.startswith(RESTART_PREFIX))
async def restart_card(query: CallbackQuery) -> None:
    owner = _is_owner_query(query)
    payload = (query.data or "")[len(RESTART_PREFIX) :]
    text = await asyncio.to_thread(restart_reply, payload, owner=owner)
    if owner and payload == STATUS_CODE and query.message is not None:
        await query.answer()
        await query.message.answer(text)
        return
    if owner:
        logger.info("Запрос перезапуска из Telegram: %s", payload)
    await query.answer(text[:200], show_alert=not owner)


async def announce_restart(bot: Bot, chat_id: str, data_dir: Path) -> bool:
    """After a watchdog restart tells the owner the bot is running again; the notice is removed once sent."""
    notice = read_notice(data_dir)
    if notice is None or not chat_id:
        return False
    logger.info("Запуск после перезапуска сторожем: %s", notice.get("reason"))
    try:
        await bot.send_message(chat_id, notice_text("vacancy", notice))
    except Exception as exc:
        logger.warning("Сообщение о перезапуске не отправлено: %s", type(exc).__name__)
        return False
    clear_notice(data_dir)
    return True


def card_actions_keyboard(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(**button) for button in row] for row in rating_rows(prefix)]
    )


@dispatcher.callback_query(F.data.startswith(UNDO_PREFIX))
async def undo_feedback_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    raw = (query.data or "")[len(UNDO_PREFIX) :]
    if not raw.isdigit():
        await query.answer("Оценка не найдена.")
        return
    text = await asyncio.to_thread(undo_event, SeenStore(), int(raw))
    await query.answer(text)


@dispatcher.callback_query(F.data.startswith(SUGGEST_PREFIX))
async def suggestion_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    action, _, raw = (query.data or "")[len(SUGGEST_PREFIX) :].partition(":")
    if action not in {"a", "d"} or not raw.isdigit():
        await query.answer("Предложение не найдено.")
        return
    suggestion_id = int(raw)
    if action == "a":
        text = await asyncio.to_thread(accept_suggestion, SeenStore(), suggestion_id)
    else:
        text = await asyncio.to_thread(decline_suggestion, SeenStore(), suggestion_id)
    await query.answer(text[:200])
    if query.message is not None:
        try:
            await query.message.edit_text(text)
        except TelegramBadRequest:
            logger.info("Сообщение предложения не обновилось")


@dispatcher.callback_query(F.data.startswith(STALE_PREFIXES))
async def stale_card(query: CallbackQuery) -> None:
    """Кнопки старых сообщений, у которых больше нет действия (сброс журнала убран)."""
    await query.answer(STALE_TEXT, show_alert=True)


@dispatcher.callback_query(F.data.startswith(MARK_PREFIX))
async def selection_mark(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    result = await asyncio.to_thread(handle_mark, query.data or "")
    if result is None:
        await query.answer("Неизвестная отметка.")
        return
    reply, keyboard = result
    await query.answer(reply)
    await _edit_markup(query, keyboard)


async def _edit_markup(query: CallbackQuery, keyboard: InlineKeyboardMarkup) -> None:
    if query.message is None:
        return
    try:
        await query.message.edit_reply_markup(reply_markup=keyboard)
    except TelegramBadRequest:
        logger.info("Клавиатуру карточки не обновил")


def blacklist_reply(argument: str, store: SeenStore | None = None) -> str:
    """/filters blacklist add|remove текст."""
    action, _, pattern = argument.partition(" ")
    action = action.lower()
    pattern = pattern.strip()
    store = store or SeenStore()
    if action == "add" and pattern:
        status = store.blacklist_add(pattern)
        return {
            "added": f"Добавлено в блэклист: {pattern}",
            "exists": f"Уже в блэклисте: {pattern}",
        }.get(status, "Паттерн должен быть не короче двух символов.")
    if action == "remove" and pattern:
        if store.blacklist_remove(pattern):
            return f"Удалено из блэклиста: {pattern}"
        return f"Такого паттерна нет: {pattern}"
    return "Формат: /filters blacklist add текст или /filters blacklist remove текст."


EXCLUDE_PREFIX = "exc:"
pending_exclusions: dict[str, str] = {}


async def _exclude_preview(message: Message, scope: str, raw_name: str) -> None:
    """Предпросмотр исключения компании или канала; применяется только кнопкой «✅ Применить»."""
    view = await asyncio.to_thread(exclusion_preview, SeenStore(), scope, raw_name)
    if not view["ok"]:
        await message.answer(view["text"])
        return
    token = exclusion_token(view["pattern"])
    pending_exclusions[token] = view["pattern"]
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Применить", callback_data=f"{EXCLUDE_PREFIX}a:{token}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data=f"{EXCLUDE_PREFIX}d:{token}"),
            ]
        ]
    )
    await message.answer(view["text"], reply_markup=keyboard, disable_web_page_preview=True)


def exclusion_token(pattern: str) -> str:
    import hashlib

    return hashlib.sha1(pattern.casefold().encode("utf-8")).hexdigest()[:12]


@dispatcher.callback_query(F.data.startswith(EXCLUDE_PREFIX))
async def exclude_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query):
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    action, _, token = (query.data or "")[len(EXCLUDE_PREFIX) :].partition(":")
    pattern = pending_exclusions.pop(token, None)
    if pattern is None:
        text = "Предпросмотр устарел, повторите команду."
    elif action == "a":
        text = await asyncio.to_thread(apply_exclusion, SeenStore(), pattern)
    else:
        text = f"Отменено, блэклист не изменён: {pattern}"
    await query.answer(text[:200])
    if query.message is not None:
        try:
            await query.message.edit_text(text)
        except TelegramBadRequest:
            logger.info("Сообщение исключения не обновилось")


@dispatcher.message(Command("stats"))
async def stats_command(message: Message) -> None:
    if await _deny(message):
        return
    reply = await asyncio.to_thread(stats_reply, SeenStore(), "runs", datetime.now(timezone.utc))
    await message.answer(reply.text or "", reply_markup=reply.markup)


@dispatcher.message(Command("filters"))
async def filters_command(message: Message) -> None:
    if await _deny(message):
        return
    word, _, rest = _command_argument(message.text).partition(" ")
    word = word.casefold()
    rest = rest.strip()
    now = datetime.now(timezone.utc)
    if word in ("company", "channel"):
        await _exclude_preview(message, word, rest)
        return
    if word == "blacklist":
        text = await asyncio.to_thread(blacklist_reply, rest)
        await message.answer(text)
        return
    if word == "senior":
        text = await asyncio.to_thread(settings_command, SeenStore(), f"senior_years {rest}".strip())
        await message.answer(text)
        return
    if word:
        await message.answer(
            "Формат: /filters company имя, /filters channel имя, /filters blacklist add|remove текст, "
            "/filters senior N. Без аргументов — вкладки."
        )
        return
    reply = await asyncio.to_thread(filters_reply, SeenStore(), "sugg", now)
    await message.answer(reply.text or "", reply_markup=reply.markup)


@dispatcher.message(Command("health"))
async def health_command(message: Message) -> None:
    if await _deny(message):
        return
    await message.answer("Проверяю источники, базу и диск.")
    await message.answer(await asyncio.to_thread(health_text), reply_markup=health_keyboard())


def health_text() -> str:
    report = build_health_report(STARTED_AT)
    return f"{report}\n{supervisor_line(default_db_path().parent, 'vacancy')}"


def health_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить", callback_data="hlt:r")]])


@dispatcher.callback_query(F.data == "hlt:r")
async def health_refresh(query: CallbackQuery) -> None:
    if not _is_owner_query(query) or query.message is None:
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    await query.answer("Проверяю.")
    text = await asyncio.to_thread(health_text)
    try:
        await query.message.edit_text(text, reply_markup=health_keyboard())
    except TelegramBadRequest:
        logger.info("Самодиагностика не обновилась: состояние прежнее")


@dispatcher.callback_query(F.data.startswith("tab:"))
async def tab_card(query: CallbackQuery) -> None:
    if not _is_owner_query(query) or query.message is None:
        await query.answer("Доступно только владельцу.", show_alert=True)
        return
    reply = await asyncio.to_thread(tab_dispatch, SeenStore(), query.data or "", now=datetime.now(timezone.utc))
    await query.answer(reply.toast or None)
    await _apply_tab_reply(query, reply)


async def _apply_tab_reply(query: CallbackQuery, reply: TabReply) -> None:
    """Меняет текст и кнопки открытой вкладки, потом шлёт отдельные части (остаток текста, файл, сводка)."""
    message = query.message
    if message is None:
        return
    if reply.text is not None:
        try:
            await message.edit_text(reply.text, reply_markup=reply.markup)
        except TelegramBadRequest:
            logger.info("Вкладка не обновилась: состояние прежнее")
    for chunk in reply.extra:
        for part in split_text(chunk):
            await answer_with_retry(message, part, disable_web_page_preview=True)
            await asyncio.sleep(SEND_PAUSE_SECONDS)
    if reply.document is not None:
        await message.answer_document(FSInputFile(reply.document))


STARTUP_DELAY_SECONDS = 5
STARTUP_MAX_DELAY_SECONDS = 300
HEARTBEAT_SECONDS = 60
TELEGRAM_CHECK_CYCLES = 5
TRANSIENT_TELEGRAM_ERRORS = (
    TelegramNetworkError,
    TelegramServerError,
    TelegramRetryAfter,
    asyncio.TimeoutError,
    OSError,
)
telegram_state = {"ok": False}
background_tasks: set[asyncio.Task] = set()


async def start_telegram(bot: Bot, *, sleep=asyncio.sleep) -> None:
    """Без Telegram бот не выходит: повторяет с растущей паузой до 5 минут."""
    delay = STARTUP_DELAY_SECONDS
    commands = list(COMMANDS)
    while True:
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
            await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
            telegram_state["ok"] = True
            return
        except TRANSIENT_TELEGRAM_ERRORS as exc:
            telegram_state["ok"] = False
            wait = exc.retry_after if isinstance(exc, TelegramRetryAfter) else delay
            logger.warning("Telegram недоступен при старте (%s), повтор через %s с", type(exc).__name__, wait)
            await sleep(wait)
            delay = min(delay * 2, STARTUP_MAX_DELAY_SECONDS)


async def poll_forever(bot: Bot, *, sleep=asyncio.sleep) -> None:
    delay = STARTUP_DELAY_SECONDS
    while True:
        try:
            await dispatcher.start_polling(bot, close_bot_session=False)
            return
        except TRANSIENT_TELEGRAM_ERRORS as exc:
            telegram_state["ok"] = False
            logger.warning("Polling остановился (%s), повтор через %s с", type(exc).__name__, delay)
            await sleep(delay)
            delay = min(delay * 2, STARTUP_MAX_DELAY_SECONDS)


async def heartbeat_loop(bot: Bot, *, cycles: int | None = None, sleep=asyncio.sleep) -> None:
    """Раз в минуту data/heartbeat.json для сторожа; доступность Telegram — раз в 5 минут."""
    cycle = 0
    while cycles is None or cycle < cycles:
        if cycle % TELEGRAM_CHECK_CYCLES == 0 and cycle:
            try:
                await asyncio.wait_for(bot.get_me(), timeout=20)
                telegram_state["ok"] = True
            except Exception as exc:
                telegram_state["ok"] = False
                logger.warning("Telegram не ответил на getMe: %s", type(exc).__name__)
        try:
            await asyncio.to_thread(write_heartbeat, telegram_ok=telegram_state["ok"])
        except OSError:
            logger.exception("heartbeat.json не записан")
        cycle += 1
        await sleep(HEARTBEAT_SECONDS)


def _spawn(coroutine) -> asyncio.Task:
    task = asyncio.create_task(coroutine)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


def start_weekly_report(bot: Bot, settings) -> asyncio.Task | None:
    try:
        from vacancy_hunter.weekly_report import weekly_loop
    except ImportError:
        logger.info("Модуль недельного отчёта не найден, отчёт не запущен")
        return None
    chat_ids = [settings.chat_id] if settings.chat_id else []
    if not chat_ids:
        return None
    return _spawn(weekly_loop(bot, chat_ids, SeenStore))


async def _run() -> None:
    settings = get_settings()
    if not settings.telegram_bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN пуст")
    restored = await asyncio.to_thread(backfill_runs_from_digests, SeenStore())
    if restored:
        logger.info("История прогонов восстановлена из дайджестов: %s", restored)
    bot = Bot(settings.telegram_bot_token)
    heartbeat = _spawn(heartbeat_loop(bot))
    try:
        await start_telegram(bot)
        await announce_restart(bot, settings.chat_id, default_db_path().parent)
        start_weekly_report(bot, settings)
        await poll_forever(bot)
    finally:
        heartbeat.cancel()
        await bot.session.close()


def main() -> None:
    setup_logging("vacancy-bot.log")
    path = default_db_path()
    try:
        check_database_file(path, deep=True)
    except DatabaseFileError as exc:
        logger.error("%s", exc)
        sys.exit(BROKEN_DATABASE_EXIT)
    lock = acquire(path.parent / BOT_LOCK_NAME)
    if lock is None:
        logger.error("Бот вакансий уже запущен (%s занят другим процессом), вторая копия не стартует", BOT_LOCK_NAME)
        sys.exit(ALREADY_RUNNING_EXIT)
    try:
        asyncio.run(_run())
    except DatabaseFileError as exc:
        logger.error("%s", exc)
        sys.exit(BROKEN_DATABASE_EXIT)
    except KeyboardInterrupt:
        logger.info("Бот остановлен")
    finally:
        release(lock)


if __name__ == "__main__":
    main()
