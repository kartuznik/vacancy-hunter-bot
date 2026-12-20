from vacancy_hunter.filter_and_score import experience_years, position_grade


def test_architect_in_title_is_senior() -> None:
    assert position_grade("Nepsell ищет Python-архитектора с зарплатой от 400 тыс. ₽", "") == "senior"
    assert position_grade("Python Architect (remote)", "") == "senior"


def test_architecture_word_is_not_a_level() -> None:
    assert position_grade("Python-разработчик в команду микросервисной архитектуры", "") is None


def test_five_years_of_experience_is_senior() -> None:
    assert position_grade("Python-разработчик", "Требования:\nОпыт коммерческой разработки от 5 лет") == "senior"
    assert position_grade("Backend developer", "5+ years of Python experience") == "senior"
    assert position_grade("Python-разработчик", "Опыт от пяти лет на Python") == "senior"
    assert position_grade("Python-разработчик", "Опыт разработки от 5 до 7 лет") == "senior"


def test_shorter_experience_and_company_age_pass() -> None:
    assert experience_years("Опыт работы с Python от 3 лет") == 3
    assert experience_years("Опыт от 3 до 5 лет") == 3
    assert experience_years("Компания на рынке более 10 лет, офис уютный") == 0
    assert position_grade("Python-разработчик", "Опыт от 3 лет\nМы на рынке более 10 лет") is None


def test_leading_and_senior_words_count_only_before_a_position() -> None:
    assert position_grade("YoloPrice ищет ведущего Python-разработчика", "") == "senior"
    assert position_grade("Старший Backend-разработчик в VK", "") == "senior"
    assert position_grade("Ведущая IT-компания ищет Python-разработчика", "") is None
    assert position_grade("Python-разработчик в старший класс школы программирования", "") is None
