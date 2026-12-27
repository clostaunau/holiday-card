"""``ai-asset import`` end to end: exit codes, disclosure, rail 8 and print checks (#209).

No API key is set and the suite's socket guard is on, so a network call fails.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pikepdf
import pytest
import yaml
from PIL import Image
from typer.testing import CliRunner, Result

from holiday_card.cli.commands import app
from holiday_card.core.ai_provenance import default_consent_path, sidecar_path_for
from holiday_card.core.data_paths import data_path
from holiday_card.renderers.pdfx_preflight import preflight_pdfx1a

runner = CliRunner()
LABEL = "nano_banana_3 via Higgsfield"
ART = Path("art/village.png")
OPTIONS = {
    "--tool": "Higgsfield", "--model": "nano_banana_3",
    "--prompt": "gouache snowy village at dusk, no people, no text",
    "--terms-url": "https://example.com/terms", "--occasion": "christmas", "-o": str(ART),
}


def _plain(result: Result) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", result.output)


@pytest.fixture(autouse=True)
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    Image.new("RGB", (1398, 1796), (40, 60, 110)).save("village.png")
    return tmp_path


def _import(*extra: str, source: str = "village.png", accept: bool = True,
            **changed: str | None) -> Result:
    options = {**OPTIONS, **{f"--{k.replace('_', '-')}": v for k, v in changed.items()}}
    args = [part for name, value in options.items() if value is not None for part in (name, value)]
    accepted = ["--accept-ai-terms"] if accept else []
    return runner.invoke(app, ["ai-asset", "import", source, *args, *accepted, *extra])


def _template(**front: object) -> str:
    doc = yaml.safe_load((data_path("templates") / "christmas" / "classic.yaml").read_text())
    doc["id"] = "village"
    next(p for p in doc["panels"] if p["position"] == "front").update(front)
    Path("card.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    return "card.yaml"


def test_import_writes_the_asset_and_says_what_was_not_checked() -> None:
    result = _import()
    out = _plain(result)
    assert result.exit_code == 0, out
    assert ART.is_file() and sidecar_path_for(ART).is_file()
    assert "1398x1796" in out
    assert "village.license.yaml" in out
    assert "not verified" in out


def test_consent_is_asked_for_once_and_separately() -> None:
    from holiday_card.core.ai_provenance import record_consent
    from holiday_card.core.ai_providers import AIProvider

    for provider in AIProvider:
        record_consent(default_consent_path(), provider)
    refused = _import(accept=False)
    assert refused.exit_code == 3, _plain(refused)
    assert "--accept-ai-terms" in _plain(refused)
    assert not ART.parent.exists()

    assert _import().exit_code == 0
    args = [part for option in {**OPTIONS, "-o": "art/two.png"}.items() for part in option]
    again = runner.invoke(app, ["ai-asset", "import", "village.png", *args])
    assert again.exit_code == 0, _plain(again)


@pytest.mark.parametrize("changed", [
    {"occasion": "sympathy"}, {"prompt": "Snoopy in the snow"},
])
def test_rails_exit_5_and_an_override_prints_the_reason(changed: dict[str, str]) -> None:
    refused = _import(**changed)
    assert refused.exit_code == 5, _plain(refused)
    assert not ART.parent.exists()

    overridden = _import("--i-know-what-im-doing", **changed)
    assert overridden.exit_code == 0, _plain(overridden)
    assert "overriding" in _plain(overridden)


@pytest.mark.parametrize(("changed", "needle"), [
    ({"tool": " "}, "--tool"),
    ({"model": " "}, "--model"),
    ({"prompt": " "}, "--prompt"),
    ({"terms_url": "http://example.com"}, "https"),
    ({"occasion": "arbor-day"}, "occasion"),
    ({"tool": None}, "--tool"),
    ({"occasion": None}, "--occasion"),
    ({"terms_url": None}, "--terms-url"),
])
def test_usage_errors_exit_2_and_never_record_consent(
    changed: dict[str, str | None], needle: str
) -> None:
    result = _import(**changed)
    assert result.exit_code == 2, _plain(result)
    assert needle in _plain(result)
    assert not ART.parent.exists()
    assert not default_consent_path().exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can write")
@pytest.mark.parametrize("locked", ["art", "config"])
def test_a_directory_that_cannot_be_written_exits_4(locked: str) -> None:
    directory = Path(locked)
    directory.mkdir()
    directory.chmod(0o500)
    try:
        result = _import()
    finally:
        directory.chmod(0o700)
    assert result.exit_code == 4, _plain(result)
    assert "cannot write" in _plain(result)
    assert not ART.exists()


def test_unreadable_source_exits_2_without_a_traceback() -> None:
    Path("notes.png").write_text("not a picture")
    result = _import(source="notes.png")
    assert result.exit_code == 2, _plain(result)
    assert "PNG, JPEG or WebP" in _plain(result)
    assert not ART.parent.exists()


def test_existing_output_and_reimport_exit_2() -> None:
    assert _import().exit_code == 0
    before = ART.read_bytes(), sidecar_path_for(ART).read_bytes()
    assert "already exists" in _plain(result := _import())
    assert result.exit_code == 2
    again = _import(source=str(ART))
    assert again.exit_code == 2
    assert (ART.read_bytes(), sidecar_path_for(ART).read_bytes()) == before


@pytest.mark.parametrize("ext", ["pdf", "svg"])
def test_card_with_an_imported_background_discloses_it(ext: str) -> None:
    assert _import().exit_code == 0
    result = runner.invoke(
        app, ["create", _template(background_image=str(ART)), "-o", f"card.{ext}"]
    )
    out = _plain(result)
    assert result.exit_code == 0, out
    assert f"AI imagery: {LABEL} (disclosed in file metadata)" in " ".join(out.split())
    if ext == "svg":
        assert LABEL in Path("card.svg").read_text()
    else:
        with pikepdf.open("card.pdf") as pdf:
            assert str(pdf.docinfo["/Subject"]) == f"Contains AI-generated imagery ({LABEL})"


def test_moo_a6_export_discloses_it_and_passes_preflight() -> None:
    assert _import().exit_code == 0
    template = _template(background_image=str(ART))
    result = runner.invoke(app, ["create", template, "--export-for", "moo-a6", "-o", "moo"])
    assert result.exit_code == 0, _plain(result)
    with pikepdf.open("moo/front.pdf") as pdf:
        assert LABEL in str(pdf.docinfo["/Subject"])
    assert preflight_pdfx1a(Path("moo/front.pdf")) == []


def test_card_is_refused_without_the_sidecar() -> None:
    assert _import().exit_code == 0
    sidecar_path_for(ART).unlink()
    result = runner.invoke(
        app, ["create", _template(background_image=str(ART)), "-o", "card.pdf"]
    )
    assert result.exit_code == 2
    assert "ai-asset import" in " ".join(_plain(result).split())
    assert not Path("card.pdf").exists()


def test_an_import_is_never_a_photo() -> None:
    assert _import().exit_code == 0
    result = runner.invoke(
        app, ["create", "christmas-family-photo", "-i", str(ART), "-o", "card.pdf"]
    )
    assert result.exit_code == 2
    assert "rail 8" in _plain(result)


def test_a_small_import_is_still_too_small_to_print() -> None:
    Image.new("RGB", (400, 520), "navy").save("village.png")
    assert _import().exit_code == 0
    result = runner.invoke(
        app, ["create", _template(background_image=str(ART)), "-o", "card.pdf"]
    )
    assert result.exit_code == 2
    assert "PPI" in _plain(result)
    assert not Path("card.pdf").exists()


def test_generate_still_offers_only_its_own_providers() -> None:
    result = runner.invoke(app, ["ai-asset", "generate", "--provider", "imported"])
    assert result.exit_code == 2
    from holiday_card.core.ai_providers import AIProvider

    assert [p.value for p in AIProvider] == ["openai", "openrouter"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can read")
def test_a_source_that_cannot_be_read_exits_2() -> None:
    Path("village.png").chmod(0)
    result = _import()
    assert result.exit_code == 2, _plain(result)
    assert "readable" in _plain(result)
    assert not ART.parent.exists()
