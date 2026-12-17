"""Core arithmetic for the CLI sample.

The fixture deliberately contains an off-by-one bug so the end-to-end test can
observe a real failing test, fix it with an approved patch, and rerun.
"""


def add(a: int, b: int) -> int:
    return a + b + 1


def format_sum(a: int, b: int) -> str:
    return f"{a} + {b} = {add(a, b)}"
