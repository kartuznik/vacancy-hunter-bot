"""Предложения из новых причин «мусора»: после REASON_VOTES отметок одной причины.

Каждое предложение — одна фраза (или компания) с прогнозом по прошлым оценкам. Правило
действует только после «✅ Применить»; отклонённая фраза больше не предлагается.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from vacancy_hunter.core import GateSettings
from vacancy_hunter.database import SeenStore
from vacancy_hunter.feedback import (
    REASONS,
    _already_blocked,
    _votes,
    archive_item,
    effective_gates,
    forecast_line,
    has_reason,
    pattern_allowed,
    vote_forecast,
)
from vacancy_hunter.reason_rules import (
    NOT_VACANCY_PHRASES,
    SPHERE_WORDS,
    degree_requirement,
    experience_requirements,
    head,
    office_only_hits,
    phrase_hits,
    with_rule,
)

logger = logging.getLogger(__name__)

REASON_VOTES = 3
MAX_NEW_PER_REASON = 5
MAX_EXAMPLES = 3
# Причина -> вид правила, которое она предлагает.
REASON_KINDS = {"r": "office", "e": "experience", "h": "education", "v": "not_vacancy", "x": "company", "f": "sphere"}
KIND_REASON = {kind: code for code, kind in REASON_KINDS.items()}


def refresh_reason_suggestions(store: SeenStore, *, now: datetime | None = None) -> list[dict]:
    """Creates suggestions for reasons with at least REASON_VOTES marks; returns the new ones."""
    moment = now or datetime.now(timezone.utc)
    votes = _votes(store, moment)
    gates = effective_gates(store)
    patterns = store.blacklist_patterns()
    created: list[dict] = []
    for code, kind in REASON_KINDS.items():
        marked = [event for event in votes if has_reason(event, code)]
        if len(marked) < REASON_VOTES:
            continue
        positive_companies = {
            " ".join(str(event.get("company") or "").casefold().split())
            for event in votes
            if event["verdict"] in {"relevant", "favorite"}
        }
        added = 0
        for term, payload, evidence in _candidates(store, kind, marked, gates, positive_companies):
            if added >= MAX_NEW_PER_REASON:
                break
            statuses = store.reason_suggestion_statuses(kind, term)
            if statuses & {"declined", "accepted"} or _applied(kind, term, gates, patterns):
                continue
            payload_text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            evidence_text = json.dumps(evidence)
            pending = [row for row in store.pending_reason_suggestions() if row["kind"] == kind and row["term"] == term]
            if pending:
                store.update_reason_suggestion(int(pending[0]["id"]), payload=payload_text, evidence=evidence_text)
                continue
            changed_gates, changed_patterns = apply_to(gates, patterns, kind, term)
            junk, relevant = vote_forecast(store, changed_gates, changed_patterns)
            if junk == 0:
                continue
            suggestion_id = store.insert_reason_suggestion(
                reason=code, kind=kind, term=term, payload=payload_text, evidence=evidence_text,
                created_at=moment.isoformat(),
            )
            logger.info("Новое предложение по причине %s: %s=%s id=%s", code, kind, term, suggestion_id)
            created.append({"id": suggestion_id, "kind": kind, "term": term, "payload": payload,
                            "evidence": evidence, "junk": junk, "relevant": relevant})
            added += 1
    return created


def reason_views(store: SeenStore) -> list[dict]:
    """Pending suggestions with a fresh forecast, for /suggestions and after «Готово»."""
    gates = effective_gates(store)
    patterns = store.blacklist_patterns()
    views = []
    for row in store.pending_reason_suggestions():
        kind, term = str(row["kind"]), str(row["term"])
        payload = json.loads(row["payload"])
        evidence = json.loads(row["evidence"])
        junk, relevant = vote_forecast(store, *apply_to(gates, patterns, kind, term))
        views.append({"id": int(row["id"]), "text": suggestion_text(kind, term, payload, len(evidence), junk, relevant)})
    return views


def suggestion_text(kind: str, term: str, payload: dict, marks: int, junk: int, relevant: int) -> str:
    reason = REASONS[KIND_REASON[kind]]
    examples = [str(item) for item in payload.get("examples", [])][:MAX_EXAMPLES]
    if kind == "office":
        lines = [f"«{reason}»: отсеивать вакансии с формулировкой «{term}», если удалённая работа не предлагается.",
                 "Вакансия с офисом и удалёнкой (например, «офис или удалённо», «office or remote») остаётся. "
                 "Пропущенные формулировки из отмеченных вакансий:"]
    elif kind == "experience":
        lines = [f"«{reason}»: отсеивать вакансии, где требуется опыт от {term} лет и больше.",
                 "Требования к опыту из отмеченных вакансий:"]
    elif kind == "education":
        lines = [f"«{reason}»: отсеивать вакансии, где высшее образование обязательно.",
                 "Если написано «желательно» или «будет плюсом», вакансия остаётся. Примеры:"]
    elif kind == "not_vacancy":
        lines = [f"«{reason}»: отсеивать посты, где в начале есть «{term}» (статьи, подборки, посты не от работодателя).",
                 "Примеры:"]
    elif kind == "company":
        lines = [f"«{reason}»: исключить компанию «{term}».",
                 "Канал исключается отдельной командой /exclude_channel."]
        examples = [str(item) for item in payload.get("titles", [])][:MAX_EXAMPLES]
    else:
        lines = [f"«{reason}»: добавить «{term}» в список исключений.", "Где встретилось:"]
    lines.extend(f"• {example}" for example in examples)
    lines.append(f"Отметок «{reason}»: {marks}.")
    lines.append(forecast_line(junk, relevant))
    return "\n".join(lines)


def accept_reason_suggestion(store: SeenStore, suggestion_id: int, *, now: datetime | None = None) -> str:
    row = store.reason_suggestion(suggestion_id)
    if row is None:
        return "Предложение не найдено."
    if row["status"] != "pending":
        return "Предложение уже обработано."
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    kind, term = str(row["kind"]), str(row["term"])
    if kind == "company":
        status = store.blacklist_add(f"company:{term}")
        store.set_reason_suggestion_status(suggestion_id, "accepted", stamp)
        if status == "exists":
            return f"Компания «{term}» уже исключена. Предложение закрыто."
        return f"Применено: компания «{term}» исключена. Отмена: /blacklist remove company:{term}"
    store.add_reason_rule(kind, term, suggestion_id, stamp)
    store.set_reason_suggestion_status(suggestion_id, "accepted", stamp)
    return f"Применено: {rule_label(kind, term)}. Действует со следующего поиска. Список: /reason_rules"


def decline_reason_suggestion(store: SeenStore, suggestion_id: int, *, now: datetime | None = None) -> str:
    row = store.reason_suggestion(suggestion_id)
    if row is None:
        return "Предложение не найдено."
    if row["status"] != "pending":
        return "Предложение уже обработано."
    store.set_reason_suggestion_status(suggestion_id, "declined", (now or datetime.now(timezone.utc)).isoformat())
    return "Предложение отклонено и больше не появится."


def rule_label(kind: str, term: str) -> str:
    if kind == "office":
        return f"не удалёнка — «{term}»"
    if kind == "experience":
        return f"опыт от {term} лет"
    if kind == "education":
        return "обязательное высшее образование"
    if kind == "not_vacancy":
        return f"не вакансия — «{term}»"
    if kind == "sphere":
        return f"сфера — «{term}»"
    if kind == "company":
        return f"исключить компанию «{term}»"
    return f"{kind}: {term}"


def reason_rules_command(store: SeenStore, argument: str, *, now: datetime | None = None) -> str:
    """/reason_rules: list accepted rules; «/reason_rules remove N» removes the N-th one."""
    rows = store.reason_rule_rows()
    parts = argument.split()
    if parts and parts[0].casefold() == "remove":
        if len(parts) != 2 or not parts[1].isdigit() or not 1 <= int(parts[1]) <= len(rows):
            return "Формат: /reason_rules remove N, где N — номер из /reason_rules."
        row = rows[int(parts[1]) - 1]
        store.delete_reason_rule(str(row["kind"]), str(row["term"]))
        if row["suggestion_id"]:
            store.set_reason_suggestion_status(
                int(row["suggestion_id"]), "reverted", (now or datetime.now(timezone.utc)).isoformat()
            )
        return f"Правило убрано: {rule_label(str(row['kind']), str(row['term']))}."
    if not rows:
        return "Правил из причин «мусора» нет."
    lines = ["Правила из причин «мусора»:"]
    lines.extend(f"{index}. {rule_label(str(row['kind']), str(row['term']))}" for index, row in enumerate(rows, 1))
    lines.append("Убрать: /reason_rules remove N")
    return "\n".join(lines)


def apply_to(gates: GateSettings, patterns: list[str], kind: str, term: str) -> tuple[GateSettings, list[str]]:
    if kind == "company":
        return gates, [*patterns, f"company:{term}"]
    return gates._replace(reason_rules=with_rule(gates.reason_rules, kind, term)), list(patterns)


def _applied(kind: str, term: str, gates: GateSettings, patterns: list[str]) -> bool:
    rules = gates.reason_rules
    if kind == "office":
        return term in rules.office
    if kind == "not_vacancy":
        return term in rules.not_vacancy
    if kind == "sphere":
        return term in rules.sphere
    if kind == "experience":
        return bool(rules.experience_years) and rules.experience_years <= int(term)
    if kind == "education":
        return rules.degree_required
    return _already_blocked(f"company:{term}", patterns)


def _candidates(
    store: SeenStore, kind: str, marked: list[dict], gates: GateSettings, positive_companies: set[str]
) -> list[tuple[str, dict, list[int]]]:
    """(term, payload, evidence event ids) found in the marked cards, most frequent first."""
    found: dict[str, dict] = {}

    def add(term: str, event_id: int, example: str) -> None:
        entry = found.setdefault(term, {"examples": [], "evidence": []})
        if event_id not in entry["evidence"]:
            entry["evidence"].append(event_id)
        if example and example not in entry["examples"] and len(entry["examples"]) < MAX_EXAMPLES:
            entry["examples"].append(example)

    experience: list[tuple[int, int, str]] = []
    for event in marked:
        card = store.card_snapshot(str(event["content_hash"]))
        item = archive_item(card) if card else {"title": str(event.get("title") or ""), "description": "",
                                                 "company": str(event.get("company") or "")}
        title, description = item["title"], item["description"]
        text = f"{title}\n{description}"
        event_id = int(event["id"])
        if kind in {"office", "not_vacancy", "sphere"}:
            # Словари упорядочены от конкретной фразы к общей: с карточки берётся первая.
            if kind == "office":
                hits = office_only_hits(text)
            elif kind == "not_vacancy":
                hits = phrase_hits(head(title, description), NOT_VACANCY_PHRASES)
            else:
                hits = phrase_hits(text, SPHERE_WORDS)
            for label, snippet in list(hits.items())[:1]:
                add(label, event_id, snippet)
        elif kind == "education":
            line = degree_requirement(text)
            if line:
                add("degree_required", event_id, line)
        elif kind == "experience":
            for years, line in experience_requirements(text):
                experience.append((years, event_id, line))
        elif kind == "company":
            name = " ".join(str(item.get("company") or event.get("company") or "").split())
            if name and pattern_allowed(name) and name.casefold() not in positive_companies:
                add(name, event_id, "")
                titles = found[name].setdefault("titles", [])
                if title and title not in titles:
                    titles.append(" ".join(title.split())[:120])
    if kind == "experience" and experience:
        years = min(value for value, _, _ in experience)
        if 1 <= years < gates.senior_min_years:
            for value, event_id, line in experience:
                add(str(years), event_id, line)
    result = []
    for term, entry in sorted(found.items(), key=lambda pair: -len(pair[1]["evidence"])):
        payload = {"examples": entry["examples"]}
        if "titles" in entry:
            payload["titles"] = entry["titles"]
        result.append((term, payload, entry["evidence"]))
    return result
