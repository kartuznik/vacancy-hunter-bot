import pytest

from vacancy_hunter.core import blacklist_match
from vacancy_hunter.database import SeenStore, content_hash
from vacancy_hunter.telegram_heading import telegram_heading
from vacancy_hunter.tg_scraper import _parse_channel


@pytest.mark.parametrize(("post", "title", "company"), [
    ("#middle #удаленка\nЛоция\nPython-разработчик", "Python-разработчик", "Лоция"),
    ("#intern\nИТ-компания «Лоция»\nИнженер данных", "Инженер данных", "Лоция"),
    ("💻\nЛоция ищет Python-разработчика", "Python-разработчика", "Лоция"),
    ("Компания: Лоция\nДолжность: Python Backend", "Python Backend", "Лоция"),
    ("Python Engineer\n🏢 Компания:\nЛоция", "Python Engineer", "Лоция"),
    ("Senior Python Developer | GO Digital", "Senior Python Developer", "GO Digital"),
    ("#senior #remote\nGO Digital\nSenior Python Engineer", "Senior Python Engineer", "GO Digital"),
    ("Ищем опытного\nSenior Python Developer", "Senior Python Developer", ""),
    ("Дайджест резюме\nSenior Python Developer", "Дайджест резюме", ""),
    ("#remote #python\nНовая роль", "Новая роль", ""),
])
def test_heading(post, title, company):
    assert telegram_heading(post) == (title, company)


def test_company_blacklist_does_not_hide_channel(tmp_path):
    store = SeenStore(tmp_path / "cards.db")
    store.blacklist_add("лоция")
    for index, employer in enumerate(("Лоция", "Другая фирма")):
        body = f"#middle #удаленка\n{employer}\nPython-разработчик\nРазработка ботов на Python и интеграций с ИИ"
        html = (
            '<div class="tgme_widget_message">'
            f'<div class="tgme_widget_message_text">{body}</div>'
            f'<a class="tgme_widget_message_date" href="/{index}"></a></div>'
        )
        item, = _parse_channel("test", html)
        assert store.remember_card(item, None)
        card = store.card_snapshot(content_hash(item["source"], item["url"]))
        assert card["description"] == body
        assert card["company"] == employer
        assert card["title"] == "Python-разработчик"
        assert bool(blacklist_match(card, store.blacklist_patterns())) == (index == 0)
