from vacancy_hunter.keyboard_layout import (
    MAX_CALLBACK_BYTES,
    MAX_PER_ROW,
    MAX_ROW_WIDTH,
    check_rows,
    head_and_rest,
    row_width,
    split_text,
    text_width,
)


def test_emoji_count_double_and_cyrillic_single():
    assert text_width("Мусор") == 5
    assert text_width("👎 Мусор") == 2 + 1 + 5
    assert text_width("⚠️ Спам") == 2 + 1 + 4


def test_row_width_uses_widest_label():
    assert row_width(["👍 Релевантно", "👎 Мусор"]) == 2 * text_width("👍 Релевантно")


def test_rating_rows_fit_phone_layout():
    assert check_rows([["👍 Релевантно", "👎 Мусор"], ["⭐ В избранное"]]) == []


def test_three_in_a_row_is_reported():
    problems = check_rows([["⭐", "👍 Релевантно", "👎 Мусор"]])
    assert any("кнопки в ряд" in problem for problem in problems)
    assert MAX_PER_ROW == 2


def test_long_pair_is_reported_by_width():
    problems = check_rows([["📉 Недостаточно опыта", "🏢 Спам-компания/канал"]])
    assert any("ширина" in problem for problem in problems)
    assert row_width(["📉 Недостаточно опыта", "🏢 Спам-компания/канал"]) > MAX_ROW_WIDTH


def test_split_text_keeps_lines_and_limit():
    text = "\n".join(f"строка {index} " + "x" * 50 for index in range(200))
    parts = split_text(text, limit=500)
    assert all(len(part) <= 500 for part in parts)
    assert "\n".join(parts).replace("\n", "") == text.replace("\n", "")


def test_head_and_rest_without_trim():
    assert head_and_rest("коротко") == ("коротко", "")


def test_head_and_rest_splits_long_text():
    head, rest = head_and_rest("a" * 10 + "\n" + "b" * 10, limit=12)
    assert head == "a" * 10
    assert rest == "b" * 10


def test_callback_limit_constant():
    assert MAX_CALLBACK_BYTES == 64
