"""Text is fitted to its box or refused: inside (#199) and cover (#200).

Positions are panel inches measured from the emitted runs: a run's ink box is
its advance width by its font's ascent / descent.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass, replace
from typing import Any

import pytest
from pydantic import ValidationError

from holiday_card.core.card_request import CardRequest, build_card
from holiday_card.core.compiler import CompileContext, compile_card
from holiday_card.core.errors import TextOverflowError
from holiday_card.core.export_targets import get_target
from holiday_card.core.generators import CardGenerator
from holiday_card.core.letter import LetterContent
from holiday_card.core.markdown import parse_markdown
from holiday_card.core.models import Card, FoldType, Panel, PanelPosition, TextElement
from holiday_card.core.per_panel import build_per_panel_card, build_per_panel_context
from holiday_card.core.render_ir import BeginGroup, DrawText, RenderCommand, TextRun
from holiday_card.core.templates import discover_templates, load_template
from holiday_card.core.text_measure import default_text_measurer
from holiday_card.core.text_utils import wrap_text
from letter_fixture import LETTER_143_MARKDOWN

_NO_IMPOSE = CompileContext(impose=False, emit_fold_lines=False)
_WIDTH, _HEIGHT = 4.25, 5.5
_TOLERANCE = 0.01 / 72
_ADVICE = r"\. Shorten it, or use a template with more room\.$"


def _paragraph(count: int) -> str:
    """``count`` numbered groups of five words."""
    return " ".join(f"w{i:02d} and some more words" for i in range(1, count + 1))


def _text(content: str = "", **fields: Any) -> TextElement:
    base: dict[str, Any] = {
        "id": "note", "content": content, "x": 0.5, "y": 3.0, "width": 3.25,
        "font_family": "Helvetica", "font_size": 14, "overflow_strategy": "wrap",
    }
    return TextElement(**{**base, **fields})


def _commands(text: TextElement, position: str = "inside_right") -> list[RenderCommand]:
    panel = Panel(
        position=PanelPosition(position), x=0.0, y=0.0,
        width=_WIDTH, height=_HEIGHT, text_elements=[text],
    )
    card = Card(name="t", template_id="t", fold_type=FoldType.HALF_FOLD, panels=[panel])
    return compile_card(card, _NO_IMPOSE)


def _runs(text: TextElement, position: str = "inside_right") -> list[TextRun]:
    return [c.run for c in _commands(text, position) if isinstance(c, DrawText)]


def _bundled(
    template: str, position: str = "inside_right", **fields: Any
) -> list[TextRun]:
    """The inside runs of a bundled template built like the CLI builds it."""
    card = build_card(CardRequest(template=template, **fields))
    panel = next(p for p in card.panels if p.position.value == position)
    context = build_per_panel_context(panel, get_target("per-panel-pdf"))
    commands = compile_card(build_per_panel_card(card, panel), context)
    return [c.run for c in commands if isinstance(c, DrawText)]


def _words(runs: list[TextRun]) -> list[str]:
    return " ".join(run.text for run in runs).split()


def _sizes(runs: list[TextRun]) -> set[float]:
    return {run.size_pt for run in runs}


def _baselines(runs: list[TextRun]) -> list[float]:
    return [run.origin.y / 72 for run in runs]


@dataclass(frozen=True)
class _Ink:
    left: float
    bottom: float
    right: float
    top: float


def _ink(runs: list[TextRun]) -> _Ink:
    """The union of the runs' ink boxes, in inches."""
    measurer = default_text_measurer()
    boxes = []
    for run in runs:
        width = measurer.string_width(run.text, run.font_id, run.size_pt)
        ascent, descent = measurer.ascent_descent(run.font_id, run.size_pt)
        left = run.origin.x - {"left": 0.0, "center": width / 2, "right": width}[run.align]
        boxes.append((left, run.origin.y + descent, left + width, run.origin.y + ascent))
    lefts, bottoms, rights, tops = zip(*boxes, strict=True)
    return _Ink(min(lefts) / 72, min(bottoms) / 72, max(rights) / 72, max(tops) / 72)


# --- keep, start higher, shrink ------------------------------------------------


def test_text_that_fits_is_returned_unchanged() -> None:
    step = 14 * 1.2 / 72
    plain = _runs(_text("Two short lines\nfor you"))
    rich = _runs(_text(rich_content=parse_markdown("Two short lines\nfor you")))
    letter = _runs(_text(letter_content=LetterContent(salutation="Dear M,", signature="Clo")))
    for runs, texts, baselines in (
        (plain, ["Two short lines", "for you"], [3.0, 3.0 - step]),
        (rich, ["Two short lines", "for you"], [3.0, 3.0 - step]),
        (letter, ["Dear M,", "Clo"], [3.0, 3.0 - 1.4 * step]),
    ):
        assert [run.text for run in runs] == texts
        assert _baselines(runs) == pytest.approx(baselines)
        assert {run.origin.x for run in runs} == {36.0}
        assert _sizes(runs) == {14.0}


def test_text_starts_higher_before_it_shrinks() -> None:
    content = _paragraph(20)
    runs = _bundled("christmas-classic", inside_message=content)
    assert _words(runs) == content.split()
    assert _sizes(runs) == {14.0}
    assert _ink(runs).bottom == pytest.approx(0.5, abs=_TOLERANCE)
    assert _baselines(runs)[0] > 3.0


def test_text_shrinks_when_starting_higher_is_not_enough() -> None:
    content = _paragraph(40)
    runs = _runs(_text(content))
    [size] = _sizes(runs)
    assert _words(runs) == content.split()
    assert 9 <= size < 14
    ink = _ink(runs)
    assert ink.bottom >= 0.5 - _TOLERANCE
    assert ink.top <= 5.0 + _TOLERANCE
    # The next size up does not fit the 4.5 in box.
    larger = int(size) + 1
    measurer = default_text_measurer()
    lines = wrap_text(measurer, content, "Helvetica", larger, 3.25 * 72)
    ascent, descent = measurer.ascent_descent("Helvetica", larger)
    assert (len(lines) - 1) * 1.2 * larger + ascent - descent > 4.5 * 72


@pytest.mark.parametrize(("min_font_size", "smallest"), [(6, 9), (8, 9), (11, 11)])
def test_smallest_size_is_9pt_and_a_larger_min_font_size_wins(
    min_font_size: int, smallest: int
) -> None:
    text = _text(_paragraph(41), width=1.5, min_font_size=min_font_size)
    expected = (
        rf"^text does not fit in t/inside_right/note: at {smallest} pt it is "
        rf"\d+\.\d in tall and the space is 4\.5 in" + _ADVICE
    )
    with pytest.raises(TextOverflowError, match=expected):
        _commands(text)


def test_font_size_below_9_is_kept() -> None:
    fits = _runs(_text("Printed small on purpose, as the template asks", font_size=7))
    assert _sizes(fits) == {7.0}
    assert _baselines(fits)[0] == pytest.approx(3.0)
    with pytest.raises(TextOverflowError, match=r"at 7 pt it is \d+\.\d in tall"):
        _commands(_text(_paragraph(41), font_size=7, width=1.0))


def test_postscript_keeps_its_ratio_when_shrunk() -> None:
    letter = LetterContent(
        salutation="Dear all,", body=_paragraph(35), signature="Clo", postscript="PS hello"
    )
    runs = _runs(_text(letter_content=letter))
    body, postscript = runs[0].size_pt, runs[-1].size_pt
    assert runs[-1].text == "PS hello"
    assert 9 <= body < 14
    assert postscript == round(body * 0.85)


def test_max_lines_does_not_drop_inside_text() -> None:
    content = _paragraph(12)
    runs = _bundled("christmas-classic", inside_message=content)
    assert _words(runs) == content.split()
    assert _sizes(runs) == {14.0}
    assert _baselines(runs)[0] == pytest.approx(3.0)


# --- overflow strategies -------------------------------------------------------


def test_inside_shrink_wraps_instead_of_printing_an_ellipsis() -> None:
    content = _paragraph(4)
    runs = _runs(_text(content, overflow_strategy="shrink"))
    assert _words(runs) == content.split()
    assert len(runs) > 1

    [line] = _runs(_text("Shrinks a little, stays on one line for you",
                         overflow_strategy="shrink"))
    assert line.size_pt < 14


def test_inside_truncate_still_prints_an_ellipsis() -> None:
    [run] = _runs(_text(_paragraph(4), overflow_strategy="truncate"))
    assert run.text.endswith("...")
    assert run.size_pt == 14.0


@pytest.mark.parametrize("surface", ["rich_content", "letter_content"])
def test_markdown_and_letters_are_fitted_on_any_panel(surface: str) -> None:
    content: Any = (
        parse_markdown(_paragraph(20)) if surface == "rich_content"
        else LetterContent(body=_paragraph(20))
    )
    runs = _runs(_text(**{surface: content}, y=1.0), "front")
    assert _ink(runs).bottom == pytest.approx(0.5, abs=_TOLERANCE)


# --- the box -------------------------------------------------------------------


def test_caption_below_the_default_margin_does_not_move() -> None:
    for text in (_text("A caption", y=0.3), _text(y=0.3, rich_content=parse_markdown("A caption"))):
        [run] = _runs(text)
        assert run.origin.y / 72 == pytest.approx(0.3)
        assert run.size_pt == 14.0


@pytest.mark.parametrize(
    "fields",
    [
        {"inside_message": "Thinking of you today."},
        {"signature": "Clo", "signature_font": "PlayfairDisplay"},
        {"signature": "Clo", "signature_font": "Caveat"},
    ],
    ids=["plain", "playfair-signature", "caveat-signature"],
)
def test_one_line_message_on_a_spare_template_does_not_move(fields: dict[str, str]) -> None:
    [run] = _bundled("sympathy-spare", "inside_left", **fields)
    assert run.size_pt == 12.0
    assert run.origin.y / 72 == pytest.approx(5.0)


@pytest.mark.parametrize(
    ("alignment", "x", "left", "right"),
    [("left", 0.75, 0.75, 4.0), ("center", 1.5, 0.25, 2.75), ("right", 3.5, 0.25, 3.5)],
)
def test_text_without_width_wraps_inside_the_panel(
    alignment: str, x: float, left: float, right: float
) -> None:
    content = _paragraph(8)
    runs = _runs(_text(content, width=None, x=x, alignment=alignment))
    assert [run.text for run in runs] == wrap_text(
        default_text_measurer(), content, "Helvetica", 14, (right - left) * 72
    )
    ink = _ink(runs)
    assert ink.left >= left - _TOLERANCE
    assert ink.right <= right + _TOLERANCE
    assert _sizes(runs) == {14.0}


def test_text_without_width_that_fits_the_panel_does_not_move() -> None:
    line = "Ends close to the edge"
    advance = default_text_measurer().string_width(line, "Helvetica", 14) / 72
    [run] = _runs(_text(line, width=None, x=_WIDTH - 0.2 - advance))
    assert run.text == line
    assert run.size_pt == 14.0
    assert _ink([run]).right == pytest.approx(_WIDTH - 0.2)


def test_text_without_width_or_room_beside_it_is_refused() -> None:
    expected = r"at 9 pt a line is \d\.\d in wide and the space is 0\.0 in: 'words'" + _ADVICE
    with pytest.raises(TextOverflowError, match=expected):
        _commands(_text("some words", width=None, x=4.1))


def test_box_edges_bound_the_text() -> None:
    content = _paragraph(12)
    ink = _ink(_runs(_text(content, y=3.0, box_top=4.0, box_bottom=2.0)))
    assert ink.bottom == pytest.approx(2.0, abs=_TOLERANCE)
    assert ink.top <= 4.0 + _TOLERANCE


def test_first_line_above_box_top_is_refused_with_its_own_reason() -> None:
    # Text is never moved down, so "too tall" would be the wrong thing to say.
    text = _text("Hello", y=4.5, box_top=4.0)
    expected = r"at 9 pt it reaches 4\.6 in and box_top is 4\.0 in" + _ADVICE
    with pytest.raises(TextOverflowError, match=expected):
        _commands(text)


def test_near_miss_never_reads_as_equal() -> None:
    measurer = default_text_measurer()
    ascent, descent = measurer.ascent_descent("Helvetica", 9)
    height = (ascent - descent + 9 * 1.2 * 9) / 72  # ten lines at 9 pt
    text = _text(
        "\n".join(["line"] * 10), font_size=9, y=1.0,
        box_bottom=0.5, box_top=0.5 + height - 0.005,
    )
    with pytest.raises(TextOverflowError, match="does not fit") as refused:
        _commands(text)
    found = re.search(r"it is (\S+) in tall and the space is (\S+) in\.", str(refused.value))
    assert found, refused.value
    assert float(found[1]) > float(found[2])


def test_box_top_must_be_above_box_bottom() -> None:
    for top, bottom in ((1.0, 2.0), (2.0, 2.0)):
        with pytest.raises(ValidationError, match="box_top .* must be above box_bottom"):
            _text("Hello", box_top=top, box_bottom=bottom)


# --- refusals ------------------------------------------------------------------


@pytest.mark.parametrize("surface", ["plain", "markdown", "letter"])
def test_word_wider_than_the_box_is_refused_and_named(surface: str) -> None:
    content = f"See https://example.com/{'a' * 80} now"
    fields: dict[str, Any] = {
        "plain": {"content": content},
        "markdown": {"rich_content": parse_markdown(content)},
        "letter": {"letter_content": LetterContent(body=content)},
    }[surface]
    with pytest.raises(TextOverflowError) as refused:
        _commands(_text(**fields))
    found = re.fullmatch(
        r"text does not fit in t/inside_right/note: at 9 pt a line is \d\.\d in wide "
        r"and the space is 3\.2 in: '(https://example\.com/a+\.\.\.)'" + _ADVICE,
        str(refused.value),
    )
    assert found, refused.value
    assert len(found[1]) == 40


# --- rotation ------------------------------------------------------------------


def test_rotated_text_is_not_moved() -> None:
    # Outside the 0.5 in margins, but inside the panel.
    text = _text("Up the side", x=0.3, y=0.2, rotation=90)
    commands = _commands(text)
    [run] = [c.run for c in commands if isinstance(c, DrawText)]
    assert (run.origin.x / 72, run.origin.y / 72) == pytest.approx((0.3, 0.2))
    assert run.size_pt == 14.0
    assert [c.transform.rotate_deg for c in commands if isinstance(c, BeginGroup)] == [0, 90]


def test_rotated_text_shrinks_to_stay_on_the_panel() -> None:
    # Turned a quarter, lines stack towards the right edge; three at 14 pt pass it.
    text = _text(_paragraph(5), x=3.8, y=0.5, width=4.0, rotation=90)
    runs = _runs(text)
    assert _words(runs) == _paragraph(5).split()
    assert 9 <= runs[0].size_pt < 14
    assert (runs[0].origin.x / 72, runs[0].origin.y / 72) == pytest.approx((3.8, 0.5))


@pytest.mark.parametrize(
    ("content", "x", "y", "rotation"),
    [
        (_paragraph(4), 3.5, 5.0, 45),
        ("Hello", 0.5, 0.01, 10),  # moving it up would fit, but rotated text never moves
    ],
    ids=["too-long", "too-low"],
)
def test_rotated_text_that_leaves_the_panel_is_refused(
    content: str, x: float, y: float, rotation: float
) -> None:
    text = _text(content, x=x, y=y, rotation=rotation)
    expected = rf"note: at 9 pt it runs off the panel when rotated {rotation} degrees" + _ADVICE
    with pytest.raises(TextOverflowError, match=expected):
        _commands(text)


# --- covers (#200) -------------------------------------------------------------


def test_cover_shrink_wraps_instead_of_printing_an_ellipsis() -> None:
    content = _paragraph(4)
    runs = _runs(_text(content, overflow_strategy="shrink"), "front")
    assert _words(runs) == content.split()
    assert len(runs) > 1


def test_cover_truncate_still_prints_an_ellipsis() -> None:
    [run] = _runs(_text(_paragraph(4), overflow_strategy="truncate"), "front")
    assert run.text.endswith("...")
    assert run.size_pt == 14.0


@pytest.mark.parametrize("min_font_size", [8, 14])
def test_cover_smallest_size_is_min_font_size_not_9pt(min_font_size: int) -> None:
    text = _text(_paragraph(41), width=1.5, font_size=20, min_font_size=min_font_size)
    expected = (
        rf"^text does not fit in t/front/note: at {min_font_size} pt it is "
        rf"\d+\.\d in tall and the space is 4\.5 in" + _ADVICE
    )
    with pytest.raises(TextOverflowError, match=expected):
        _commands(text, "front")


@pytest.mark.parametrize(
    ("template", "message", "lines"),
    [
        ("christmas-holiday-masterpiece", "Christmas wishes from our home to yours",
         ["Christmas wishes from", "our home to yours"]),
        ("christmas-festive-stripes", "Wishing you a warm and joyful Christmas",
         ["Wishing you a warm", "and joyful Christmas"]),
    ],
)
def test_cover_lines_are_balanced(template: str, message: str, lines: list[str]) -> None:
    assert [run.text for run in _bundled(template, "front", message=message)] == lines


def test_kept_cover_is_not_rebalanced() -> None:
    content = _paragraph(2)
    runs = _runs(_text(content), "front")
    greedy = wrap_text(default_text_measurer(), content, "Helvetica", 14, 3.25 * 72)
    assert [run.text for run in runs] == greedy
    assert len(greedy[-1]) < len(greedy[0]) / 2  # balancing would even these out
    assert _baselines(runs)[0] == pytest.approx(3.0)


def test_cover_with_a_line_break_moves_up() -> None:
    runs = _bundled(
        "christmas-winter-sky", "front", message="Merry Christmas\nfrom all of us"
    )
    assert [run.text for run in runs] == ["Merry Christmas", "from all of us"]
    ink = _ink(runs)
    assert ink.bottom == pytest.approx(0.23, abs=_TOLERANCE)
    assert ink.top <= 0.75 + _TOLERANCE
    assert _baselines(runs)[0] > 0.3


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("generic-celebration", "Sending warm wishes\n \nto you all"),
        ("christmas-winter-sky", "Merry Christmas\nfrom all of us\n "),
    ],
    ids=["middle", "end"],
)
def test_cover_line_of_only_spaces_is_an_empty_line(template: str, message: str) -> None:
    runs = _bundled(template, "front", message=message)
    assert _words(runs) == message.split()
    assert runs == _bundled(template, "front", message=message.replace("\n ", "\n"))


def test_cover_with_a_line_of_only_spaces_is_refused_when_too_long() -> None:
    text = _text(f"{_paragraph(41)}\n ", width=1.5, overflow_strategy="shrink")
    with pytest.raises(TextOverflowError, match=r"at 8 pt it is \d+\.\d in tall"):
        _commands(text, "front")


def test_cover_without_width_near_the_edge_does_not_move() -> None:
    [run] = _bundled("generic-celebration", "front", message="Peace and blessings")
    assert run.text == "Peace and blessings"
    assert run.size_pt == 30.0
    assert (run.origin.x / 72, run.origin.y / 72) == pytest.approx((2.125, 2.75))
    assert 0 < _WIDTH - _ink([run]).right < 0.25


def test_cover_without_width_wraps_inside_the_panel() -> None:
    message = "Reluctantly: thinking of you"
    runs = _bundled("generic-celebration", "front", message=message)
    assert _words(runs) == message.split()
    assert _sizes(runs) == {30.0}
    ink = _ink(runs)
    assert ink.left >= 0.25 - _TOLERANCE
    assert ink.right <= _WIDTH - 0.25 + _TOLERANCE


def test_auto_added_greeting_stays_on_the_panel() -> None:
    template = load_template("christmas-classic").model_copy(deep=True)
    [front] = [p for p in template.panels if p.position is PanelPosition.FRONT]
    front.text_elements = []
    message = "Merry Christmas to you all"
    card = CardGenerator().create_card_from_template(template, message=message)
    [front] = [p for p in card.panels if p.position is PanelPosition.FRONT]
    runs = _runs(front.text_elements[0], "front")
    assert _words(runs) == message.split()
    assert {run.origin.x / 72 for run in runs} == {_WIDTH / 2}
    assert _ink(runs).right <= _WIDTH - 0.25 + _TOLERANCE


def test_cover_word_wider_than_the_panel_is_refused() -> None:
    expected = (
        r"^text does not fit in christmas-classic/front/greeting: at 12 pt a line is "
        r"\d\.\d in wide and the space is 3\.7 in: 'M{37}\.\.\.'" + _ADVICE
    )
    with pytest.raises(TextOverflowError, match=expected):
        _bundled("christmas-classic", "front", message="M" * 60)


def test_cover_anchored_at_the_panel_edge_is_refused() -> None:
    text = _text("Merry Christmas", x=0.05, width=3.75, alignment="center")
    expected = r"at 8 pt a line is \d\.\d in wide and the space is 0\.0 in: '\w+'" + _ADVICE
    with pytest.raises(TextOverflowError, match=expected):
        _commands(text, "front")


@pytest.mark.parametrize(
    ("position", "element"), [("back", "note"), ("front", "subtitle"), ("back", "subtitle")]
)
def test_back_text_and_subtitles_are_fitted_as_covers(position: str, element: str) -> None:
    content = _paragraph(3)
    runs = _runs(_text(content, id=element, y=0.6, overflow_strategy="shrink"), position)
    greedy = wrap_text(default_text_measurer(), content, "Helvetica", 14, 3.25 * 72)
    assert _words(runs) == content.split()
    assert len(runs) == len(greedy) > 1
    assert [run.text for run in runs] != greedy  # balanced, as only covers are
    assert _ink(runs).bottom == pytest.approx(0.5, abs=_TOLERANCE)

    # Covers shrink to min_font_size, below the 9 pt floor of inside text.
    expected = rf"^text does not fit in t/{position}/{element}: at 8 pt it is "
    with pytest.raises(TextOverflowError, match=expected):
        _commands(_text(_paragraph(41), id=element, width=1.5), position)


def test_cover_max_lines_does_not_drop_words() -> None:
    content = _paragraph(4)
    runs = _runs(_text(content, max_lines=1), "front")
    assert _words(runs) == content.split()
    assert _sizes(runs) == {14.0}


def test_rotated_cover_that_fits_does_not_move() -> None:
    [run] = _runs(_text("Up the side", x=0.3, y=0.2, rotation=90), "front")
    assert (run.origin.x / 72, run.origin.y / 72) == pytest.approx((0.3, 0.2))
    assert run.size_pt == 14.0


def test_rotated_cover_is_laid_out_again_in_place_and_unbalanced() -> None:
    # The first 4 in line runs off the top; the room beside x limits it to 3 in.
    content = "Merry Christmas to every one of you and all of us here"
    text = _text(content, x=1.0, y=2.0, width=4.0, rotation=90)
    runs = _runs(text, "front")
    assert [run.text for run in runs] == wrap_text(
        default_text_measurer(), content, "Helvetica", 14, 3.0 * 72
    )
    assert (runs[0].origin.x / 72, runs[0].origin.y / 72) == pytest.approx((1.0, 2.0))


# --- targets -------------------------------------------------------------------


def test_every_target_gets_the_same_lines_and_size() -> None:
    card = build_card(
        CardRequest(template="christmas-classic", inside_markdown=LETTER_143_MARKDOWN)
    )
    for panel in card.panels:
        if panel.position.value != "inside_right":
            panel.text_elements = []
    [panel] = [p for p in card.panels if p.text_elements]
    moo = get_target("moo-a6")
    targets = {
        "per-panel-pdf": get_target("per-panel-pdf"),
        "moo-a6 fill": moo,
        "moo-a6 letterbox": replace(moo, panel_fit="letterbox"),
    }
    drawn = {
        "letter": [c.run for c in compile_card(card) if isinstance(c, DrawText)],
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # moo-a6 may warn about its safe zone
        for name, target in targets.items():
            commands = compile_card(
                build_per_panel_card(card, panel), build_per_panel_context(panel, target)
            )
            drawn[name] = [c.run for c in commands if isinstance(c, DrawText)]
            assert _ink(drawn[name]).bottom >= 0.5 - _TOLERANCE, name

    lines = {name: [(r.text, r.size_pt) for r in runs] for name, runs in drawn.items()}
    for name in targets:
        assert lines[name] == lines["letter"], name
    assert max(_sizes(drawn["letter"])) < 14


# --- lines of only spaces (#213) ------------------------------------------------


@pytest.mark.parametrize("template", [t["id"] for t in discover_templates()])
def test_line_of_only_spaces_prints_like_an_empty_line(template: str) -> None:
    # Every panel: the message goes on whichever inside panel the template uses.
    def commands(message: str) -> list[RenderCommand]:
        return compile_card(build_card(CardRequest(template=template, inside_message=message)))

    spaces = commands("Hello\n   \nWorld")
    drawn = [c.run.text for c in spaces if isinstance(c, DrawText)]
    assert {"Hello", "World"} <= set(drawn)
    assert spaces == commands("Hello\n\nWorld")


@pytest.mark.parametrize("width", [3.25, None], ids=["width", "no-width"])
@pytest.mark.parametrize("strategy", ["wrap", "shrink", "truncate", "auto"])
@pytest.mark.parametrize("position", ["front", "inside_right"])
def test_text_of_only_spaces_prints_nothing(
    position: str, strategy: str, width: float | None
) -> None:
    text = _text("  \n ", overflow_strategy=strategy, width=width)
    assert _runs(text, position) == []


# --- text past the panel's sides (#214) -----------------------------------------

_LONG_LINE = "A line of words that is long enough to run past the edge of the panel"


@pytest.mark.parametrize(
    "surface",
    [
        {"content": _LONG_LINE},
        {"rich_content": parse_markdown(f"{_LONG_LINE} in **bold**")},
        {"letter_content": LetterContent(salutation="Dear M,", body=_LONG_LINE)},
        {"content": _LONG_LINE, "overflow_strategy": "truncate"},
    ],
    ids=["plain", "markdown", "letter", "truncate"],
)
@pytest.mark.parametrize(
    ("alignment", "x", "side"),
    [("left", 0.6, "right"), ("right", 3.65, "left"), ("center", 2.125, "left")],
)
def test_text_past_the_panel_side_is_refused(
    surface: dict[str, Any], alignment: str, x: float, side: str
) -> None:
    text = _text(**surface, x=x, width=6.0, font_size=16, alignment=alignment)
    with pytest.raises(
        TextOverflowError,
        match=rf"^text does not fit in t/inside_right/note: it runs \d+\.\d in past the "
        rf"panel's {side} edge\. Reduce the element's width \(6 in\) or move its x\.$",
    ):
        _commands(text)


def test_text_shrunk_to_its_height_is_still_checked_against_the_sides() -> None:
    with pytest.raises(TextOverflowError, match="past the panel's right edge"):
        _commands(_text(_paragraph(40), x=0.6, y=1.0, width=6.0))


def test_width_past_the_panel_is_fine_when_the_lines_fit() -> None:
    wide = _runs(_text("Two short lines\nfor you", x=0.6, width=6.0))
    assert wide == _runs(_text("Two short lines\nfor you", x=0.6, width=3.25))


def test_cover_that_truncates_past_the_panel_side_is_refused() -> None:
    text = _text(_LONG_LINE, x=0.6, width=6.0, overflow_strategy="truncate")
    with pytest.raises(TextOverflowError, match="past the panel's right edge"):
        _commands(text, "front")
