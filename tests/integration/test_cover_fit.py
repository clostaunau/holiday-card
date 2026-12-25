"""A long cover greeting prints whole or is refused with nothing written (#200)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from holiday_card.cli import app

runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LINE_A = "Wishing you a warm and joyful Christmas"
_TOO_LONG = (
    "Happy Birthday to the most patient, generous and thoroughly wonderful grandmother "
    "anyone could ever hope to have, with all our love today and always"
)
_REFUSAL = (
    "Error: text does not fit in birthday-photo/front/greeting: at 14 pt it is 1.2 in tall "
    "and the space is 0.9 in. Shorten it, or use a template with more room."
)


def _run(*args: str) -> Result:
    return runner.invoke(app, list(args))


def _plain(result: Result) -> str:
    """Output without colour codes, on one line (CI forces colour)."""
    return " ".join(_ANSI.sub("", result.output).split())


@pytest.mark.parametrize("ext", ["pdf", "svg"])
def test_curated_cover_prints_in_full(ext: str, tmp_path: Path) -> None:
    args = ["create", "christmas-family-photo", "--voice", "warm", "--seed", "1"]
    out = tmp_path / f"card.{ext}"

    result = _run(*args, "-o", str(out))

    assert result.exit_code == 0, _plain(result)
    assert f"Picked cover: {_LINE_A}" in _plain(result)
    assert out.stat().st_size > 0
    if ext == "svg":
        drawn = re.findall(r"<text[^>]*>([^<]*)</text>", out.read_text(encoding="utf-8"))
    else:
        ir = json.loads(_run(*args, "--debug-emit-ir").stdout)
        drawn = [command["run"]["text"] for command in ir if command["cmd"] == "draw_text"]
    assert _LINE_A in " ".join(" ".join(drawn).split())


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
def test_over_long_cover_is_refused_and_writes_nothing(
    command: str, name: str, extra: tuple[str, ...], tmp_path: Path
) -> None:
    assert len(_TOO_LONG) == 148
    out = tmp_path / "new" / name

    result = _run(command, "birthday-photo", "-m", _TOO_LONG, *extra, "-o", str(out))

    assert result.exit_code == 2, _plain(result)
    assert _REFUSAL in _plain(result)
    assert not out.parent.exists()


def test_an_existing_output_file_is_left_untouched(tmp_path: Path) -> None:
    out = tmp_path / "card.pdf"
    out.write_bytes(b"last year's card")

    result = _run("create", "birthday-photo", "-m", _TOO_LONG, "-o", str(out))

    assert result.exit_code == 2, _plain(result)
    assert out.read_bytes() == b"last year's card"
