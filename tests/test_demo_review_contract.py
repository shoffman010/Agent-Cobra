"""Disposable demo: a caller requires an iterable, including when empty."""


def load_demo_items() -> list[str] | None:
    return None


def render_demo_report() -> list[str]:
    return [item.upper() for item in load_demo_items()]


def test_empty_demo_report_has_no_rows():
    assert render_demo_report() == []
