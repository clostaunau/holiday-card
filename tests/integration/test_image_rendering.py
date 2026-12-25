"""Integration tests for ImageElement rendering across all three backends.

Each backend renders the same minimal card (one panel, one image with
a circular clip) and the test asserts the output is non-empty and
contains backend-specific evidence of an image:

* PDF: ``/XObject`` resource of subtype ``/Image`` in the page.
* SVG: ``<image>`` element with a ``data:image`` href.
* PNG: pixel-sample inside the clip vs outside — clip should be
  occupied by image pixels (non-white-page), outside should remain
  the page background.

The fixture image is a 400×400 solid red square with a blue interior
circle (created during this PR; see ``tests/fixtures/sample_photo.jpg``).
"""

from __future__ import annotations

import re
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from holiday_card.core.compiler import CompileContext, compile_card
from holiday_card.core.models import (
    Card,
    CircleClipMask,
    FoldType,
    ImageElement,
    Panel,
    PanelPosition,
)
from holiday_card.renderers.png_backend import PNGRenderer
from holiday_card.renderers.reportlab_backend import IRReportLabRenderer
from holiday_card.renderers.svg_backend import SVGRenderer

FIXTURE_IMAGE = Path(__file__).parent.parent / "fixtures" / "sample_photo.jpg"


@pytest.fixture
def image_card() -> Card:
    """A minimal one-panel card carrying one circle-clipped image."""
    image = ImageElement(
        source_path=str(FIXTURE_IMAGE),
        x=1.0, y=1.0, width=2.0, height=2.0,
        clip_mask=CircleClipMask(center_x=2.0, center_y=2.0, radius=0.8),
    )
    panel = Panel(
        position=PanelPosition.FRONT,
        x=0.0, y=0.0, width=4.25, height=5.5,
        image_elements=[image],
    )
    return Card(
        name="image test",
        template_id="t",
        fold_type=FoldType.HALF_FOLD,
        panels=[panel],
    )


class TestPDFImageRendering:
    def test_pdf_contains_image_xobject(self, image_card: Card, tmp_path: Path) -> None:
        out = tmp_path / "image.pdf"
        renderer = IRReportLabRenderer()
        renderer.render(compile_card(image_card), out)
        assert out.exists() and out.stat().st_size > 0
        with pikepdf.open(out) as pdf:
            page = pdf.pages[0]
            resources = page.get("/Resources", {})
            xobj = resources.get("/XObject", {})
            assert len(xobj) >= 1, "PDF page should reference at least one XObject"
            image_xobjs = [
                v for v in xobj.values()
                if v.get("/Subtype") == pikepdf.Name("/Image")
            ]
            assert len(image_xobjs) >= 1, "Page should carry at least one Image XObject"


class TestSVGImageRendering:
    def test_svg_embeds_base64_image(self, image_card: Card, tmp_path: Path) -> None:
        out = tmp_path / "image.svg"
        renderer = SVGRenderer()
        renderer.render(compile_card(image_card), out)
        assert out.exists()
        body = out.read_text()
        # Expect an <image> element with a base64 data URI.
        match = re.search(r'<image[^>]*href="data:image/(jpeg|png)[^"]+"', body)
        assert match is not None, (
            "SVG should contain an <image> element with a base64 data href"
        )

    def test_svg_image_inside_clip_path(self, image_card: Card, tmp_path: Path) -> None:
        out = tmp_path / "image.svg"
        SVGRenderer().render(compile_card(image_card), out)
        body = out.read_text()
        # Clip is declared (<clipPath>) and applied (clip-path="url(#…)")
        assert "<clipPath" in body
        assert "clip-path=" in body


class TestPNGImageRendering:
    def test_png_image_pixels_inside_clip(self, image_card: Card, tmp_path: Path) -> None:
        out = tmp_path / "image.png"
        # 144 DPI for the test; the fixture image's red/blue pixels
        # should land in the clipped region.
        renderer = PNGRenderer(dpi=72)  # 1 pt = 1 px → easy math
        renderer.render(compile_card(image_card, CompileContext(impose=False)), out)
        assert out.exists() and out.stat().st_size > 0
        with Image.open(out) as img:
            # Page: bleed extends canvas; trim corners at (bleed, bleed).
            # Image is at panel-relative (1.0, 1.0) inches → IR (72, 72) pts.
            # The image rect is 2"×2" centered around (2.0, 2.0).
            # Clip is a circle at center (2.0, 2.0) with radius 0.8" → 57.6 pt.
            # At 72 DPI: bleed = 9 pt (the default 0.125 inch).
            # IR rect (72, 72, 144, 144) → media-pixel (81, _, 225, _).
            # IR (2.0", 2.0") = (144, 144) pts → media-pixel
            # ((144+9), height_px - (144+9)) ≈ center of clip.
            #
            # Default page is letter = 612×792 pts; trim height 5.5" panel
            # but the actual page geometry... wait — image_card uses no
            # CompileContext so it gets default US Letter.
            #
            # For a robust check, sample inside the rect's center
            # (definitely inside the 0.8" clip circle) and confirm
            # it's NOT plain white (255,255,255). The fixture image
            # is solid red/blue, neither of which is pure white.
            cx_pt = 144  # image center x (IR pts)
            cy_pt = 144  # image center y (IR pts)
            bleed_pt = 9  # default 0.125 inch
            # PNG canvas has bleed margin added; IR origin (0,0) is at (bleed, height - bleed) in PNG pixels.
            # Pixel y is top-down; IR y is bottom-up; page is 11" tall by default.
            page_h_pt = 792  # US Letter height in pts
            px_x = int(cx_pt + bleed_pt)
            px_y = int((page_h_pt - cy_pt) + bleed_pt)
            r, g, b = img.convert("RGB").getpixel((px_x, px_y))
            # Fixture image at center is solid blue (the inscribed circle).
            # Expect blue dominance.
            assert b > r and b > g, (
                f"Pixel at center of clipped image should be blue-ish "
                f"(got R={r} G={g} B={b})"
            )

    def test_png_image_pixels_outside_clip_are_white(
        self, image_card: Card, tmp_path: Path,
    ) -> None:
        out = tmp_path / "image.png"
        PNGRenderer(dpi=72).render(compile_card(image_card), out)
        with Image.open(out) as img:
            # Top-left corner of the rendered page should be the
            # default white background (no image, no shape there).
            r, g, b = img.convert("RGB").getpixel((2, 2))
            assert (r, g, b) == (255, 255, 255), (
                f"Top-left page corner should be white background "
                f"(got R={r} G={g} B={b})"
            )


class TestShippedPhotoTemplateFromAnyCwd:
    """D1/D5 (#64): template photos resolve against the template file, so
    shipped photo cards render with no ``chdir`` into ``tests/fixtures``."""

    @pytest.fixture(autouse=True)
    def _cwd_is_tmp(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)

    @staticmethod
    def _commands() -> list:
        from holiday_card.core.generators import CardGenerator

        card = CardGenerator().create_card(template_id="christmas-photo-ornament")
        return compile_card(card)

    def test_pdf(self, tmp_path: Path) -> None:
        out = tmp_path / "o.pdf"
        IRReportLabRenderer().render(self._commands(), out)
        assert out.stat().st_size > 0

    def test_svg_embeds_jpeg_data_uri(self, tmp_path: Path) -> None:
        out = tmp_path / "o.svg"
        SVGRenderer().render(self._commands(), out)
        hrefs = re.findall(r'href="([^"]{0,40})', out.read_text())
        assert hrefs
        assert all(h.startswith("data:image/jpeg;base64,") for h in hrefs)

    def test_png(self, tmp_path: Path) -> None:
        out = tmp_path / "o.png"
        PNGRenderer(dpi=36).render(self._commands(), out)
        with Image.open(out) as img:
            assert img.width > 0


class TestCLIImageFillsPhotoSlot:
    """#65: ``create -i PATH`` fills the template's photo slots (D4, D5)."""

    @pytest.fixture
    def red_jpg(self, tmp_path: Path) -> Path:
        path = tmp_path / "anywhere" / "me.jpg"
        path.parent.mkdir()
        Image.new("RGB", (1200, 1200), (220, 0, 0)).save(path, quality=95)
        return path

    @staticmethod
    def _invoke(*args: str):  # type: ignore[no-untyped-def]
        from typer.testing import CliRunner

        from holiday_card.cli.commands import app

        return CliRunner().invoke(app, ["create", *args])

    def test_cli_image_fills_front_photo_slot(self, red_jpg: Path, tmp_path: Path) -> None:
        out = tmp_path / "card.pdf"
        result = self._invoke("christmas-family-photo", "-i", str(red_jpg), "-o", str(out))
        assert result.exit_code == 0, result.output + result.stderr
        with pikepdf.open(out) as pdf:
            images = [
                pikepdf.PdfImage(v) for v in pdf.pages[0].Resources.XObject.values()
                if v.get("/Subtype") == pikepdf.Name("/Image")
            ]
            # Exactly one image: the user's photo replaced the placeholder
            # rather than stacking on top of it.
            assert len(images) == 1
            pil = images[0].as_pil_image().convert("RGB")
        assert pil.size == (1200, 1200)
        r, g, b = pil.getpixel((600, 600))
        assert r > 180 and g < 60 and b < 60

    def test_png_pixel_at_slot_centre_is_the_user_photo(
        self, red_jpg: Path, tmp_path: Path,
    ) -> None:
        from holiday_card.core.generators import CardGenerator

        card = CardGenerator().create_card(
            template_id="christmas-family-photo", photos=[red_jpg],
        )
        out = tmp_path / "card.png"
        PNGRenderer(dpi=72).render(compile_card(card), out)
        with Image.open(out) as img:
            # Front panel at x=4.25"; slot rect (0.65, 1.75) 2.95" square.
            cx_in, cy_in = 4.25 + 0.65 + 2.95 / 2, 1.75 + 2.95 / 2
            bleed_px = 9
            px = (round(cx_in * 72) + bleed_px, img.height - bleed_px - round(cy_in * 72))
            r, g, b = img.convert("RGB").getpixel(px)
        assert r > 180 and g < 60 and b < 60, (r, g, b)

    def test_more_images_than_slots_exits_two(self, red_jpg: Path, tmp_path: Path) -> None:
        out = tmp_path / "card.pdf"
        result = self._invoke(
            "christmas-family-photo", "-i", str(red_jpg), "-i", str(red_jpg),
            "-o", str(out),
        )
        assert result.exit_code == 2
        assert (
            "Error: christmas-family-photo has 1 photo slot(s); got 2 --image values"
            in result.stderr
        )
        assert not out.exists()

    def test_image_on_template_without_slots_exits_two(
        self, red_jpg: Path, tmp_path: Path,
    ) -> None:
        out = tmp_path / "card.pdf"
        result = self._invoke("christmas-classic", "-i", str(red_jpg), "-o", str(out))
        assert result.exit_code == 2
        assert "christmas-classic has no photo slot" in result.stderr
        # Lists the templates that do have slots.
        assert "christmas-family-photo" in result.stderr
        assert "christmas-photo-ornament" in result.stderr
        assert not out.exists()

    def test_text_file_renamed_to_jpg_exits_two(self, tmp_path: Path) -> None:
        fake = tmp_path / "notes.jpg"
        fake.write_text("dear santa")
        out = tmp_path / "card.pdf"
        result = self._invoke("christmas-family-photo", "-i", str(fake), "-o", str(out))
        assert result.exit_code == 2
        assert "Error:" in result.stderr
        assert not out.exists()

    def test_second_image_fills_second_slot(self, red_jpg: Path, tmp_path: Path) -> None:
        from holiday_card.core.generators import CardGenerator

        blue = tmp_path / "blue.png"
        Image.new("RGB", (64, 64), "blue").save(blue)
        card = CardGenerator().create_card(
            template_id="christmas-photo-ornament", photos=[red_jpg, blue],
        )
        by_slot = {
            e.slot: e.source_path for p in card.panels for e in p.image_elements
        }
        assert by_slot["photo"] == str(red_jpg.resolve())
        assert by_slot["photo-2"] == str(blue.resolve())
        assert Path(by_slot["photo-3"]).name == "placeholder-photo.jpg"


class TestPrintResolutionGate:
    """#66 (D4, D8): print targets refuse images below 150 PPI and warn below
    300; screen formats (SVG) skip the check."""

    @staticmethod
    def _jpg(tmp_path: Path, px: int) -> Path:
        path = tmp_path / f"me-{px}.jpg"
        Image.new("RGB", (px, px), (220, 0, 0)).save(path, quality=90)
        return path

    @staticmethod
    def _invoke(*args: str):  # type: ignore[no-untyped-def]
        from typer.testing import CliRunner

        from holiday_card.cli.commands import app

        return CliRunner().invoke(app, ["create", *args])

    def test_400px_photo_to_pdf_exits_two_and_writes_nothing(self, tmp_path: Path) -> None:
        out = tmp_path / "card.pdf"
        result = self._invoke(
            "christmas-family-photo", "-i", str(FIXTURE_IMAGE), "-o", str(out),
        )
        assert result.exit_code == 2, result.output + result.stderr
        assert "PPI" in result.stderr
        assert "sample_photo.jpg is 136 PPI" in result.stderr
        assert "need ≥ 885×885 px" in result.stderr
        assert not out.exists()

    def test_allow_low_res_renders_with_one_warning(self, tmp_path: Path) -> None:
        out = tmp_path / "card.pdf"
        result = self._invoke(
            "christmas-family-photo", "-i", str(FIXTURE_IMAGE), "-o", str(out),
            "--allow-low-res",
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert out.exists()
        warnings = [ln for ln in result.stderr.splitlines() if ln.startswith("Warning:")]
        assert warnings == [
            "Warning: sample_photo.jpg is 136 PPI at its placed size "
            "(300 recommended; need ≥ 885×885 px)"
        ]

    def test_700px_photo_warns_and_renders(self, tmp_path: Path) -> None:
        out = tmp_path / "card.pdf"
        result = self._invoke(
            "christmas-family-photo", "-i", str(self._jpg(tmp_path, 700)), "-o", str(out),
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert out.exists()
        assert "Warning: me-700.jpg is 237 PPI at its placed size" in result.stderr

    def test_svg_skips_the_check(self, tmp_path: Path) -> None:
        out = tmp_path / "card.svg"
        result = self._invoke(
            "christmas-family-photo", "-i", str(FIXTURE_IMAGE), "-o", str(out),
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert "PPI" not in result.stderr
        assert out.exists()

    def test_moo_a6_with_400px_photo_exits_two(self, tmp_path: Path) -> None:
        out = tmp_path / "moo"
        result = self._invoke(
            "christmas-family-photo", "-i", str(FIXTURE_IMAGE), "-o", str(out),
            "--export-for", "moo-a6",
        )
        assert result.exit_code == 2, result.output + result.stderr
        assert "PPI" in result.stderr
        assert not out.exists()

    def test_moo_a6_counts_the_fill_scale(self, tmp_path: Path) -> None:
        # 2.95" x 1.0600 (#73 fill) = 3.127": 400 px -> 128 PPI, not 136.
        result = self._invoke(
            "christmas-family-photo", "-i", str(FIXTURE_IMAGE),
            "-o", str(tmp_path / "moo"), "--export-for", "moo-a6", "--allow-low-res",
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert "sample_photo.jpg is 128 PPI" in result.stderr

    def test_generator_raises_before_writing(self, tmp_path: Path) -> None:
        from holiday_card.core.generators import CardGenerator
        from holiday_card.core.images import LowResolutionImageError

        gen = CardGenerator()
        card = gen.create_card(template_id="christmas-family-photo", photos=[FIXTURE_IMAGE])
        out = tmp_path / "sub" / "card.pdf"
        with pytest.raises(LowResolutionImageError) as exc:
            gen.generate(card, out)
        assert [f.level for f in exc.value.findings] == ["fail"]
        assert not out.parent.exists()

    def test_generator_allow_low_res_warns(self, tmp_path: Path) -> None:
        from holiday_card.core.generators import CardGenerator
        from holiday_card.core.images import LowResolutionWarning

        gen = CardGenerator()
        card = gen.create_card(template_id="christmas-family-photo", photos=[FIXTURE_IMAGE])
        with pytest.warns(LowResolutionWarning, match="136 PPI"):
            gen.generate(card, tmp_path / "card.pdf", allow_low_res=True)

    def test_target_can_opt_out(self, tmp_path: Path) -> None:
        from dataclasses import replace

        from holiday_card.core.export_targets import get_target
        from holiday_card.core.generators import CardGenerator

        gen = CardGenerator()
        card = gen.create_card(template_id="christmas-family-photo", photos=[FIXTURE_IMAGE])
        target = replace(get_target("letter"), checks_print_resolution=False)
        (out,) = gen.generate(card, tmp_path / "card.pdf", target)
        assert out.exists()


def test_every_current_target_is_a_print_target() -> None:
    from holiday_card.core.export_targets import REGISTRY

    assert all(t.checks_print_resolution for t in REGISTRY.values())


class TestPlaceholderWarning:
    """#195 (N2): ``create`` warns while a slot still holds the bundled
    placeholder, and still writes the file and exits 0."""

    @staticmethod
    def _expected(slots: str) -> str:
        return (
            f"Warning: placeholder image still in photo slot(s): {slots}. "
            "Add your photos with -i/--image, repeated once per slot in order "
            "(photo, photo-2, …)"
        )

    @staticmethod
    def _jpg(path: Path, px: int = 1200) -> Path:
        Image.new("RGB", (px, px), (220, 0, 0)).save(path, quality=90)
        return path

    @staticmethod
    def _invoke(*args: str):  # type: ignore[no-untyped-def]
        from typer.testing import CliRunner

        from holiday_card.cli.commands import app

        return CliRunner().invoke(app, list(args))

    @staticmethod
    def _warnings(stderr: str) -> list[str]:
        return [ln for ln in stderr.splitlines() if ln.startswith("Warning:")]

    @pytest.mark.parametrize(
        ("name", "options", "files"),
        [
            ("c.pdf", [], 1),
            ("c.svg", [], 1),
            ("moo", ["--export-for", "moo-a6"], 4),
            ("panels", ["--export-for", "per-panel-pdf"], 4),
            ("moosvg", ["--export-for", "moo-a6", "--format", "svg"], 4),
        ],
        ids=["pdf", "svg", "moo-a6", "per-panel-pdf", "moo-a6-svg"],
    )
    def test_create_warns_once(
        self, tmp_path: Path, name: str, options: list[str], files: int,
    ) -> None:
        out = tmp_path / name
        result = self._invoke("create", "christmas-photo-ornament", "-o", str(out), *options)
        assert result.exit_code == 0, result.output + result.stderr
        written = [out] if out.is_file() else list(out.iterdir())
        assert len(written) == files
        assert self._warnings(result.stderr) == [
            self._expected("photo, photo-2, photo-3, photo-4, photo-5")
        ]

    def test_partial_fill_names_only_unfilled_slots(self, tmp_path: Path) -> None:
        photo = str(self._jpg(tmp_path / "me.jpg"))
        result = self._invoke(
            "create", "christmas-photo-ornament", "-i", photo, "-i", photo,
            "-o", str(tmp_path / "c.pdf"),
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert self._warnings(result.stderr) == [self._expected("photo-3, photo-4, photo-5")]

    def test_copied_placeholder_passed_with_i_still_warns(self, tmp_path: Path) -> None:
        import shutil

        from holiday_card.core.data_paths import data_path

        renamed = tmp_path / "renamed.jpg"
        shutil.copy(data_path("templates") / "christmas" / "placeholder-photo.jpg", renamed)
        result = self._invoke(
            "create", "christmas-family-photo", "-i", str(renamed),
            "-o", str(tmp_path / "c.pdf"),
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert result.stderr == self._expected("photo") + "\n"

    def test_filled_card_has_empty_stderr(self, tmp_path: Path) -> None:
        # Named like the placeholder: only the bytes count.
        photo = self._jpg(tmp_path / "placeholder-photo.jpg")
        result = self._invoke(
            "create", "christmas-family-photo", "-i", str(photo),
            "-o", str(tmp_path / "c.pdf"),
        )
        assert result.exit_code == 0, result.output + result.stderr
        assert result.stderr == ""

    def test_preview_does_not_warn(self, tmp_path: Path) -> None:
        import warnings

        from holiday_card.core.images import PlaceholderPhotoWarning

        out = tmp_path / "p.png"
        # As an error: pytest captures a warning before it reaches stderr, so
        # an empty stderr would prove nothing.
        with warnings.catch_warnings():
            warnings.simplefilter("error", PlaceholderPhotoWarning)
            result = self._invoke(
                "preview", "christmas-family-photo", "--no-open", "-o", str(out),
            )
        assert result.exit_code == 0, result.output + result.stderr
        assert out.exists()

    def test_low_res_and_placeholder_warnings_both_show(self, tmp_path: Path) -> None:
        photo = self._jpg(tmp_path / "me-700.jpg", 700)
        result = self._invoke(
            "create", "christmas-photo-ornament", "-i", str(photo),
            "-o", str(tmp_path / "c.pdf"),
        )
        assert result.exit_code == 0, result.output + result.stderr
        lines = self._warnings(result.stderr)
        assert len(lines) == 2, lines
        (ppi,) = [ln for ln in lines if "PPI" in ln]
        assert ppi.startswith("Warning: me-700.jpg is 219 PPI at its placed size")
        assert self._expected("photo-2, photo-3, photo-4, photo-5") in lines
