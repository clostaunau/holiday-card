"""A character the font cannot draw is refused and nothing is written (#197)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PIL import ImageChops
from typer.testing import CliRunner, Result

from holiday_card.cli import app
from rasterize import rasterize_pdf

runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_EMOJI_HINT = "Emoji are not supported; remove or replace the character."


def _run(*args: str) -> Result:
    return runner.invoke(app, list(args))


def _plain(result: Result) -> str:
    """Output without colour codes, on one line (CI forces colour)."""
    return " ".join(_ANSI.sub("", result.output).split())


def _assert_refused(result: Result, character: str, font: str) -> None:
    output = _plain(result)
    assert result.exit_code == 2, output
    assert f"font '{font}' cannot draw {character}" in output
    assert _EMOJI_HINT in output


_LI = "'李' (U+674E CJK UNIFIED IDEOGRAPH-674E)"


@pytest.mark.parametrize("ext", ["pdf", "svg"])
@pytest.mark.parametrize(
    ("flag", "value", "font"),
    [
        ("--message", "李 Merry", "PlayfairDisplay"),
        ("--inside-message", "李 Merry", "Cormorant"),
        ("--inside-message-md", "Dear **李** friend", "Cormorant-Bold"),
        ("--salutation", "Dear 李,", "Cormorant"),
        ("--signoff", "李 Love,", "Cormorant"),
        ("--signature", "李", "Cormorant"),
        ("--ps", "PS 李", "Cormorant"),
    ],
)
def test_create_refuses_and_writes_nothing(
    flag: str, value: str, font: str, ext: str, tmp_path: Path
) -> None:
    if flag == "--inside-message-md":
        letter = tmp_path / "letter.md"
        letter.write_text(value, encoding="utf-8")
        value = str(letter)
    out = tmp_path / "new" / f"card.{ext}"

    result = _run("create", "christmas-classic", flag, value, "-o", str(out))

    _assert_refused(result, _LI, font)
    assert not out.parent.exists()


@pytest.mark.parametrize(
    ("message", "character"),
    [
        ("Merry Christmas 🎄", "'🎄' (U+1F384 CHRISTMAS TREE)"),
        # The invisible variation selector is dropped, so the snowflake is named alone.
        ("Love \u2744\ufe0f", "'❄' (U+2744 SNOWFLAKE) in"),
        # No precomposed letter exists.
        ("x\u0302", "U+0302 COMBINING CIRCUMFLEX ACCENT in"),
    ],
    ids=["emoji", "emoji-with-selector", "unpositioned-mark"],
)
def test_message_names_the_character(message: str, character: str, tmp_path: Path) -> None:
    out = tmp_path / "card.pdf"
    result = _run("create", "christmas-classic", "-m", message, "-o", str(out))
    _assert_refused(result, character, "PlayfairDisplay")
    assert not out.exists()


def test_moo_a6_refuses_and_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "moo"
    result = _run(
        "create", "christmas-classic", "--salutation", "Dear 李雷,",
        "--export-for", "moo-a6", "-o", str(out),
    )
    _assert_refused(result, f"{_LI}, '雷' (U+96F7 CJK UNIFIED IDEOGRAPH-96F7)", "Cormorant")
    assert not out.exists()


def test_preview_refuses_and_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "new" / "card.png"
    result = _run(
        "preview", "christmas-classic", "--salutation", "Dear 李,", "--no-open", "-o", str(out)
    )
    _assert_refused(result, _LI, "Cormorant")
    assert not out.parent.exists()


def test_an_existing_output_file_is_left_untouched(tmp_path: Path) -> None:
    out = tmp_path / "card.pdf"
    out.write_bytes(b"last year's card")
    result = _run("create", "christmas-classic", "-m", "李", "-o", str(out))
    _assert_refused(result, _LI, "PlayfairDisplay")
    assert out.read_bytes() == b"last year's card"


def test_signature_font_decides(tmp_path: Path) -> None:
    refused, drawn = tmp_path / "caveat.pdf", tmp_path / "default.pdf"
    base = ("create", "christmas-classic", "--signature", "Ω")

    result = _run(*base, "--signature-font", "Caveat", "-o", str(refused))
    _assert_refused(result, "'Ω' (U+03A9 GREEK CAPITAL LETTER OMEGA)", "Caveat")
    assert not refused.exists()

    result = _run(*base, "-o", str(drawn))
    assert result.exit_code == 0, _plain(result)
    assert drawn.exists()


def test_decomposed_name_draws_like_the_composed_one(tmp_path: Path) -> None:
    def render(name: str, message: str, signature: str) -> Path:
        out = tmp_path / name
        result = _run(
            "create", "christmas-classic", "-m", message,
            "--signature", signature, "--signature-font", "Caveat", "-o", str(out),
        )
        assert result.exit_code == 0, _plain(result)
        return out

    composed = rasterize_pdf(render("nfc.pdf", "Jos\u00e9 \u00c3", "Zo\u00eb"), 144)
    decomposed = rasterize_pdf(render("nfd.pdf", "Jose\u0301 A\u0303", "Zoe\u0308"), 144)
    unaccented = rasterize_pdf(render("ascii.pdf", "Jose A", "Zoe"), 144)

    assert ImageChops.difference(composed, decomposed).getbbox() is None
    assert ImageChops.difference(composed, unaccented).getbbox() is not None
