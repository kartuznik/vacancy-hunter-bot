"""Кнопки причин «мусора»: группы, выбор нескольких, предложения после 3 отметок. Без сети."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import (
    MULTI_REASON_PREFIX,
    REASON_BUTTONS,
    REASON_LAYOUT,
    REASON_ORDER,
    card_actions_keyboard,
    mask_codes,
    multi_reason_keyboard,
    multi_reason_reply,
    reason_mask,
    reason_reply,
)
from vacancy_hunter import panels
from vacancy_hunter.core import evaluate
from vacancy_hunter.database import SeenStore, content_hash
from vacancy_hunter.feedback import REASONS, effective_gates, feedback_report
from vacancy_hunter.reason_feedback import (
    accept_reason_suggestion,
    decline_reason_suggestion,
    reason_views,
    refresh_reason_suggestions,
    remove_reason_rule,
)
from vacancy_hunter.reason_rules import (
    EMPTY_RULES,
    OFFICE_PHRASES,
    ReasonRules,
    degree_requirement,
    has_remote,
    rule_hit,
)
from vacancy_hunter.report import HASH_PREFIX_CHARS

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
GOOD = "Python-разработчик удаленно, fastapi, django."
ON_SITE = "Python-разработчик, fastapi, django."


def _store(tmp_path: Path) -> SeenStore:
    return SeenStore(tmp_path / "seen.db")


def _card(url: str, description: str = GOOD, **extra) -> dict:
    item = {
        "source": "habr",
        "source_type": "habr",
        "channel_name": "",
        "company": "",
        "url": url,
        "title": "Python Developer",
        "description": description,
        "salary": "от 150 000 ₽",
        "published_at": NOW,
        "score": 80,
        "matched_whitelist_words": ["fastapi"],
    }
    item.update(extra)
    return item


def _prefix(url: str) -> str:
    return content_hash("habr", url)[:HASH_PREFIX_CHARS]


def _mark(store: SeenStore, url: str, codes: list[str], description: str = GOOD, **extra) -> list[dict]:
    """Taps the reasons and «Готово»; returns suggestions created by that tap."""
    store.remember_card(_card(url, description, **extra), None)
    store.set_label(content_hash("habr", url), "junk")
    reply, keyboard, created = multi_reason_reply(f"ok:{reason_mask(codes):x}:{_prefix(url)}", store)
    assert reply.startswith("Причины сохранены"), reply
    assert keyboard is not None
    return created


def _pending(store: SeenStore) -> set[tuple[str, str]]:
    return {(str(row["kind"]), str(row["term"])) for row in store.pending_reason_suggestions()}


def _relevant(store: SeenStore, url: str, description: str = GOOD, **extra) -> None:
    store.remember_card(_card(url, description, **extra), None)
    store.add_feedback_event(
        content_hash=content_hash("habr", url), verdict="relevant", reason=None, source="habr",
        channel_name="", company=str(extra.get("company") or ""), salary_ceiling=None,
        title="Python Developer", created_at=NOW.isoformat(),
    )


def _reject_reason(item: dict, store: SeenStore) -> str | None:
    reasons: list[str] = []
    verdict, _ = evaluate(item, [], effective_gates(store), rejection_reasons=reasons)
    return reasons[0] if verdict == "reject" and reasons else None


def _texts(keyboard) -> list[list[str]]:
    return [[button.text for button in row] for row in keyboard.inline_keyboard]


def test_new_reasons_exist_and_grouped_in_order():
    for code, name in {"e": "недостаточно опыта", "r": "не удалёнка", "v": "не вакансия",
                       "x": "подозрительная вакансия", "h": "требуется высшее образование",
                       "f": "нежелательная сфера"}.items():
        assert REASONS[code] == name
    rows = _texts(multi_reason_keyboard("a" * HASH_PREFIX_CHARS, 0))
    assert rows == [
        ["🎓 Не тот грейд", "📉 Мало опыта"],
        ["🏠 Не удалёнка", "🚫 Не та сфера"],
        ["💸 Низкая ЗП", "🔁 Дубль"],
        ["🧰 Не мой стек", "📰 Не вакансия"],
        ["🏫 Нужно высшее", "🤐 Без причины"],
        ["🏢 Спам-компания"],
        ["⚠️ Подозрительно"],
        ["✔️ Готово"],
        ["↩️ Отменить оценку"],
    ]
    assert set(REASON_BUTTONS) == set(REASON_ORDER) == set(REASONS)


def test_every_reason_row_is_at_most_two_and_fits_width():
    from vacancy_hunter.keyboard_layout import check_rows

    rows = [[REASON_BUTTONS[code] for code in line] for line in REASON_LAYOUT]
    assert check_rows(rows) == []
    assert all(len(line) <= 2 for line in REASON_LAYOUT)
    assert sorted(code for line in REASON_LAYOUT for code in line) == sorted(REASON_ORDER)


def test_callback_data_fits_telegram_limit():
    keyboard = multi_reason_keyboard("f" * HASH_PREFIX_CHARS, reason_mask(REASON_ORDER))
    for row in keyboard.inline_keyboard:
        for button in row:
            assert button.callback_data.startswith(MULTI_REASON_PREFIX)
            assert len(button.callback_data.encode()) <= 64


def test_toggle_marks_and_unmarks():
    prefix = "a" * HASH_PREFIX_CHARS
    text, keyboard, _ = multi_reason_reply(f"t:0:r:{prefix}", None)
    assert text == "Не удалёнка: отмечено"
    assert "✅ Не удалёнка" in [t for row in _texts(keyboard) for t in row]
    assert "✔️ Готово (1)" in [t for row in _texts(keyboard) for t in row]
    mask = reason_mask(["r"])
    text, keyboard, _ = multi_reason_reply(f"t:{mask:x}:h:{prefix}", None)
    flat = [t for row in _texts(keyboard) for t in row]
    assert "✅ Нужно высшее" in flat and "✅ Не удалёнка" in flat
    text, keyboard, _ = multi_reason_reply(f"t:{mask:x}:r:{prefix}", None)
    assert text == "Не удалёнка: снято"
    assert "🏠 Не удалёнка" in [t for row in _texts(keyboard) for t in row]
    assert multi_reason_reply(f"ok:0:{prefix}", None)[0] == "Выберите хотя бы одну причину."
    assert mask_codes(reason_mask(["n", "g"])) == ["g", "n"]


def test_done_saves_all_reasons_and_restores_card_buttons(tmp_path):
    store = _store(tmp_path)
    url = "https://habr.com/vacancies/1"
    store.remember_card(_card(url), None)
    reply, _, _ = multi_reason_reply(f"ok:{reason_mask(['r', 'h', 'g']):x}:{_prefix(url)}", store)
    assert reply == "Причины сохранены: не тот грейд, не удалёнка, требуется высшее образование."
    assert store.feedback_recent(10)[0]["reasons"] == ["g", "r", "h"]
    _, keyboard, _ = multi_reason_reply(f"ok:{reason_mask(['r']):x}:{_prefix(url)}", store)
    assert _texts(keyboard) == _texts(card_actions_keyboard(_prefix(url)))
    events = store.feedback_recent(10)
    assert len(events) == 1
    assert events[0]["reasons"] == ["r"]
    assert events[0]["reason"] == "g"


def test_without_reason_is_dropped_when_others_chosen(tmp_path):
    store = _store(tmp_path)
    url = "https://habr.com/vacancies/1"
    store.remember_card(_card(url), None)
    reply, _, _ = multi_reason_reply(f"ok:{reason_mask(['n', 'v']):x}:{_prefix(url)}", store)
    assert reply == "Причины сохранены: не вакансия."


def test_legacy_single_reason_marks_still_count(tmp_path):
    store = _store(tmp_path)
    url = "https://habr.com/vacancies/1"
    store.remember_card(_card(url), None)
    store.set_label(content_hash("habr", url), "junk")
    assert reason_reply(f"g:{_prefix(url)}", store)[0] == "Причина сохранена: не тот грейд."
    event = store.feedback_recent(10)[0]
    assert event["reason"] == "g" and event["reasons"] == ["g"]
    _mark(store, "https://habr.com/vacancies/2", ["g", "e"])
    report = feedback_report(store, now=NOW)
    assert "• не тот грейд — 2" in report
    assert "• недостаточно опыта — 1" in report


def _mark_many(store: SeenStore, codes: list[str], description: str = GOOD, *, start: int = 1,
               count: int = 3, **extra) -> list[dict]:
    created: list[dict] = []
    for index in range(start, start + count):
        created += _mark(store, f"https://habr.com/vacancies/{index}", codes, description, **extra)
    return created


def test_no_proposal_before_three_marks(tmp_path):
    store = _store(tmp_path)
    office = ON_SITE + " Нужна релокация в Белград."
    assert _mark_many(store, ["r"], office, count=2) == []
    assert refresh_reason_suggestions(store, now=NOW) == []
    assert _pending(store) == set()
    created = _mark(store, "https://habr.com/vacancies/3", ["r"], office)
    assert [(item["kind"], item["term"]) for item in created] == [("office", "релокация")]


def test_office_proposal_shows_phrases_and_forecast(tmp_path):
    store = _store(tmp_path)
    office = ON_SITE + " Нужна релокация в Белград."
    created = _mark_many(store, ["r"], office)
    assert created[0]["junk"] == 3 and created[0]["relevant"] == 0
    _relevant(store, "https://habr.com/vacancies/9", office)
    view = reason_views(store)[0]["text"]
    assert "отсеивать вакансии с формулировкой «релокация»" in view
    assert "Нужна релокация" in view
    assert "Отметок «не удалёнка»: 3." in view
    assert "Затронет прошлые оценки: мусор 3, релевантно 1." in view


def test_proposal_applies_only_after_accept(tmp_path):
    store = _store(tmp_path)
    office = ON_SITE + " Нужна релокация в Белград."
    created = _mark_many(store, ["r"], office)
    fresh = _card("https://habr.com/vacancies/50", office)
    assert evaluate(fresh, [], effective_gates(store))[0] != "reject"
    assert accept_reason_suggestion(store, created[0]["id"], now=NOW).startswith("Применено")
    assert _reject_reason(fresh, store) == "location:релокация"
    assert "не удалёнка — «релокация»" in panels.filters_reply(store, "rules", NOW).text
    assert accept_reason_suggestion(store, created[0]["id"], now=NOW) == "Предложение уже обработано."
    assert remove_reason_rule(store, 1, now=NOW).startswith("Правило убрано")
    assert evaluate(fresh, [], effective_gates(store))[0] != "reject"


def test_declined_proposal_never_returns(tmp_path):
    store = _store(tmp_path)
    office = ON_SITE + " Нужна релокация в Белград."
    created = _mark_many(store, ["r"], office)
    assert decline_reason_suggestion(store, created[0]["id"], now=NOW) == "Предложение отклонено и больше не появится."
    assert _mark_many(store, ["r"], office, start=4, count=8) == []
    assert refresh_reason_suggestions(store, now=NOW) == []
    assert reason_views(store) == []
    assert evaluate(_card("https://habr.com/vacancies/50", office), [], effective_gates(store))[0] != "reject"


def test_experience_proposal_below_senior_threshold(tmp_path):
    store = _store(tmp_path)
    text = GOOD + "\nТребования: опыт коммерческой разработки от 3 лет."
    created = _mark_many(store, ["e"], text)
    assert [(item["kind"], item["term"]) for item in created] == [("experience", "3")]
    view = reason_views(store)[0]["text"]
    assert "опыт от 3 лет и больше" in view and "опыт коммерческой разработки от 3 лет" in view


def test_education_proposal_ignores_optional_degree(tmp_path):
    store = _store(tmp_path)
    required = GOOD + "\nОбязательно высшее техническое образование."
    created = _mark_many(store, ["h"], required)
    assert [(item["kind"], item["term"]) for item in created] == [("education", "degree_required")]
    accept_reason_suggestion(store, created[0]["id"], now=NOW)
    optional = _card("https://habr.com/vacancies/60", GOOD + "\nВысшее образование будет плюсом.")
    assert evaluate(optional, [], effective_gates(store))[0] != "reject"
    assert _reject_reason(_card("https://habr.com/vacancies/61", required), store) == "education"


def test_not_vacancy_and_sphere_proposals(tmp_path):
    store = _store(tmp_path)
    digest = "Дайджест вакансий недели. " + GOOD
    created = _mark_many(store, ["v"], digest)
    assert [(item["kind"], item["term"]) for item in created] == [("not_vacancy", "дайджест")]
    casino = GOOD + " Онлайн-казино, продукт для игроков."
    created = _mark_many(store, ["f"], casino, start=4)
    assert [(item["kind"], item["term"]) for item in created] == [("sphere", "казино")]


def test_multi_reason_mark_counts_for_each_reason(tmp_path):
    store = _store(tmp_path)
    text = ON_SITE + " Нужна релокация в Белград. Обязательно высшее образование."
    created = _mark_many(store, ["r", "h"], text)
    assert {(item["kind"], item["term"]) for item in created} == {
        ("office", "релокация"),
        ("education", "degree_required"),
    }


def test_suspicious_company_proposal_excludes_company_not_channel(tmp_path):
    store = _store(tmp_path)
    created = _mark_many(store, ["x"], company="Shady Corp")
    assert [(item["kind"], item["term"]) for item in created] == [("company", "Shady Corp")]
    text = reason_views(store)[0]["text"]
    assert "исключить компанию «Shady Corp»" in text and "/filters channel" in text
    accept_reason_suggestion(store, created[0]["id"], now=NOW)
    assert store.blacklist_patterns() == ["company:Shady Corp"]


def test_company_with_positive_vote_is_not_proposed(tmp_path):
    store = _store(tmp_path)
    _relevant(store, "https://habr.com/vacancies/9", company="Good Corp")
    assert _mark_many(store, ["x"], company="Good Corp") == []
    assert refresh_reason_suggestions(store, now=NOW) == []


def test_rule_hit_kinds():
    assert rule_hit("Python", GOOD, EMPTY_RULES) is None
    rules = ReasonRules(office=("гибрид",), experience_years=3, degree_required=True,
                        not_vacancy=("дайджест",), sphere=("казино",))
    assert rule_hit("Python", ON_SITE + " Гибрид или полностью удалённо", rules) is None
    assert rule_hit("Python", ON_SITE + " Гибрид, удалённо по пятницам", rules) == "location:гибрид"
    assert rule_hit("Python", ON_SITE + " Гибрид", rules) == "location:гибрид"
    assert rule_hit("Python", GOOD + "\nОпыт от 5 лет", rules) == "experience:3"
    assert rule_hit("Python", GOOD + "\nОпыт от 1 года", rules) is None
    assert rule_hit("Дайджест", GOOD, rules) == "not_vacancy:дайджест"
    assert rule_hit("Python", GOOD + " Онлайн-казино", rules) == "sphere:казино"
    assert rule_hit("Python", GOOD + "\nПолная ставка", ReasonRules(sphere=("ставки",))) is None
    assert degree_requirement("Высшее образование обязательно") is not None
    assert degree_requirement("Высшее образование желательно") is None


OFFICE_RULES = ReasonRules(office=("гибрид", "в офисе", "офис", "on-site"))


def test_office_or_remote_wording_is_kept():
    for text in (
        "Работа в офисе или удалённо",
        "Работа в офисе или удаленно",
        "Офис или удалёнка на выбор",
        "Office or remote",
        "Hybrid or fully remote",
        "On-site in Berlin, remotely possible",
        "Офис в Москве, можно work from home",
        "Возможна полностью удалённая работа",
        "Удалённая работа, офис по желанию",
    ):
        assert has_remote(text), text
        assert rule_hit("Python Developer", text, OFFICE_RULES) is None, text


def test_office_or_hybrid_only_is_rejected_when_rule_accepted():
    cases = {
        "Работа в офисе": "location:в офисе",
        "Office": "location:офис",
        "Гибридный формат": "location:гибрид",
        "Hybrid": "location:гибрид",
        "Onsite only": "location:on-site",
        "In-office, Berlin": "location:офис",
        "Гибрид, частично удалённо": "location:гибрид",
        "Офис, без удалёнки": "location:офис",
        "Офис, не удаленно": "location:офис",
        "Гибрид, удалённо по пятницам": "location:гибрид",
        "Офис, WFH по пятницам": "location:офис",
        "2 дня в офисе, остальные удалённо": "location:в офисе",
        "Hybrid, remote on Fridays": "location:гибрид",
    }
    for text, reason in cases.items():
        assert not has_remote(text), text
        assert rule_hit("Python Developer", text, OFFICE_RULES) == reason, text
    assert rule_hit("Python Developer", "Работа в офисе", EMPTY_RULES) is None


def test_office_phrases_cover_russian_and_english_variants():
    from vacancy_hunter.reason_rules import phrase_hits

    assert "офис или удалёнка" not in OFFICE_PHRASES
    for word in ("офис", "office", "гибрид", "hybrid", "on-site", "onsite", "in-office"):
        assert phrase_hits(f"Формат: {word}", OFFICE_PHRASES), word


def test_office_proposal_ignores_cards_with_remote_option(tmp_path):
    store = _store(tmp_path)
    assert _mark_many(store, ["r"], ON_SITE + " Работа в офисе или удалённо.") == []
    assert refresh_reason_suggestions(store, now=NOW) == []


def test_accepted_office_or_remote_rule_is_retired(tmp_path):
    store = _store(tmp_path)
    suggestion_id = store.insert_reason_suggestion(
        reason="r", kind="office", term="офис или удалёнка", payload="{}", evidence="[]", created_at=NOW.isoformat()
    )
    store.add_reason_rule("office", "офис или удалёнка", suggestion_id, NOW.isoformat())
    store.set_reason_suggestion_status(suggestion_id, "accepted", NOW.isoformat())
    reopened = SeenStore(store.path)
    assert reopened.reason_rule_rows() == []
    assert reopened.reason_suggestion(suggestion_id)["status"] == "reverted"
    assert effective_gates(reopened).reason_rules.office == ()
