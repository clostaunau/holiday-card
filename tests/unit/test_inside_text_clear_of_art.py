"""Inside text stays in its box and off photos and art, on every template (#199).

Everything is geometry on the compiled IR. The expected box is worked out here
from the rules in the issue, never from the compiler's own helper.
"""

from __future__ import annotations

import pytest

from holiday_card.core.card_request import CardRequest, build_card
from holiday_card.core.compiler import compile_card
from holiday_card.core.errors import TextOverflowError
from holiday_card.core.export_targets import get_target
from holiday_card.core.models import Card, Panel, Rectangle, TextElement
from holiday_card.core.per_panel import build_per_panel_card, build_per_panel_context
from holiday_card.core.render_ir import DrawText, TextRun
from holiday_card.core.template_checks import _shape_box
from holiday_card.core.templates import discover_templates
from holiday_card.core.text_measure import default_text_measurer
from letter_fixture import SURFACES

_TEMPLATES = sorted(t["id"] for t in discover_templates())
_TOLERANCE = 0.01 / 72

# (top, bottom) of the message box, for the templates with art on that panel.
_MESSAGE_BOXES = {
    "christmas-artist": (4.45, 0.65),
    "christmas-geometric": (4.6, 0.65),
    "christmas-festive-stripes": (4.55, 0.95),
    "christmas-holiday-masterpiece": (5.0, 1.7),
    "christmas-photo-ornament": (5.0, 4.3),
}
_SHORT_CASES: dict[str, dict[str, str]] = {
    "default": {},
    "one line": {"inside_message": "Thinking of you today."},
}

Box = tuple[float, float, float, float]


def _inside_texts(card: Card) -> list[tuple[Panel, TextElement]]:
    return [
        (panel, text)
        for panel in card.panels
        if panel.position.value in ("inside_left", "inside_right")
        for text in panel.text_elements
    ]


def _draw(card: Card, panel: Panel, text: TextElement) -> list[TextRun]:
    """Compile ``panel`` with ``text`` as its only text; coordinates are panel-relative."""
    alone = panel.model_copy(update={"text_elements": [text]})
    context = build_per_panel_context(alone, get_target("per-panel-pdf"))
    commands = compile_card(build_per_panel_card(card, alone), context)
    return [c.run for c in commands if isinstance(c, DrawText) and c.run.text.strip()]


def _ink(run: TextRun) -> Box:
    measurer = default_text_measurer()
    width = measurer.string_width(run.text, run.font_id, run.size_pt)
    ascent, descent = measurer.ascent_descent(run.font_id, run.size_pt)
    left = run.origin.x - {"left": 0.0, "center": width / 2, "right": width}[run.align]
    return (
        left / 72, (run.origin.y + descent) / 72,
        (left + width) / 72, (run.origin.y + ascent) / 72,
    )


def _contains(outer: Box, inner: Box) -> bool:
    return (
        inner[0] >= outer[0] - _TOLERANCE and inner[1] >= outer[1] - _TOLERANCE
        and inner[2] <= outer[2] + _TOLERANCE and inner[3] <= outer[3] + _TOLERANCE
    )


def _overlap(a: Box, b: Box) -> bool:
    return (
        a[0] < b[2] - _TOLERANCE and b[0] < a[2] - _TOLERANCE
        and a[1] < b[3] - _TOLERANCE and b[1] < a[3] - _TOLERANCE
    )


def _expected_box(
    template_id: str, panel: Panel, text: TextElement, runs: list[TextRun]
) -> Box:
    measurer = default_text_measurer()
    metrics = [measurer.ascent_descent(f, text.font_size) for f in {r.font_id for r in runs}]
    top = max(panel.height - 0.5, text.y + max(m[0] for m in metrics) / 72)
    bottom = min(0.5, text.y + min(m[1] for m in metrics) / 72)
    if text.id == "message" and template_id in _MESSAGE_BOXES:
        top, bottom = _MESSAGE_BOXES[template_id]
    if not text.width:
        return (0.0, bottom, panel.width, top)
    left = text.x - {"left": 0.0, "center": 0.5, "right": 1.0}[text.alignment.value] * text.width
    return (left, bottom, left + text.width, top)


def _obstacles(panel: Panel, ink: list[Box]) -> list[tuple[str, Box]]:
    found = [
        (f"image {i.source_path}", (i.x, i.y, i.x + (i.width or 0), i.y + (i.height or 0)))
        for i in panel.image_elements
    ]
    for shape in panel.shape_elements:
        x0, y0, x1, y1 = _shape_box(shape, panel)
        backdrop = isinstance(shape, Rectangle) and shape.rotation == 0
        if backdrop and all(_contains((x0, y0, x1, y1), box) for box in ink):
            continue  # the element is printed on this rectangle
        half = shape.stroke_width / 2 / 72
        found.append((shape.type.value, (x0 - half, y0 - half, x1 + half, y1 + half)))
    return found


def _problems(template_id: str, card: Card, panel: Panel, text: TextElement) -> list[str]:
    """What is wrong with ``text`` as printed. Raises when the compiler refuses it."""
    runs = _draw(card, panel, text)
    if not runs:
        return []
    assert text.rotation == 0, "teach this test about rotated inside text"
    where = f"{panel.position.value}/{text.id}"
    ink = [_ink(run) for run in runs]
    box = _expected_box(template_id, panel, text, runs)
    problems = [
        f"{where}: {run.text!r} leaves its box"
        for run, shape in zip(runs, ink, strict=True) if not _contains(box, shape)
    ]
    problems += [
        f"{where}: {run.text!r} is over {name}"
        for name, obstacle in _obstacles(panel, ink)
        for run, shape in zip(runs, ink, strict=True) if _overlap(shape, obstacle)
    ]
    return problems


def test_all_21_bundled_templates_are_covered() -> None:
    assert len(_TEMPLATES) == 21
    assert set(_MESSAGE_BOXES) <= set(_TEMPLATES)


@pytest.mark.parametrize("template_id", _TEMPLATES)
def test_inside_text_is_in_its_box_and_clear_of_art(template_id: str) -> None:
    problems: list[str] = []
    for case, fields in {**_SHORT_CASES, **SURFACES}.items():
        card = build_card(CardRequest(template=template_id, **fields))
        for panel, text in _inside_texts(card):
            try:
                found = _problems(template_id, card, panel, text)
            except TextOverflowError:
                assert case not in _SHORT_CASES, f"{case} text is refused"
                continue
            problems += [f"{case}: {problem}" for problem in found]
    assert problems == []


@pytest.mark.parametrize("surface", sorted(SURFACES))
def test_143_word_letter_fits_most_templates(surface: str) -> None:
    fits: list[str] = []
    damaged: list[str] = []
    expected = " ".join(SURFACES[surface].values()).replace("**", "").split()
    for template_id in _TEMPLATES:
        card = build_card(CardRequest(template=template_id, **SURFACES[surface]))
        try:
            compile_card(card)
        except TextOverflowError:
            continue
        texts = _inside_texts(card)
        problems = [p for panel, text in texts for p in _problems(template_id, card, panel, text)]
        printed = [
            " ".join(run.text for run in _draw(card, panel, text)).split()
            for panel, text in texts
        ]
        # The message holds every word of the letter, whatever order the flags came in.
        complete = any(sorted(words) == sorted(expected) for words in printed)
        (fits if complete and not problems else damaged).append(template_id)
    assert damaged == []
    assert len(fits) >= 16, fits
    assert "christmas-classic" in fits
