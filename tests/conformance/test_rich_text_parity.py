"""A mixed-style Markdown line has the same extent in SVG, PDF and PNG (#198).

The line ends on a styled word: SVG viewers drop a run's leading space unless
told to keep it, which pulls that last word left and shows in the ink box.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from holiday_card.core.compiler import CompileContext, compile_card
from holiday_card.core.markdown import parse_markdown
from holiday_card.core.models import (
    Card,
    FoldType,
    Panel,
    PanelPosition,
    TextAlignment,
    TextElement,
)
from holiday_card.core.render_ir import DrawText, RenderCommand
from holiday_card.renderers.reportlab_backend import IRReportLabRenderer
from holiday_card.renderers.svg_backend import SVGRenderer

DPI = 144
_ANCHOR_PX = 594  # (panel x 1.5 in + element x 2.625 in) at 144 DPI
_ANCHOR_TOLERANCE_PX = 4


def _commands(alignment: str) -> list[RenderCommand]:
    text = TextElement(
        id="letter", content="", rich_content=parse_markdown("We met in *March*. See **you**"),
        x=2.625, y=2.0, width=3.25, font_family="Helvetica", font_size=14,
        alignment=TextAlignment(alignment),
    )
    # Offset from the page edge so the right-aligned line is not clipped.
    panel = Panel(
        id="front-panel", position=PanelPosition.FRONT,
        x=1.5, y=0.0, width=5.25, height=5.5, text_elements=[text],
    )
    card = Card(
        name="rich-parity", template_id="rich-parity",
        fold_type=FoldType.HALF_FOLD, panels=[panel],
    )
    return compile_card(card, CompileContext(impose=False, emit_fold_lines=False))


@pytest.mark.parametrize("alignment", ["left", "center", "right"])
def test_mixed_style_line_matches_in_every_backend(
    alignment: str,
    tmp_path: Path,
    rasterize_svg: Callable[[Path, int], Image.Image],
    rasterize_pdf: Callable[[Path, int], Image.Image],
    render_png: Callable[..., Image.Image],
    text_matches: Callable[[Image.Image, Image.Image], tuple[bool, str]],
) -> None:
    commands = _commands(alignment)
    assert len({c.run.origin.y for c in commands if isinstance(c, DrawText)}) == 1

    svg_path, pdf_path = tmp_path / "line.svg", tmp_path / "line.pdf"
    SVGRenderer().render(commands, svg_path)
    IRReportLabRenderer().render(commands, pdf_path)
    svg, pdf = rasterize_svg(svg_path, DPI), rasterize_pdf(pdf_path, DPI)
    png = render_png(commands, DPI, f"rich-parity-{alignment}")

    ink = ImageChops.difference(pdf, Image.new("RGB", pdf.size, (255, 255, 255))).getbbox()
    assert ink is not None
    left, _, right, _ = ink
    edge = {"left": left, "center": (left + right) / 2, "right": right}[alignment]
    assert abs(edge - _ANCHOR_PX) <= _ANCHOR_TOLERANCE_PX, f"PDF ink box {ink}"

    for name, image in (("svg", svg), ("png", png)):
        matched, detail = text_matches(image, pdf)
        assert matched, f"{name} differs from the PDF: {detail}"
