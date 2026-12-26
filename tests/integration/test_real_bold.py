"""The bold a PDF prints is the bold file the project ships (#194).

ReportLab shares one face between fonts whose TTFs carry the same PostScript
name, so ``**bold**`` in Cormorant and Playfair Display used to print as
regular weight. These tests read the embedded font program, the ink and the
TTF advances, not ReportLab's own idea of which font it used.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pikepdf
import pytest
from fontTools.ttLib import TTFont

from holiday_card.core.compiler import compile_card
from holiday_card.core.generators import CardGenerator
from holiday_card.core.markdown import parse_markdown
from holiday_card.core.models import Card
from holiday_card.core.render_ir import (
    RGBA,
    BeginPage,
    DrawText,
    EndPage,
    Point,
    TextRun,
)
from holiday_card.renderers.font_registry import (
    known_font_ids,
    resolve_font_id,
    ttf_path_for,
)
from holiday_card.renderers.pdfx_preflight import preflight_pdfx1a
from holiday_card.renderers.reportlab_backend import IRReportLabRenderer
from rasterize import rasterize_pdf

LETTER = "Dear friends, **Merry Christmas** and ***joy*** to *all*.\n"

# Bold font_id -> the same slope at regular weight.
REGULAR_OF = {
    "Cormorant-Bold": "Cormorant",
    "Cormorant-BoldItalic": "Cormorant-Italic",
    "PlayfairDisplay-Bold": "PlayfairDisplay",
    "PlayfairDisplay-BoldItalic": "PlayfairDisplay-Italic",
}


def _render_line(font_id: str, out_dir: Path) -> Path:
    """One 36 pt line of ``font_id``, alone on a page."""
    path = out_dir / f"{font_id}.pdf"
    run = TextRun(
        text="Merry Christmas", origin=Point(x=20, y=40), font_id=font_id,
        size_pt=36, color=RGBA(r=0, g=0, b=0),
    )
    IRReportLabRenderer().render(
        [BeginPage(width=400, height=100), DrawText(run=run), EndPage()], path,
    )
    return path


def _embedded_fonts(path: Path) -> list[tuple[str, str, int]]:
    """``(/BaseFont, /FontName, OS/2 weight)`` of each font on page 1.

    Raises on a font that is listed but not embedded.
    The weight comes from the embedded program's ``OS/2`` table. Its ``name``
    table is no use: the shipped bold files call themselves Light / Regular.
    """
    fonts = []
    with pikepdf.open(path) as pdf:
        for font in pdf.pages[0].Resources.Font.values():
            descriptor = font.FontDescriptor
            with TTFont(io.BytesIO(descriptor.FontFile2.read_bytes())) as ttf:
                weight = ttf["OS/2"].usWeightClass
            fonts.append((str(font.BaseFont), str(descriptor.FontName), weight))
    return fonts


def _ink(path: Path) -> float:
    """Summed darkness of page 1 at 144 DPI, in fully black pixels."""
    histogram = rasterize_pdf(path, 144).convert("L").histogram()
    return sum((255 - level) * count for level, count in enumerate(histogram)) / 255


def _letter_card() -> Card:
    """christmas-classic with ``LETTER`` as its inside message (Cormorant)."""
    card = CardGenerator().create_card("christmas-classic")
    message = next(
        text for panel in card.panels for text in panel.text_elements if text.id == "message"
    )
    message.rich_content = parse_markdown(LETTER)
    return card


@pytest.mark.parametrize("font_id", sorted(REGULAR_OF))
def test_pdf_embeds_the_bold_file(font_id: str, tmp_path: Path) -> None:
    weights = [weight for _, _, weight in _embedded_fonts(_render_line(font_id, tmp_path))]
    assert weights == [700]


@pytest.mark.parametrize("font_id", sorted(REGULAR_OF))
def test_bold_has_more_ink_than_regular(font_id: str, tmp_path: Path) -> None:
    bold = _ink(_render_line(font_id, tmp_path))
    regular = _ink(_render_line(REGULAR_OF[font_id], tmp_path))
    assert regular > 0
    assert bold / regular > 1.3


@pytest.mark.parametrize("font_id", sorted(known_font_ids()))
def test_embedded_font_names_are_valid_and_consistent(font_id: str, tmp_path: Path) -> None:
    ((base_font, font_name, _),) = _embedded_fonts(_render_line(font_id, tmp_path))
    assert re.fullmatch(r"/[A-Z]{6}\+[A-Za-z0-9-]{1,63}", base_font), base_font
    assert font_name == base_font
    assert base_font.endswith(f"+{resolve_font_id(font_id)}")


def test_text_after_a_bold_span_starts_where_the_bold_ends() -> None:
    """Every backend draws at these positions, so this covers SVG and PNG too."""
    runs = [cmd.run for cmd in compile_card(_letter_card()) if isinstance(cmd, DrawText)]
    index = next(i for i, run in enumerate(runs) if run.font_id == "Cormorant-Bold")
    bold, following = runs[index], runs[index + 1]
    assert (bold.text, following.text) == (" Merry Christmas", " and")
    assert following.origin.y == bold.origin.y

    with TTFont(ttf_path_for("Cormorant-Bold")) as ttf:
        cmap, hmtx = ttf.getBestCmap(), ttf["hmtx"]
        units = sum(hmtx[cmap[ord(char)]][0] for char in bold.text)
        expected = units * bold.size_pt / ttf["head"].unitsPerEm
    assert following.origin.x - bold.origin.x == pytest.approx(expected, abs=0.05)


@pytest.mark.pdfx
def test_moo_a6_letter_embeds_real_bold(tmp_path: Path) -> None:
    paths = CardGenerator().generate(_letter_card(), tmp_path / "moo", target="moo-a6")
    assert len(paths) == 4
    assert {path.name: preflight_pdfx1a(path) for path in paths} == {
        path.name: [] for path in paths
    }
    weights = {
        base_font.partition("+")[2]: weight
        for path in paths
        for base_font, _, weight in _embedded_fonts(path)
    }
    assert weights.get("Cormorant-Bold") == 700, weights
    assert weights.get("Cormorant-BoldItalic") == 700, weights
