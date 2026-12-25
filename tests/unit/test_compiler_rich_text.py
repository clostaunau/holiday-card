"""Line layout of mixed-style Markdown: alignment, spaces and wrapping (#198).

Every box here is a run's origin and ``align`` plus its measured width, so the
tests describe where text lands rather than how the compiler splits it.
"""

from __future__ import annotations

from itertools import groupby, pairwise
from typing import Any

import pytest

from holiday_card.core.compiler import (
    CompileContext,
    _compile_rich_text,
    _wrap_styled_runs,
    compile_card,
)
from holiday_card.core.markdown import parse_markdown
from holiday_card.core.models import (
    Card,
    FoldType,
    Panel,
    PanelPosition,
    TextAlignment,
    TextElement,
)
from holiday_card.core.render_ir import DrawText, RenderCommand, TextRun
from holiday_card.core.text_measure import default_text_measurer
from holiday_card.utils.measurements import inches_to_points

_NO_IMPOSE = CompileContext(impose=False, emit_fold_lines=False)
_ALIGNMENTS = ("left", "center", "right")
_X_IN = 2.125
_ANCHOR = inches_to_points(_X_IN)

_LONG = (
    "Thank you for *everything you did* for **all of us** this year, "
    "and for the *long* drive home."
)


def _front_panel(markdown: str, **overrides: Any) -> Panel:
    """A hand-placed front panel holding ``markdown`` as its only text."""
    fields: dict[str, Any] = {
        "x": _X_IN, "y": 2.75, "width": 3.25,
        "font_family": "Helvetica", "font_size": 12,
        "alignment": TextAlignment.LEFT,
    }
    fields.update(overrides)
    text = TextElement(id="letter", content="", rich_content=parse_markdown(markdown), **fields)
    return Panel(
        id="front-panel", position=PanelPosition.FRONT,
        x=0.0, y=0.0, width=4.25, height=5.5, text_elements=[text],
    )


def _by_baseline(commands: list[RenderCommand]) -> list[list[TextRun]]:
    runs = [c.run for c in commands if isinstance(c, DrawText)]
    return [list(line) for _, line in groupby(runs, key=lambda r: r.origin.y)]


def _lines(markdown: str, **overrides: Any) -> list[list[TextRun]]:
    """Compile ``markdown`` on a hand-placed front panel; runs grouped by baseline."""
    card = Card(
        name="rich-text", template_id="rich-text",
        fold_type=FoldType.HALF_FOLD, panels=[_front_panel(markdown, **overrides)],
    )
    return _by_baseline(compile_card(card, _NO_IMPOSE))


def _box(run: TextRun) -> tuple[float, float]:
    width = default_text_measurer().string_width(run.text, run.font_id, run.size_pt)
    left = run.origin.x - {"left": 0.0, "center": width / 2, "right": width}[run.align]
    return left, left + width


def _joined(lines: list[list[TextRun]]) -> list[str]:
    return ["".join(run.text for run in line) for line in lines]


@pytest.mark.parametrize("width", [3.25, 1.5, None])
@pytest.mark.parametrize("alignment", _ALIGNMENTS)
def test_run_boxes_abut_and_line_sits_on_its_anchor(alignment: str, width: float | None) -> None:
    lines = _lines(_LONG, alignment=TextAlignment(alignment), width=width)

    assert any(len(line) > 1 for line in lines)
    for line in lines:
        boxes = [_box(run) for run in line]
        for before, after in pairwise(boxes):
            assert after[0] == pytest.approx(before[1], abs=0.01), _joined([line])
        left, right = boxes[0][0], boxes[-1][1]
        edge = {"left": left, "center": (left + right) / 2, "right": right}[alignment]
        assert edge == pytest.approx(_ANCHOR, abs=1.0), _joined([line])


@pytest.mark.parametrize("width", [3.25, None])
@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("We met in *March*. See you", "We met in March. See you"),
        ("**Love**, us", "Love, us"),
        ("un*believ*able", "unbelievable"),
        ("(*March*)", "(March)"),
        ("**a***b*", "ab"),
        ("*First* then", "First then"),
        ("a* b*", "a b"),
        ("*a *b", "a b"),
    ],
)
def test_spaces_come_only_from_the_source(
    markdown: str, expected: str, width: float | None
) -> None:
    assert _joined(_lines(markdown, width=width)) == [expected]


@pytest.mark.parametrize("alignment", _ALIGNMENTS)
def test_styled_word_and_its_punctuation_wrap_together(alignment: str) -> None:
    lines = _lines("aaa *bbb*.", alignment=TextAlignment(alignment), width=0.64)
    assert _joined(lines) == ["aaa", "bbb."]


def test_overlong_mixed_word_sits_alone_on_its_line() -> None:
    # Called directly: compile_card refuses a word wider than its element (#199).
    [paragraph] = parse_markdown("a un*believ*able b").paragraphs
    [runs] = paragraph.hard_lines
    lines = _wrap_styled_runs(
        runs, inches_to_points(0.4), "Helvetica", 12, default_text_measurer()
    )
    assert ["".join(run.text for run in line) for line in lines] == ["a", "unbelievable", "b"]


@pytest.mark.parametrize("markdown", ["unbelievable b", "un*believ*able b"])
def test_overlong_first_word_starts_on_the_first_baseline(markdown: str) -> None:
    # Called directly: compile_card refuses a word wider than its element (#199).
    panel = _front_panel(markdown, width=0.4)
    lines = _by_baseline(
        _compile_rich_text(panel.text_elements[0], panel, default_text_measurer())
    )
    assert _joined(lines) == ["unbelievable", "b"]
    assert lines[0][0].origin.y == inches_to_points(2.75)


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("of everything", ["of everything"]),  # 68.7 pt: fits in 72
        ("of **everything**", ["of", "everything"]),  # 74.0 pt: does not
    ],
)
def test_wrap_measures_each_piece_in_its_own_font(markdown: str, expected: list[str]) -> None:
    assert _joined(_lines(markdown, width=1.0)) == expected


@pytest.mark.parametrize("markdown", ["Merry Christmas", "**Merry Christmas**"])
@pytest.mark.parametrize("alignment", _ALIGNMENTS)
def test_single_run_line_keeps_alignment_and_anchor(alignment: str, markdown: str) -> None:
    [[run]] = _lines(markdown, alignment=TextAlignment(alignment))
    assert run.text == "Merry Christmas"
    assert run.align == alignment
    assert run.origin.x == _ANCHOR


def test_left_line_with_styles_changing_at_spaces_is_unchanged() -> None:
    [line] = _lines("We met in *March* and **you** left", x=0.5)
    assert [(run.text, round(run.origin.x, 2)) for run in line] == [
        ("We met in", 36.0),
        (" March", 90.01),
        (" and", 126.68),
        (" you", 150.04),
        (" left", 174.71),
    ]
    assert {run.align for run in line} == {"left"}
