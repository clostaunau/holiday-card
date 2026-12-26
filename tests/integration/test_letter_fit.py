"""A long inside letter prints whole or is refused with nothing written (#199)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pytest
from typer.testing import CliRunner, Result

from holiday_card.cli import app
from holiday_card.core.data_paths import data_path
from letter_fixture import SURFACES, cli_args

runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_REFUSAL = re.compile(
    r"text does not fit in christmas-classic/inside_right/message: at 9 pt it is "
    r"\d+\.\d in tall and the space is 4\.5 in\. "
    r"Shorten it, or use a template with more room\."
)


def _run(*args: str) -> Result:
    return runner.invoke(app, list(args))


def _plain(result: Result) -> str:
    """Output without colour codes, on one line (CI forces colour)."""
    return " ".join(_ANSI.sub("", result.output).split())


def _signature_margins(commands: list[dict[str, Any]]) -> tuple[float, float]:
    """Inches from the signature's baseline to its panel's bottom and top edges."""
    panel: dict[str, Any] = {}
    for before, command in zip(commands, commands[1:], strict=False):
        if before["cmd"] == "begin_group" and command["cmd"] == "draw_shape":
            panel = command["geometry"]  # each panel group opens with its background
        elif command["cmd"] == "draw_text" and "The Smiths" in command["run"]["text"]:
            y = command["run"]["origin"]["y"]
            return (y - panel["y"]) / 72, (panel["y"] + panel["height"] - y) / 72
    raise AssertionError("the signature is not in the IR")


@pytest.mark.parametrize("ext", ["pdf", "svg"])
@pytest.mark.parametrize("surface", sorted(SURFACES))
def test_143_word_letter_keeps_its_signature(surface: str, ext: str, tmp_path: Path) -> None:
    args = ["create", "christmas-classic", *cli_args(surface, tmp_path)]
    out = tmp_path / f"card.{ext}"

    result = _run(*args, "-o", str(out))

    assert result.exit_code == 0, _plain(result)
    if ext == "svg":
        drawn = out.read_text(encoding="utf-8")
    else:
        drawn = pdfium.PdfDocument(out)[0].get_textpage().get_text_range()
    assert "The Smiths" in drawn

    ir = _run(*args, "--debug-emit-ir")
    bottom, top = _signature_margins(json.loads(ir.stdout))
    assert bottom >= 0.5
    assert top >= 0.5


@pytest.fixture
def long_letter(tmp_path: Path) -> Path:
    path = tmp_path / "long.md"
    paragraph = " ".join(["We had a good and busy year."] * 10)[:-1] + " indeed, all."
    path.write_text("\n\n".join([paragraph] * 17), encoding="utf-8")
    assert len(path.read_text(encoding="utf-8").split()) >= 1200
    return path


@pytest.mark.parametrize(
    ("command", "name", "extra"),
    [
        ("create", "card.pdf", ()),
        ("create", "card.svg", ()),
        ("create", "moo", ("--export-for", "moo-a6")),
        ("preview", "card.png", ("--no-open",)),
    ],
    ids=["pdf", "svg", "moo-a6", "preview"],
)
def test_1200_word_letter_is_refused_and_writes_nothing(
    command: str, name: str, extra: tuple[str, ...], long_letter: Path, tmp_path: Path
) -> None:
    out = tmp_path / "new" / name

    result = _run(
        command, "christmas-classic", "--inside-message-md", str(long_letter),
        *extra, "-o", str(out),
    )

    assert result.exit_code == 2, _plain(result)
    assert _REFUSAL.search(_plain(result)), _plain(result)
    assert not out.parent.exists()


def test_an_existing_output_file_is_left_untouched(long_letter: Path, tmp_path: Path) -> None:
    out = tmp_path / "card.pdf"
    out.write_bytes(b"last year's card")

    result = _run(
        "create", "christmas-classic", "--inside-message-md", str(long_letter), "-o", str(out)
    )

    assert result.exit_code == 2, _plain(result)
    assert out.read_bytes() == b"last year's card"


@pytest.mark.parametrize("command", ["create", "preview"])
def test_inside_text_past_the_panel_edge_writes_nothing(command: str, tmp_path: Path) -> None:
    classic = data_path("templates") / "christmas" / "classic.yaml"
    source = classic.read_text(encoding="utf-8")
    message = 'x: 0.5\n        y: 3.0\n        width: 3.25'
    assert source.count(message) == 1
    wide = tmp_path / "wide.yaml"
    wide.write_text(source.replace(message, message.replace("3.25", "6.0")), encoding="utf-8")
    out = tmp_path / "out" / ("card.png" if command == "preview" else "card.pdf")
    options = ["--no-open"] if command == "preview" else []

    result = _run(
        command, str(wide), "--inside-message", "Wishing you joy this season. " * 4,
        "-o", str(out), *options,
    )

    assert result.exit_code == 2, _plain(result)
    assert "in past the panel's right edge" in _plain(result)
    assert not out.exists()
