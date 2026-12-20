from __future__ import annotations

import pytest

from vacancy_hunter import core
from vacancy_hunter.database import SeenStore
from vacancy_hunter.filter_and_score import position_grade


@pytest.mark.parametrize(("title", "text", "expected"), [
    ("GO Digital", "#senior\nSenior Python Backend разработчик", "senior"),
    ("Python developer Middle+/Senior", "", "senior"),
    ("Middle / Senior Backend Engineer", "", "senior"),
    ("Python developer", "Middle+ / Senior", "senior"),
    ("Компания", "Ищем опытного\nSenior Python Developer", "senior"),
    ("Python Developer", "Разработка " * 20 + "Требуемые навыки: #senior, #Python", "senior"),
    ("Python Developer", "Backend Senior", "senior"),
    ("Python Developer", "Грейд: Сеньор", "senior"),
    ("Компания", "Team Lead Python", "lead"),
    ("Компания", "#lead #remote", "lead"),
    ("Компания", "Head of Engineering", "head"),
    ("Компания", "#head", "head"),
    ("Синьор Софт", "#middle\nPython Developer", None),
    ("Python Developer", "Будет плюсом опыт senior Python Developer", None),
    ("Python Developer", "Менторство разработчиков (актуально для middle, senior)", None),
    ("Python Developer", "Разработка " * 20 + "Senior Python Developer", None),
    ("Python Developer", "Под руководством Head of Engineering", None),
    ("Python Developer", "senior в команде", None),
    ("Python Developer", "headless CMS, leading fintech", None),
    ("Дайджест резюме", "#senior\nSenior Python Developer", None),
    ("Подборка", "📍📍📍\nSenior Python Developer", None),
])
def test_grade_context(title, text, expected):
    assert position_grade(title, text) == expected


def test_rejections_are_audit_only(tmp_path, monkeypatch):
    store = SeenStore(tmp_path / "history.db")
    item = dict(source="telegram", title="Python Developer", url="job-1",
                description="#senior\nPython разработчик удаленно fastapi django")
    monkeypatch.setattr(core, "get_settings", lambda: None)
    monkeypatch.setattr(core, "SeenStore", lambda: store)
    monkeypatch.setattr(core, "open_store_if_exists", lambda: store)
    monkeypatch.setattr(core, "digests_dir", lambda: tmp_path)
    monkeypatch.setattr(core, "collect", lambda _: {"telegram": [item, dict(item, url="")]})
    for _ in range(2):
        assert not core.run_search(notify=False).selected
    with store._connect() as conn:
        assert [r[0] for r in conn.execute("SELECT reason FROM vacancy_rejections ORDER BY id")] == [
            "grade:senior", "missing_url",
        ] * 2
        assert conn.execute("SELECT COUNT(*) FROM rejection_texts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(DISTINCT run_id) FROM vacancy_rejections").fetchone()[0] == 2
    assert not store.has("telegram", "job-1")
    item["description"] = item["description"].replace("#senior", "#middle")
    assert core.run_search(notify=False).selected[0]["url"] == "job-1"
