from money.percent import percent_of
from money.rounding import round_to_step


def test_percent_of() -> None:
    assert percent_of(25, 200) == 12.5


def test_round_down() -> None:
    assert round_to_step(24, 10) == 20


def test_round_up() -> None:
    assert round_to_step(26, 10) == 30


def test_exact_multiple() -> None:
    assert round_to_step(40, 10) == 40
