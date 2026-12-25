"""Every curated line prints whole on every bundled template of its occasion (#200).

Geometry on the compiled IR, one panel at a time in panel inches, with the ink
box and obstacle rules of ``test_inside_text_clear_of_art``.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import cache

import pytest
from test_inside_text_clear_of_art import Box, _contains, _draw, _ink, _obstacles, _overlap

from holiday_card.core.compiler import _compile_text_body
from holiday_card.core.errors import TextOverflowError
from holiday_card.core.generators import CardGenerator
from holiday_card.core.models import Card, Panel, Template, TextElement
from holiday_card.core.render_ir import DrawText, TextRun
from holiday_card.core.sentiments import available_voices, load_sentiment_file
from holiday_card.core.templates import discover_templates, load_template
from holiday_card.core.text_measure import default_text_measurer

_TEMPLATE_IDS = sorted(t["id"] for t in discover_templates() if t["source"] == "builtin")

_A = "Wishing you a warm and joyful Christmas"
_B = "Christmas wishes from our home to yours"
_C = "May your Christmas be filled with light"
_REFITTED: dict[str, tuple[str, ...]] = {
    "christmas-family-photo": (_A, _B),
    "christmas-geometric": (_A, _B),
    "christmas-holiday-masterpiece": (_A, _B),
    "christmas-festive-stripes": (_A, _B, _C),
    "christmas-holly-wreath": (_A, _B, _C),
    "christmas-metallic-ornaments": (_A, _B, _C),
    "christmas-photo-ornament": (_A, _B, _C),
    "christmas-winter-sky": (_A, _B, _C),
    "birthday-balloons": (
        "Wishing you the best of birthdays",
        "Happy Birthday with all our love",
        "You've outlived something today",
    ),
    "hanukkah-menorah": (
        "A great miracle happened there",
        "Blessed are You who works wonders",
        "Hanukkah: still won the war, though",
        "Eight nights of mediocre presents",
    ),
    "generic-celebration": (
        "Sending warm wishes",
        "A whole card. For you.",
        "Blessings on your day",
        "Reluctantly: thinking of you",
        "A card. Yes. From me.",
    ),
}
_REFITTED_PAIRS = [(t, line) for t, lines in _REFITTED.items() for line in lines]


@cache
def _template(template_id: str) -> Template:
    return load_template(template_id)


def _curated(role: str) -> list[tuple[str, str]]:
    """Every (template, line) pair a ``--voice`` pick can produce for ``role``."""
    return [
        (template_id, line)
        for template_id in _TEMPLATE_IDS
        for voice in available_voices(_template(template_id).occasion)
        for line in load_sentiment_file(
            _template(template_id).occasion.value, voice, role
        ).sentiments
    ]


def _cover(template_id: str, line: str | None) -> tuple[Card, Panel, TextElement]:
    """The card with ``line`` as its cover greeting (``None``: the template's own)."""
    card = CardGenerator().create_card_from_template(_template(template_id), message=line)
    panel = next(p for p in card.panels if p.position.value == "front")
    return card, panel, next(t for t in panel.text_elements if t.id == "greeting")


def _inside(template_id: str, line: str) -> tuple[Card, Panel, TextElement]:
    card = CardGenerator().create_card_from_template(_template(template_id), inside_message=line)
    [(panel, text)] = [
        (p, t)
        for p in card.panels
        if p.position.value in ("inside_left", "inside_right")
        for t in p.text_elements
        if t.content == line
    ]
    return card, panel, text


def _damage(panel: Panel, text: TextElement, runs: list[TextRun]) -> list[str]:
    problems = []
    printed = " ".join(run.text for run in runs)
    if printed.split() != text.content.split():
        problems.append(f"prints {printed!r}")
    if not all(_contains((0.0, 0.0, panel.width, panel.height), _ink(run)) for run in runs):
        problems.append("leaves the panel")
    return problems


def _damaged(
    pairs: list[tuple[str, str]], cards: list[tuple[Card, Panel, TextElement]]
) -> list[str]:
    found = []
    for (template_id, line), (card, panel, text) in zip(pairs, cards, strict=True):
        try:
            problems = _damage(panel, text, _draw(card, panel, text))
        except TextOverflowError as refused:
            problems = [str(refused)]
        found += [f"{template_id}: {line!r}: {problem}" for problem in problems]
    return found


def _todays_layout(panel: Panel, text: TextElement) -> list[TextRun]:
    at_origin = panel.model_copy(update={"x": 0.0, "y": 0.0, "rotation": 0.0})
    commands = _compile_text_body(text, at_origin, default_text_measurer())
    return [c.run for c in commands if isinstance(c, DrawText)]


def _touched(card: Card, panel: Panel, text: TextElement) -> Iterator[tuple[str, Box]]:
    """The art, photos and other texts that ``text`` prints over."""
    ink = [_ink(run) for run in _draw(card, panel, text)]
    obstacles = _obstacles(panel, ink) + [
        (f"text {other.id}", _ink(run))
        for other in panel.text_elements
        if other.id != text.id
        for run in _draw(card, panel, other)
    ]
    for name, box in obstacles:
        if any(_overlap(mine, box) for mine in ink):
            yield name, box


def test_all_21_bundled_templates_are_covered() -> None:
    assert len(_TEMPLATE_IDS) == 21
    assert len(_curated("cover")) == 451
    assert len(_curated("inside")) == 380
    assert len(_REFITTED_PAIRS) == 33
    assert set(_REFITTED_PAIRS) <= set(_curated("cover"))


def test_every_curated_cover_prints_every_word_inside_its_panel() -> None:
    pairs = _curated("cover")
    assert _damaged(pairs, [_cover(*pair) for pair in pairs]) == []


def test_the_33_refitted_covers_are_clear_of_art_photos_and_text() -> None:
    problems = []
    for template_id, line in _REFITTED_PAIRS:
        # Skies and snow lie under the template's own greeting too.
        backdrop = set(_touched(*_cover(template_id, None)))
        card, panel, text = _cover(template_id, line)
        problems += [
            f"{template_id}: {line!r} is over {name}"
            for name, box in _touched(card, panel, text)
            if (name, box) not in backdrop
        ]
        lines = [run.text for run in _draw(card, panel, text)]
        if len(lines) != 2:
            problems.append(f"{template_id}: {line!r} is set as {lines}")
    assert problems == []


@pytest.mark.parametrize(
    ("template_id", "box_top", "box_bottom"),
    [
        ("christmas-artist", 0.95, 0.35),
        ("mothers-day", 4.6, 2.5),
        ("mothers-day-photo", 1.55, 1.0),
    ],
)
def test_long_greeting_stays_in_its_box_where_no_curated_cover_is_refitted(
    template_id: str, box_top: float, box_bottom: float
) -> None:
    message = "With all our love today and always, to the most patient and generous person we know"
    card, panel, text = _cover(template_id, message)
    runs = _draw(card, panel, text)
    ink = [_ink(run) for run in runs]
    assert _damage(panel, text, runs) == []
    assert len(runs) > 1
    assert min(box[1] for box in ink) == pytest.approx(box_bottom, abs=0.001)
    assert max(box[3] for box in ink) <= box_top + 0.001
    assert list(_touched(card, panel, text)) == []


def test_every_other_curated_cover_does_not_move() -> None:
    others = [pair for pair in _curated("cover") if pair not in _REFITTED_PAIRS]
    assert len(others) == 418
    moved = []
    for template_id, line in others:
        card, panel, text = _cover(template_id, line)
        if _draw(card, panel, text) != _todays_layout(panel, text):
            moved.append((template_id, line))
    assert moved == []


def test_every_curated_inside_line_fits_and_does_not_move() -> None:
    pairs = _curated("inside")
    cards = [_inside(*pair) for pair in pairs]
    assert _damaged(pairs, cards) == []
    moved = [
        pair
        for pair, (card, panel, text) in zip(pairs, cards, strict=True)
        if _draw(card, panel, text) != _todays_layout(panel, text)
    ]
    assert moved == []
