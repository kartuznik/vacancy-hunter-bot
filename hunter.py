"""CLI-обёртка одного прогона vacancy-hunter."""

from __future__ import annotations

import argparse
import logging
import sys

from rich.console import Console
from rich.table import Table

from vacancy_hunter.core import (
    TOP_N,
    gather,
    open_store_if_exists,
    run_search,
    split_duplicates,
    unseen,
    write_export_jsonl,
    write_search_last,
)
from vacancy_hunter.database import DatabaseFileError, check_database_file, default_db_path
from vacancy_hunter.heartbeat import setup_logging, utc_now
from vacancy_hunter.report import duplicate_note, relevance_label
from vacancy_hunter.single_instance import (
    ALREADY_RUNNING_EXIT,
    BROKEN_DATABASE_EXIT,
    SEARCH_LOCK_NAME,
    acquire,
    release,
)

logger = logging.getLogger(__name__)


def main() -> None:
    setup_logging("vacancy-search.log")
    args = _parse_args()
    data_dir = default_db_path().parent
    try:
        check_database_file(default_db_path(), deep=True)
    except DatabaseFileError as exc:
        logger.error("%s", exc)
        sys.exit(BROKEN_DATABASE_EXIT)
    if args.stats or args.export:
        _run(args)
        return
    lock = acquire(data_dir / SEARCH_LOCK_NAME)
    if lock is None:
        logger.error("Поиск вакансий уже запущен другим процессом (%s занят), этот запуск завершён", SEARCH_LOCK_NAME)
        sys.exit(ALREADY_RUNNING_EXIT)
    started_at = utc_now()
    try:
        _run(args)
    except DatabaseFileError as exc:
        logger.error("%s", exc)
        sys.exit(BROKEN_DATABASE_EXIT)
    except Exception as exc:
        logger.exception("Поиск вакансий завершился с ошибкой")
        write_search_last(data_dir, started_at=started_at, status="error", error=type(exc).__name__)
        sys.exit(1)
    finally:
        release(lock)


def _run(args: argparse.Namespace) -> None:
    if args.export:
        path = write_export_jsonl(args.days)
        logger.info("Экспорт за %s дн. записан: %s", args.days, path)
        return
    if args.stats:
        collected, passed, rejected, parked = gather()
        logger.info("На парковку ушли бы: %s", len(parked))
        store = open_store_if_exists()
        new_items = unseen(passed, store)
        uniques, duplicates = split_duplicates(new_items, store)
        _print_stats(collected, rejected, passed, uniques, duplicates)
        by_url = {item["url"]: item for item in duplicates}
        shown = passed if args.all else passed[:TOP_N]
        _print_vacancies([by_url.get(item["url"], item) for item in shown], "Прошедшие фильтр")
        if duplicates:
            _print_vacancies(duplicates, "Повторы")
        return

    result = run_search(notify=not args.no_notify, show_all=args.all)
    logger.info("Дайджест записан: %s", result.digest_path.name)
    if result.delivery is not None:
        logger.info(
            "Отправлено карточек: %s, в файле: %s, в очереди: %s%s",
            result.delivery["sent_cards"],
            result.delivery["sent_in_file"],
            result.delivery["queued"],
            f", ошибка: {result.delivery['error']}" if result.delivery["error"] else "",
        )
    _print_vacancies(result.selected, "Новые вакансии")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Сбор и фильтрация удалённых вакансий")
    parser.add_argument(
        "--all",
        action="store_true",
        help="взять все новые вакансии, прошедшие фильтр, а не только топ",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="показать счётчики и таблицу, без записи в базу, дайджеста и Telegram",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="записать файл и базу без отправки текста в Telegram",
    )
    parser.add_argument(
        "--export",
        action="store_true",
        help="записать JSONL со всеми вакансиями за период в exports/ и выйти",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="период экспорта в днях (по умолчанию 30)",
    )
    return parser.parse_args()


def _print_vacancies(items: list[dict], title: str) -> None:
    table = Table(title=title)
    table.add_column("Уровень")
    table.add_column("Источник")
    table.add_column("Канал")
    table.add_column("Совпадения")
    table.add_column("Название")
    table.add_column("Оценка", justify="right")
    table.add_column("Повтор")
    for item in items:
        words = ", ".join(item.get("matched_whitelist_words") or [])
        repeat = duplicate_note(item) if item.get("duplicate_of") else ""
        table.add_row(
            relevance_label(int(item.get("score") or 0)),
            str(item.get("source_type") or item.get("source") or ""),
            str(item.get("channel_name") or "—"),
            words,
            str(item.get("title")),
            str(item.get("score")),
            repeat,
        )
    Console().print(table)


def _print_stats(
    collected: dict[str, list[dict]],
    rejected: int,
    passed: list[dict],
    new_items: list[dict],
    duplicates: list[dict],
) -> None:
    table = Table(title="Сводка")
    table.add_column("Показатель")
    table.add_column("Значение", justify="right")
    for source, items in collected.items():
        table.add_row(f"Получено: {source}", str(len(items)))
    table.add_row("Отклонено фильтром", str(rejected))
    table.add_row("Прошли фильтр", str(len(passed)))
    table.add_row("Уже в базе", str(len(passed) - len(new_items) - len(duplicates)))
    table.add_row("Новые", str(len(new_items)))
    table.add_row("Дубликаты", str(len(duplicates)))
    Console().print(table)


if __name__ == "__main__":
    main()
