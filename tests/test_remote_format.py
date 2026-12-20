"""Формат работы в основном фильтре: офис и гибрид отсеиваются, вариант полностью удалённой работы — нет."""

import pytest

from vacancy_hunter.filter_and_score import full_remote, location_hit, remote_kind, score_text

BASE = "Python-разработчик, fastapi, django. "


def _reasons(text: str) -> list[str]:
    reasons: list[str] = []
    score_text(BASE + text, rejection_reasons=reasons)
    return reasons


SOME_DAYS_OR_PARTLY = (
    "Гибрид, удалённо по пятницам",
    "Офис, WFH по пятницам",
    "2 дня в офисе, остальные удалённо",
    "Hybrid, remote on Fridays",
    "Гибрид, частично удалённо",
    "Офис, удалённо 2 дня в неделю",
    "Hybrid: 3 days a week in the office, the rest remote",
    "Частично удалённо",
    "Partly remote",
)

FULL_REMOTE_OPTION = (
    "Работа в офисе или удалённо",
    "Office or remote",
    "Hybrid or fully remote",
    "Офис в Москве, можно work from home",
    "Возможна полностью удалённая работа",
    "Офис или удалёнка на выбор",
    "Удалённая работа, офис по желанию",
    "Remote. Офис в Белграде для желающих",
)

NEGATED = (
    "Офис, без удалёнки",
    "Офис, не удалённо",
    "Гибрид, частично удалённо",
    "Office, no remote",
    "Office, partly remote",
    "Без удалёнки",
)


@pytest.mark.parametrize("text", SOME_DAYS_OR_PARTLY)
def test_some_days_or_partly_remote_is_rejected(text):
    assert not full_remote(text)
    assert _reasons(text) == ["location"]


@pytest.mark.parametrize("text", FULL_REMOTE_OPTION)
def test_full_remote_option_is_kept(text):
    assert full_remote(text)
    assert _reasons(text) == []
    assert score_text(BASE + text).remote is True


@pytest.mark.parametrize("text", NEGATED)
def test_negated_remote_does_not_count_as_remote(text):
    assert remote_kind(text) == "limited"
    assert _reasons(text) == ["location"]


@pytest.mark.parametrize(
    "text",
    ("Office", "Hybrid", "On-site", "Onsite", "In-office", "Работа в офисе", "Офиса в центре",
     "Гибридный формат", "Гибридная работа", "Формат: офис", "Москва", "Санкт-Петербург"),
)
def test_location_words_in_english_and_any_russian_ending(text):
    assert location_hit(text) is not None
    assert _reasons(text) == ["location"]


def test_cities_still_need_whole_word_and_pass_with_remote():
    assert location_hit("Москвариум") is None
    assert location_hit("Officer") is None
    assert _reasons("Москва, удалённо") == []
    assert _reasons("Санкт-Петербург или удалённо") == []


def test_remote_not_mentioned_and_unrelated_weekly_events():
    assert remote_kind("Python, fastapi") is None
    assert _reasons("Remote-first команда, созвоны 2 раза в неделю") == []
    assert _reasons("Удалённая работа, ретро раз в неделю") == []
