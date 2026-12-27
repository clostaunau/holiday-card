"""``import_ai_asset``: an outside AI picture becomes a marked asset with a sidecar (#209)."""

from __future__ import annotations

import hashlib
import io
import os
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageCms, PngImagePlugin

from ai_fixtures import bake_fake_ai_asset
from holiday_card.core import ai_assets, ai_import
from holiday_card.core.ai_assets import (
    SRGB_PROFILE_NAME,
    ConsentRequiredError,
    ImagePayloadError,
    RailRefusedError,
)
from holiday_card.core.ai_import import ImportArgumentError, ImportResult, import_ai_asset
from holiday_card.core.ai_provenance import (
    IMPORT_CONSENT,
    is_ai_asset,
    read_ai_marker,
    record_consent,
    require_sidecar,
    sidecar_path_for,
)
from holiday_card.core.models import OccasionType
from icc_fixtures import display_p3_profile, p3_to_srgb

TERMS = "https://example.com/terms"
STAMP = "2026-12-27T10:00:00"


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "art" / "village.png"


def _import(source: Path, out: Path, **fields: Any) -> ImportResult:
    consent = source.parent / ".consent.json"
    record_consent(consent, IMPORT_CONSENT)
    base: dict[str, Any] = {
        "source": source, "out_path": out, "tool": "Higgsfield", "model": "nano_banana_3",
        "prompt": "gouache snowy village at dusk", "terms_urls": [TERMS],
        "occasion": OccasionType.CHRISTMAS, "consent_path": consent, "timestamp": STAMP,
    }
    return import_ai_asset(**{**base, **fields})


def _picture(mode: str = "RGB", size: tuple[int, int] = (31, 47)) -> Image.Image:
    """Every pixel differs from its neighbours, so any resample or shift shows."""
    img = Image.new("RGB", size)
    img.putdata([(x * 7 % 256, y * 5 % 256, (x * y) % 256)
                 for y in range(size[1]) for x in range(size[0])])
    if mode == "RGBA":
        img.putalpha(Image.linear_gradient("L").resize(size))
    return img


def _saved(path: Path, img: Image.Image, **options: Any) -> Path:
    img.save(path, **options)
    return path


def _assert_nothing_written(out: Path) -> None:
    assert not out.parent.exists()


# --- what is written ------------------------------------------------------------


def test_opaque_png_keeps_every_pixel_and_its_size(tmp_path: Path, out: Path) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    result = _import(source, out)
    with Image.open(out) as img:
        assert (img.format, img.mode, img.size) == ("PNG", "RGB", (31, 47))
        assert img.tobytes() == _picture().tobytes()
        assert img.info["icc_profile"]
        assert "dpi" not in img.info
    assert (result.width_px, result.height_px) == (31, 47)


def test_alpha_is_kept(tmp_path: Path, out: Path) -> None:
    _import(_saved(tmp_path / "v.png", _picture("RGBA")), out)
    with Image.open(out) as img:
        assert img.mode == "RGBA"
        assert img.tobytes() == _picture("RGBA").tobytes()


def test_alpha_channel_that_hides_nothing_is_dropped(tmp_path: Path, out: Path) -> None:
    # Many tools export RGBA with every pixel opaque; moo-a6 treats any alpha as translucent.
    img = _picture()
    img.putalpha(255)
    _import(_saved(tmp_path / "v.png", img), out)
    with Image.open(out) as baked:
        assert baked.mode == "RGB"
        assert baked.tobytes() == _picture().tobytes()


@pytest.mark.parametrize("mode", ["P", "L", "LA", "1"])
def test_other_eight_bit_modes_look_the_same(mode: str, tmp_path: Path, out: Path) -> None:
    img = _picture().convert("L").convert(mode)
    _import(_saved(tmp_path / "v.png", img), out)
    with Image.open(out) as baked:
        assert baked.mode == "RGB"
        assert baked.tobytes() == img.convert("RGB").tobytes()


@pytest.mark.parametrize(("name", "media_type"), [
    ("v.jpg", "image/jpeg"), ("v.webp", "image/webp"), ("v.png", "image/png"),
])
def test_media_type_comes_from_the_bytes(
    name: str, media_type: str, tmp_path: Path, out: Path
) -> None:
    source = _saved(tmp_path / name, _picture()).rename(tmp_path / "picture.dat")
    _import(source, out)
    assert require_sidecar(out).media_type == media_type


def test_exif_orientation_is_applied(tmp_path: Path, out: Path) -> None:
    img = Image.new("RGB", (40, 24), "white")
    img.paste("black", (0, 0, 40, 8))  # the stored top edge
    exif = Image.Exif()
    exif[0x0112] = 6  # shown turned 90 degrees clockwise: the top goes to the right
    _import(_saved(tmp_path / "v.jpg", img, exif=exif, quality=95), out)
    with Image.open(out) as baked:
        assert baked.size == (24, 40)
        assert baked.getpixel((22, 20))[0] < 40
        assert baked.getpixel((2, 20))[0] > 215
        assert not baked.getexif()


@pytest.mark.parametrize("alpha", [False, True])
def test_icc_profile_is_converted_to_srgb(alpha: bool, tmp_path: Path, out: Path) -> None:
    p3 = (200, 120, 90)
    img = Image.new("RGBA", (8, 8), (*p3, 128)) if alpha else Image.new("RGB", (8, 8), p3)
    _import(_saved(tmp_path / "v.png", img, icc_profile=display_p3_profile()), out)
    with Image.open(out) as baked:
        pixel = baked.getpixel((4, 4))
    expected = p3_to_srgb(p3)
    assert all(abs(a - b) <= 2 for a, b in zip(pixel[:3], expected, strict=True)), pixel
    assert max(abs(a - b) for a, b in zip(pixel[:3], p3, strict=True)) > 5
    assert pixel[3:] == ((128,) if alpha else ())


@pytest.mark.parametrize("mode", ["L", "LA", "1"])
def test_grey_picture_with_an_rgb_profile_is_converted(
    mode: str, tmp_path: Path, out: Path
) -> None:
    # Pillow writes these: .convert("L") on an sRGB-tagged picture keeps the profile.
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    img = _picture().convert("L").convert(mode)
    _import(_saved(tmp_path / "v.png", img, icc_profile=srgb), out)
    with Image.open(out) as baked:
        assert baked.tobytes() == img.convert("RGB").tobytes()


def test_other_metadata_is_dropped(tmp_path: Path, out: Path) -> None:
    info = PngImagePlugin.PngInfo()
    info.add_text("parameters", "secret workflow")
    exif = Image.Exif()
    exif[0x010F] = "Camera"
    _import(_saved(tmp_path / "v.png", _picture(), pnginfo=info, exif=exif, dpi=(72, 72)), out)
    data = out.read_bytes()
    assert b"secret workflow" not in data
    assert b"Camera" not in data


def test_sidecar_and_marker(tmp_path: Path, out: Path) -> None:
    source = _saved(tmp_path / "my village.png", _picture())
    result = _import(source, out, style="gouache")
    record = require_sidecar(out)  # the marker and the sidecar agree
    assert result.sidecar_path == sidecar_path_for(out)
    assert result.label == "nano_banana_3 via Higgsfield"
    assert record.origin == "imported"
    assert record.provider is None
    assert record.source_tool == "Higgsfield"
    assert record.source_name == "my village.png"
    assert record.source_sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert record.model == record.requested_model == "nano_banana_3"
    assert record.prompt == "gouache snowy village at dusk"
    assert record.style == "gouache"
    assert record.policy_urls == [TERMS]
    assert record.timestamp == STAMP
    assert (record.width_px, record.height_px) == (31, 47)
    assert record.cost_source == "unknown"
    assert record.request_shape is None
    assert record.native_ppi is None
    assert record.color_profile == SRGB_PROFILE_NAME
    assert record.commercial_use_determination == "UNREVIEWED"
    marker = read_ai_marker(out)
    assert marker is not None and marker.model == "nano_banana_3"
    assert str(tmp_path) not in sidecar_path_for(out).read_text()


def test_surrounding_spaces_are_trimmed(tmp_path: Path, out: Path) -> None:
    _import(_saved(tmp_path / "v.png", _picture()), out, tool=" Higgsfield ", model=" m ")
    assert _record_label(out) == "m via Higgsfield"


def _record_label(out: Path) -> str:
    from holiday_card.core.ai_provenance import ai_disclosure_label

    return ai_disclosure_label(require_sidecar(out))


# --- consent and rails ----------------------------------------------------------


def test_consent_is_required(tmp_path: Path, out: Path) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    with pytest.raises(ConsentRequiredError):
        _import(source, out, consent_path=tmp_path / "none.json")
    _assert_nothing_written(out)


@pytest.mark.parametrize(("fields", "category"), [
    ({"occasion": OccasionType.SYMPATHY}, "occasion"),
    ({"prompt": "Snoopy in the snow"}, "trademark"),
])
def test_rails_refuse_and_an_override_is_recorded(
    fields: dict[str, Any], category: str, tmp_path: Path, out: Path
) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    with pytest.raises(RailRefusedError):
        _import(source, out, **fields)
    _assert_nothing_written(out)

    _import(source, out, override=True, **fields)
    [reason] = require_sidecar(out).override_reasons
    assert reason.startswith(f"[{category}]")


# --- refused sources ------------------------------------------------------------


def _animated(path: Path) -> None:
    _picture().save(path, save_all=True, append_images=[_picture().rotate(180)])


def _truncated(path: Path) -> None:
    _picture(size=(200, 200)).save(path)
    path.write_bytes(path.read_bytes()[:2000])


def _bad_icc(path: Path) -> None:
    _picture().save(path, icc_profile=b"not a profile" * 20)


def _damaged_icc_png(path: Path) -> None:
    # Pillow reports a profile that does not decompress as None, without an error.
    _picture().save(path, icc_profile=display_p3_profile())
    data = bytearray(path.read_bytes())
    start = data.index(b"iCCP")
    length = struct.unpack(">I", data[start - 4:start])[0]
    data[start + 4 + length // 2] ^= 0xFF
    data[start + 4 + length:start + 8 + length] = struct.pack(
        ">I", zlib.crc32(bytes(data[start:start + 4 + length]))
    )
    path.write_bytes(data)


def _incomplete_icc_jpeg(path: Path) -> None:
    _picture().save(path, format="JPEG", icc_profile=display_p3_profile())
    data = path.read_bytes()
    tag = data.index(b"ICC_PROFILE\0") + 12
    path.write_bytes(data[:tag] + b"\x01\x02" + data[tag + 2:])  # "segment 1 of 2"


def _cmyk(path: Path) -> None:
    _picture().convert("CMYK").save(path, format="JPEG")


def _sixteen_bit_grey(path: Path) -> None:
    Image.new("I;16", (8, 8), 40000).save(path)


@pytest.mark.parametrize(("make", "reason"), [
    (_animated, "2 frames"),
    (_truncated, "could not be decoded"),
    (lambda p: p.write_text("OPENAI_API_KEY=sk-x"), "not a PNG, JPEG or WebP"),
    (lambda p: _picture().save(p, format="GIF"), "not a PNG, JPEG or WebP"),
    (_bad_icc, "colour profile"),
    (_damaged_icc_png, "colour profile"),
    (_incomplete_icc_jpeg, "colour profile"),
    (_cmyk, "CMYK"),
    (_sixteen_bit_grey, "I;16"),
], ids=["animated", "truncated", "text", "gif", "bad-icc", "damaged-icc", "incomplete-icc", "cmyk", "16-bit-grey"])
def test_unusable_source_is_refused(
    make: Any, reason: str, tmp_path: Path, out: Path
) -> None:
    source = tmp_path / "v.png"
    make(source)
    with pytest.raises(ImagePayloadError, match=reason):
        _import(source, out)
    _assert_nothing_written(out)


def test_too_many_pixels_are_refused(
    tmp_path: Path, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ai_assets, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(ImagePayloadError, match="megapixels"):
        _import(_saved(tmp_path / "v.png", _picture()), out)
    _assert_nothing_written(out)


def test_too_large_a_file_is_refused_before_it_is_read(
    tmp_path: Path, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    monkeypatch.setattr(ai_import, "MAX_IMAGE_BYTES", source.stat().st_size - 1)
    monkeypatch.setattr(io, "BytesIO", None)
    with pytest.raises(ImagePayloadError, match="limit"):
        _import(source, out)
    _assert_nothing_written(out)


def test_a_marked_asset_is_refused_as_a_source(tmp_path: Path, out: Path) -> None:
    source = bake_fake_ai_asset(tmp_path, size=(64, 96))
    with pytest.raises(ImportArgumentError, match="already"):
        _import(source, out)
    sidecar_path_for(source).unlink()  # the marker alone is enough
    with pytest.raises(ImportArgumentError, match="already"):
        _import(source, out)
    _assert_nothing_written(out)


def test_a_source_with_only_a_sidecar_is_refused(tmp_path: Path, out: Path) -> None:
    source = _saved(tmp_path / "old.png", _picture())
    sidecar_path_for(source).write_text("{}")
    assert is_ai_asset(source)
    with pytest.raises(ImportArgumentError, match="already"):
        _import(source, out)
    _assert_nothing_written(out)


def test_a_link_to_an_asset_is_refused(tmp_path: Path, out: Path) -> None:
    source = _saved(tmp_path / "old.png", _picture())
    sidecar_path_for(source).write_text("{}")
    link = tmp_path / "links" / "old.png"
    link.parent.mkdir()
    link.symlink_to(source)
    with pytest.raises(ImportArgumentError, match="already"):
        _import(link, out)


def test_paths_the_system_refuses_are_argument_errors(tmp_path: Path) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    with pytest.raises(ImportArgumentError, match="too long"):
        _import(source, tmp_path / f"{'x' * 300}.png")
    with pytest.raises(ImportArgumentError, match="too long|not a file"):
        _import(tmp_path / f"{'x' * 300}.png", tmp_path / "new.png")


@pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")
def test_source_name_with_a_backslash_is_refused(tmp_path: Path, out: Path) -> None:
    with pytest.raises(ImportArgumentError, match="backslash"):
        _import(_saved(tmp_path / "a\\b.png", _picture()), out)


@pytest.mark.parametrize("source", ["missing.png", "."])
def test_source_must_be_a_file(source: str, tmp_path: Path, out: Path) -> None:
    with pytest.raises(ImportArgumentError, match="not a file"):
        import_ai_asset(
            source=tmp_path / source, out_path=out, tool="T", model="m", prompt="p",
            terms_urls=[TERMS], occasion=OccasionType.CHRISTMAS,
            consent_path=tmp_path / "c.json", timestamp=STAMP,
        )


# --- refused arguments ----------------------------------------------------------


@pytest.mark.parametrize(("fields", "reason"), [
    ({"tool": "  "}, "--tool"),
    ({"model": ""}, "--model"),
    ({"prompt": "\n"}, "--prompt"),
    ({"tool": "Higgs\x07field"}, "--tool"),
    ({"model": "a\nb"}, "--model"),
    ({"terms_urls": []}, "--terms-url"),
    ({"terms_urls": [TERMS, "http://example.com"]}, "https"),
    ({"terms_urls": ["https://"]}, "https"),
    ({"terms_urls": ["https://exa mple.com"]}, "https"),
    ({"terms_urls": ["https://[bad"]}, "https"),
])
def test_bad_argument_is_refused(
    fields: dict[str, Any], reason: str, tmp_path: Path, out: Path
) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    with pytest.raises(ImportArgumentError, match=reason):
        _import(source, out, **fields)
    _assert_nothing_written(out)


def test_output_must_be_a_new_png(tmp_path: Path, out: Path) -> None:
    source = _saved(tmp_path / "v.png", _picture())
    before = source.read_bytes()
    with pytest.raises(ImportArgumentError, match="same file"):
        _import(source, source)
    with pytest.raises(ImportArgumentError, match=r"\.png"):
        _import(source, out.with_suffix(".jpg"))
    taken = _saved(tmp_path / "taken.png", _picture())
    with pytest.raises(ImportArgumentError, match="already exists"):
        _import(source, taken)
    orphan = tmp_path / "orphan.license.yaml"  # another picture's provenance
    orphan.write_text("keep me")
    with pytest.raises(ImportArgumentError, match="already exists"):
        _import(source, tmp_path / "orphan.png")
    dangling = tmp_path / "link.png"
    dangling.symlink_to(tmp_path / "elsewhere.png")
    with pytest.raises(ImportArgumentError, match="already exists"):
        _import(source, dangling)
    assert source.read_bytes() == before
    assert orphan.read_text() == "keep me"
    assert not (tmp_path / "elsewhere.png").exists()


def test_no_asset_is_left_when_the_sidecar_cannot_be_written(
    tmp_path: Path, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(ai_import, "write_sidecar", fail)
    with pytest.raises(OSError, match="disk full"):
        _import(_saved(tmp_path / "v.png", _picture()), out)
    assert not out.exists()
    assert not sidecar_path_for(out).exists()
