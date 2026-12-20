"""Отправка примеров отбора с кнопками отметки и приём нажатий.

Шлёт только сообщения из файла примеров: поиск не запускается, меню команд не меняется.
Запуск из корня репозитория:
    python send_selection_examples.py <examples.json> [--listen-minutes N]
Файл примеров: {"intro": "...", "examples": [{"id": "V1", "text": "..."}]}
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter

from config import get_settings
from vacancy_hunter.selection_marks import handle_mark, mark_keyboard, marks_path, parse_mark

logger = logging.getLogger("selection_examples")

SEND_PAUSE_SECONDS = 1.0
MAX_RETRY_AFTER = 30
MAX_POLL_ERRORS = 10


async def send_examples(bot: Bot, chat_id: str, data: dict) -> int:
    messages = [(data["intro"], None)] if data.get("intro") else []
    messages += [(item["text"], mark_keyboard(item["id"])) for item in data["examples"]]
    sent = 0
    for text, markup in messages:
        try:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, disable_web_page_preview=True)
        except TelegramRetryAfter as error:
            if error.retry_after > MAX_RETRY_AFTER:
                raise
            await asyncio.sleep(error.retry_after)
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, disable_web_page_preview=True)
        if markup is not None:
            sent += 1
        await asyncio.sleep(SEND_PAUSE_SECONDS)
    return sent


async def listen(bot: Bot, owner: str, wanted: set[str], minutes: float) -> set[str]:
    marked: set[str] = set()
    deadline = time.monotonic() + minutes * 60
    offset: int | None = None
    errors = 0
    while marked < wanted and time.monotonic() < deadline:
        try:
            updates = await bot.get_updates(offset=offset, timeout=25, allowed_updates=["callback_query"])
            errors = 0
        except Exception as error:
            errors += 1
            logger.warning("getUpdates не ответил (%s/%s): %s", errors, MAX_POLL_ERRORS, type(error).__name__)
            if errors >= MAX_POLL_ERRORS:
                break
            await asyncio.sleep(5)
            continue
        for update in updates:
            offset = update.update_id + 1
            query = update.callback_query
            if query is None or parse_mark(query.data or "") is None:
                continue
            if str(query.from_user.id) != owner:
                await _answer(bot, query.id, "Доступно только владельцу.")
                continue
            answer, markup = handle_mark(query.data or "")
            marked.add(parse_mark(query.data or "")[0])
            logger.info("Отметка записана: %s", answer)
            await _answer(bot, query.id, answer)
            if query.message is not None:
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=query.message.chat.id, message_id=query.message.message_id, reply_markup=markup
                    )
                except Exception as error:
                    logger.info("Клавиатуру не обновил: %s", type(error).__name__)
    if offset is not None:
        try:
            await bot.get_updates(offset=offset, timeout=0, allowed_updates=["callback_query"])
        except Exception:
            pass
    return marked


async def _answer(bot: Bot, query_id: str, text: str) -> None:
    try:
        await bot.answer_callback_query(query_id, text=text[:180])
    except Exception as error:
        logger.info("Ответ на нажатие не отправлен: %s", type(error).__name__)


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("examples")
    parser.add_argument("--listen-minutes", type=float, default=180)
    args = parser.parse_args()

    settings = get_settings()
    if not settings.telegram_bot_token or not settings.chat_id:
        logger.error("TELEGRAM_BOT_TOKEN или CHAT_ID пуст, ничего не отправлено")
        return 2
    data = json.loads(Path(args.examples).read_text(encoding="utf-8"))
    wanted = {item["id"] for item in data["examples"]}
    bot = Bot(settings.telegram_bot_token)
    try:
        try:
            await asyncio.wait_for(bot.get_me(), timeout=15)
            pending = await asyncio.wait_for(bot.get_updates(timeout=0), timeout=15)
        except Exception as error:
            logger.error("Telegram недоступен, ничего не отправлено: %s", type(error).__name__)
            return 2
        logger.info("Необработанных обновлений до отправки: %s", len(pending))
        try:
            sent = await send_examples(bot, settings.chat_id, data)
        except Exception as error:
            logger.error("Отправка остановлена без повторов: %s", type(error).__name__)
            return 3
        logger.info("Отправлено примеров: %s из %s; файл отметок: %s", sent, len(wanted), marks_path().name)
        marked = await listen(bot, settings.chat_id, wanted, args.listen_minutes)
        logger.info("Приём нажатий закончен: отмечено %s из %s", len(marked), len(wanted))
        return 0
    finally:
        await bot.session.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
