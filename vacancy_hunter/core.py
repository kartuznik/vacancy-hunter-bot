"""Один прогон сбора: его вызывают CLI и долгоживущий бот."""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

import requests

from config import (
    EXCLUDED_GRADES,
    HIDE_DUPLICATES,
    MIN_SALARY_RUB,
    PARK_DAYS,
    PARK_FLOOR,
    PASS_SCORE,
    PENALTY_SENIOR,
    SENIOR_MIN_YEARS,
    get_settings,
)
from vacancy_hunter.database import OUTBOX_GIVE_UP_ATTEMPTS, SeenStore, default_db_path, title_key
from vacancy_hunter.filter_and_score import position_grade, score_text
from vacancy_hunter.reason_rules import EMPTY_RULES, ReasonRules, rule_hit
from vacancy_hunter.heartbeat import utc_now, write_json_atomic
from vacancy_hunter.rejection_history import record_rejections
from vacancy_hunter.salary import parse_salary, salary_below_minimum
from vacancy_hunter.habr_parser import fetch_habr
from vacancy_hunter.hh_parser import fetch_hh
from vacancy_hunter.report import (
    EMPTY_DIGEST_MARKER,
    DOWNLOAD_PREFIX,
    build_stats,
    render_markdown,
    render_rest_markdown,
    sources_down_message,
    telegram_card_entries,
    telegram_card_messages,
    telegram_tail_blocks,
)
from vacancy_hunter.source_rvc import fetch_rvc
from vacancy_hunter.tg_scraper import fetch_telegram

logger = logging.getLogger(__name__)

TOP_N = 10
TELEGRAM_LIMIT = 3500
SEND_PAUSE_SECONDS = 1.0
EXPORT_FIELDS = ("title", "url", "score", "saved", "label", "seen_at", "source")
DIGEST_NAME = re.compile(r"^digest_[0-9_-]+\.md$")
SUMMARY_SOURCES = (("HH.ru", "hh"), ("Habr", "habr"), ("Telegram", "telegram"), ("RVC", "rvc"))
MAX_RETRY_WAIT_SECONDS = 60
SEND_ATTEMPTS = 3
SOURCE_ERROR_CHARS = 160
SEARCH_LAST_FILE = "search_last.json"


class SearchResult(NamedTuple):
    digest_path: Path
    messages: list[tuple[str, dict | None]]
    selected: list[dict]
    suggestion_text: str = ""
    rest: list[dict] = []
    delivery: dict | None = None


class SourceResult(NamedTuple):
    items: list[dict]
    status: str
    error: str = ""


class SendOutcome(NamedTuple):
    ok: bool
    retry_after: int | None = None
    error: str = ""
    permanent: bool = False


_last_source_status: dict[str, dict] = {}


class GateSettings(NamedTuple):
    min_salary_rub: int
    penalty_senior: int
    excluded_grades: tuple[str, ...]
    senior_min_years: int = SENIOR_MIN_YEARS
    reason_rules: ReasonRules = EMPTY_RULES


def default_gates() -> GateSettings:
    return GateSettings(MIN_SALARY_RUB, PENALTY_SENIOR, EXCLUDED_GRADES, SENIOR_MIN_YEARS)


def digests_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "digests"


def _digest_files() -> list[Path]:
    directory = digests_dir()
    if not directory.is_dir():
        return []
    files = [path for path in directory.glob("digest_*.md") if path.is_file()]
    return sorted(files, key=lambda path: path.stat().st_mtime)


def is_empty_digest(path: Path) -> bool:
    return EMPTY_DIGEST_MARKER in path.read_text(encoding="utf-8")


def latest_digest() -> Path | None:
    for path in reversed(_digest_files()):
        if not is_empty_digest(path):
            return path
    return None


def newest_digest() -> Path | None:
    files = _digest_files()
    return files[-1] if files else None


def digest_by_name(name: str) -> Path | None:
    if not DIGEST_NAME.fullmatch(name or ""):
        return None
    directory = digests_dir().resolve()
    path = (directory / name).resolve()
    if path.parent != directory or not path.is_file():
        return None
    return path


def digest_moment(name: str) -> datetime | None:
    match = re.match(r"^digest_(\d{4}-\d{2}-\d{2})(?:_(\d{4}))?", name)
    if match is None:
        return None
    day, hhmm = match.groups()
    return datetime.strptime(f"{day} {hhmm or '0000'}", "%Y-%m-%d %H%M")


def download_note(latest: Path, newest: Path | None) -> str | None:
    if newest is None or newest == latest:
        return None
    empty_at = digest_moment(newest.name)
    found_at = digest_moment(latest.name)
    if empty_at is None or found_at is None:
        return None
    when = f"{empty_at:%H:%M}" if empty_at.date() == datetime.now().date() else f"{empty_at:%d.%m %H:%M}"
    return f"Последний прогон в {when} был пустой, вот находки от {found_at:%d.%m %H:%M}"


def parse_digest_summary(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")

    def number(label: str) -> int:
        match = re.search(rf"^- {re.escape(label)}: (\d+)", text, re.M)
        return int(match.group(1)) if match else 0

    by_source = {}
    for label, key in SUMMARY_SOURCES:
        match = re.search(rf"^- {re.escape(label)} — (\d+)", text, re.M)
        if match:
            by_source[key] = int(match.group(1))
    moment = digest_moment(path.name)
    return {
        "started_at": moment.astimezone().isoformat() if moment else "",
        "collected_by_source": by_source,
        "passed": number("Прошло фильтр"),
        "filtered": number("Отсеяно фильтром"),
        "new_count": number("Новых"),
        "duplicates_count": number("Дубликаты из других каналов"),
        "digest_file": path.name,
    }


def backfill_runs_from_digests(store: SeenStore) -> int:
    files = sorted(_digest_files(), key=lambda path: (digest_moment(path.name) or datetime.min, path.name))
    if not files or store.recent_runs(1):
        return 0
    return store.backfill_runs([parse_digest_summary(path) for path in files])


def run_search(
    notify: bool,
    *,
    show_all: bool = False,
    chat_id: str | None = None,
    download_button: bool = False,
    sender=None,
) -> SearchResult:
    """notify=False — старый режим без Telegram: новые вакансии сразу становятся виденными.

    notify=True — вакансии сначала ложатся в очередь vacancy_outbox и становятся виденными
    только после успешной отправки: топ карточками, остальные одним файлом.
    """
    settings = get_settings()
    store = SeenStore()
    started_at = utc_now()
    backfill_runs_from_digests(store)
    run_id = store.start_run()
    store.purge_expired_parked()
    _last_source_status.clear()
    collected, passed, rejected, parked = gather()
    source_status = last_source_status()
    if rejected:
        try:
            record_rejections(store, run_id, collected)
        except sqlite3.Error:
            logger.exception("Не удалось записать журнал отказов для прогона %s", run_id)
    store.park(parked, PARK_DAYS)
    for item in passed:
        store.remember_card(item, run_id)
    new_items = unseen(passed, store)
    uniques, duplicates = split_duplicates(new_items, store)
    if notify and sender is None:
        sender = default_sender(settings, chat_id)
    queue_mode = notify and sender is not None
    selected = uniques if show_all else uniques[:TOP_N]
    rest = [] if show_all or not queue_mode else uniques[TOP_N:]
    delivered_keys = {item["title_key"] for item in (*selected, *rest)}
    delivered_urls = {str(item.get("vacancy_url") or "").strip() for item in (*selected, *rest)} - {""}
    duplicates = [
        item
        for item in duplicates
        if item["duplicate_of"][1] is not None
        or item["title_key"] in delivered_keys
        or str(item.get("vacancy_url") or "").strip() in delivered_urls
    ]
    stats = build_stats(
        collected, rejected, passed, uniques, duplicates, parked=len(parked), source_status=source_status
    )
    for item in (*selected, *rest):
        item["original_source"] = source_label(item)
    if queue_mode:
        store.enqueue_outbox([*selected, *rest], run_id)
    else:
        for item in selected:
            store.remember(
                item["source"],
                item["url"],
                item["title"],
                item["score"],
                title_key=item["title_key"],
                original_source=item["original_source"],
                run_id=run_id,
                vacancy_url=item.get("vacancy_url"),
            )
    for item in duplicates:
        store.remember(
            item["source"],
            item["url"],
            item["title"],
            item["score"],
            title_key=item["title_key"],
            is_duplicate=True,
            original_source=item["duplicate_of"][0],
            run_id=run_id,
            vacancy_url=item.get("vacancy_url"),
        )
    shown_duplicates = [] if HIDE_DUPLICATES else duplicates
    digest_path = write_digest([*selected, *rest], stats, duplicates=shown_duplicates)
    messages = telegram_messages(selected, stats, shown_duplicates)
    delivery = None
    if queue_mode:
        tail = [(chunk, None) for chunk in chunk_messages(telegram_tail_blocks(stats, shown_duplicates))]
        if download_button and tail:
            tail[-1] = (tail[-1][0], _download_markup(digest_path.name))
        delivery = deliver_outbox(store, sender, show_all=show_all, tail=tail)
        if stats.sources_down and not delivery["sent_cards"] and not delivery["sent_in_file"]:
            delivery["alert_sent"] = sender.send_message(sources_down_message(stats)).ok
    elif notify:
        logger.warning("TELEGRAM_BOT_TOKEN или CHAT_ID пуст, отправка пропущена")
    store.finish_run(
        run_id,
        collected_by_source={source: len(items) for source, items in collected.items()},
        passed=len(passed),
        filtered=rejected,
        new_count=len(uniques),
        duplicates_count=len(duplicates),
        digest_file=digest_path.name,
        source_status=source_status,
    )
    write_search_last(
        store.path.parent,
        started_at=started_at,
        status="sources_down" if stats.sources_down else "ok",
        source_status=source_status,
        collected={source: len(items) for source, items in collected.items()},
        delivery=delivery,
        run_id=run_id,
    )
    suggestion_text = _suggestion_text(store)
    if queue_mode and suggestion_text:
        time.sleep(SEND_PAUSE_SECONDS)
        sender.send_message(suggestion_text, parse_mode=None)
    return SearchResult(digest_path, messages, selected, suggestion_text, rest, delivery)


def last_source_status() -> dict[str, dict]:
    return {label: dict(info) for label, info in _last_source_status.items()}


def write_search_last(
    directory: Path,
    *,
    started_at: str,
    status: str,
    source_status: dict | None = None,
    collected: dict | None = None,
    delivery: dict | None = None,
    run_id: int | None = None,
    error: str = "",
) -> None:
    """Итог последнего поиска для сторожа и сводки."""
    sources = {}
    for label, count in (collected or {}).items():
        info = (source_status or {}).get(label) or {}
        sources[label] = {"count": count, "status": info.get("status") or "unknown", "error": info.get("error") or ""}
    payload = {
        "started_at": started_at,
        "finished_at": utc_now(),
        "status": status,
        "run_id": run_id,
        "collected": sources,
        "delivery": delivery or {},
        "error": error,
    }
    try:
        write_json_atomic(directory / SEARCH_LAST_FILE, payload)
    except OSError:
        logger.exception("Не удалось записать %s", SEARCH_LAST_FILE)


def default_sender(settings, chat_id: str | None = None):
    target = (chat_id or getattr(settings, "chat_id", "") or "").strip()
    token = (getattr(settings, "telegram_bot_token", "") or "").strip()
    if not token or not target:
        return None
    return TelegramSender(token, target)


def _download_markup(digest_file: str) -> dict:
    return {
        "inline_keyboard": [
            [{"text": "📥 Скачать этот дайджест", "callback_data": f"{DOWNLOAD_PREFIX}{digest_file}"}]
        ]
    }


class TelegramSender:
    """Отправка через Bot API: 429 с retry_after до минуты ждём, дольше — откладываем."""

    def __init__(self, token: str, chat_id: str, *, sleep=None, max_wait: int = MAX_RETRY_WAIT_SECONDS) -> None:
        self.token = token
        self.chat_id = chat_id
        self.max_wait = max_wait
        self._sleep = sleep or time.sleep

    def send_message(self, text: str, markup: dict | None = None, *, parse_mode: str | None = "HTML") -> SendOutcome:
        data = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": "true"}
        if parse_mode:
            data["parse_mode"] = parse_mode
        if markup is not None:
            data["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        return self._call("sendMessage", data)

    def send_document(self, filename: str, content: bytes, caption: str = "") -> SendOutcome:
        data = {"chat_id": self.chat_id, "caption": caption}
        return self._call("sendDocument", data, files={"document": (filename, content)})

    def _call(self, method: str, data: dict, files: dict | None = None) -> SendOutcome:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        for attempt in range(SEND_ATTEMPTS):
            try:
                response = requests.post(url, data=data, files=files, timeout=(10, 60))
            except requests.RequestException as exc:
                # Текст исключения содержит адрес с токеном, поэтому в журнал идёт только тип.
                logger.warning("Telegram %s не выполнен: %s", method, type(exc).__name__)
                return SendOutcome(False, error=type(exc).__name__)
            if response.ok:
                return SendOutcome(True)
            if response.status_code == 429:
                delay = _retry_after(response)
                if delay > self.max_wait or attempt == SEND_ATTEMPTS - 1:
                    logger.warning("Telegram ответил 429, retry_after=%s с, вакансии остаются в очереди", delay)
                    return SendOutcome(False, retry_after=delay, error="HTTP 429")
                logger.warning("Telegram ответил 429, повтор через %s с", delay)
                self._sleep(delay)
                continue
            logger.warning("Telegram %s ответил статусом %s", method, response.status_code)
            return SendOutcome(False, error=f"HTTP {response.status_code}", permanent=response.status_code == 400)
        return SendOutcome(False, error="нет ответа")


def deliver_outbox(
    store: SeenStore,
    sender,
    *,
    show_all: bool = False,
    tail: list[tuple[str, dict | None]] | tuple = (),
    now: datetime | None = None,
) -> dict:
    """Досылает очередь: топ карточками, остальное файлом; виденными становятся только доставленные."""
    report = {"sent_cards": 0, "sent_in_file": 0, "queued": 0, "error": "", "tail_sent": False}
    items = store.outbox_items(now=now)
    stopped = False
    if items:
        _annotate_warnings(items, store)
        cards = items if show_all else items[:TOP_N]
        rest = [] if show_all else items[TOP_N:]
        entries = telegram_card_entries(cards)
        for index, (text, markup, item) in enumerate(entries):
            if index:
                time.sleep(SEND_PAUSE_SECONDS)
            outcome = sender.send_message(text, markup)
            if outcome.ok:
                store.mark_delivered([item])
                report["sent_cards"] += 1
                continue
            if outcome.permanent:
                _handle_rejected_card(store, item, outcome)
                continue
            remaining = [entry[2] for entry in entries[index:]] + rest
            store.defer_outbox(remaining, error=outcome.error, next_attempt_at=_next_attempt(outcome, now))
            report["error"] = outcome.error
            stopped = True
            break
        if rest and not stopped:
            time.sleep(SEND_PAUSE_SECONDS)
            moment = datetime.now()
            content = render_rest_markdown(rest, day=moment.date().isoformat()).encode("utf-8")
            outcome = sender.send_document(
                f"vacancies_rest_{moment:%Y-%m-%d_%H%M}.md",
                content,
                caption=f"Остальные подходящие вакансии: {len(rest)}",
            )
            if outcome.ok:
                store.mark_delivered(rest)
                report["sent_in_file"] = len(rest)
            else:
                store.defer_outbox(rest, error=outcome.error, next_attempt_at=_next_attempt(outcome, now))
                report["error"] = outcome.error
                stopped = True
    report["queued"] = store.outbox_count()
    if not stopped and (report["sent_cards"] or report["sent_in_file"]):
        for text, markup in tail:
            time.sleep(SEND_PAUSE_SECONDS)
            if not sender.send_message(text, markup).ok:
                break
        else:
            report["tail_sent"] = bool(tail)
    if report["queued"]:
        logger.warning("В очереди на отправку осталось вакансий: %s", report["queued"])
    return report


def _next_attempt(outcome: SendOutcome, now: datetime | None) -> datetime | None:
    if not outcome.retry_after:
        return None
    return (now or datetime.now(timezone.utc)) + timedelta(seconds=outcome.retry_after)


def _handle_rejected_card(store: SeenStore, item: dict, outcome: SendOutcome) -> None:
    attempts = int((item.get("_outbox") or {}).get("attempts") or 0) + 1
    if attempts >= OUTBOX_GIVE_UP_ATTEMPTS:
        logger.error(
            "Telegram %s раз отклонил карточку (%s), она отмечена виденной и есть в дайджесте: %s",
            attempts,
            outcome.error,
            item.get("url"),
        )
        store.mark_delivered([item])
        return
    store.defer_outbox([item], error=outcome.error)


def _annotate_warnings(items: list[dict], store: SeenStore) -> None:
    try:
        from vacancy_hunter.warnings import annotate_warnings
    except ImportError:
        return
    try:
        annotate_warnings(items, store)
    except Exception:
        logger.exception("Предупреждения к вакансиям не посчитаны, отправляю без них")


def telegram_messages(items: list[dict], stats, duplicates: list[dict]) -> list[tuple[str, dict | None]]:
    messages: list[tuple[str, dict | None]] = list(telegram_card_messages(items))
    messages.extend((chunk, None) for chunk in chunk_messages(telegram_tail_blocks(stats, duplicates)))
    return messages


def gather() -> tuple[dict[str, list[dict]], list[dict], int, list[dict]]:
    settings = get_settings()
    collected = collect(settings)
    store = open_store_if_exists()
    patterns = store.blacklist_patterns() if store is not None else []
    from vacancy_hunter.feedback import effective_gates

    passed, rejected, parked = apply_filter(collected, patterns, effective_gates(store), annotate=True)
    passed.sort(key=lambda item: (-item["score"], item["title"]))
    return collected, passed, rejected, parked


def collect(settings) -> dict[str, list[dict]]:
    sources = {
        "hh": lambda: fetch_hh(settings.hh_queries),
        "telegram": fetch_telegram,
        "habr": lambda: fetch_habr(settings.habr_rss),
        "rvc": fetch_rvc,
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {label: pool.submit(safe, label, func) for label, func in sources.items()}
        results = {label: future.result() for label, future in futures.items()}
    _last_source_status.clear()
    for label, result in results.items():
        _last_source_status[label] = {"status": result.status, "count": len(result.items), "error": result.error}
        logger.info("Источник %s: %s, вакансий %s", label, result.status, len(result.items))
    return {label: result.items for label, result in results.items()}


class _ThreadWarnings(logging.Handler):
    """Парсеры глотают сетевые ошибки и пишут WARNING: ловим их в потоке своего источника."""

    def __init__(self, thread_id: int) -> None:
        super().__init__(logging.WARNING)
        self.thread_id = thread_id
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.thread_id:
            return
        try:
            self.messages.append(record.getMessage())
        except Exception:
            self.messages.append(str(record.msg))


def safe(label: str, func) -> SourceResult:
    """Статусы: ok — есть вакансии; partial — есть, но были ошибки; empty — пусто без ошибок; error — сбой."""
    watcher = _ThreadWarnings(threading.get_ident())
    root = logging.getLogger()
    root.addHandler(watcher)
    try:
        items = list(func() or [])
    except Exception as exc:
        logger.exception("%s: сбор прерван, источник пропущен", label)
        return SourceResult([], "error", f"{type(exc).__name__}: {exc}"[:SOURCE_ERROR_CHARS])
    finally:
        root.removeHandler(watcher)
    if watcher.messages:
        return SourceResult(items, "partial" if items else "error", watcher.messages[-1][:SOURCE_ERROR_CHARS])
    return SourceResult(items, "ok" if items else "empty")


def open_store_if_exists() -> SeenStore | None:
    if default_db_path().exists():
        return SeenStore()
    return None


def unseen(items: list[dict], store: SeenStore | None) -> list[dict]:
    if store is None:
        return list(items)
    return [
        item
        for item in items
        if not store.has(item["source"], item["url"]) and not store.queued(item["source"], item["url"])
    ]


def source_label(item: dict) -> str:
    return str(item.get("channel_name") or item.get("source_type") or item.get("source") or "")


def split_duplicates(items: list[dict], store: SeenStore | None) -> tuple[list[dict], list[dict]]:
    uniques: list[dict] = []
    duplicates: list[dict] = []
    first_in_run: dict[str, str] = {}
    first_url_in_run: dict[str, str] = {}
    same_link: set[tuple[str, str]] = set()
    for item in items:
        # Один источник может вернуть ту же ссылку на два запроса (HH): это не повтор, а та же запись.
        link = (str(item.get("source") or ""), str(item.get("url") or ""))
        if link in same_link:
            continue
        same_link.add(link)
        enriched = dict(item)
        key = title_key(enriched.get("title") or "", enriched.get("description") or "")
        enriched["title_key"] = key
        vacancy_url = str(enriched.get("vacancy_url") or "").strip()
        original = store.find_original(key) if store is not None else None
        if original is None and vacancy_url and store is not None:
            original = store.find_by_vacancy_url(vacancy_url)
        if original is not None:
            enriched["duplicate_of"] = original
            duplicates.append(enriched)
        elif key in first_in_run:
            enriched["duplicate_of"] = (first_in_run[key], None)
            duplicates.append(enriched)
        elif vacancy_url and vacancy_url in first_url_in_run:
            enriched["duplicate_of"] = (first_url_in_run[vacancy_url], None)
            duplicates.append(enriched)
        else:
            first_in_run[key] = source_label(enriched)
            if vacancy_url:
                first_url_in_run[vacancy_url] = source_label(enriched)
            uniques.append(enriched)
    return uniques, duplicates


def apply_filter(
    collected: dict[str, list[dict]],
    blacklist: list[str] | tuple[str, ...] = (),
    gates: GateSettings | None = None,
    *,
    annotate: bool = False,
) -> tuple[list[dict], int, list[dict]]:
    passed: list[dict] = []
    parked: list[dict] = []
    rejected = 0
    for items in collected.values():
        for index, item in enumerate(items):
            reasons: list[str] = []
            verdict, enriched = evaluate(item, blacklist, gates, rejection_reasons=reasons)
            if verdict == "pass":
                passed.append(enriched)
            elif verdict == "park":
                parked.append(enriched)
            else:
                rejected += 1
                if annotate:
                    items[index] = dict(item, rejection_reason=reasons[0])
    return passed, rejected, parked


def evaluate(
    item: dict,
    blacklist: list[str] | tuple[str, ...] = (),
    gates: GateSettings | None = None,
    *,
    rejection_reasons: list[str] | None = None,
) -> tuple[str, dict | None]:
    """Гейты по порядку: ссылка, блэклист, грейд, зарплата, скоринг, порог."""
    def reject(reason: str) -> tuple[str, None]:
        if rejection_reasons is not None:
            rejection_reasons.append(reason)
        return "reject", None

    gates = gates or default_gates()
    if not item.get("url"):
        return reject("missing_url")
    if blacklist_match(item, blacklist) is not None:
        return reject("blacklist")
    title = item.get("title") or ""
    level = str(item.get("seniority_level") or "").casefold()
    if level == "senior" or (level in ("lead", "head") and level in gates.excluded_grades):
        return reject(f"grade:{level}")
    grade = position_grade(title, item.get("description") or "", gates.excluded_grades,
                           company=item.get("company") or "", senior_min_years=gates.senior_min_years)
    if grade:
        return reject(f"grade:{grade}")
    salary = parse_salary(item)
    if salary_below_minimum(salary, gates.min_salary_rub):
        return reject("salary")
    owner_rule = rule_hit(title, item.get("description") or "", gates.reason_rules)
    if owner_rule:
        return reject(owner_rule)
    text = "\n".join(
        part for part in (title, item.get("description") or "", item.get("salary") or "") if part
    )
    scored = score_text(text, item.get("published_at"), rejection_reasons=rejection_reasons)
    if scored is None:
        return "reject", None
    score = scored.score
    if score < PARK_FLOOR:
        return reject("below_park_floor")
    enriched = dict(item)
    enriched["score"] = score
    enriched["source_type"] = enriched.get("source_type") or enriched.get("source")
    enriched["channel_name"] = enriched.get("channel_name") or ""
    enriched["company"] = enriched.get("company") or ""
    enriched["matched_whitelist_words"] = list(scored.whitelist_hits)
    if salary is not None and salary.from_text:
        enriched["salary"] = salary.text
        enriched["salary_from_text"] = True
    return ("pass" if score >= PASS_SCORE else "park"), enriched


BLACKLIST_SCOPES = {"company": ("company",), "channel": ("channel_name",)}


def blacklist_match(item: dict, patterns: list[str] | tuple[str, ...]) -> str | None:
    """'company:X' checks only the employer, 'channel:X' only the channel, plain X checks both."""
    for pattern in patterns:
        scope, needle = split_blacklist_pattern(pattern)
        if not needle:
            continue
        names = BLACKLIST_SCOPES.get(scope, ("channel_name", "company"))
        fields = [" ".join(str(item.get(name) or "").casefold().replace("ё", "е").split()) for name in names]
        if any(needle in field for field in fields):
            return pattern
    return None


def split_blacklist_pattern(pattern: str) -> tuple[str, str]:
    scope, sep, rest = pattern.partition(":")
    key = scope.strip().casefold()
    if sep and key in BLACKLIST_SCOPES:
        value = rest
    else:
        key, value = "", pattern
    return key, " ".join(value.casefold().replace("ё", "е").split())


def write_digest(
    items: list[dict],
    stats,
    *,
    now: datetime | None = None,
    duplicates: list[dict] | None = None,
) -> Path:
    directory = digests_dir()
    directory.mkdir(parents=True, exist_ok=True)
    moment = now or datetime.now()
    stem = f"digest_{moment:%Y-%m-%d_%H%M}"
    path = directory / f"{stem}.md"
    suffix = 2
    while path.exists():
        path = directory / f"{stem}_{suffix}.md"
        suffix += 1
    text = render_markdown(items, stats, day=moment.date().isoformat(), duplicates=duplicates or [])
    path.write_text(text, encoding="utf-8")
    return path


def _suggestion_text(store: SeenStore) -> str:
    from vacancy_hunter.feedback import format_created, forecast_line, refresh_suggestions
    from vacancy_hunter.reason_feedback import refresh_reason_suggestions, rule_label

    text = format_created(store, refresh_suggestions(store))
    created = refresh_reason_suggestions(store)
    if created:
        lines = [f"Новые предложения из причин «мусора»: {len(created)}. Подтверждение: /suggestions"]
        lines.extend(
            f"• {rule_label(item['kind'], item['term'])}. {forecast_line(item['junk'], item['relevant'])}"
            for item in created
        )
        text = "\n".join(part for part in (text, "\n".join(lines)) if part)
    return text


def notify_owner(text: str) -> None:
    settings = get_settings()
    if not text or not settings.telegram_bot_token or not settings.chat_id:
        return
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    _post_chunk(
        url,
        {"chat_id": settings.chat_id, "text": text, "disable_web_page_preview": "true"},
    )


def send_telegram(
    token: str,
    chat_id: str,
    items: list[dict],
    messages: list[tuple[str, dict | None]],
) -> None:
    if not items:
        logger.info("Новых вакансий нет, Telegram пропущен")
        return
    if not token or not chat_id:
        logger.warning("TELEGRAM_BOT_TOKEN или CHAT_ID пуст, отправка пропущена")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    for index, (text, markup) in enumerate(messages):
        if index:
            time.sleep(SEND_PAUSE_SECONDS)
        data = {**payload, "text": text}
        if markup is not None:
            data["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        if not _post_chunk(url, data):
            return


def _post_chunk(url: str, data: dict) -> bool:
    for attempt in range(2):
        try:
            response = requests.post(url, data=data, timeout=10)
        except requests.RequestException as exc:
            logger.warning("Telegram не принял сообщение: %s", type(exc).__name__)
            return False
        if response.ok:
            return True
        if response.status_code == 429 and attempt == 0:
            delay = _retry_after(response)
            logger.warning("Telegram ответил 429, повтор через %s с", delay)
            time.sleep(delay)
            continue
        logger.warning("Telegram ответил статусом %s", response.status_code)
        return False
    return False


def _retry_after(response) -> int:
    try:
        value = response.json().get("parameters", {}).get("retry_after")
    except ValueError:
        value = None
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 5


def chunk_messages(blocks: list[str]) -> list[str]:
    chunks: list[str] = []
    current = ""
    for block in blocks:
        candidate = block if not current else f"{current}\n\n{block}"
        if current and len(candidate) > TELEGRAM_LIMIT:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def exports_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "exports"


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def export_csv(store: SeenStore, days: int) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_FIELDS)
    writer.writeheader()
    for row in store.export_rows(_since(days)):
        writer.writerow(
            {
                "title": row["title"],
                "url": row["url"],
                "score": row["score"],
                "saved": 1 if row["saved_at"] else 0,
                "label": row["label"] or "",
                "seen_at": row["seen_at"],
                "source": row["source"],
            }
        )
    return buffer.getvalue().encode("utf-8-sig")


def export_records(store: SeenStore, days: int) -> list[dict]:
    records = []
    for row in store.export_rows(_since(days)):
        record = dict(row)
        record["matched_words"] = json.loads(row["matched_words"]) if row["matched_words"] else []
        record["has_card"] = bool(row["has_card"])
        record["saved"] = row["saved_at"] is not None
        records.append(record)
    return records


def write_export_jsonl(days: int, store: SeenStore | None = None) -> Path:
    store = store or SeenStore()
    directory = exports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"vacancies_{datetime.now():%Y-%m-%d}.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for record in export_records(store, days):
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path
