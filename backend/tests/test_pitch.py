"""docs/PITCH.md carries no hand-typed results: its numbers block must equal
what the generator script produces from the seeded runs."""

from __future__ import annotations

from app.evaluation.pitch import END, PITCH, START, render


def test_the_pitch_numbers_are_exactly_the_scripts_output():
    document = PITCH.read_text()
    block = document[document.index(START): document.index(END) + len(END)]
    assert block == render(), (
        "docs/PITCH.md has drifted from its generated numbers; run "
        "`python -m app.evaluation.pitch --write` from backend/"
    )


def test_the_readme_types_no_test_counts():
    """Hand-typed counts went stale on every commit; CI reports them now."""
    import re

    readme = (PITCH.parents[1] / "README.md").read_text()
    assert not re.search(r"badge/(tests|backend|frontend|end--to--end)-\d", readme)
    assert not re.search(r"\*\*\d+ (passed|unit tests)\*\*", readme)
