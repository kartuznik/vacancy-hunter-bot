"""Сбор текста постов с публичных страниц https://t.me/s/<channel>."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

from config import USER_AGENT
from vacancy_hunter.telegram_heading import telegram_heading

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10
MAX_ATTEMPTS = 3
MIN_TEXT_LENGTH = 80


def fetch_telegram(channels: list[str] | tuple[str, ...] | None = None) -> list[dict]:
    vacancies: list[dict] = []
    if channels is None:
        from vacancy_hunter.database import SeenStore

        channels = SeenStore().channels_for_search()
    if not channels:
        logger.warning("Активных Telegram-каналов нет, источник пропущен")
        return vacancies

    for channel in channels:
        name = channel.strip().lstrip("@")
        if not name:
            continue
        html = _download(f"https://t.me/s/{name}")
        if html is None:
            continue
        vacancies.extend(_parse_channel(name, html))
    return vacancies


def _download(url: str) -> str | None:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            logger.warning("Telegram %s попытка %s: %s", url, attempt, exc)
            time.sleep(attempt)
            continue
        if response.status_code in (429, 503):
            logger.warning("Telegram %s вернул %s, повтор", url, response.status_code)
            time.sleep(attempt)
            continue
        if response.status_code >= 400:
            logger.warning("Telegram %s вернул %s, канал пропущен", url, response.status_code)
            return None
        return response.text
    logger.warning("Telegram %s не ответил после повторов", url)
    return None


def _parse_channel(channel: str, html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    vacancies: list[dict] = []
    for message in soup.select("div.tgme_widget_message"):
        parsed = _parse_message(channel, message)
        if parsed is not None:
            vacancies.append(parsed)
    return vacancies


def _parse_message(channel: str, message) -> dict | None:
    text_node = message.select_one("div.tgme_widget_message_text")
    if text_node is None:
        return None
    text = text_node.get_text("\n", strip=True)
    if len(text) < MIN_TEXT_LENGTH:
        return None
    link = message.select_one("a.tgme_widget_message_date")
    url = ""
    if link is not None:
        url = (link.get("href") or "").strip()
    if not url or url.rstrip("/").endswith(f"/{channel}"):
        return None
    published_at = None
    time_node = message.select_one("time")
    if time_node is not None:
        published_at = _parse_time(time_node.get("datetime"))
    title, company = telegram_heading(text)
    links = [((a.get("href") or "").strip(), a.get_text(" ", strip=True)) for a in text_node.select("a[href]")]
    return {
        "source": "telegram",
        "source_type": "telegram",
        "channel_name": channel,
        "company": company,
        "id": (message.get("data-post") or "").strip(),
        "title": title[:180],
        "url": url,
        "vacancy_url": vacancy_link(links),
        "salary": "",
        "description": text,
        "published_at": published_at,
    }


_SKIP_HOSTS = (
    "t.me", "telegram.me", "telegram.org", "telegram.dog", "youtube.com", "youtu.be", "vk.com", "vk.ru",
    "instagram.com", "facebook.com", "twitter.com", "x.com", "dzen.ru", "boosty.to", "tenchat.ru",
)
_BOARDS = (
    "hh.ru", "career.habr.com", "getmatch.ru", "geekjob.ru", "superjob.ru", "rabota.ru", "trudvsem.ru",
    "careers.", "jobs.", "career.", "linkedin.com", "djinni.co", "remocate.app", "finder.work",
    "huntflow.io", "teamtailor.com", "lever.co", "greenhouse.io", "workable.com", "ashbyhq.com",
)
_JOB_PATH = re.compile(r"vacanc|vakans|/jobs?(?:/|$)|career|position|apply|/forms?/|/job-|вакан", re.I)
_APPLY_TEXT = re.compile(r"откликн|отклик|apply|вакансия|подробнее|описание|резюме", re.I)
_TRACKING = re.compile(r"^(?:utm_\w*|fbclid|gclid|yclid|ysclid|_openstat|ref|referrer|from|source|hhtmfrom\w*)$", re.I)


def vacancy_link(links: list[tuple[str, str]]) -> str:
    """Best link to the job itself: a job board first, then a careers page or an «Откликнуться» link."""
    best: tuple[int, int, str] | None = None
    for position, (href, text) in enumerate(links):
        clean = clean_vacancy_url(href)
        if not clean:
            continue
        parts = urlsplit(clean)
        host = parts.netloc
        if any(host == board or host.endswith("." + board) or host.startswith(board) for board in _BOARDS):
            rank = 0
        elif _JOB_PATH.search(parts.path) or _APPLY_TEXT.search(text or ""):
            rank = 1
        else:
            continue
        if best is None or (rank, position) < best[:2]:
            best = (rank, position, clean)
    return best[2] if best else ""


def clean_vacancy_url(href: str) -> str:
    if not href.lower().startswith(("http://", "https://")):
        return ""
    try:
        parts = urlsplit(href)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower().removeprefix("www.")
    if not host or any(host == skip or host.endswith("." + skip) for skip in _SKIP_HOSTS):
        return ""
    hh = re.search(r"/vacancy/(\d+)", parts.path)
    if host == "hh.ru" or host.endswith(".hh.ru"):
        return f"https://hh.ru/vacancy/{hh.group(1)}" if hh else ""
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", host, path, query, ""))


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        logger.warning("Telegram дата не разобрана: %s", value)
        return None
    return parsed
