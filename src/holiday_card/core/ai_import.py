"""Import a picture made in another AI tool as a holiday-card AI asset (#209).

``ai-asset generate`` marks what it bakes. A picture from any other AI tool
carries no marker, so ``create`` would print it as ordinary art.
:func:`import_ai_asset` writes a marked copy and a provenance sidecar; the
existing disclosure, sidecar and photo-slot checks then apply to it. It makes
no network call and needs no API key.

The tool, model, prompt and terms are the user's statement: nothing here can
verify them, and the sidecar keeps ``commercial_use_determination:
UNREVIEWED``. Pixels are never resampled or cropped, so ``create`` still sees
an import that is too small to print.

Order: arguments, consent, rails, decode, write. A refusal writes nothing.
"""

from __future__ import annotations

import hashlib
import io
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageCms, ImageOps

from holiday_card.core.ai_assets import (
    MAX_IMAGE_BYTES,
    SRGB_PROFILE_NAME,
    ConsentRequiredError,
    ImageMediaType,
    ImagePayloadError,
    RailRefusedError,
    checked_image,
    save_marked_png,
)
from holiday_card.core.ai_provenance import (
    AI_MARKER_KEY,
    IMPORT_CONSENT,
    LicenseRecord,
    ai_disclosure_label,
    has_consented,
    sidecar_path_for,
    write_sidecar,
)
from holiday_card.core.ai_rails import evaluate_rails
from holiday_card.core.models import OccasionType

__all__ = [
    "ImportArgumentError",
    "ImportResult",
    "check_import_arguments",
    "import_ai_asset",
]


class ImportArgumentError(ValueError):
    """An argument of the import is not acceptable (CLI: exit 2)."""


@dataclass(frozen=True)
class ImportResult:
    """Outcome of a successful import."""

    asset_path: Path
    sidecar_path: Path
    width_px: int
    height_px: int
    label: str  # what a card that uses the asset discloses


def check_import_arguments(
    *,
    source: Path,
    out_path: Path,
    tool: str,
    model: str,
    prompt: str,
    terms_urls: Sequence[str],
) -> None:
    """Refuse bad arguments without decoding ``source`` or writing anything.

    Raises:
        ImportArgumentError: Naming the option and what is wrong with it.
    """
    for option, value in (("--tool", tool), ("--model", model), ("--prompt", prompt)):
        if not value.strip():
            raise ImportArgumentError(f"{option} is blank")
    for option, value in (("--tool", tool), ("--model", model)):
        # Both are printed in the metadata of every card that uses the asset.
        if not value.strip().isprintable():
            raise ImportArgumentError(f"{option} must be one line without control characters")
    if not terms_urls:
        raise ImportArgumentError("--terms-url is required")
    for url in terms_urls:
        if not _is_https_url(url):
            raise ImportArgumentError(f"--terms-url {url!r} is not an https:// address")

    try:
        _check_paths(source, out_path)
    except OSError as e:  # e.g. a name that is too long, or a directory that is off limits
        raise ImportArgumentError(f"{e.filename or source}: {e.strerror or e}") from e


def _check_paths(source: Path, out_path: Path) -> None:
    if not source.is_file():
        raise ImportArgumentError(f"{source} is not a file")
    if "\\" in source.name:  # the sidecar records a basename that is safe on every system
        raise ImportArgumentError(f"rename {source}: its name contains a backslash")
    if out_path.exists() and out_path.samefile(source):
        raise ImportArgumentError(
            f"--output is the same file as the source {source}; choose a new name"
        )
    if out_path.suffix.lower() != ".png":
        raise ImportArgumentError(f"--output {out_path} must end in .png")
    for path in (out_path, sidecar_path_for(out_path)):
        if os.path.lexists(path):  # a dangling symlink too: writing would follow it
            raise ImportArgumentError(f"{path} already exists; choose a new --output")
    # The real file's sidecar: a link does not hide what it points at.
    if sidecar_path_for(source.resolve()).exists() or sidecar_path_for(source).exists():
        raise _already_an_asset(source)


def import_ai_asset(
    *,
    source: Path,
    out_path: Path,
    tool: str,
    model: str,
    prompt: str,
    terms_urls: Sequence[str],
    occasion: OccasionType,
    consent_path: Path,
    timestamp: str,
    style: str | None = None,
    override: bool = False,
) -> ImportResult:
    """Write ``source`` as a marked sRGB PNG at ``out_path``, with its sidecar.

    Raises:
        ImportArgumentError: A bad argument, or a source that is already a
            holiday-card AI asset.
        ConsentRequiredError: The import acknowledgement is not recorded.
        RailRefusedError: A hard rail refused it and ``override`` is false.
        ImagePayloadError: ``source`` is not one usable PNG, JPEG or WebP.
    """
    check_import_arguments(
        source=source, out_path=out_path, tool=tool, model=model, prompt=prompt,
        terms_urls=terms_urls,
    )
    if not has_consented(consent_path, IMPORT_CONSENT):
        raise ConsentRequiredError(
            "Importing AI imagery requires a one-time consent acknowledgement first."
        )
    violations = evaluate_rails(occasion, prompt)
    if violations and not override:
        raise RailRefusedError(violations)

    data = _read_capped(source)
    img, media_type = _open_as_srgb(data, source)

    tool, model = tool.strip(), model.strip()
    record = LicenseRecord(
        origin="imported",
        source_tool=tool,
        source_name=source.name,
        source_sha256=hashlib.sha256(data).hexdigest(),
        prompt=prompt.strip(),
        style=style,
        requested_model=model,
        model=model,
        timestamp=timestamp,
        media_type=media_type,
        width_px=img.width,
        height_px=img.height,
        color_profile=SRGB_PROFILE_NAME,
        policy_urls=list(terms_urls),
        override_reasons=[f"[{v.category}] {v.reason}" for v in violations],
    )
    try:
        save_marked_png(img, out_path, model=model, timestamp=timestamp)
        sidecar = write_sidecar(out_path, record)
    except BaseException:
        # Neither file existed before; half an asset would only be refused later.
        out_path.unlink(missing_ok=True)
        sidecar_path_for(out_path).unlink(missing_ok=True)
        raise
    return ImportResult(
        asset_path=out_path,
        sidecar_path=sidecar,
        width_px=img.width,
        height_px=img.height,
        label=ai_disclosure_label(record),
    )


def _is_https_url(url: str) -> bool:
    if not url.isprintable() or " " in url:
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(parts.hostname)
    except ValueError:  # e.g. an unclosed IPv6 bracket
        return False


def _already_an_asset(source: Path) -> ImportArgumentError:
    return ImportArgumentError(
        f"{source} is already a holiday-card AI asset (it has a marker or a "
        f"{sidecar_path_for(source).name} sidecar); importing it would replace its provenance"
    )


def _read_capped(source: Path) -> bytes:
    try:
        if source.stat().st_size <= MAX_IMAGE_BYTES:
            with source.open("rb") as f:
                data = f.read(MAX_IMAGE_BYTES + 1)  # the file may have grown since
            if len(data) <= MAX_IMAGE_BYTES:
                return data
    except OSError as e:
        raise ImagePayloadError(f"the file cannot be read: {e.strerror or e}") from e
    raise ImagePayloadError(
        f"{source.name} is over the {MAX_IMAGE_BYTES / 1024 / 1024:g} MB limit"
    )


def _open_as_srgb(data: bytes, source: Path) -> tuple[Image.Image, ImageMediaType]:
    """Decode ``data`` as untrusted input: upright, sRGB, RGB or RGBA."""
    with checked_image(data) as (opened, media_type):
        opened.load()
        marked = AI_MARKER_KEY in getattr(opened, "text", {})
        icc_profile = opened.info.get("icc_profile")
        if "icc_profile" in opened.info and not icc_profile:
            raise _unreadable_profile()  # damaged or incomplete: Pillow reports it as None
        img = _to_srgb(_upright(opened), icc_profile)
    if marked:  # raised out here: checked_image maps any ValueError to a decode failure
        raise _already_an_asset(source)
    if img.mode == "RGBA" and img.getchannel("A").getextrema() == (255, 255):
        # Nothing is transparent, and moo-a6 reads any alpha channel as translucent.
        img = img.convert("RGB")
    clean = Image.new(img.mode, img.size)  # a new image carries none of the source's metadata
    clean.paste(img)
    return clean, media_type


def _upright(img: Image.Image) -> Image.Image:
    try:
        return ImageOps.exif_transpose(img)
    except Exception as e:  # malformed EXIF fails in many ways (struct, type, key errors)
        raise ImagePayloadError("the image has unreadable EXIF orientation data") from e


def _unreadable_profile() -> ImagePayloadError:
    return ImagePayloadError(
        "the image's embedded colour profile cannot be read; export it as sRGB"
    )


def _to_srgb(img: Image.Image, icc_profile: bytes | None) -> Image.Image:
    """``img`` as RGB, or RGBA when it has alpha, with ``icc_profile`` applied."""
    if img.mode == "CMYK":
        if not icc_profile:
            raise ImagePayloadError(
                "the image is CMYK without a colour profile; export it as RGB"
            )
        colour, alpha = img, None
    elif img.mode in ("1", "L", "LA", "P", "PA", "RGB", "RGBA"):
        with_alpha = img.convert("RGBA") if img.has_transparency_data else None
        alpha = with_alpha.getchannel("A") if with_alpha is not None else None
        grey = img.mode in ("1", "L", "LA")
        colour = (with_alpha or img).convert("L" if grey else "RGB")
    else:
        raise ImagePayloadError(
            f"the image's pixel format {img.mode} is not supported; export it as 8-bit RGB"
        )
    if icc_profile:
        try:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(icc_profile))
            if colour.mode == "L" and profile.profile.xcolor_space.strip() == "RGB":
                colour = colour.convert("RGB")  # a grey copy keeps the original's RGB profile
            colour = ImageCms.profileToProfile(
                colour,
                profile,
                ImageCms.createProfile("sRGB"),
                outputMode="RGB",
            ) or colour
        except (ImageCms.PyCMSError, OSError, ValueError, TypeError) as e:
            raise _unreadable_profile() from e
    result = colour.convert("RGB")
    if alpha is not None:
        result.putalpha(alpha)
    return result
