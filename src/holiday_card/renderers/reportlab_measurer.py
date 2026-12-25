"""ReportLab-backed ``TextMeasurer`` (issue #75).

Measures the IR ``font_id`` exactly as ``Canvas.stringWidth`` did when the
compiler owned a throwaway canvas: base-14 names use ReportLab's AFM
metrics, curated names their registered TTFs.
"""

from __future__ import annotations

import unicodedata

from reportlab.pdfbase.pdfmetrics import getAscentDescent, getFont, stringWidth

from holiday_card.renderers.font_registry import (
    ensure_default_fonts_registered,
    known_font_ids,
    resolve_font_id,
)

__all__ = ["ReportLabTextMeasurer"]

# Control characters and combining marks: the backends cannot draw the former
# or position the latter, whatever the font's cmap says.
_UNDRAWABLE_CATEGORIES = frozenset({"Cc", "Mn", "Mc", "Me"})


class ReportLabTextMeasurer:
    """``TextMeasurer`` over ``reportlab.pdfbase.pdfmetrics``."""

    def __init__(self) -> None:
        # Curated TTFs are unknown to ReportLab until registered (KeyError).
        ensure_default_fonts_registered()

    def string_width(self, text: str, font_id: str, size_pt: float) -> float:
        """Advance width in points (same call ``Canvas.stringWidth`` makes)."""
        return float(stringWidth(text, font_id, size_pt))

    def ascent_descent(self, font_id: str, size_pt: float) -> tuple[float, float]:
        """``(ascent, descent)`` in points, from the font's metrics."""
        ascent, descent = getAscentDescent(font_id, size_pt)
        return (ascent, descent)

    def known_font_ids(self) -> frozenset[str]:
        """The bundled base-14 + curated catalog."""
        return known_font_ids()

    def missing_glyphs(self, text: str, font_id: str) -> tuple[str, ...]:
        """Characters with no glyph (or glyph 0), plus every control and combining mark.

        Strict: newline, tab and absent spaces are reported too; the compiler
        repairs those first (``core.printable_text.normalize_text``).
        """
        # The resolved name is the embedded TTF; "Helvetica" itself is an AFM font.
        glyphs = getFont(resolve_font_id(font_id)).face.charToGlyph
        return tuple(
            char
            for char in dict.fromkeys(text)
            if not glyphs.get(ord(char))
            or unicodedata.category(char) in _UNDRAWABLE_CATEGORIES
        )
