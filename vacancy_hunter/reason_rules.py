"""Правила отбора, которые владелец включает из причин «мусора». Сеть и модели не используются.

Каждое правило — фраза из словаря ниже. Предлагаются только фразы, найденные в отмеченных
вакансиях, а действуют только принятые владельцем.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from vacancy_hunter.filter_and_score import experience_years

HEAD_CHARS = 300
SNIPPET_CHARS = 40

# Формулировки офиса и гибрида. Принятая фраза отсеивает вакансию, только если в тексте
# нет признака удалённой работы: «офис или удалённо» подходит, «только офис» — нет.
# Порядок — от конкретной фразы к общей: в предложение попадает первая найденная.
OFFICE_PHRASES: dict[str, str] = {
    "гибрид": r"гибрид\w*|hybrid\w*",
    "дни в офисе": (
        r"\d+\s*(?:-\s*\d+\s*)?(?:дн\w*|раз\w*)\s+в\s+(?:неделю\s+)?(?:в\s+)?офис\w*|"
        r"\d+\s*(?:-\s*\d+\s*)?days?\s+(?:a|per)\s+week\s+(?:in|at)\s+(?:the\s+)?office"
    ),
    "частично удалённо": r"частично\s+удален\w*|partially\s+remote|partly\s+remote",
    "выход в офис": r"(?:выход\w*|посещени\w*|присутстви\w*)\s+(?:в\s+)?офис\w*",
    "в офисе": r"(?:в|из)\s+офисе|работа\s+в\s+офисе|in\s+(?:the|our)\s+office",
    "офис": r"офис\w*|office\w*",
    "on-site": r"on-?site|on\s+site|in-?office",
    "релокация": r"релокац\w*|relocation",
}

# Признаки удалённой работы (текст уже с «е» вместо «ё»).
_REMOTE_MARKER = re.compile(
    r"(?<!\w)(?:удален\w*|remote\w*|work(?:ing)?\s+from\s+home|wfh|дистанционн\w*)",
    re.I,
)
# «не удалённо», «без удалёнки», «частично удалённо», «no remote» — это не удалённая работа.
_REMOTE_NEGATION = re.compile(r"(?:^|\W)(?:не|без|нет|частично|no|not|non|partially|partly)[\s-]+$", re.I)

# Признаки статьи, подборки или поста не от работодателя; ищутся в заголовке и начале текста.
NOT_VACANCY_PHRASES: dict[str, str] = {
    "дайджест": r"дайджест\w*|digest",
    "подборка": r"подборк\w*",
    "статья": r"стать(?:я|и|ю|ей)(?!\w)|#статья",
    "обзор": r"обзор\w*",
    "новости": r"новост\w*",
    "ищу работу": r"ищу\s+работу|#резюме|#ищу",
    "курс": r"курс(?:ы|ов|а)?(?!\w)",
    "вебинар": r"вебинар\w*",
    "митап": r"митап\w*|meetup",
    "конференция": r"конференци\w*",
    "хакатон": r"хакатон\w*",
    "розыгрыш": r"розыгрыш\w*",
    "гайд": r"гайд\w*",
    "подкаст": r"подкаст\w*",
    "вопросы на собеседовании": r"вопрос\w*\s+(?:на|с)\s+собеседовани\w*",
    "реклама": r"#реклама|на\s+правах\s+рекламы",
}

# Слова нежелательных сфер. Ищутся во всём тексте вакансии.
SPHERE_WORDS: dict[str, str] = {
    "казино": r"казино|casino",
    "ставки": r"ставк\w*\s+на\s+спорт|спортивн\w*\s+ставк\w*|беттинг\w*|betting|букмекер\w*|bookmak\w*",
    "гемблинг": r"г[еэ]мблинг\w*|gambling|i-?gaming",
    "покер": r"покер\w*|poker",
    "лотереи": r"лотере\w*|lottery",
    "форекс": r"форекс|forex",
    "микрозаймы": r"микрозайм\w*|мфо(?!\w)",
    "коллекторы": r"коллектор\w*",
    "adult": r"adult|эротик\w*|эскорт\w*",
    "арбитраж трафика": r"арбитраж\w*\s+трафик\w*",
    "нутра": r"нутра(?!\w)|nutra",
    "крипта": r"криптовалют\w*|crypto\w*|блокчейн\w*|blockchain|web3|defi",
    "трейдинг": r"трейдинг\w*|trading",
}

_DEGREE = re.compile(
    r"высш\w*\s+(?:[\w-]+\s+){0,2}?образовани\w*|"
    r"(?:bachelor|master)'?s?\s+degree|degree\s+in\s+(?:computer|cs|math)\w*|диплом\w*\s+(?:о\s+)?высш\w*",
    re.I,
)
_DEGREE_OPTIONAL = re.compile(
    r"желательн|будет\s+плюсом|плюсом|приветству|не\s+обязательн|необязательн|или\s+опыт|"
    r"preferred|nice\s+to\s+have|is\s+a\s+plus|or\s+equivalent",
    re.I,
)
_EXPERIENCE_LINE = re.compile(r"опыт|стаж|experience", re.I)


@dataclass(frozen=True)
class ReasonRules:
    office: tuple[str, ...] = ()
    experience_years: int = 0
    degree_required: bool = False
    not_vacancy: tuple[str, ...] = ()
    sphere: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.office or self.experience_years or self.degree_required or self.not_vacancy or self.sphere)


EMPTY_RULES = ReasonRules()

_COMPILED: dict[str, re.Pattern[str]] = {}


def _pattern(raw: str) -> re.Pattern[str]:
    compiled = _COMPILED.get(raw)
    if compiled is None:
        compiled = re.compile(rf"(?<!\w)(?:{raw})", re.I)
        _COMPILED[raw] = compiled
    return compiled


def normalize(text: str) -> str:
    return text.replace("ё", "е").replace("Ё", "Е")


def _snippet(text: str, match: re.Match[str]) -> str:
    start = max(0, match.start() - SNIPPET_CHARS)
    end = min(len(text), match.end() + SNIPPET_CHARS)
    return " ".join(text[start:end].split())


def phrase_hits(text: str, dictionary: dict[str, str]) -> dict[str, str]:
    """Label -> first snippet for every dictionary phrase found in the text."""
    normalized = normalize(text)
    found: dict[str, str] = {}
    for label, raw in dictionary.items():
        match = _pattern(raw).search(normalized)
        if match is not None:
            found[label] = _snippet(normalized, match)
    return found


def has_remote(text: str) -> bool:
    """True if the text offers remote work anywhere; negated mentions do not count."""
    normalized = normalize(text)
    for match in _REMOTE_MARKER.finditer(normalized):
        if not _REMOTE_NEGATION.search(normalized[max(0, match.start() - 20) : match.start()]):
            return True
    return False


def office_only_hits(text: str) -> dict[str, str]:
    """Office and hybrid phrases of a vacancy without any remote option; empty if remote is offered."""
    if has_remote(text):
        return {}
    return phrase_hits(text, OFFICE_PHRASES)


def head(title: str, description: str) -> str:
    return f"{title}\n{description[:HEAD_CHARS]}"


def degree_requirement(text: str) -> str | None:
    """Line where a university degree is required, not merely welcome."""
    for line in normalize(text).splitlines():
        match = _DEGREE.search(line)
        if match is not None and not _DEGREE_OPTIONAL.search(line):
            return " ".join(line.split())[:160]
    return None


def experience_requirements(text: str) -> list[tuple[int, str]]:
    """(years, line) for every line that asks for N years of experience."""
    found = []
    for line in normalize(text).splitlines():
        if not _EXPERIENCE_LINE.search(line):
            continue
        years = experience_years(line)
        if years:
            found.append((years, " ".join(line.split())[:160]))
    return found


def rule_hit(title: str, description: str, rules: ReasonRules) -> str | None:
    """Rejection reason for the first accepted rule that matches, else None."""
    if rules.is_empty():
        return None
    text = f"{title}\n{description}"
    normalized = normalize(text)
    if rules.office and not has_remote(normalized):
        for label in rules.office:
            raw = OFFICE_PHRASES.get(label)
            if raw and _pattern(raw).search(normalized):
                return f"location:{label}"
    if rules.experience_years and experience_years(normalized) >= rules.experience_years:
        return f"experience:{rules.experience_years}"
    if rules.degree_required and degree_requirement(text) is not None:
        return "education"
    beginning = normalize(head(title, description))
    for label in rules.not_vacancy:
        raw = NOT_VACANCY_PHRASES.get(label)
        if raw and _pattern(raw).search(beginning):
            return f"not_vacancy:{label}"
    for label in rules.sphere:
        raw = SPHERE_WORDS.get(label)
        if raw and _pattern(raw).search(normalized):
            return f"sphere:{label}"
    return None


def rules_from_rows(rows: list[dict]) -> ReasonRules:
    """Build rules from reason_rules table rows (kind, term); unknown terms are ignored."""
    office, not_vacancy, sphere = [], [], []
    years = 0
    degree = False
    for row in rows:
        kind, term = str(row["kind"]), str(row["term"])
        if kind == "office" and term in OFFICE_PHRASES:
            office.append(term)
        elif kind == "experience" and term.isdigit():
            value = int(term)
            years = value if not years else min(years, value)
        elif kind == "education" and term == "degree_required":
            degree = True
        elif kind == "not_vacancy" and term in NOT_VACANCY_PHRASES:
            not_vacancy.append(term)
        elif kind == "sphere" and term in SPHERE_WORDS:
            sphere.append(term)
    return ReasonRules(tuple(office), years, degree, tuple(not_vacancy), tuple(sphere))


def with_rule(rules: ReasonRules, kind: str, term: str) -> ReasonRules:
    """Rules after accepting one more (kind, term)."""
    if kind == "office":
        return ReasonRules(rules.office + (term,), rules.experience_years, rules.degree_required, rules.not_vacancy, rules.sphere)
    if kind == "experience":
        value = int(term) if not rules.experience_years else min(rules.experience_years, int(term))
        return ReasonRules(rules.office, value, rules.degree_required, rules.not_vacancy, rules.sphere)
    if kind == "education":
        return ReasonRules(rules.office, rules.experience_years, True, rules.not_vacancy, rules.sphere)
    if kind == "not_vacancy":
        return ReasonRules(rules.office, rules.experience_years, rules.degree_required, rules.not_vacancy + (term,), rules.sphere)
    if kind == "sphere":
        return ReasonRules(rules.office, rules.experience_years, rules.degree_required, rules.not_vacancy, rules.sphere + (term,))
    return rules
