"""``ReportLabTextMeasurer`` is numerically identical to ``Canvas.stringWidth`` (#75)."""

from __future__ import annotations

import io

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase.pdfmetrics import getAscentDescent, getFont
from reportlab.pdfgen import canvas

from holiday_card.core.data_paths import data_path
from holiday_card.core.sentiments import load_sentiment_file
from holiday_card.renderers.font_registry import (
    CURATED_FONTS,
    FONT_MAP,
    ensure_default_fonts_registered,
    known_font_ids,
    resolve_font_id,
)
from holiday_card.renderers.reportlab_measurer import ReportLabTextMeasurer

FONT_IDS = sorted(set(FONT_MAP) | set(CURATED_FONTS))
SIZES = (7.5, 12, 36)
SAMPLE = "Merry Christmas — and a joyful, peaceful New Year! 0123 éñü"


@pytest.fixture(scope="module")
def reference() -> canvas.Canvas:
    ensure_default_fonts_registered()
    return canvas.Canvas(io.BytesIO(), pagesize=letter)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("font_id", FONT_IDS)
def test_string_width_matches_canvas(reference: canvas.Canvas, font_id: str, size: float) -> None:
    measured = ReportLabTextMeasurer().string_width(SAMPLE, font_id, size)
    assert measured == reference.stringWidth(SAMPLE, font_id, size)


@pytest.mark.parametrize("font_id", FONT_IDS)
def test_ascent_descent_matches_pdfmetrics(font_id: str) -> None:
    ensure_default_fonts_registered()
    assert ReportLabTextMeasurer().ascent_descent(font_id, 18) == getAscentDescent(font_id, 18)


def test_known_font_ids_is_the_registry_catalog() -> None:
    assert ReportLabTextMeasurer().known_font_ids() == known_font_ids()


def test_a_fresh_measurer_registers_the_fonts_itself() -> None:
    # Curated TTFs are unknown to ReportLab until registered: the measurer
    # must not rely on some earlier caller having done it.
    assert ReportLabTextMeasurer().string_width("Hi", "Caveat", 10) > 0


# ---------------------------------------------------------------------------
# missing_glyphs (#197)
# ---------------------------------------------------------------------------


def test_missing_glyphs_reports_distinct_characters_in_order() -> None:
    assert ReportLabTextMeasurer().missing_glyphs("李a雷李", "Cormorant") == ("李", "雷")


def test_missing_glyphs_uses_the_embedded_font_not_the_afm() -> None:
    # The base-14 AFM font has neither; the Liberation Sans that is drawn has both.
    assert ReportLabTextMeasurer().missing_glyphs("Ж♥", "Helvetica") == ()


def test_missing_glyphs_is_per_font() -> None:
    measurer = ReportLabTextMeasurer()
    assert measurer.missing_glyphs("Ωế", "Caveat") == ("Ω", "ế")
    assert measurer.missing_glyphs("Ωế", "Cormorant") == ()


@pytest.mark.parametrize("char", ["\u0301", "\n", "\t", "\x1b", "\x00"], ids=ascii)
@pytest.mark.parametrize("font_id", FONT_IDS)
def test_missing_glyphs_reports_marks_and_controls(font_id: str, char: str) -> None:
    assert ReportLabTextMeasurer().missing_glyphs(f"a{char}b", font_id) == (char,)


@pytest.mark.parametrize("font_id", [f for f in FONT_IDS if f != "Inter"])
def test_missing_glyphs_reports_a_character_mapped_to_glyph_zero(font_id: str) -> None:
    # Every bundled font but Inter maps U+FFFF to glyph 0, the "missing" box.
    face = getFont(resolve_font_id(font_id)).face
    assert face.charToGlyph[0xFFFF] == 0
    assert ReportLabTextMeasurer().missing_glyphs("a\uffff", font_id) == ("\uffff",)


@pytest.mark.parametrize("font_id", FONT_IDS)
def test_every_curated_sentiment_character_is_in_every_font(font_id: str) -> None:
    root = data_path("sentiments")
    files = sorted(root.rglob("*.yaml"))
    assert len(files) == 70
    lines = [
        line
        for path in files
        for line in load_sentiment_file(*path.relative_to(root).with_suffix("").parts).sentiments
    ]
    assert lines
    # Lines are laid out one at a time, so a newline is never drawn.
    text = "".join(lines).replace("\n", "")
    assert ReportLabTextMeasurer().missing_glyphs(text, font_id) == ()
