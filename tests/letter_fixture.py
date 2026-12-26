"""The 143-word inside letter of #199, on each of the three inside surfaces.

``SURFACES`` maps a surface name to the ``CardRequest`` fields that carry it;
``cli_args`` gives the matching ``create`` / ``preview`` flags.
"""

from __future__ import annotations

from pathlib import Path

_PARAGRAPHS = [
    f"Paragraph {n}: we had a **good** and busy year and hope that you did too, "
    "with plenty of good food and long walks."
    for n in range(1, 7)
]

LETTER_143_MARKDOWN = "\n\n".join(["Dear all,", *_PARAGRAPHS, "Love,\nThe Smiths"]) + "\n"
LETTER_143_PLAIN = LETTER_143_MARKDOWN.replace("**", "").strip()
_BODY = "\n\n".join(_PARAGRAPHS).replace("**", "")

SURFACES: dict[str, dict[str, str]] = {
    "markdown": {"inside_markdown": LETTER_143_MARKDOWN},
    "plain": {"inside_message": LETTER_143_PLAIN},
    "letter": {
        "salutation": "Dear all,",
        "inside_message": _BODY,
        "signoff": "Love,",
        "signature": "The Smiths",
    },
}


def cli_args(surface: str, tmp_path: Path) -> list[str]:
    """The CLI flags for ``surface``; the Markdown form is written to ``tmp_path``."""
    if surface == "markdown":
        path = tmp_path / "letter.md"
        path.write_text(LETTER_143_MARKDOWN, encoding="utf-8")
        return ["--inside-message-md", str(path)]
    flags = [(f"--{name.replace('_', '-')}", text) for name, text in SURFACES[surface].items()]
    return [arg for pair in flags for arg in pair]
