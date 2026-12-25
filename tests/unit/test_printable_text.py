"""``core.printable_text``: repair what can be repaired, refuse the rest (#197)."""

from __future__ import annotations

import pytest

from holiday_card.core.errors import (
    CardContentError,
    MissingGlyphError,
    TextOverflowError,
)
from holiday_card.core.printable_text import normalize_text, require_glyphs
from holiday_card.core.text_measure import TextMeasurer
from holiday_card.renderers.reportlab_measurer import ReportLabTextMeasurer

_INVISIBLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x180E, 0x180E),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x206F),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xE0020, 0xE007F),
    (0xE0100, 0xE01EF),
)
_WHERE = "christmas-classic/inside_right/message"


@pytest.fixture(scope="module")
def measurer() -> TextMeasurer:
    return ReportLabTextMeasurer()


def _error(text: str, measurer: TextMeasurer, font_id: str = "Cormorant") -> str:
    with pytest.raises(MissingGlyphError) as exc:
        require_glyphs(text, font_id, _WHERE, measurer)
    return str(exc.value)


def test_content_errors_are_value_errors() -> None:
    # The CLI maps ValueError to exit 2 and ``validate`` reports it.
    assert issubclass(CardContentError, ValueError)
    assert issubclass(MissingGlyphError, CardContentError)
    assert issubclass(TextOverflowError, CardContentError)


def test_nfd_name_is_composed(measurer: TextMeasurer) -> None:
    assert normalize_text("Jose\u0301 Zoe\u0308", "Caveat", measurer) == "Jos\u00e9 Zo\u00eb"


@pytest.mark.parametrize(
    "separator", ["\r\n", "\r", "\v", "\f", "\x85", "\u2028", "\u2029", "\n"], ids=ascii
)
def test_line_separators_become_newlines(separator: str, measurer: TextMeasurer) -> None:
    assert normalize_text(f"a{separator}b", "Lato", measurer) == "a\nb"
    assert normalize_text(f"a{separator}{separator}b", "Lato", measurer) == "a\n\nb"


def test_tab_becomes_a_space(measurer: TextMeasurer) -> None:
    assert normalize_text("a\tb", "Lato", measurer) == "a b"


@pytest.mark.parametrize(
    ("first", "last"), _INVISIBLE_RANGES, ids=[f"U+{lo:04X}" for lo, _hi in _INVISIBLE_RANGES]
)
def test_invisible_characters_are_removed(first: int, last: int, measurer: TextMeasurer) -> None:
    for code in range(first, last + 1):
        assert normalize_text(f"a{chr(code)}b", "Helvetica", measurer) == "ab", f"U+{code:04X}"


def test_an_invisible_character_does_not_block_composition(measurer: TextMeasurer) -> None:
    assert normalize_text("Jose\u200d\u0301", "Lato", measurer) == "Jos\u00e9"


@pytest.mark.parametrize("char", ["\u0600", "\u06dd", "\u2065", "\ufffc"], ids=ascii)
def test_other_format_characters_are_not_dropped(char: str, measurer: TextMeasurer) -> None:
    # Visible Arabic signs are category Cf too: dropping them would lose content.
    assert normalize_text(f"a{char}b", "Lato", measurer) == f"a{char}b"


def test_space_missing_from_the_font_becomes_a_plain_space(measurer: TextMeasurer) -> None:
    assert measurer.missing_glyphs("\u3000", "Lato") == ("\u3000",)
    assert normalize_text("a\u3000b", "Lato", measurer) == "a b"


@pytest.mark.parametrize("space", ["\u00a0", "\u2009", "\u202f"], ids=ascii)
def test_space_the_font_has_is_kept(space: str, measurer: TextMeasurer) -> None:
    assert measurer.missing_glyphs(space, "Helvetica") == ()
    assert normalize_text(f"a{space}b", "Helvetica", measurer) == f"a{space}b"


@pytest.mark.parametrize(
    "text",
    ["", " ", "Merry Christmas!", "  two  spaces ", "line one\nline two\n\nstanza",
     "“Joy” — peace… É ñ ü"],
    ids=ascii,
)
def test_ordinary_text_is_unchanged(text: str, measurer: TextMeasurer) -> None:
    assert normalize_text(text, "Cormorant", measurer) == text
    require_glyphs(text.replace("\n", ""), "Cormorant", _WHERE, measurer)


def test_message_names_characters_code_points_font_and_emoji(measurer: TextMeasurer) -> None:
    assert _error("Dear 李雷李,", measurer) == (
        "font 'Cormorant' cannot draw '李' (U+674E CJK UNIFIED IDEOGRAPH-674E), "
        "'雷' (U+96F7 CJK UNIFIED IDEOGRAPH-96F7) in christmas-classic/inside_right/message. "
        "Emoji are not supported; remove or replace the character."
    )


@pytest.mark.parametrize(
    ("char", "shown"),
    [
        ("\u0302", "cannot draw U+0302 COMBINING CIRCUMFLEX ACCENT in"),
        ("\x1b", "cannot draw U+001B in"),
        ("\u3000", "cannot draw U+3000 IDEOGRAPHIC SPACE in"),
    ],
    ids=ascii,
)
def test_marks_and_unprintable_characters_are_shown_by_code_point(
    char: str, shown: str, measurer: TextMeasurer
) -> None:
    message = _error(f"x{char}", measurer, "Lato")
    assert shown in message
    assert char not in message


def test_message_for_a_lone_surrogate_can_be_encoded(measurer: TextMeasurer) -> None:
    text = normalize_text("a\ud83c", "Lato", measurer)
    message = _error(text, measurer, "Lato")
    assert "cannot draw U+D83C in" in message
    message.encode("utf-8")
