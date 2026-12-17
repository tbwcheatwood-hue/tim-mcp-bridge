from cli_app.core import add, format_sum


def test_add():
    assert add(2, 2) == 4


def test_format_sum():
    assert format_sum(2, 2) == "2 + 2 = 4"
