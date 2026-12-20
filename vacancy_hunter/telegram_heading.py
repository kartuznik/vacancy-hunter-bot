"""Extract Telegram header fields without changing the text used for scoring."""

from __future__ import annotations

import re

_EMPLOYER = re.compile(r"^(?:компания|работодатель|company|employer)\s*[:：–—-]\s*", re.I)
_POSITION = re.compile(r"^(?:вакансия|позиция|должность|position|role)\s*[:：–—-]\s*", re.I)
_ROLE = re.compile(
    r"\b(?:разработчик|разработк|инженер|аналитик|программист|специалист|тестировщик|"
    r"технический лидер|архитектор|стаж[её]р|лид[ауы]?\b|developer|engineer|analyst|devops|sre|"
    r"backend|frontend|full[- ]?stack|team lead|data scientist)\w*\b", re.I
)
_HIRING = re.compile(r"^(.{1,70}?)\s+(?:ищет|нанимает|приглашает)\s+(.+)$", re.I)
_NOT_COMPANY = re.compile(
    r"^(?:ищем|ищу|вакансия|нужен|нужна|требуется|в команду|опыт|зарплата|график|формат|"
    r"удал[её]н\w*|remote|middle|junior|senior|от\s+\d+)\b|[:@#₽$!?·]|\b(?:https?|ищет|нанимает)\b", re.I
)


def _company(value: str) -> str:
    value = re.sub(r"^(?:(?:ит|it)[- ]?)?компания\s+", "", value, flags=re.I)
    value = value.strip(" «»\"“”")
    if not 1 <= len(value) <= 70 or not any(c.isalpha() for c in value):
        return ""
    return "" if _NOT_COMPANY.search(value) or _ROLE.fullmatch(value) else value


def telegram_heading(text: str) -> tuple[str, str]:
    """Return (title, company); leave uncertain employers blank, never use the channel."""
    lines = []
    for raw in text.splitlines():
        line = re.sub(r"^[^\w#]+", "", raw).strip()
        if not line or not any(c.isalpha() for c in line):
            continue
        if re.fullmatch(r"(?:#\w+[\s,+/|]*)+", line):
            continue
        lines.append(line)
        if len(lines) == 12:
            break
    if not lines:
        return "", ""
    first = lines[0]
    if re.match(r"(?:дайджест|подборка)\b", first, re.I) or text.count("📍") >= 3:
        return first[:180], ""

    company = title = ""
    # Inline markup can split a field label and its value across text nodes.
    for i, line in enumerate(lines):
        label = _EMPLOYER.match(line) or _POSITION.match(line)
        if label:
            value = line[label.end():].strip() or (lines[i + 1] if i + 1 < len(lines) else "")
            if label.re is _EMPLOYER:
                company = company or _company(value)
            else:
                title = title or value
    if title:
        return title[:180], company

    hiring = _HIRING.match(first)
    if hiring and _ROLE.search(hiring[2]):
        return hiring[2][:180], company or _company(hiring[1])
    for i, line in enumerate(lines[:5]):
        if _EMPLOYER.match(line) or not _ROLE.search(line) or len(line) > 180:
            continue
        parts = re.split(r"\s+[|—]\s+", line)
        if len(parts) == 2 and _ROLE.search(parts[0]) and not _ROLE.search(parts[1]) and _company(parts[1]):
            return parts[0], company or _company(parts[1])
        if len(parts) == 2 and _ROLE.search(parts[1]) and not _ROLE.search(parts[0]) and _company(parts[0]):
            return parts[1], company or _company(parts[0])
        if i == 1 and not company:
            company = _company(first)
        return line, company
    return first[:180], company
