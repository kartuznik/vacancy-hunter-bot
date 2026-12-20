"""Детерминированный фильтр и скоринг. Сеть и LLM не используются."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from config import (
    AI_INTEGRATION_MARKERS,
    BLACKLIST_HARD,
    BLACKLIST_LOCATION,
    BLACKLIST_SOFT,
    CORE_PYTHON,
    EXCLUDED_GRADES,
    LOCATION_STEMS,
    ML_TERMS,
    PENALTY_SENIOR,
    PYTHON_COMPANION_TERMS,
    ROLE_MARKERS,
    SENIOR_MIN_YEARS,
    SENIOR_WORDS,
    STEM_MARKERS,
    VACANCY_MARKERS,
    WHITELIST,
)

WHITELIST_BONUS = 30
CORE_ONLY_BONUS = 10
JUNIOR_BONUS = 20
REMOTE_BONUS = 15
FRESH_BONUS = 10
SOFT_PENALTY = 15
FRESH_WINDOW = timedelta(hours=24)
HEAD_CHARS = 300
ROLE_STEMS = ("разработчик", "инженер", "программист")

_JUNIOR = re.compile(
    r"(?<![\w])(?:junior|intern|стажер\w{0,6}|без\s+опыта)(?![\w])",
    re.IGNORECASE,
)
_REMOTE = re.compile(
    r"(?<![\w])(?:remote|remotely|удален(?:но|ка|ке|ку|ки|ная|ную|ной|ное|ный|ные)?|дистанционн\w*|"
    r"work(?:ing)?\s+from\s+home|wfh)(?![\w])",
    re.IGNORECASE,
)
# «без удалёнки», «не удалённо», «no remote» — удалённой работы нет;
# «частично удалённо», «partly remote» — только часть времени.
_REMOTE_NOT_FULL_BEFORE = re.compile(
    r"(?:^|\W)(?:не|без|нет|no|not|non|частично|частичн\w*|partly|partially|partial)[\s-]+$",
    re.IGNORECASE,
)
# Явный вариант полностью удалённой работы: «полностью удалённо», «или удалённо», «fully remote».
_REMOTE_FULL_BEFORE = re.compile(
    r"(?<![\w])(?:полностью|fully|full|100\s*%|или|либо|or)[\s-]+(?:\w+[\s-]+)?$",
    re.IGNORECASE,
)
# Удалёнка только в отдельные дни: «по пятницам», «on Fridays», «2 дня в офисе», «остальные удалённо».
_SOME_DAYS = re.compile(
    r"(?<![\w])(?:"
    r"по\s+(?:понедельникам|вторникам|средам|четвергам|пятницам|субботам|воскресеньям)|"
    r"(?:on\s+)?(?:mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays)|"
    r"(?:\d+\s*(?:-\s*\d+\s*)?|один\s+|два\s+|три\s+|четыре\s+|одного\s+|двух\s+|трех\s+)"
    r"(?:дн\w*|days?)\s+(?:в\s+неделю|(?:a|per)\s+week|(?:в|из)\s+офис\w*|удален\w*|remote|"
    r"in\s+(?:the\s+)?office|on-?site)|"
    r"(?:\d+\s*|два\s+|три\s+)?раз\w*\s+в\s+неделю\s+(?:в\s+)?офис\w*|"
    r"(?:once|twice)\s+a\s+week\s+(?:in|at)\s+(?:the\s+)?office|"
    r"остальн\w*\s+(?:дни\s+|время\s+)?удален\w*|the\s+rest\s+(?:of\s+the\s+week\s+)?remote"
    r")(?![\w])",
    re.IGNORECASE,
)
_HYBRID = re.compile(r"(?<![\w])(?:гибрид\w*|hybrid\w*)", re.IGNORECASE)
_CLAUSE_END = re.compile(r"[.;!?\n]")


@dataclass(frozen=True)
class VacancyScore:
    score: int
    whitelist_hits: tuple[str, ...]
    soft_hits: tuple[str, ...]
    junior: bool
    remote: bool
    fresh: bool


def score_text(
    text: str,
    published_at: datetime | None = None,
    *,
    now: datetime | None = None,
    rejection_reasons: list[str] | None = None,
) -> VacancyScore | None:
    def reject(reason: str) -> None:
        if rejection_reasons is not None:
            rejection_reasons.append(reason)

    normalized = _normalize(text)
    if not normalized.strip():
        return reject("empty_text")

    head = _head(normalized)
    remote_mode = remote_kind(normalized)
    remote = remote_mode == "full"

    title_line = normalized.partition("\n")[0]
    python_at = min((m.start() for t in CORE_PYTHON for m in [_pattern(t).search(title_line)] if m), default=None)
    ai_integration = _has_any(normalized, AI_INTEGRATION_MARKERS)
    companion_hits: list[str] = []
    for term in BLACKLIST_HARD:
        if not _pattern(term).search(head):
            continue
        if term in PYTHON_COMPANION_TERMS and _second_stack(term, title_line, head, python_at):
            companion_hits.append(term)
            continue
        if term in ML_TERMS and ai_integration:
            continue
        return reject(f"blocked_term:{term}")
    if remote_mode == "limited" or (not remote and location_hit(normalized) is not None):
        return reject("location")

    if not _has_any(normalized, VACANCY_MARKERS) and not _has_stem(normalized, STEM_MARKERS):
        return reject("no_vacancy_marker")
    if not _has_any(normalized, CORE_PYTHON):
        return reject("no_python")

    whitelist_hits = tuple(term for term in WHITELIST if _pattern(term).search(normalized))
    if not whitelist_hits and not _has_any(head, ROLE_MARKERS) and not _has_stem(head, ROLE_STEMS):
        return reject("no_role_or_whitelist")

    soft_hits = tuple(term for term in BLACKLIST_SOFT if _pattern(term).search(normalized))
    soft_hits += tuple(dict.fromkeys(companion_hits))
    junior = _JUNIOR.search(normalized) is not None
    fresh = _is_fresh(published_at, now)

    if whitelist_hits:
        score = WHITELIST_BONUS * len(whitelist_hits)
    else:
        score = CORE_ONLY_BONUS
    if junior:
        score += JUNIOR_BONUS
    if remote:
        score += REMOTE_BONUS
    if fresh:
        score += FRESH_BONUS
    score -= SOFT_PENALTY * len(soft_hits)

    return VacancyScore(
        score=score,
        whitelist_hits=whitelist_hits,
        soft_hits=soft_hits,
        junior=junior,
        remote=remote,
        fresh=fresh,
    )


def excluded_grade(title: str, grades: tuple[str, ...] = EXCLUDED_GRADES) -> str | None:
    normalized = _normalize(title)
    for grade in grades:
        if _grade_pattern(grade).search(normalized):
            return grade
    return None


def senior_penalty(title: str, penalty: int = PENALTY_SENIOR) -> int:
    """Legacy feedback signal; not a deduction from the vacancy score."""
    if penalty and _has_any(_normalize(title), SENIOR_WORDS):
        return penalty
    return 0


_LEVEL = re.compile(
    r"(?<![\w@.#])(?:senior|сеньор|синьор|сениор|lead|head|"
    r"ведущ(?:ий|его|ему|им|ая|ую|ей)|старш(?:ий|его|ему|им|ая|ую|ей))(?!\w)",
    re.I,
)
_TAG = re.compile(r"(?<!\w)#(senior|сеньор|синьор|сениор|lead|head)(?!\w)", re.I)
_LEVEL_LINE = re.compile(
    r"(?:(?:middle|мидл)\+?\s*[/–-]\s*)?(?:senior|сеньор|синьор|сениор|lead|head)\+?", re.I,
)
_LEADING_LEVEL = re.compile(
    r"^(?:грейд\s*:\s*|уровень\s*:\s*)?(?:(?:middle|мидл)\+?\s*[/–-]\s*)?"
    r"(senior|сеньор|синьор|сениор|lead|head)\+?(?=\s*(?:[.,;:|•]|$))",
    re.I,
)
_ROLE = re.compile(
    r"\b(?:developer|engineer|разработчик\w*|инженер\w*|программист\w*|backend|бэкенд|"
    r"full-?stack|аналитик\w*|analyst|designer|дизайнер\w*|руководител\w*|devops|sre|aqa|qa|"
    r"python|team\s+lead|head\s+of)\b", re.I,
)
# «ведущий/старший» is a level only right before the position: «ведущий Python-разработчик»,
# not «ведущая IT-компания ищет разработчика».
_ROLE_AFTER = re.compile(
    r"^[\s\-–]*(?:[\w+#.]+[\s\-–]+){0,2}?(?:разработчик\w*|инженер\w*|программист\w*|developer|engineer|"
    r"аналитик\w*|analyst|специалист\w*|архитектор\w*|backend|бэкенд|full-?stack|devops|qa|тестировщик\w*)",
    re.I,
)
_ARCHITECT = re.compile(r"(?<!\w)(?:архитектор\w*|architect)(?!\w)", re.I)
_YEAR_WORDS = {"пяти": 5, "шести": 6, "семи": 7, "восьми": 8, "десяти": 10}
_YEARS = re.compile(
    r"(?:(?:от|более|больше|не менее|минимум)\s+(\d{1,2}|пяти|шести|семи|восьми|десяти)\s*\+?"
    r"(?:\s*(?:до|-|–)\s*\d{1,2})?|"
    r"(?<![\d–-])(\d{1,2})\s*\+)\s*(?:-?х\s+)?(?:лет|года?|years?)(?!\w)",
    re.I,
)
_EXPERIENCE = re.compile(r"опыт|стаж|experience|коммерческ|python|разработк", re.I)


def experience_years(text: str) -> int:
    """Largest required experience in years, counted only on lines that talk about experience."""
    best = 0
    for line in text.splitlines():
        if not _EXPERIENCE.search(line):
            continue
        for match in _YEARS.finditer(line):
            raw = (match.group(1) or match.group(2)).casefold()
            best = max(best, _YEAR_WORDS.get(raw) or int(raw))
    return best


_INCIDENTAL = re.compile(
    r"плюс|желательно|актуально для|ментор|наставни|под руководством|вместе с|у нас|в команде|"
    r"работать с|опыт|на уровне|mentoring|report(?:s|ing)? to|nice to have|bonus", re.I,
)


def position_grade(title: str, description: str, grades: tuple[str, ...] = EXCLUDED_GRADES,
                   *, company: str = "", senior_min_years: int = SENIOR_MIN_YEARS) -> str | None:
    """Strict level from a job heading or metadata, not from incidental prose."""
    other = excluded_grade(title, tuple(g for g in grades if g not in ("lead", "head")))
    text = _normalize(f"{title}\n{description}")
    if text.count("📍") >= 3 or "дайджест" in text.casefold():
        return other
    if _ARCHITECT.search(_normalize(title)) or experience_years(text) >= senior_min_years:
        return "senior"
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    found = other
    for index, line in enumerate(lines):
        if company and line.casefold() == _normalize(company).strip().casefold():
            continue
        # Habr embeds grade tags at the end of a long, single-line description.
        matches = list(_TAG.finditer(line))
        if index < 12:
            # «Senior. Удалённо…» — the level opens the line as its own statement.
            matches.extend(_LEADING_LEVEL.finditer(line))
        if index < 12 and len(line) <= 120 and not _INCIDENTAL.search(line):
            role = _ROLE.search(line) or re.search(r"^(?:грейд|уровень|grade|level)\s*:", line, re.I)
            if role or _LEVEL_LINE.fullmatch(line) or (index == 0 and line.startswith("Требуется «")):
                matches.extend(_LEVEL.finditer(line))
        for match in matches:
            level = (match.group(1) if match.re.groups else match.group()).lstrip("#").casefold()
            if level.startswith(("ведущ", "старш")) and not _ROLE_AFTER.match(line[match.end():]):
                continue
            if level not in ("lead", "head"):
                return "senior"
            if level in grades:
                found = level
    return found


def _grade_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(_normalize(term))
    if re.search(r"[а-яА-Я]", term):
        return re.compile(rf"(?<![\w]){escaped}", re.IGNORECASE)
    return re.compile(rf"(?<![\w]){escaped}(?![\w])", re.IGNORECASE)


def _head(normalized: str) -> str:
    title, _, description = normalized.partition("\n")
    return f"{title}\n{description[:HEAD_CHARS]}"


def remote_kind(text: str) -> str | None:
    """«full» — fully remote work is offered, at least as an option («офис или удалённо»);
    «limited» — remote is mentioned only negated («без удалёнки»), partially («частично удалённо»)
    or for some days («удалённо по пятницам», «2 дня в офисе, остальные удалённо», hybrid in the same sentence);
    None — remote work is not mentioned.
    """
    normalized = _normalize(text)
    kind = None
    for match in _REMOTE.finditer(normalized):
        kind = "limited"
        before = normalized[max(0, match.start() - 30) : match.start()]
        if _REMOTE_NOT_FULL_BEFORE.search(before):
            continue
        if _REMOTE_FULL_BEFORE.search(before):
            return "full"
        start = max((m.end() for m in _CLAUSE_END.finditer(normalized, 0, match.start())), default=0)
        found_end = _CLAUSE_END.search(normalized, match.end())
        clause = normalized[start : found_end.start() if found_end else len(normalized)]
        if _SOME_DAYS.search(clause) or _HYBRID.search(clause):
            continue
        return "full"
    return kind


def full_remote(text: str) -> bool:
    return remote_kind(text) == "full"


def location_hit(text: str) -> str | None:
    """First BLACKLIST_LOCATION term in the text; LOCATION_STEMS match with any ending («офисе», «гибридный»)."""
    normalized = _normalize(text)
    for term in BLACKLIST_LOCATION:
        if term in LOCATION_STEMS:
            pattern = re.compile(rf"(?<![\w]){re.escape(_normalize(term))}\w*", re.IGNORECASE)
        else:
            pattern = _pattern(term)
        if pattern.search(normalized):
            return term
    return None


def _has_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(_pattern(term).search(text) for term in terms)


def _second_stack(term: str, title: str, head: str, python_at: int | None) -> bool:
    """«Python/React-разработчик»: in the title and in every head line the term comes after Python."""
    if python_at is None:
        return False
    in_title = [m.start() for m in _pattern(term).finditer(title)]
    if not in_title or min(in_title) < python_at:
        return False
    for line in head.splitlines():
        found = _pattern(term).search(line)
        if found is None:
            continue
        before = [m.start() for t in CORE_PYTHON for m in [_pattern(t).search(line)] if m]
        if not before or min(before) > found.start():
            return False
    return True


def _has_stem(text: str, stems: tuple[str, ...]) -> bool:
    return any(re.search(rf"(?<![\w]){re.escape(stem)}\w{{0,4}}(?![\w])", text, re.I) for stem in stems)


def _normalize(text: str) -> str:
    return text.replace("ё", "е").replace("Ё", "Е")


def _pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(_normalize(term))
    # «тестиров» — основа (тестировщик, тестирование): граница только слева.
    if _normalize(term) == "тестиров":
        return re.compile(rf"(?<![\w]){escaped}", re.IGNORECASE)
    return re.compile(rf"(?<![\w]){escaped}(?![\w])", re.IGNORECASE)


def _is_fresh(published_at: datetime | None, now: datetime | None) -> bool:
    if published_at is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    published = published_at
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    age = current - published
    return timedelta(0) <= age < FRESH_WINDOW
