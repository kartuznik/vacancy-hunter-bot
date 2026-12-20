from datetime import datetime, timezone

from vacancy_hunter.core import evaluate
from vacancy_hunter.database import SeenStore
from vacancy_hunter.feedback import effective_gates, reset_override, settings_command

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
BODY = "Python-разработчик (FastAPI, PostgreSQL). Удалённо. Зарплата 250 000 ₽.\nОпыт коммерческой разработки от 4 лет"


def _item() -> dict:
    return {
        "source": "telegram", "url": "https://t.me/job_python/7", "title": "Python-разработчик",
        "description": BODY, "company": "Acme", "salary": "250 000 ₽",
    }


def test_default_threshold_is_five(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    assert effective_gates(store).senior_min_years == 5
    text = settings_command(store, "")
    assert "senior_years = 5 (config.py)" in text


def test_threshold_change_applies_to_filter_and_resets(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    reasons: list[str] = []
    evaluate(_item(), gates=effective_gates(store), rejection_reasons=reasons)
    assert "grade:senior" not in reasons

    assert settings_command(store, "senior_years 4", now=NOW) == "senior_years: 5 → 4. Действует со следующего поиска."
    assert effective_gates(store).senior_min_years == 4
    assert "(подмена)" in settings_command(store, "")
    reasons = []
    assert evaluate(_item(), gates=effective_gates(store), rejection_reasons=reasons)[0] == "reject"
    assert reasons == ["grade:senior"]

    assert "config.py: 5" in settings_command(store, "senior_years reset")
    assert effective_gates(store).senior_min_years == 5


def test_bad_values_are_refused(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    assert "вне допустимых границ" in settings_command(store, "senior_years 1")
    assert "вне допустимых границ" in settings_command(store, "senior_years 40")
    assert "целое число" in settings_command(store, "senior_years пять")
    assert "Неизвестная настройка" in settings_command(store, "salary 1")
    assert effective_gates(store).senior_min_years == 5


def test_override_reset_knows_the_new_key(tmp_path):
    store = SeenStore(tmp_path / "s.db")
    settings_command(store, "senior_years 7", now=NOW)
    assert reset_override(store, "senior_min_years").startswith("SENIOR_MIN_YEARS")
    assert effective_gates(store).senior_min_years == 5
