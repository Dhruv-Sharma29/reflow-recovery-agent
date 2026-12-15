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
