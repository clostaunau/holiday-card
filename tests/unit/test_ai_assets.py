"""POD-aware sizing + generate-orchestration tests for AI imagery.

Covers ``build_ai_request`` (resolve print geometry to the exact baked
size at 300 PPI plus a model-supported request size, issue #87) and ``generate_ai_asset`` (the authoring-time
orchestration: consent → rails → client call → sRGB-tagged PNG +
provenance sidecar). The model call is injected as a fake client, so no
network and no ``OPENAI_API_KEY`` are needed — the panel's
"authoring-time bake to disk, never render-time" shape (Agreement A2).
"""

from __future__ import annotations

import base64
import io
import struct
import zlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import EpsImagePlugin, Image, ImageFile

from holiday_card.core import ai_assets
from holiday_card.core.ai_assets import (
    MAX_IMAGE_BYTES,
    MODEL_SIZE_POLICIES,
    RESOLUTION_LONG_EDGE_PX,
    AIRequest,
    AspectSize,
    ConsentRequiredError,
    GeneratedImage,
    ImageMediaType,
    ImagePayloadError,
    ModelSizePolicy,
    PixelSize,
    RailRefusedError,
    RequestShape,
    aspect_ratio_value,
    build_ai_request,
    build_panel_background_request,
    choose_aspect_shape,
    choose_request_shape,
    choose_request_size,
    decode_b64_image,
    generate_ai_asset,
    open_generated_image,
    probe_generated_image,
    request_shape_record,
    size_is_allowed,
)
from holiday_card.core.ai_cost import CostCapExceededError, NoPriceOnRecordError
from holiday_card.core.ai_openrouter_models import (
    OPENROUTER_IMAGE_MODELS,
    openrouter_model,
)
from holiday_card.core.ai_provenance import read_sidecar, record_consent
from holiday_card.core.ai_providers import AIProvider
from holiday_card.core.export_targets import REGISTRY
from holiday_card.core.images import MAX_IMAGE_PIXELS
from holiday_card.core.models import OccasionType

# --- Fake injectable client -------------------------------------------------


@dataclass
class FakeImageClient:
    """Records the size it was sent; returns a solid image of ``returns`` or that size.

    ``fmt`` / ``media_type`` pick the encoding, ``raw`` replaces the bytes
    outright, and ``cost_usd=None`` is a provider that reports no cost.
    """

    calls: list[dict] | None = None
    model: str = "gpt-image-2"
    provider: AIProvider = AIProvider.OPENAI
    returns: tuple[int, int] | None = None
    image: Image.Image | None = None
    fmt: str = "PNG"
    media_type: ImageMediaType = "image/png"
    raw: bytes | None = None
    cost_usd: float | None = 0.13

    def generate(
        self,
        *,
        prompt: str,
        reference_path: str | None,
        shape: RequestShape,
        seed: int | None,
        transparent: bool,
    ) -> GeneratedImage:
        if self.calls is None:
            self.calls = []
        self.calls.append({
            "prompt": prompt, "reference_path": reference_path, "shape": shape, "seed": seed,
            "transparent": transparent,
        })
        assert isinstance(shape, PixelSize)
        buf = io.BytesIO()
        size = self.returns or (shape.width_px, shape.height_px)
        img = self.image or Image.new("RGB", size, (10, 120, 60))
        img.save(buf, format=self.fmt)
        return GeneratedImage(
            image_bytes=self.raw if self.raw is not None else buf.getvalue(),
            media_type=self.media_type,
            cost_usd=self.cost_usd,
            cost_source="reported" if self.cost_usd is not None else "unknown",
            model_version="2027-01",
            generation_id=None,
            provider_route=None,
        )


def _consented(tmp_path: Path) -> Path:
    path = tmp_path / "ai-consent.json"
    record_consent(path, AIProvider.OPENAI)
    return path


def _page_dims(target: str) -> dict[str, float]:
    """The trim and bleed the CLI passes to ``build_ai_request`` for ``target``."""
    geom = REGISTRY[target].geometry
    assert geom is not None
    return {
        "trim_width_in": geom.trim_width_in,
        "trim_height_in": geom.trim_height_in,
        "bleed_in": geom.bleed_in,
    }


def _small_request() -> AIRequest:
    return AIRequest(
        prompt="watercolor pine bough border",
        width_px=64,
        height_px=96,
        shape=PixelSize(64, 96),
        provider=AIProvider.OPENAI,
        model="gpt-image-2",
        dpi=300,
        reference_path="ref.png",
    )


# --- Sizing -----------------------------------------------------------------

# Models grouped as in the #196 bake table.
_FLEXIBLE = ("gpt-image-2", "gpt-image-2.5-sunburst", "gpt-image-2.5-flare")
_FIXED = ("gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5")
_TIERED = (
    "google/gemini-3-pro-image", "google/gemini-3.1-flash-image", "bytedance-seed/seedream-4.5",
)  # fmt: skip
_UNTIERED = (
    "black-forest-labs/flux.2-pro", "openai/gpt-image-2", "openai/gpt-image-2.5-sunburst",
)  # fmt: skip


class TestBuildAIRequest:
    def test_target_is_exact_trim_plus_bleed_at_300_dpi(self) -> None:
        # MOO A6: trim 105x148 mm + 2 mm bleed each side, generate at
        # trim + 2*bleed so the model paints into the bleed band.
        req = build_ai_request(
            prompt="x",
            **_page_dims("moo-a6"),
            dpi=300,
            provider=AIProvider.OPENAI,
            model="gpt-image-2",
        )
        # 109 x 152 mm at 300 PPI is 1287.4 x 1795.3 px: the baked file is
        # that rounded up, not /16-rounded (1280 would be 298 PPI).
        assert (req.width_px, req.height_px) == (1288, 1796)
        assert req.dpi == 300

    @pytest.mark.parametrize(
        ("target", "size"), [("moo-a6", (1288, 1796)), ("letter", (2550, 3300))]
    )
    def test_page_bake_never_prints_below_300_ppi(
        self, target: str, size: tuple[int, int]
    ) -> None:
        # #196: round() would bake 1287 x 1795 for moo-a6, and `create` would warn.
        dims = _page_dims(target)
        req = build_ai_request(
            prompt="x", **dims, provider=AIProvider.OPENAI, model="gpt-image-2"
        )
        assert (req.width_px, req.height_px) == size
        assert req.width_px / (dims["trim_width_in"] + 2 * dims["bleed_in"]) >= 300
        assert req.height_px / (dims["trim_height_in"] + 2 * dims["bleed_in"]) >= 300

    @pytest.mark.parametrize(
        ("panel", "provider", "models", "written", "shape"),
        [
            (None, AIProvider.OPENAI, _FLEXIBLE, (1288, 1796), PixelSize(1296, 1808)),
            (None, AIProvider.OPENAI, _FIXED, (1288, 1796), PixelSize(1024, 1536)),
            (None, AIProvider.OPENROUTER, _TIERED, (1288, 1796), AspectSize("3:4", "2K")),
            (None, AIProvider.OPENROUTER, _UNTIERED, (1288, 1796), AspectSize("3:4", None)),
            ((4.25, 5.5), AIProvider.OPENAI, _FLEXIBLE, (1398, 1796), PixelSize(1408, 1808)),
            ((4.25, 5.5), AIProvider.OPENAI, _FIXED, (1398, 1796), PixelSize(1024, 1536)),
            ((4.25, 5.5), AIProvider.OPENROUTER, _TIERED, (1398, 1796), AspectSize("4:5", "2K")),
            ((4.25, 5.5), AIProvider.OPENROUTER, _UNTIERED, (1398, 1796), AspectSize("3:4", None)),
            ((5.0, 7.0), AIProvider.OPENAI, _FLEXIBLE, (1296, 1796), PixelSize(1296, 1808)),
            # The issue's table gives no request shape for these two: written size only.
            ((5.0, 7.0), AIProvider.OPENAI, _FIXED, (1296, 1796), None),
            ((5.0, 7.0), AIProvider.OPENROUTER, _TIERED + _UNTIERED, (1296, 1796), None),
        ],
        ids=[
            "page-openai-flexible", "page-openai-fixed",
            "page-openrouter-tiered", "page-openrouter-untiered",
            "panel-openai-flexible", "panel-openai-fixed",
            "panel-openrouter-tiered", "panel-openrouter-untiered",
            "panel-5x7-openai-flexible", "panel-5x7-openai-fixed", "panel-5x7-openrouter",
        ],
    )  # fmt: skip
    def test_moo_a6_bake_table(
        self,
        panel: tuple[float, float] | None,
        provider: AIProvider,
        models: tuple[str, ...],
        written: tuple[int, int],
        shape: RequestShape | None,
    ) -> None:
        for model in models:
            if panel is None:
                req = build_ai_request(
                    prompt="x", **_page_dims("moo-a6"), provider=provider, model=model
                )
            else:
                req = build_panel_background_request(
                    prompt="x", target=REGISTRY["moo-a6"],
                    panel_width_in=panel[0], panel_height_in=panel[1],
                    provider=provider, model=model,
                )  # fmt: skip
            assert (req.width_px, req.height_px) == written, model
            if shape is not None:
                assert req.shape == shape, model

    def test_moo_a6_bake_table_covers_every_model(self) -> None:
        assert set(_FLEXIBLE + _FIXED) == set(MODEL_SIZE_POLICIES)
        assert set(_TIERED + _UNTIERED) == set(OPENROUTER_IMAGE_MODELS)

    def test_flexible_model_shape_is_rounded_up_to_16(self) -> None:
        req = build_ai_request(
            prompt="x",
            **_page_dims("moo-a6"),
            provider=AIProvider.OPENAI,
            model="gpt-image-2",
        )
        assert (req.provider, req.model) == (AIProvider.OPENAI, "gpt-image-2")
        # Rounded up to /16 so the request never under-resolves the target.
        assert req.shape == PixelSize(1296, 1808)
        assert size_is_allowed("gpt-image-2", req.shape.width_px, req.shape.height_px)

    def test_fixed_size_model_gets_its_closest_aspect(self) -> None:
        req = build_ai_request(
            prompt="x",
            **_page_dims("moo-a6"),
            provider=AIProvider.OPENAI,
            model="gpt-image-1",
        )
        assert req.shape == PixelSize(1024, 1536)
        assert (req.width_px, req.height_px) == (1288, 1796)

    def test_provider_and_model_are_required(self) -> None:
        with pytest.raises(TypeError):
            build_ai_request(prompt="x", **_page_dims("moo-a6"))  # type: ignore[call-arg]

    def test_is_deterministic(self) -> None:
        kwargs = {
            "prompt": "x",
            **_page_dims("moo-a6"),
            "provider": AIProvider.OPENAI,
            "model": "gpt-image-2",
        }
        assert build_ai_request(**kwargs) == build_ai_request(**kwargs)


class TestChooseRequestShape:
    @pytest.mark.parametrize("model", sorted(MODEL_SIZE_POLICIES))
    @pytest.mark.parametrize("target", [(1288, 1796), (2550, 3300)], ids=["moo-a6", "letter"])
    def test_openai_shape_is_the_pixel_size(self, model: str, target: tuple[int, int]) -> None:
        shape = choose_request_shape(AIProvider.OPENAI, model, *target)
        assert shape == PixelSize(*choose_request_size(model, *target))

    def test_unknown_model_raises(self) -> None:
        with pytest.raises(ValueError, match="dall-e-9"):
            choose_request_shape(AIProvider.OPENAI, "dall-e-9", 1314, 1824)

    def test_openrouter_shape_is_the_aspect_and_tier(self) -> None:
        # moo-a6 trim+bleed: 3:4 at the 2K tier (the golden request, #149).
        assert choose_request_shape(
            AIProvider.OPENROUTER, "google/gemini-3-pro-image", 1288, 1796
        ) == AspectSize("3:4", "2K")

    def test_openrouter_unknown_model_raises(self) -> None:
        with pytest.raises(ValueError, match="foo/bar"):
            choose_request_shape(AIProvider.OPENROUTER, "foo/bar", 1314, 1824)

    def test_aspect_size_is_a_request_shape(self) -> None:
        shape: RequestShape = AspectSize("3:4", "2K")
        assert (shape.aspect_ratio, shape.resolution) == ("3:4", "2K")


def _target_px(name: str) -> tuple[int, int]:
    geom = REGISTRY[name].geometry
    assert geom is not None
    req = build_ai_request(
        prompt="x",
        trim_width_in=geom.trim_width_in,
        trim_height_in=geom.trim_height_in,
        bleed_in=geom.bleed_in,
        provider=AIProvider.OPENAI,
        model="gpt-image-2",
    )
    return req.width_px, req.height_px


_GEOMETRY_TARGETS = sorted(name for name, t in REGISTRY.items() if t.geometry is not None)
_GEMINI_PRO = "google/gemini-3-pro-image"


# Synthetic tier sets drop the recorded --max-cost bounds (keyed by tier, #151).
_UNBOUNDED: dict[str, Any] = {
    "output_image_tokens": None, "input_image_tokens": None, "bound_source": None,
    "output_text_tokens": None, "output_text_usd_per_token": None,
    "observed_long_edge_px": None, "observed_source": None,
}  # fmt: skip


class TestChooseAspectShape:
    """OpenRouter sizing: nearest aspect in log space, then a resolution tier (#148)."""

    @pytest.mark.parametrize(
        ("ratio", "value"),
        [("3:4", 0.75), ("9:19.5", 9 / 19.5), ("19.5:9", 19.5 / 9), ("2.35:1", 2.35), ("1:1", 1.0)],
    )
    def test_aspect_ratio_value(self, ratio: str, value: float) -> None:
        assert aspect_ratio_value(ratio) == pytest.approx(value)

    @pytest.mark.parametrize(
        "ratio", ["auto", "", "3", "0:4", "3:0", "a:b", "-3:4", "inf:1", "nan:1", "1:2:3", ":4"]
    )
    def test_aspect_ratio_value_refuses(self, ratio: str) -> None:
        with pytest.raises(ValueError, match="aspect ratio"):
            aspect_ratio_value(ratio)

    def test_resolution_tiers(self) -> None:
        assert dict(RESOLUTION_LONG_EDGE_PX) == {
            "512": 512,
            "768": 768,
            "1K": 1024,
            "2K": 2048,
            "4K": 4096,
        }

    def test_target_sizes(self) -> None:
        assert _target_px("letter") == (2550, 3300)
        assert _target_px("moo-a6") == (1288, 1796)

    @pytest.mark.parametrize("target", _GEOMETRY_TARGETS)
    @pytest.mark.parametrize("model", sorted(OPENROUTER_IMAGE_MODELS))
    def test_chosen_shape_is_advertised_by_the_pinned_endpoint(
        self, model: str, target: str
    ) -> None:
        entry = OPENROUTER_IMAGE_MODELS[model]
        shape = choose_aspect_shape(entry, *_target_px(target))
        assert shape.aspect_ratio in entry.aspect_ratios
        if entry.resolutions:
            assert shape.resolution in entry.resolutions
        else:
            assert shape.resolution is None

    @pytest.mark.parametrize("model", sorted(OPENROUTER_IMAGE_MODELS))
    @pytest.mark.parametrize("target", ["letter", "moo-a6"])
    def test_every_curated_model_picks_3_4_for_portrait_targets(
        self, model: str, target: str
    ) -> None:
        shape = choose_aspect_shape(OPENROUTER_IMAGE_MODELS[model], *_target_px(target))
        assert shape.aspect_ratio == "3:4"

    def test_gemini_pro_moo_a6(self) -> None:
        assert choose_aspect_shape(openrouter_model(_GEMINI_PRO), 1288, 1796) == AspectSize("3:4", "2K")

    def test_gemini_pro_letter(self) -> None:
        assert choose_aspect_shape(openrouter_model(_GEMINI_PRO), 2550, 3300) == AspectSize("3:4", "4K")

    def test_gemini_pro_2200_long_edge_gets_2k_from_the_observation(self) -> None:
        # #174: Gemini 3 Pro's 2K is 1792x2400 at 3:4, so a 2200 px bake fits it.
        entry = openrouter_model(_GEMINI_PRO)
        assert choose_aspect_shape(entry, 1650, 2200) == AspectSize("3:4", "2K")
        assert choose_aspect_shape(entry, 1800, 2400) == AspectSize("3:4", "2K")
        assert choose_aspect_shape(entry, 1801, 2401) == AspectSize("3:4", "4K")

    def test_unobserved_entry_keeps_the_nominal_tier(self) -> None:
        entry = openrouter_model("bytedance-seed/seedream-4.5")
        assert choose_aspect_shape(entry, 1650, 2200) == AspectSize("3:4", "4K")

    def test_flux_has_no_resolution(self) -> None:
        entry = openrouter_model("black-forest-labs/flux.2-pro")
        assert choose_aspect_shape(entry, 1314, 1824) == AspectSize("3:4", None)

    def test_landscape(self) -> None:
        assert choose_aspect_shape(openrouter_model(_GEMINI_PRO), 1824, 1314).aspect_ratio == "4:3"

    def test_decimal_ratio_is_reachable(self) -> None:
        entry = openrouter_model("bytedance-seed/seedream-4.5")
        assert choose_aspect_shape(entry, 900, 1950).aspect_ratio == "9:19.5"

    @pytest.mark.parametrize(
        ("ratios", "expected"),
        [
            (("4:3", "3:4"), "3:4"),
            (("3:4", "4:3"), "3:4"),
            (("2:1", "1:2"), "1:2"),
            (("1:2", "2:1"), "1:2"),
        ],
    )
    def test_tie_goes_to_the_narrower_ratio_in_any_order(
        self, ratios: tuple[str, ...], expected: str
    ) -> None:
        entry = replace(openrouter_model(_GEMINI_PRO), aspect_ratios=ratios)
        assert choose_aspect_shape(entry, 1000, 1000).aspect_ratio == expected

    def test_equal_values_tie_on_the_string(self) -> None:
        entry = replace(openrouter_model(_GEMINI_PRO), aspect_ratios=("6:8", "3:4"))
        assert choose_aspect_shape(entry, 1314, 1824).aspect_ratio == "3:4"

    def test_reversed_catalogue_order_gives_the_same_shape(self) -> None:
        for entry in OPENROUTER_IMAGE_MODELS.values():
            flipped = replace(
                entry,
                aspect_ratios=entry.aspect_ratios[::-1],
                resolutions=entry.resolutions[::-1],
            )
            for size in [(1314, 1824), (2550, 3300), (1824, 1314), (1000, 1000)]:
                assert choose_aspect_shape(flipped, *size) == choose_aspect_shape(entry, *size)

    def test_resolution_falls_back_to_the_largest_tier(self) -> None:
        entry = replace(openrouter_model(_GEMINI_PRO), resolutions=("1K", "2K"), **_UNBOUNDED)
        assert choose_aspect_shape(entry, 2550, 3300).resolution == "2K"

    def test_resolution_is_the_smallest_tier_that_covers_the_long_edge(self) -> None:
        entry = replace(openrouter_model(_GEMINI_PRO), resolutions=("512", "1K", "2K"), **_UNBOUNDED)
        assert choose_aspect_shape(entry, 1000, 1000).resolution == "1K"
        assert choose_aspect_shape(entry, 1024, 500).resolution == "1K"
        assert choose_aspect_shape(entry, 1025, 500).resolution == "2K"


class TestModelSizePolicy:
    @pytest.mark.parametrize("model", ["gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5"])
    def test_legacy_models_are_fixed_size(self, model: str) -> None:
        assert MODEL_SIZE_POLICIES[model].fixed_sizes == (
            (1024, 1024),
            (1536, 1024),
            (1024, 1536),
        )

    def test_fixed_model_picks_closest_aspect(self) -> None:
        assert choose_request_size("gpt-image-1", 1314, 1824) == (1024, 1536)
        assert choose_request_size("gpt-image-1", 1824, 1314) == (1536, 1024)
        assert choose_request_size("gpt-image-1", 900, 1000) == (1024, 1024)

    def test_fixed_model_tie_goes_to_larger_area(self) -> None:
        policy = ModelSizePolicy(model="m", fixed_sizes=((100, 100), (200, 200)))
        MODEL_SIZE_POLICIES["test-tie"] = policy
        try:
            assert choose_request_size("test-tie", 50, 50) == (200, 200)
        finally:
            del MODEL_SIZE_POLICIES["test-tie"]

    def test_flexible_valid_size_passes_through(self) -> None:
        assert choose_request_size("gpt-image-2", 1312, 1824) == (1312, 1824)

    def test_flexible_off_grid_size_rounds_up_to_multiple(self) -> None:
        assert choose_request_size("gpt-image-2", 1314, 1824) == (1328, 1824)

    def test_flexible_oversize_is_scaled_into_limits(self) -> None:
        policy = MODEL_SIZE_POLICIES["gpt-image-2"]
        w, h = choose_request_size("gpt-image-2", 4000, 1000)
        assert policy.max_edge is not None and max(w, h) <= policy.max_edge
        assert policy.max_aspect is not None and max(w, h) / min(w, h) <= policy.max_aspect
        assert w % 16 == 0 and h % 16 == 0
        assert size_is_allowed("gpt-image-2", w, h)

    def test_flexible_too_many_pixels_is_scaled_down(self) -> None:
        w, h = choose_request_size("gpt-image-2", 3600, 3600)
        assert size_is_allowed("gpt-image-2", w, h)
        assert abs(w - h) <= 16

    def test_flexible_too_few_pixels_is_scaled_up(self) -> None:
        w, h = choose_request_size("gpt-image-2", 64, 96)
        assert size_is_allowed("gpt-image-2", w, h)
        assert w * h >= 655_360

    def test_unknown_model_raises(self) -> None:
        with pytest.raises(ValueError, match="no-such-model"):
            choose_request_size("no-such-model", 1314, 1824)
        with pytest.raises(ValueError, match="no-such-model"):
            size_is_allowed("no-such-model", 1024, 1024)

    def test_size_is_allowed(self) -> None:
        assert size_is_allowed("gpt-image-1", 1024, 1536)
        assert not size_is_allowed("gpt-image-1", 1312, 1824)
        assert size_is_allowed("gpt-image-2", 1312, 1824)
        assert not size_is_allowed("gpt-image-2", 1314, 1824)  # not /16
        assert not size_is_allowed("gpt-image-2", 3840, 1024)  # aspect > 3
        assert not size_is_allowed("gpt-image-2", 4096, 2048)  # edge > 3840
        assert not size_is_allowed("gpt-image-2", 512, 512)  # < min pixels


# --- Orchestration ----------------------------------------------------------


class TestGenerateHappyPath:
    def test_writes_srgb_png_and_sidecar(self, tmp_path: Path) -> None:
        out = tmp_path / "border.png"
        client = FakeImageClient()
        result = generate_ai_asset(
            prompt="watercolor pine bough border",
            occasion=OccasionType.CHRISTMAS,
            out_path=out,
            request=_small_request(),
            client=client,
            style="watercolor",
            seed=42,
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )

        # PNG written at the requested size and tagged sRGB.
        assert out.exists()
        with Image.open(out) as img:
            assert img.size == (64, 96)
            assert img.info.get("icc_profile")  # sRGB tag embedded

        # Sidecar written with provenance.
        record = read_sidecar(out)
        assert record.prompt == "watercolor pine bough border"
        assert record.seed == 42
        assert record.cost_usd == 0.13
        assert record.cost_source == "reported"
        assert record.model_version == "2027-01"
        assert record.color_profile == "sRGB IEC61966-2.1"

        assert result.cost_usd == 0.13
        assert result.cost_source == "reported"
        assert result.asset_path == out
        assert result.overridden == []

    def test_passes_the_request_shape_to_the_client(self, tmp_path: Path) -> None:
        client = FakeImageClient()
        generate_ai_asset(
            prompt="balloons",
            occasion=OccasionType.BIRTHDAY,
            out_path=tmp_path / "b.png",
            request=_small_request(),
            client=client,
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )
        assert client.calls is not None
        assert client.calls[0]["shape"] == PixelSize(64, 96)

    def test_request_for_another_model_is_refused_before_the_call(self, tmp_path: Path) -> None:
        client = FakeImageClient(model="gpt-image-2")
        request = replace(_small_request(), model="gpt-image-1")
        out = tmp_path / "b.png"
        with pytest.raises(ValueError, match="gpt-image-1"):
            generate_ai_asset(
                prompt="balloons",
                occasion=OccasionType.BIRTHDAY,
                out_path=out,
                request=request,
                client=client,
                timestamp="2027-01-15T10:00:00Z",
                consent_path=_consented(tmp_path),
            )
        assert client.calls is None
        assert not out.exists()


class TestResampleToTarget:
    def _moo_a6_run(self, tmp_path: Path, client: FakeImageClient) -> Path:
        out = tmp_path / "moo.png"
        generate_ai_asset(
            prompt="watercolor pine bough border",
            occasion=OccasionType.CHRISTMAS,
            out_path=out,
            request=build_ai_request(
                prompt="watercolor pine bough border",
                **_page_dims("moo-a6"),
                provider=client.provider,
                model=client.model,
            ),
            client=client,
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )
        return out

    def test_fixed_size_output_is_resampled_to_the_exact_target(self, tmp_path: Path) -> None:
        client = FakeImageClient(model="gpt-image-1", returns=(1024, 1536))
        out = self._moo_a6_run(tmp_path, client)

        assert client.calls is not None
        assert client.calls[0]["shape"] == PixelSize(1024, 1536)
        with Image.open(out) as img:
            assert img.size == (1288, 1796)
            assert img.info["dpi"] == pytest.approx((300, 300), abs=0.01)
            assert img.info.get("icc_profile")

        record = read_sidecar(out)
        assert (record.width_px, record.height_px) == (1288, 1796)
        assert (record.generated_width_px, record.generated_height_px) == (1024, 1536)
        assert record.native_ppi == pytest.approx(238.5, abs=0.05)
        assert record.model == "gpt-image-1"

    def test_flexible_output_is_cropped_not_scaled(self, tmp_path: Path) -> None:
        client = FakeImageClient(model="gpt-image-2")
        out = self._moo_a6_run(tmp_path, client)

        assert client.calls is not None
        assert client.calls[0]["shape"] == PixelSize(1296, 1808)
        with Image.open(out) as img:
            assert img.size == (1288, 1796)
        record = read_sidecar(out)
        assert record.native_ppi == pytest.approx(301.9, abs=0.05)
        assert record.model == "gpt-image-2"

    def test_cover_crop_keeps_the_centre(self, tmp_path: Path) -> None:
        # A 2:1 source with a red left half, green centre, blue right half:
        # cropping to the portrait target keeps only the green centre.
        img = Image.new("RGB", (1536, 1024), (0, 200, 0))
        img.paste((200, 0, 0), (0, 0, 384, 1024))
        img.paste((0, 0, 200), (1152, 0, 1536, 1024))

        out = self._moo_a6_run(tmp_path, FakeImageClient(model="gpt-image-1", image=img))
        with Image.open(out) as img:
            rgb = img.convert("RGB")
            assert rgb.getpixel((2, 900)) == (0, 200, 0)
            assert rgb.getpixel((1285, 900)) == (0, 200, 0)


class TestConsentEnforced:
    def test_refuses_without_consent(self, tmp_path: Path) -> None:
        with pytest.raises(ConsentRequiredError):
            generate_ai_asset(
                prompt="balloons",
                occasion=OccasionType.BIRTHDAY,
                out_path=tmp_path / "b.png",
                request=_small_request(),
                client=FakeImageClient(),
                timestamp="2027-01-15T10:00:00Z",
                consent_path=tmp_path / "absent.json",
            )

    def test_another_providers_consent_does_not_count(self, tmp_path: Path) -> None:
        consent = tmp_path / "ai-consent.json"
        consent.write_text('{"providers": {"openrouter": {"acknowledged": true}}}')
        client = FakeImageClient()
        with pytest.raises(ConsentRequiredError, match="openai"):
            generate_ai_asset(
                prompt="balloons",
                occasion=OccasionType.BIRTHDAY,
                out_path=tmp_path / "b.png",
                request=_small_request(),
                client=client,
                timestamp="2027-01-15T10:00:00Z",
                consent_path=consent,
            )
        assert client.calls is None


class TestRequestShapeRecord:
    @pytest.mark.parametrize(
        ("shape", "expected"),
        [
            (PixelSize(1328, 1824), {"size": "1328x1824"}),
            (AspectSize("3:4", "2K"), {"aspect_ratio": "3:4", "resolution": "2K"}),
            (AspectSize("3:4", None), {"aspect_ratio": "3:4"}),
        ],
    )
    def test_shapes(self, shape: RequestShape, expected: dict[str, str]) -> None:
        assert request_shape_record(shape) == expected


class TestProviderNeutralSidecar:
    def test_moo_a6_bake_records_provider_route_and_policies(self, tmp_path: Path) -> None:
        target = REGISTRY["moo-a6"].geometry
        assert target is not None
        request = build_ai_request(
            prompt="watercolor pine bough border",
            trim_width_in=target.trim_width_in,
            trim_height_in=target.trim_height_in,
            bleed_in=target.bleed_in,
            reference_path=None,
            provider=AIProvider.OPENAI,
            model="gpt-image-2",
        )
        out = tmp_path / "border.png"
        result = generate_ai_asset(
            prompt="watercolor pine bough border",
            occasion=OccasionType.CHRISTMAS,
            out_path=out,
            request=request,
            client=FakeImageClient(),
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )
        record = read_sidecar(out)
        assert record.provider is AIProvider.OPENAI
        assert record.requested_model == record.model == "gpt-image-2"
        assert record.request_shape == {"size": "1296x1808"}
        assert record.media_type == "image/png"
        assert record.generation_id is None
        assert record.provider_route is None
        assert record.policy_urls == ["https://openai.com/policies/usage-policies"]
        assert result.policy_urls == ("https://openai.com/policies/usage-policies",)
        assert result.provider_route is None


class TestRailsEnforced:
    def test_refuses_sympathy_occasion_by_default(self, tmp_path: Path) -> None:
        client = FakeImageClient()
        with pytest.raises(RailRefusedError) as exc:
            generate_ai_asset(
                prompt="a calm field",
                occasion=OccasionType.SYMPATHY,
                out_path=tmp_path / "s.png",
                request=_small_request(),
                client=client,
                timestamp="2027-01-15T10:00:00Z",
                consent_path=_consented(tmp_path),
            )
        assert any(v.category == "occasion" for v in exc.value.violations)
        # The model was never called — fail before spending money.
        assert not client.calls
        assert not (tmp_path / "s.png").exists()

    def test_refuses_trademark_prompt_by_default(self, tmp_path: Path) -> None:
        with pytest.raises(RailRefusedError):
            generate_ai_asset(
                prompt="mickey mouse in a santa hat",
                occasion=OccasionType.CHRISTMAS,
                out_path=tmp_path / "m.png",
                request=_small_request(),
                client=FakeImageClient(),
                timestamp="2027-01-15T10:00:00Z",
                consent_path=_consented(tmp_path),
            )

    def test_override_proceeds_and_records_reasons(self, tmp_path: Path) -> None:
        out = tmp_path / "s.png"
        result = generate_ai_asset(
            prompt="a calm field",
            occasion=OccasionType.SYMPATHY,
            out_path=out,
            request=_small_request(),
            client=FakeImageClient(),
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
            override=True,
        )
        assert out.exists()
        assert any(v.category == "occasion" for v in result.overridden)
        # Override reasons are persisted into the sidecar for audit.
        record = read_sidecar(out)
        assert record.override_reasons


# --- Model output is untrusted (#141) ---------------------------------------


def _encoded(fmt: str, size: tuple[int, int] = (16, 16), **save: object) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (10, 120, 60)).save(buf, format=fmt, **save)
    return buf.getvalue()


def _animated(fmt: str) -> bytes:
    buf = io.BytesIO()
    frames = [Image.new("RGB", (16, 16), c) for c in ((255, 0, 0), (0, 0, 255))]
    frames[0].save(buf, format=fmt, save_all=True, append_images=frames[1:])
    return buf.getvalue()


def _png_with_ihdr(width: int, height: int) -> bytes:
    """A tiny PNG whose header claims ``width``×``height`` (one short IDAT)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\x00" * 64))
        + chunk(b"IEND", b"")
    )


_EPS = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\n"


@pytest.fixture
def no_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if any raster is decoded."""

    def refuse(_self: object) -> None:
        raise AssertionError("the raster was decoded")

    monkeypatch.setattr(ImageFile.ImageFile, "load", refuse)


class TestGeneratedImage:
    def test_reported_cost_requires_a_value(self) -> None:
        with pytest.raises(ValueError, match="cost_source"):
            GeneratedImage(
                image_bytes=b"", media_type="image/png", cost_usd=None, cost_source="reported",
                generation_id=None, provider_route=None,
            )

    def test_unknown_cost_must_have_no_value(self) -> None:
        with pytest.raises(ValueError, match="cost_source"):
            GeneratedImage(
                image_bytes=b"", media_type="image/png", cost_usd=0.1, cost_source="unknown",
                generation_id=None, provider_route=None,
            )


    def test_route_fields_are_required(self) -> None:
        # Spec §6.1: a client states them, even as None; no silent default.
        with pytest.raises(TypeError, match="generation_id"):
            GeneratedImage(  # type: ignore[call-arg]
                image_bytes=b"", media_type="image/png", cost_usd=None, cost_source="unknown",
            )

    def test_route_fields_are_kept(self) -> None:
        img = GeneratedImage(
            image_bytes=b"",
            media_type="image/png",
            cost_usd=None,
            cost_source="unknown",
            generation_id="gen-1",
            provider_route="seed",
        )
        assert (img.generation_id, img.provider_route) == ("gen-1", "seed")


class TestProbeGeneratedImage:
    """Header-only checks (#149 row 22): the same refusals, no pixel decoded."""

    @pytest.mark.usefixtures("no_load")
    @pytest.mark.parametrize(
        ("fmt", "media_type"),
        [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")],
    )
    def test_valid_image_returns_its_size_without_decoding(
        self, fmt: str, media_type: ImageMediaType
    ) -> None:
        assert probe_generated_image(_encoded(fmt, (8, 5)), media_type) == (8, 5)

    @pytest.mark.usefixtures("no_load")
    def test_bomb_is_refused_without_decoding(self) -> None:
        with pytest.raises(ImagePayloadError):
            probe_generated_image(_png_with_ihdr(20000, 20000), "image/png")

    @pytest.mark.usefixtures("no_load")
    def test_type_mismatch_is_refused(self) -> None:
        with pytest.raises(ImagePayloadError, match="image/jpeg"):
            probe_generated_image(_encoded("PNG"), "image/jpeg")

    def test_animation_is_refused(self) -> None:
        with pytest.raises(ImagePayloadError, match="frames"):
            probe_generated_image(_animated("PNG"), "image/png")

    def test_non_image_is_refused(self) -> None:
        with pytest.raises(ImagePayloadError, match="not a PNG"):
            probe_generated_image(b"<svg/>", "image/png")


class TestDecodeB64Image:
    def test_round_trip(self) -> None:
        raw = _encoded("PNG")
        assert decode_b64_image(base64.b64encode(raw).decode()) == raw

    def test_non_alphabet_characters_are_refused(self) -> None:
        good = base64.b64encode(_encoded("PNG")).decode()
        with pytest.raises(ImagePayloadError, match="base64"):
            decode_b64_image(good[:8] + "!*" + good[8:])

    def test_oversize_is_refused_before_decoding(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_args: object, **_kwargs: object) -> bytes:
            raise AssertionError("b64decode was called")

        monkeypatch.setattr(base64, "b64decode", boom)
        with pytest.raises(ImagePayloadError, match="1024"):
            decode_b64_image("A" * (4 * -(-1024 // 3) + 4), max_bytes=1024)

    def test_default_cap_is_32_mib(self) -> None:
        assert MAX_IMAGE_BYTES == 32 * 1024 * 1024


class TestOpenGeneratedImage:
    @pytest.mark.parametrize(
        ("fmt", "media_type"),
        [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")],
    )
    def test_valid_image_opens_as_rgb(self, fmt: str, media_type: ImageMediaType) -> None:
        img = open_generated_image(_encoded(fmt), media_type)
        assert img.mode == "RGB"
        assert img.size == (16, 16)

    def test_eps_is_refused_without_ghostscript(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def ghostscript(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("Ghostscript was invoked")

        monkeypatch.setattr(EpsImagePlugin, "Ghostscript", ghostscript)
        with pytest.raises(ImagePayloadError):
            open_generated_image(_EPS, "image/png")

    def test_gif_is_refused(self) -> None:
        with pytest.raises(ImagePayloadError):
            open_generated_image(_encoded("GIF"), "image/png")

    def test_declared_type_must_match_the_bytes(self) -> None:
        with pytest.raises(ImagePayloadError, match="image/jpeg"):
            open_generated_image(_encoded("PNG"), "image/jpeg")

    @pytest.mark.parametrize(("fmt", "media_type"), [("PNG", "image/png"), ("WEBP", "image/webp")])
    def test_animated_image_is_refused(self, fmt: str, media_type: ImageMediaType) -> None:
        with pytest.raises(ImagePayloadError, match="frames"):
            open_generated_image(_animated(fmt), media_type)

    @pytest.mark.usefixtures("no_load")
    def test_decompression_bomb_is_refused_before_decoding(self) -> None:
        with pytest.raises(ImagePayloadError):
            open_generated_image(_png_with_ihdr(20000, 20000), "image/png")

    @pytest.mark.usefixtures("no_load")
    def test_our_pixel_cap_applies_below_pillows_threshold(self) -> None:
        assert MAX_IMAGE_PIXELS < 8000 * 7000
        assert Image.MAX_IMAGE_PIXELS > 8000 * 7000
        with pytest.raises(ImagePayloadError, match="megapixels"):
            open_generated_image(_png_with_ihdr(8000, 7000), "image/png")

    def test_truncated_image_is_refused(self) -> None:
        raw = _encoded("PNG", (64, 64))
        with pytest.raises(ImagePayloadError):
            open_generated_image(raw[: len(raw) // 2], "image/png")

    def test_message_never_echoes_the_payload(self) -> None:
        with pytest.raises(ImagePayloadError) as info:
            open_generated_image(b"SECRET-PAYLOAD-BYTES" * 4, "image/png")
        assert "SECRET" not in str(info.value)


_MAGIC = st.sampled_from([b"", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF\x00\x00\x00\x00WEBPVP8 "])


@settings(max_examples=200, deadline=None)
@given(
    prefix=_MAGIC,
    body=st.binary(max_size=512),
    media_type=st.sampled_from(["image/png", "image/jpeg", "image/webp"]),
)
def test_open_generated_image_returns_or_refuses(
    prefix: bytes, body: bytes, media_type: ImageMediaType
) -> None:
    try:
        img = open_generated_image(prefix + body, media_type)
    except ImagePayloadError:
        return
    assert img.mode == "RGB"


_SEEDS: dict[ImageMediaType, bytes] = {
    "image/png": _encoded("PNG", (24, 24)),
    "image/jpeg": _encoded("JPEG", (24, 24)),
    "image/webp": _encoded("WEBP", (24, 24)),
}


@settings(max_examples=200, deadline=None)
@given(
    media_type=st.sampled_from(sorted(_SEEDS)),
    edits=st.lists(st.tuples(st.integers(min_value=0), st.integers(0, 255)), max_size=8),
    keep=st.floats(min_value=0.0, max_value=1.0),
)
def test_mutated_real_image_returns_or_refuses(
    media_type: ImageMediaType, edits: list[tuple[int, int]], keep: float
) -> None:
    # Byte flips and truncation of a valid image reach the decoders' inner paths.
    data = bytearray(_SEEDS[media_type])
    for index, value in edits:
        data[index % len(data)] = value
    data = data[: max(1, round(len(data) * keep))]
    try:
        img = open_generated_image(bytes(data), media_type)
    except ImagePayloadError:
        return
    assert img.mode == "RGB"


class TestBakePayload:
    def _run(self, tmp_path: Path, client: FakeImageClient, out: Path | None = None) -> Path:
        out = out or tmp_path / "bake.png"
        generate_ai_asset(
            prompt="watercolor pine bough border",
            occasion=OccasionType.CHRISTMAS,
            out_path=out,
            request=_small_request(),
            client=client,
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )
        return out

    def test_unreported_cost_is_recorded_as_unknown(self, tmp_path: Path) -> None:
        out = self._run(tmp_path, FakeImageClient(cost_usd=None))
        record = read_sidecar(out)
        assert record.cost_usd is None
        assert record.cost_source == "unknown"
        text = out.with_suffix(".license.yaml").read_text()
        assert "cost_usd: null" in text
        assert "cost_source: unknown" in text

    @pytest.mark.parametrize(
        ("fmt", "media_type"), [("JPEG", "image/jpeg"), ("WEBP", "image/webp")]
    )
    def test_jpeg_and_webp_bake_to_the_exact_target(
        self, tmp_path: Path, fmt: str, media_type: ImageMediaType
    ) -> None:
        out = self._run(tmp_path, FakeImageClient(fmt=fmt, media_type=media_type))
        with Image.open(out) as img:
            assert img.format == "PNG"
            assert img.size == (64, 96)

    def test_refused_payload_writes_nothing(self, tmp_path: Path) -> None:
        out = tmp_path / "out" / "bake.png"
        with pytest.raises(ImagePayloadError):
            self._run(tmp_path, FakeImageClient(raw=_EPS), out=out)
        assert not out.parent.exists()


class TestBakeMarker:
    """#144: the bake marks its PNG with an iTXt chunk naming the sidecar."""

    def test_baked_asset_carries_the_marker(self, tmp_path: Path) -> None:
        from holiday_card.core.ai_provenance import AI_MARKER_KEY, AIMarker

        client = FakeImageClient(model="gpt-image-1", returns=(1024, 1536))
        out = TestResampleToTarget()._moo_a6_run(tmp_path, client)

        with Image.open(out) as img:
            payload = img.text[AI_MARKER_KEY]  # type: ignore[attr-defined]
            assert img.info["dpi"] == pytest.approx((300, 300), abs=0.01)
            assert img.info.get("icc_profile")
        marker = AIMarker.model_validate_json(payload)
        assert marker.model == "gpt-image-1"
        assert marker.sidecar == out.with_suffix(".license.yaml").name
        assert marker.timestamp == "2027-01-15T10:00:00Z"
        assert "/" not in payload
        assert str(tmp_path) not in payload


# --- --max-cost (#151) -------------------------------------------------------


@pytest.fixture
def priced_gpt_image_2(monkeypatch: pytest.MonkeyPatch) -> float:
    """Give gpt-image-2 a recorded upper bound so the cap has something to check."""
    price = 0.13
    policy = replace(MODEL_SIZE_POLICIES["gpt-image-2"], max_price_usd=price)
    monkeypatch.setitem(MODEL_SIZE_POLICIES, "gpt-image-2", policy)
    return price


def _capped_run(
    tmp_path: Path,
    client: FakeImageClient,
    cap: float | None,
    *,
    occasion: OccasionType = OccasionType.CHRISTMAS,
) -> Path:
    ref = tmp_path / "ref.png"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(ref, format="PNG")
    out = tmp_path / "out" / "asset.png"
    generate_ai_asset(
        prompt="watercolor pine bough border",
        occasion=occasion,
        out_path=out,
        request=replace(_small_request(), reference_path=str(ref)),
        client=client,
        timestamp="2027-01-15T10:00:00Z",
        consent_path=_consented(tmp_path),
        max_cost_usd=cap,
    )
    return out


class TestMaxCost:
    @pytest.mark.usefixtures("priced_gpt_image_2")
    def test_over_the_cap_refuses_before_the_call(self, tmp_path: Path) -> None:
        client = FakeImageClient()
        with pytest.raises(CostCapExceededError) as err:
            _capped_run(tmp_path, client, 0.10)
        assert err.value.estimate.usd == 0.13
        assert not client.calls
        assert not (tmp_path / "out").exists()

    def test_under_the_cap_calls_once_and_records_cap_and_estimate(
        self, tmp_path: Path, priced_gpt_image_2: float
    ) -> None:
        client = FakeImageClient()
        out = _capped_run(tmp_path, client, priced_gpt_image_2)  # equal is allowed
        assert client.calls is not None and len(client.calls) == 1
        record = read_sidecar(out)
        assert record.cost_cap_usd == priced_gpt_image_2
        assert record.cost_estimate_usd == priced_gpt_image_2

    def test_no_price_on_record_refuses_before_the_call(self, tmp_path: Path) -> None:
        client = FakeImageClient()
        with pytest.raises(NoPriceOnRecordError, match=r"gpt-image-2 \(openai\)"):
            _capped_run(tmp_path, client, 1.0)
        assert not client.calls
        assert not (tmp_path / "out").exists()

    @pytest.mark.usefixtures("priced_gpt_image_2")
    def test_rails_come_before_the_cost_check(self, tmp_path: Path) -> None:
        client = FakeImageClient()
        with pytest.raises(RailRefusedError):
            _capped_run(tmp_path, client, 0.01, occasion=OccasionType.SYMPATHY)
        assert not client.calls

    def test_no_cap_never_estimates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def spy(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("estimate_max_cost must not run without --max-cost")

        monkeypatch.setattr(ai_assets, "estimate_max_cost", spy)
        out = _capped_run(tmp_path, FakeImageClient(), None)
        record = read_sidecar(out)
        assert record.cost_cap_usd is None
        assert record.cost_estimate_usd is None
        dumped = out.with_suffix(".license.yaml").read_text()
        assert "cost_cap_usd: null" in dumped


# --- Panel background sizing (#168) -----------------------------------------


def _panel_background_request(target: str, **kwargs: Any) -> AIRequest:
    return build_panel_background_request(
        prompt="x", target=REGISTRY[target], panel_width_in=4.25, panel_height_in=5.5,
        provider=AIProvider.OPENAI, model="gpt-image-2", **kwargs,
    )


class TestPanelBackgroundRequest:
    def test_moo_a6_fill_covers_the_fitted_bleed_rect_at_300_ppi(self) -> None:
        # 4.25 × (148 mm / 5.5 in) + 4 mm = 4.660 in → 1397.99 px and 152 mm →
        # 1795.3 px, rounded up: the compiler's own "need ≥" counts.
        req = _panel_background_request("moo-a6")
        assert (req.width_px, req.height_px) == (1398, 1796)
        assert req.shape == choose_request_shape(AIProvider.OPENAI, "gpt-image-2", 1398, 1796)

    def test_letter_is_the_panel_with_no_bleed(self) -> None:
        req = _panel_background_request("letter")
        assert (req.width_px, req.height_px) == (1275, 1650)

    def test_per_panel_native_is_the_panel_plus_bleed(self) -> None:
        req = _panel_background_request("per-panel-pdf")
        assert (req.width_px, req.height_px) == (1350, 1725)

    def test_records_purpose_and_target(self) -> None:
        req = _panel_background_request("moo-a6")
        assert (req.purpose, req.export_target) == ("panel_background", "moo-a6")

    def test_page_request_is_unchanged_and_says_so(self) -> None:
        req = build_ai_request(
            prompt="x", **_page_dims("moo-a6"),
            provider=AIProvider.OPENAI, model="gpt-image-2", export_target="moo-a6",
        )
        assert (req.width_px, req.height_px) == (1288, 1796)
        assert (req.purpose, req.export_target) == ("page", "moo-a6")

    def test_sidecar_records_purpose_and_target(self, tmp_path: Path) -> None:
        out = tmp_path / "bg.png"
        generate_ai_asset(
            prompt="watercolor pine bough border", occasion=OccasionType.CHRISTMAS,
            out_path=out, request=_panel_background_request("moo-a6"),
            client=FakeImageClient(), timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )
        record = read_sidecar(out)
        assert (record.purpose, record.export_target) == ("panel_background", "moo-a6")
        assert (record.width_px, record.height_px) == (1398, 1796)

    def test_sidecar_without_purpose_still_reads(self, tmp_path: Path) -> None:
        out = tmp_path / "old.png"
        generate_ai_asset(
            prompt="watercolor pine bough border", occasion=OccasionType.CHRISTMAS,
            out_path=out, request=_small_request(), client=FakeImageClient(),
            timestamp="2027-01-15T10:00:00Z", consent_path=_consented(tmp_path),
        )
        record = read_sidecar(out)
        assert (record.purpose, record.export_target) == ("page", None)


# --- Transparent motifs (#169) ------------------------------------------------


def _motif(size: tuple[int, int] = (64, 96)) -> Image.Image:
    """An RGBA motif: an opaque green disc-ish square on a fully transparent field."""
    img = Image.new("RGBA", size, (255, 0, 0, 0))  # transparent *red*: must never fringe
    w, h = size
    img.paste((10, 120, 60, 255), (w // 4, h // 4, 3 * w // 4, 3 * h // 4))
    return img


class TestTransparentBake:
    def _run(
        self, tmp_path: Path, client: FakeImageClient, *, transparent: bool = True
    ) -> Path:
        out = tmp_path / "out" / "motif.png"
        generate_ai_asset(
            prompt="watercolor holly sprig",
            occasion=OccasionType.CHRISTMAS,
            out_path=out,
            request=replace(_small_request(), transparent=transparent),
            client=client,
            timestamp="2027-01-15T10:00:00Z",
            consent_path=_consented(tmp_path),
        )
        return out

    def test_the_client_is_asked_for_a_transparent_background(self, tmp_path: Path) -> None:
        client = FakeImageClient(image=_motif())
        self._run(tmp_path, client)
        assert client.calls is not None
        assert client.calls[0]["transparent"] is True

    def test_an_opaque_request_asks_for_no_transparency(self, tmp_path: Path) -> None:
        client = FakeImageClient()
        self._run(tmp_path, client, transparent=False)
        assert client.calls is not None
        assert client.calls[0]["transparent"] is False

    def test_the_bake_keeps_the_alpha_channel(self, tmp_path: Path) -> None:
        out = self._run(tmp_path, FakeImageClient(image=_motif()))
        with Image.open(out) as img:
            assert img.format == "PNG"
            assert img.mode == "RGBA"
            assert img.size == (64, 96)
            assert img.getpixel((1, 1))[3] == 0
            assert img.getpixel((32, 48)) == (10, 120, 60, 255)

    def test_the_sidecar_records_the_transparent_background(self, tmp_path: Path) -> None:
        out = self._run(tmp_path, FakeImageClient(image=_motif()))
        assert read_sidecar(out).background == "transparent"
        assert "background: transparent" in out.with_suffix(".license.yaml").read_text()

    def test_an_opaque_bake_records_no_background(self, tmp_path: Path) -> None:
        out = self._run(tmp_path, FakeImageClient(), transparent=False)
        assert read_sidecar(out).background is None

    def test_an_opaque_bake_drops_any_alpha_the_model_returned(self, tmp_path: Path) -> None:
        out = self._run(tmp_path, FakeImageClient(image=_motif()), transparent=False)
        with Image.open(out) as img:
            assert img.mode == "RGB"

    def test_the_resample_does_not_fringe_with_transparent_colour(self, tmp_path: Path) -> None:
        # 2x downsample: LANCZOS must weight by alpha, or the transparent red
        # field bleeds into the motif's edge.
        out = self._run(tmp_path, FakeImageClient(image=_motif((128, 192))))
        with Image.open(out) as img:
            rgba = img.convert("RGBA")
            for x in range(64):
                for y in range(96):
                    r, g, _b, a = rgba.getpixel((x, y))
                    if a >= 32:
                        assert r <= g, f"red fringe at {(x, y)}: {rgba.getpixel((x, y))}"

    @pytest.mark.parametrize(
        ("image", "fmt", "media_type"),
        [
            (Image.new("RGB", (64, 96), (10, 120, 60)), "PNG", "image/png"),
            (Image.new("RGB", (64, 96), (10, 120, 60)), "JPEG", "image/jpeg"),
            (Image.new("RGBA", (64, 96), (10, 120, 60, 255)), "PNG", "image/png"),
        ],
        ids=["rgb-png", "jpeg", "opaque-rgba"],
    )
    def test_output_with_no_transparent_pixel_is_refused(
        self, tmp_path: Path, image: Image.Image, fmt: str, media_type: ImageMediaType
    ) -> None:
        # Advertised isn't proof (#140): an ignored `background` must fail
        # loud, never bake an opaque asset whose sidecar says transparent.
        client = FakeImageClient(image=image, fmt=fmt, media_type=media_type)
        with pytest.raises(ImagePayloadError, match="transparent"):
            self._run(tmp_path, client)
        assert not (tmp_path / "out").exists()


class TestOpenGeneratedImageAlpha:
    def test_keep_alpha_returns_rgba(self) -> None:
        buf = io.BytesIO()
        _motif().save(buf, "PNG")
        img = open_generated_image(buf.getvalue(), "image/png", keep_alpha=True)
        assert img.mode == "RGBA"
        assert img.getpixel((0, 0))[3] == 0

    def test_default_is_still_rgb(self) -> None:
        buf = io.BytesIO()
        _motif().save(buf, "PNG")
        assert open_generated_image(buf.getvalue(), "image/png").mode == "RGB"
