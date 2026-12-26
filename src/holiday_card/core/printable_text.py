"""Make user text printable, or refuse it (#197).

A font draws a box, or nothing, for a character it lacks, and no backend
positions combining marks. ``normalize_text`` repairs what can be repaired
without losing anything visible; ``require_glyphs`` refuses what is left. The
compiler runs the first before layout and the second on the text it emits.
"""

from __future__ import annotations

import re
import unicodedata

from holiday_card.core.errors import MissingGlyphError
from holiday_card.core.text_measure import TextMeasurer

__all__ = ["normalize_text", "require_glyphs"]

# CRLF first, so it is one break: CR, VT, FF, NEL, LINE and PARAGRAPH SEPARATOR.
_LINE_BREAKS = re.compile("\r\n|[\r\v\f\x85\u2028\u2029]")

# Characters with no visible form that some fonts draw as a mark or a box: soft
# hyphen, joiners, direction controls, variation selectors, BOM, tags. Not all
# of category Cf, which also holds visible Arabic signs.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f"
    "\ufe00-\ufe0f\ufeff\U000e0020-\U000e007f\U000e0100-\U000e01ef]"
)


def normalize_text(text: str, font_id: str, measurer: TextMeasurer) -> str:
    """Return ``text`` as ``font_id`` can print it, without visible loss.

    Line separators become ``\\n``, invisible characters go, decomposed
    letters are composed (NFC), tabs become spaces, and a space the font lacks
    becomes a plain one.
    """
    text = _LINE_BREAKS.sub("\n", text)
    text = _INVISIBLE.sub("", text)
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\t", " ")
    absent = {
        ord(char): " "
        for char in measurer.missing_glyphs(text, font_id)
        if unicodedata.category(char) == "Zs"
    }
    return text.translate(absent)


def require_glyphs(text: str, font_id: str, where: str, measurer: TextMeasurer) -> None:
    """Raise ``MissingGlyphError`` naming every character ``font_id`` cannot draw."""
    missing = measurer.missing_glyphs(text, font_id)
    if missing:
        raise MissingGlyphError(
            f"font {font_id!r} cannot draw {', '.join(map(_describe, missing))} in {where}. "
            "Emoji are not supported; remove or replace the character."
        )


def _describe(char: str) -> str:
    # A mark would sit on the quote, and a control or surrogate may not encode.
    label = f"U+{ord(char):04X} {unicodedata.name(char, '')}".rstrip()
    if unicodedata.category(char).startswith("M") or not char.isprintable():
        return label
    return f"'{char}' ({label})"
