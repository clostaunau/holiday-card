"""Card → list[RenderCommand] compiler.

This is the *decision* layer of the rendering pipeline (Wave 2 Step 2b in
``/tmp/wave2_architecture.md``). It owns:

* the single inches→points conversion (the IR is in points)
* z-index sorting of panel elements
* text-overflow strategy selection (delegated to ``core.text_fitting``)
* fold-line emission per ``FoldType``
* invariant checking via ``assert_balanced``

It is intentionally pure: ``compile_card(card)`` is a function from a
domain object to a deterministic command list. Text is measured through an
injected ``core.text_measure.TextMeasurer`` (``CompileContext.measurer``,
else the registered default; the ReportLab one lives in
``renderers/reportlab_measurer.py``), so the compiler imports no backend
(#75). The only I/O is probing image files.

Features the compiler cannot lower raise ``UnsupportedFeatureError`` rather
than being dropped (fail loud). ``CardGenerator`` compiles every card through
here; the hidden ``create --debug-emit-ir`` flag prints the result.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from holiday_card.core.ai_provenance import (
    AIProvenanceError,
    LicenseRecord,
    ai_disclosure_label,
    is_ai_asset,
    photo_slot_refusal,
    require_sidecar,
)
from holiday_card.core.errors import TextOverflowError, UnsupportedFeatureError
from holiday_card.core.flatten import Flattener, flatten_transparency
from holiday_card.core.images import ImageSourceError, probe_image
from holiday_card.core.imposition import impose_letter
from holiday_card.core.models import (
    Border,
    BorderStyle,
    Card,
    Circle,
    CircleClipMask,
    Color,
    EllipseClipMask,
    FoldType,
    FontStyle,
    ImageElement,
    Line,
    OverflowStrategy,
    Panel,
    PanelPosition,
    PatternFill,
    Rectangle,
    RectangleClipMask,
    Star,
    StarClipMask,
    SVGPath,
    TextElement,
    Triangle,
)
from holiday_card.core.printable_text import normalize_text, require_glyphs
from holiday_card.core.render_ir import (
    AI_IMAGERY_METADATA_KEY,
    RGBA,
    BeginClip,
    BeginGroup,
    BeginPage,
    CircleGeom,
    DrawFoldLine,
    DrawImage,
    DrawShape,
    DrawText,
    EllipseGeom,
    EndClip,
    EndGroup,
    EndPage,
    GeomU,
    GradientStop,
    ImageRef,
    LinearGradientPaint,
    PaintU,
    PathGeom,
    PathOp,
    Point,
    PolygonGeom,
    PolylineGeom,
    RadialGradientPaint,
    RectGeom,
    RenderCommand,
    SetMetadata,
    SolidPaint,
    Stroke,
    TextRun,
    Transform,
    assert_balanced,
)
from holiday_card.core.text_fitting import fit_text_element
from holiday_card.core.text_measure import TextMeasurer, default_text_measurer
from holiday_card.utils.measurements import (
    EDGE_TOUCH_EPSILON,
    PageGeometry,
    PanelFit,
    inches_to_points,
    panel_fit_scale,
)

__all__ = [
    "AIAssetUse",
    "CompileContext",
    "SafeZoneWarning",
    "compile_card",
    "embedded_ai_assets",
    "flatten_transparency",
    "UnknownFontError",
    "UnsupportedFeatureError",
]


# Default fold-line styling — matches the legacy renderer.
_FOLD_LINE_GREY = RGBA(r=0.7, g=0.7, b=0.7)

class UnknownFontError(UnsupportedFeatureError):
    """Raised when a text element names a font no backend can render."""


class SafeZoneWarning(UserWarning):
    """A fitted panel's text crosses the page's safe zone (ArtBox) (D8)."""


@dataclass(frozen=True)
class CompileContext:
    """Optional context for compilation.

    Holds the :class:`PageGeometry` that tells the compiler the trim
    dimensions, the bleed extension, and the safe margin. Defaults to
    ``PageGeometry.us_letter()``: a true 8.5×11 home-printer page with
    **no bleed** (D7, #59), which is what ``preview``, ``--debug-emit-ir``
    and the ``letter`` export target use. Background bleed extension is
    capped at ``geometry.bleed_in``, so on this default page nothing
    extends past the trim. POD targets pass a geometry with their own bleed.
    """

    geometry: PageGeometry = field(default_factory=PageGeometry.us_letter)
    emit_fold_lines: bool = True
    # Place each panel in its letter-sheet slot from the fold type (D6).
    # Per-panel output (``per_panel.build_per_panel_context``) turns this
    # off because each panel becomes its own page.
    impose: bool = True
    # PDF/X targets (D10, #71): resolve every alpha < 1 against a known
    # solid backdrop and emit opaque draws, or raise.
    flatten_transparency: bool = False
    # Per-panel fixed-trim targets (D8, #73): fit the one native panel onto
    # the trim with a single scale group. "fill" scales by max (crops the
    # overflow) and warns when text crosses the safe zone; "letterbox" by min.
    panel_fit: PanelFit = "native"
    # Text metrics (#75). None: ``default_text_measurer()`` (ReportLab unless
    # the composition root registered another); tests inject fakes.
    measurer: TextMeasurer | None = None

    @property
    def page_width_inches(self) -> float:
        """Backwards-compat alias for ``geometry.trim_width_in``."""
        return self.geometry.trim_width_in

    @property
    def page_height_inches(self) -> float:
        """Backwards-compat alias for ``geometry.trim_height_in``."""
        return self.geometry.trim_height_in


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def compile_card(card: Card, ctx: CompileContext | None = None) -> list[RenderCommand]:
    """Lower a ``Card`` to a flat, ordered, balanced list of ``RenderCommand``.

    The returned list is fully self-describing: every coordinate is in
    points, every paint is resolved, every text run is at its final size.
    Backends can render it without consulting the original ``Card``.

    Raises ``UnsupportedFeatureError`` if the card uses features not yet
    implemented by the compiler (e.g. image elements, gradient fills,
    clip masks, SVG paths). Step 2b deliberately
    refuses rather than silently dropping content.
    """
    ctx = ctx or CompileContext()
    measurer = ctx.measurer or default_text_measurer()
    geometry = ctx.geometry

    commands: list[RenderCommand] = []
    commands.append(BeginPage(
        width=geometry.trim_width_pts,
        height=geometry.trim_height_pts,
        bleed=geometry.bleed_pts,
        safe_margin=geometry.safe_margin_pts,
    ))
    commands.extend(_emit_metadata(card))
    metadata_end = len(commands)

    panels = impose_letter(card.panels, card.fold_type) if ctx.impose else card.panels
    fit = _panel_fit_transform(panels, ctx) if ctx.panel_fit != "native" else None
    for panel in panels:
        commands.extend(_compile_panel(panel, card, ctx, measurer, fit))

    # After the panels, so path / probe errors keep their messages and order.
    uses = embedded_ai_assets(card)
    if uses:
        labels = sorted({ai_disclosure_label(u.record) for u in uses})
        commands.insert(
            metadata_end, SetMetadata(key=AI_IMAGERY_METADATA_KEY, value="; ".join(labels)),
        )

    if ctx.emit_fold_lines:
        commands.extend(_emit_fold_lines(card.fold_type, ctx))

    commands.append(EndPage())

    assert_balanced(commands)
    return commands


# ---------------------------------------------------------------------------
# AI assets (#144)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AIAssetUse:
    """One AI asset a card embeds, with its checked provenance."""

    path: Path  # absolute, as probed
    where: str  # "<template>/<panel>/image_elements[i] (id 'x')" or ".../background_image"
    record: LicenseRecord


def embedded_ai_assets(card: Card) -> list[AIAssetUse]:
    """Every AI asset ``card`` embeds, per panel: background image, then elements.

    An AI asset (marked, or legacy with a sibling sidecar) must have intact
    provenance (``require_sidecar``) and may not sit in a photo slot, even
    as a template's placeholder (rail 8); a panel ``background_image`` is
    not a slot. Relative paths are skipped: the panel compile refuses them.

    Raises:
        AIProvenanceError: naming the element, for either failure.
        ImageSourceError: a path that is not a readable PNG/JPEG.
    """
    uses: list[AIAssetUse] = []
    for panel in card.panels:
        if panel.background_image and Path(panel.background_image).is_absolute():
            # A background is not a photo slot: provenance only, no rail 8.
            path = probe_image(Path(panel.background_image)).path
            where = f"{card.template_id}/{panel.position.value}/background_image"
            try:
                if is_ai_asset(path):
                    uses.append(AIAssetUse(path=path, where=where, record=require_sidecar(path)))
            except AIProvenanceError as e:
                raise AIProvenanceError(f"{where}: {e}") from e
        for i, element in enumerate(panel.image_elements):
            path = Path(element.source_path)
            if not path.is_absolute():
                continue
            path = probe_image(path).path
            where = (
                f"{card.template_id}/{panel.position.value}/image_elements[{i}] "
                f"(id {element.id!r})"
            )
            try:
                if not is_ai_asset(path):
                    continue
                if element.slot is not None:
                    raise photo_slot_refusal(path)
                record = require_sidecar(path)
            except AIProvenanceError as e:
                raise AIProvenanceError(f"{where}: {e}") from e
            uses.append(AIAssetUse(path=path, where=where, record=record))
    return uses


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def _emit_metadata(card: Card) -> list[RenderCommand]:
    out: list[RenderCommand] = [
        SetMetadata(key="template_id", value=card.template_id),
        SetMetadata(key="fold_type", value=card.fold_type.value),
    ]
    if card.theme_id:
        out.append(SetMetadata(key="theme_id", value=card.theme_id))
    return out


# ---------------------------------------------------------------------------
# Panel compilation
# ---------------------------------------------------------------------------


def _panel_fit_transform(panels: list[Panel], ctx: CompileContext) -> Transform:
    """The one scale group that fits a native panel onto the trim (D8 / D14).

    ``s`` is ``max`` (fill) or ``min`` (letterbox) of the two axis ratios;
    the pivot is the origin and the offset centres the scaled panel.
    """
    if len(panels) != 1:
        raise ValueError(
            f"panel_fit={ctx.panel_fit!r} needs exactly one panel, got {len(panels)}"
        )
    panel = panels[0]
    if panel.x != 0 or panel.y != 0 or panel.rotation != 0:
        raise ValueError(
            f"panel_fit={ctx.panel_fit!r} needs a native panel at the origin with no "
            f"rotation (see per_panel.prepare_native_panel); panel "
            f"{panel.position.value!r} is at ({panel.x}, {panel.y}) rotated {panel.rotation}"
        )
    geometry = ctx.geometry
    s = panel_fit_scale(panel.width, panel.height, geometry, ctx.panel_fit)
    return Transform(
        scale_x=s,
        scale_y=s,
        offset_x=(geometry.trim_width_pts - inches_to_points(panel.width) * s) / 2,
        offset_y=(geometry.trim_height_pts - inches_to_points(panel.height) * s) / 2,
    )


def _compile_panel(
    panel: Panel,
    card: Card,
    ctx: CompileContext,
    measurer: TextMeasurer,
    fit: Transform | None = None,
) -> list[RenderCommand]:
    for text in panel.text_elements:
        _check_text_fonts(
            text, f"{card.template_id}/{panel.position.value}/{text.id}", measurer
        )

    # PDF/X targets resolve alpha against the backdrop drawn so far (D10).
    flattener = Flattener(measurer) if ctx.flatten_transparency else None
    where_panel = f"{card.template_id}/{panel.position.value}"

    def emit(commands: list[RenderCommand], label: str) -> list[RenderCommand]:
        if flattener is None:
            return commands
        return flattener.element(commands, where=f"{where_panel}/{label}")

    out: list[RenderCommand] = []

    # Panel rotation is about its center; the pivot is materialized here so
    # backends never compute it (see the ``Transform`` docstring). A fitted
    # panel is native (no rotation), so the fit group takes its place.
    transform = fit if fit is not None else _panel_transform(panel)
    out.append(BeginGroup(transform=transform))

    out.extend(emit(_emit_panel_background(panel, card, ctx.geometry, fit), "background"))
    out.extend(emit(
        _emit_panel_background_image(panel, card, ctx.geometry, fit), "background_image",
    ))
    out.extend(emit(_emit_panel_border(panel), "border"))

    for kind, element in _flatten_and_sort(panel):
        if kind == "shape":
            out.extend(emit(_compile_shape(element, panel), _element_label(panel, element)))
        elif kind == "text":
            assert isinstance(element, TextElement)  # narrowed via _flatten_and_sort
            text_commands = _compile_text(
                _printable_copy(element, measurer), panel, measurer,
                where=f"{where_panel}/{element.id}",
            )
            _require_drawn_glyphs(text_commands, f"{where_panel}/{element.id}", measurer)
            if fit is not None:
                _warn_outside_safe_zone(
                    text_commands, fit, ctx.geometry, measurer,
                    where=f"{where_panel}/{element.id}",
                )
            out.extend(emit(text_commands, _element_label(panel, element)))
        elif kind == "image":
            assert isinstance(element, ImageElement)  # narrowed via _flatten_and_sort
            out.extend(emit(_compile_image(element, panel), _element_label(panel, element)))

    out.append(EndGroup())
    return out


def _element_label(panel: Panel, element: object) -> str:
    # e.g. "shape_elements[3] (star, id 'glow')": the YAML list index finds it.
    for field_name in ("shape_elements", "text_elements", "image_elements"):
        items = getattr(panel, field_name)
        for index, item in enumerate(items):
            if item is element:
                kind = getattr(item, "type", None)
                kind_name = getattr(kind, "value", None) or type(item).__name__
                return f"{field_name}[{index}] ({kind_name}, id {getattr(item, 'id', '?')!r})"
    return type(element).__name__


def _check_text_fonts(text: TextElement, where: str, measurer: TextMeasurer) -> None:
    # Runs before any measurement: ReportLab raises a bare KeyError otherwise.
    if text.font_file:
        raise UnsupportedFeatureError(
            f"font_file is not supported ({where}); use a font_family from the bundled set"
        )
    _require_known_font(text.font_family or "Helvetica", where, measurer)
    if text.letter_content is not None and text.letter_content.signature_font_family:
        _require_known_font(text.letter_content.signature_font_family, where, measurer)


def _require_known_font(font_id: str, where: str, measurer: TextMeasurer) -> None:
    known = measurer.known_font_ids()
    if font_id not in known:
        raise UnknownFontError(
            f"unknown font {font_id!r} in {where}. Available: {', '.join(sorted(known))}"
        )


def _printable_copy(text: TextElement, measurer: TextMeasurer) -> TextElement:
    """Copy ``text`` with the surface that will be drawn normalized (#197).

    Mirrors ``_compile_text_body``'s choice (letter, rich, plain) and gives
    each part the font that draws it, so widths are measured on what prints.
    """
    from holiday_card.core.markdown import font_id_for_run

    font_id = _styled_font_id(text)
    letter = text.letter_content
    if letter is not None and not letter.is_empty():
        fonts = dict.fromkeys(("salutation", "body", "signoff", "signature", "postscript"), font_id)
        fonts["signature"] = letter.signature_font_family or font_id
        parts = {
            # Stripped again: LetterContent did it before invisible characters went.
            name: normalize_text(getattr(letter, name), font, measurer).strip()
            for name, font in fonts.items()
        }
        # No content: a letter that normalizes to nothing must not fall through to it.
        return text.model_copy(
            update={"content": "", "letter_content": letter.model_copy(update=parts)}
        )

    if text.rich_content is not None:
        family = text.font_family or "Helvetica"
        paragraphs = [
            paragraph.model_copy(update={"hard_lines": [
                [
                    run.model_copy(update={"text": normalize_text(
                        run.text,
                        font_id_for_run(family, bold=run.bold, italic=run.italic),
                        measurer,
                    ).replace("\n", " ")})  # lines are already split
                    for run in line
                ]
                for line in paragraph.hard_lines
            ]})
            for paragraph in text.rich_content.paragraphs
        ]
        return text.model_copy(update={
            "rich_content": text.rich_content.model_copy(update={"paragraphs": paragraphs})
        })

    return text.model_copy(update={"content": normalize_text(text.content, font_id, measurer)})


def _require_drawn_glyphs(
    commands: list[RenderCommand], where: str, measurer: TextMeasurer
) -> None:
    # Joined per font, in drawing order: one error lists every character of a font.
    drawn: dict[str, str] = {}
    for command in commands:
        if isinstance(command, DrawText):
            run = command.run
            drawn[run.font_id] = drawn.get(run.font_id, "") + run.text
    for font_id, text in drawn.items():
        require_glyphs(text, font_id, where, measurer)


def _panel_transform(panel: Panel) -> Transform:
    """Resolve panel rotation around its center to a pivot-rotate ``Transform``."""
    if panel.rotation == 0:
        return Transform()
    cx_pt = inches_to_points(panel.x + panel.width / 2)
    cy_pt = inches_to_points(panel.y + panel.height / 2)
    return Transform(pivot_x=cx_pt, pivot_y=cy_pt, rotate_deg=panel.rotation)


def _emit_panel_background(
    panel: Panel, card: Card, geometry: PageGeometry, fit: Transform | None = None
) -> list[RenderCommand]:
    """Emit the panel's solid-color background, extended by bleed on
    edges that touch the page trim.

    Effective bleed resolves as ``panel.bleed if panel.bleed is not None
    else card.bleed``, capped at ``geometry.bleed_in`` (the page has no
    media area beyond that, #59). Per-panel ``None`` is the inherit
    signal; an explicit ``Panel(bleed=0.0)`` overrides the card default
    to zero.

    Edge-detection is in **page coords** (panel.x, .y, .width, .height
    are page-coords already). For each page-edge the panel touches, the
    background extends outward by the bleed amount in **panel-local
    coords** — the mapping accounts for panel rotation so that a 180°
    rotated panel still bleeds in the correct page direction.

    A fitted panel (``fit``) is detected in the fitted frame instead: see
    :func:`_fitted_bleed_rect`.
    """
    if panel.background_color is None:
        return []
    return [
        DrawShape(
            geometry=_panel_background_rect(panel, card, geometry, fit),
            fill=SolidPaint(color=_color_to_rgba(panel.background_color)),
        ),
    ]


def _emit_panel_background_image(
    panel: Panel, card: Card, geometry: PageGeometry, fit: Transform | None = None
) -> list[RenderCommand]:
    """Emit ``panel.background_image`` cover-fit over the background rect (#153).

    The rect is the solid background's (bleed included); a cover overflow
    is cropped by a ``BeginClip`` of that rect, as for a cover photo (#98).
    """
    if not panel.background_image:
        return []
    where = f"{card.template_id}/{panel.position.value}/background_image"
    source = Path(panel.background_image)
    if not source.is_absolute():
        raise ImageSourceError(
            f"{where}: {panel.background_image!r} is relative; template images "
            f"are resolved against the template file at load time"
        )
    try:
        probed = probe_image(source)
    except ImageSourceError as e:
        raise ImageSourceError(f"{where}: {e}") from e
    bg_rect = _panel_background_rect(panel, card, geometry, fit)
    draw_rect = _cover_rect(bg_rect, probed.width_px, probed.height_px)
    draw = DrawImage(
        image=ImageRef(
            source=str(probed.path),
            rect=draw_rect,
            format=probed.format,
            width_px=probed.width_px,
            height_px=probed.height_px,
            preserve_aspect=True,
        ),
        opacity=1.0,
    )
    if draw_rect == bg_rect:
        return [draw]
    return [BeginClip(geometry=bg_rect), draw, EndClip()]


def _panel_background_rect(
    panel: Panel, card: Card, geometry: PageGeometry, fit: Transform | None
) -> RectGeom:
    # The one background rect: colour and image bleed exactly alike.
    if fit is not None:
        return _fitted_bleed_rect(panel, card, geometry, fit)
    return _bleed_extended_panel_rect(panel, card, geometry)


def _bleed_extended_panel_rect(
    panel: Panel, card: Card, geometry: PageGeometry
) -> RectGeom:
    """Compute the panel-background ``RectGeom`` with bleed applied on
    panel-local edges that map to page-trim edges.

    Returns coordinates in **points**, in the panel's local frame
    (i.e. inside the BeginGroup that applies ``_panel_transform``).
    """
    requested_bleed_in = panel.bleed if panel.bleed is not None else card.bleed
    effective_bleed_in = min(requested_bleed_in, geometry.bleed_in)
    if effective_bleed_in == 0.0:
        return RectGeom(
            x=inches_to_points(panel.x),
            y=inches_to_points(panel.y),
            width=inches_to_points(panel.width),
            height=inches_to_points(panel.height),
        )

    # Page-coord trim-edge touches.
    eps = EDGE_TOUCH_EPSILON
    touches_left = abs(panel.x) <= eps
    touches_right = abs((panel.x + panel.width) - geometry.trim_width_in) <= eps
    touches_bottom = abs(panel.y) <= eps
    touches_top = abs((panel.y + panel.height) - geometry.trim_height_in) <= eps

    # Map page-touches to panel-local edges. The panel's transform rotates
    # the local rect around the panel center; for the rect we draw inside
    # the group, "extend leftward in panel-local" maps to "extend rightward
    # in page" under a 180° rotation. Compose the page-edge touches into
    # panel-local touches accordingly.
    if panel.rotation == 0:
        local_left, local_right = touches_left, touches_right
        local_bottom, local_top = touches_bottom, touches_top
    elif panel.rotation in (180.0, -180.0):
        # Page L↔panel-local R, page B↔panel-local T.
        local_left, local_right = touches_right, touches_left
        local_bottom, local_top = touches_top, touches_bottom
    else:
        raise UnsupportedFeatureError(
            f"Bleed extension is only implemented for panel rotations "
            f"of 0° or 180°; panel {panel.position.value!r} has rotation "
            f"{panel.rotation}°. Set Panel.bleed=0 to opt out, or extend "
            f"_bleed_extended_panel_rect to map page-edges through arbitrary "
            f"rotations."
        )

    bleed_pt = inches_to_points(effective_bleed_in)
    x_pt = inches_to_points(panel.x) - (bleed_pt if local_left else 0.0)
    y_pt = inches_to_points(panel.y) - (bleed_pt if local_bottom else 0.0)
    width_pt = (
        inches_to_points(panel.width)
        + (bleed_pt if local_left else 0.0)
        + (bleed_pt if local_right else 0.0)
    )
    height_pt = (
        inches_to_points(panel.height)
        + (bleed_pt if local_bottom else 0.0)
        + (bleed_pt if local_top else 0.0)
    )
    return RectGeom(x=x_pt, y=y_pt, width=width_pt, height=height_pt)


def _fitted_bleed_rect(
    panel: Panel, card: Card, geometry: PageGeometry, fit: Transform
) -> RectGeom:
    """Background ``RectGeom`` for a panel drawn inside the fit group (#73).

    An edge extends when the scaled panel reaches or overflows that trim
    edge (every edge under fill; only the fitted axis under letterbox), by
    ``bleed / s`` in the panel-native frame so it lands exactly on the
    bleed edge after scaling.
    """
    requested_bleed_in = panel.bleed if panel.bleed is not None else card.bleed
    bleed_pt = inches_to_points(min(requested_bleed_in, geometry.bleed_in))
    w_pt = inches_to_points(panel.width)
    h_pt = inches_to_points(panel.height)
    eps = inches_to_points(EDGE_TOUCH_EPSILON)
    reaches_x = fit.offset_x <= eps  # centred, so both sides alike
    reaches_y = fit.offset_y <= eps
    ext_x = bleed_pt / fit.scale_x if reaches_x else 0.0
    ext_y = bleed_pt / fit.scale_y if reaches_y else 0.0
    return RectGeom(x=-ext_x, y=-ext_y, width=w_pt + 2 * ext_x, height=h_pt + 2 * ext_y)


def _warn_outside_safe_zone(
    commands: list[RenderCommand],
    fit: Transform,
    geometry: PageGeometry,
    measurer: TextMeasurer,
    *,
    where: str,
) -> None:
    """Warn when a fitted text element's measured ink box leaves the ArtBox (D8).

    Each run's box (advance width × ascent/descent) goes through the fit
    transform and any group inside the element (text rotation), then is
    compared with the trim inset by ``safe_margin_in``.
    """
    margin = geometry.safe_margin_pts
    art = (margin, margin, geometry.trim_width_pts - margin, geometry.trim_height_pts - margin)
    overshoot = max(
        (
            max(art[0] - x0, art[1] - y0, x1 - art[2], y1 - art[3])
            for _, (x0, y0, x1, y1) in _ink_boxes(commands, measurer, fit.to_matrix())
        ),
        default=0.0,
    )
    if overshoot > _INK_TOLERANCE_PT:
        warnings.warn(
            SafeZoneWarning(
                f"{where}: text crosses the safe zone by {overshoot / 72:.3f}\" "
                f"(keep text {geometry.safe_margin_in}\" inside the trim; the cutter "
                f"may trim it)"
            ),
            stacklevel=2,
        )


_Matrix = tuple[float, float, float, float, float, float]
_Box = tuple[float, float, float, float]  # x0, y0, x1, y1

_INK_TOLERANCE_PT = 0.01


def _ink_boxes(
    commands: list[RenderCommand],
    measurer: TextMeasurer,
    outer: _Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
) -> list[tuple[TextRun, _Box]]:
    """Each visible run with its ink box: advance width × ascent / descent.

    Boxes go through ``outer`` and any group in ``commands`` (text rotation);
    a turned box is reported as its upright bounds.
    """
    boxes: list[tuple[TextRun, _Box]] = []
    stack = [outer]
    for cmd in commands:
        if isinstance(cmd, BeginGroup):
            stack.append(_compose(stack[-1], cmd.transform.to_matrix()))
        elif isinstance(cmd, EndGroup):
            stack.pop()
        elif isinstance(cmd, DrawText) and cmd.run.text.strip():
            run = cmd.run
            width = measurer.string_width(run.text, run.font_id, run.size_pt)
            ascent, descent = measurer.ascent_descent(run.font_id, run.size_pt)
            x0 = run.origin.x - {"left": 0.0, "center": width / 2, "right": width}[run.align]
            corners = [
                _apply(stack[-1], x, y)
                for x in (x0, x0 + width)
                for y in (run.origin.y + descent, run.origin.y + ascent)
            ]
            xs = [p[0] for p in corners]
            ys = [p[1] for p in corners]
            boxes.append((run, (min(xs), min(ys), max(xs), max(ys))))
    return boxes


def _ink_inside(inked: list[tuple[TextRun, _Box]], box: _Box, rise: float = 0.0) -> bool:
    """True when every ink box, moved up by ``rise``, is inside ``box``."""
    return all(
        x0 >= box[0] - _INK_TOLERANCE_PT
        and y0 + rise >= box[1] - _INK_TOLERANCE_PT
        and x1 <= box[2] + _INK_TOLERANCE_PT
        and y1 + rise <= box[3] + _INK_TOLERANCE_PT
        for _, (x0, y0, x1, y1) in inked
    )


def _compose(outer: _Matrix, inner: _Matrix) -> _Matrix:
    """``outer · inner`` for PDF ``cm`` tuples (``inner`` applies first)."""
    a1, b1, c1, d1, e1, f1 = outer
    a2, b2, c2, d2, e2, f2 = inner
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _apply(m: _Matrix, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _emit_panel_border(panel: Panel) -> list[RenderCommand]:
    if panel.border is None:
        return []
    border = panel.border
    if border.style == BorderStyle.DECORATIVE:
        raise UnsupportedFeatureError(
            f"Border style {border.style.value!r} not yet supported by the compiler."
        )
    return [
        DrawShape(
            geometry=RectGeom(
                x=inches_to_points(panel.x),
                y=inches_to_points(panel.y),
                width=inches_to_points(panel.width),
                height=inches_to_points(panel.height),
                corner_radius=inches_to_points(border.corner_radius / 72.0)
                if border.corner_radius
                else 0.0,
            ),
            stroke=_border_to_stroke(border),
        ),
    ]


def _border_to_stroke(border: Border) -> Stroke:
    dash: tuple[float, ...]
    if border.style == BorderStyle.DASHED:
        dash = (3.0, 3.0)
    elif border.style == BorderStyle.DOTTED:
        dash = (1.0, 2.0)
    else:
        dash = ()
    return Stroke(color=_color_to_rgba(border.color), width=border.width, dash=dash)


# ---------------------------------------------------------------------------
# Element ordering — one typed, z-sorted list of a panel's elements
# ---------------------------------------------------------------------------


def _flatten_and_sort(
    panel: Panel,
) -> list[tuple[str, object]]:
    """Merge shapes/images/text into one z-sorted list with stable secondary
    ordering by definition order.

    Returns ``(kind, element)`` tuples where ``kind`` is ``"shape"``,
    ``"image"``, or ``"text"``.
    """
    enumerated: list[tuple[int, int, str, object]] = []  # (z, order, kind, elem)
    order = 0
    for shape in panel.shape_elements:
        enumerated.append((getattr(shape, "z_index", 0), order, "shape", shape))
        order += 1
    for image in panel.image_elements:
        enumerated.append((getattr(image, "z_index", 100), order, "image", image))
        order += 1
    for text in panel.text_elements:
        enumerated.append((getattr(text, "z_index", 100), order, "text", text))
        order += 1
    enumerated.sort(key=lambda t: (t[0], t[1]))
    return [(kind, elem) for _z, _order, kind, elem in enumerated]


# ---------------------------------------------------------------------------
# Shape compilation
# ---------------------------------------------------------------------------


def _compile_shape(shape: object, panel: Panel) -> list[RenderCommand]:
    if isinstance(shape, SVGPath):
        return _compile_svg_path(shape, panel)  # rotates about its own path bbox
    if isinstance(shape, Rectangle):
        commands = _compile_rectangle(shape, panel)
    elif isinstance(shape, Circle):
        commands = _compile_circle(shape, panel)
    elif isinstance(shape, Triangle):
        commands = _compile_triangle(shape, panel)
    elif isinstance(shape, Star):
        commands = _compile_star(shape, panel)
    elif isinstance(shape, Line):
        commands = [_compile_line(shape, panel)]
    else:
        raise UnsupportedFeatureError(
            f"Shape type {type(shape).__name__} is not yet supported by the compiler."
        )
    return _rotate_about_bbox_centre(shape, panel, commands)


def _rotate_about_bbox_centre(
    shape: Rectangle | Circle | Triangle | Star | Line,
    panel: Panel,
    commands: list[RenderCommand],
) -> list[RenderCommand]:
    """Wrap ``commands`` in a pivot-rotate group about the shape's bbox centre (#135).

    A line pivots on its midpoint (``_shape_bbox_pts`` pads a flat line's
    bbox to 1 pt for gradient maths, which would move the pivot).
    """
    if shape.rotation == 0:
        return commands
    if isinstance(shape, Line):
        cx = inches_to_points(panel.x + (shape.start_x + shape.end_x) / 2)
        cy = inches_to_points(panel.y + (shape.start_y + shape.end_y) / 2)
    else:
        x, y, width, height = _shape_bbox_pts(shape, panel)
        cx, cy = x + width / 2, y + height / 2
    transform = Transform(pivot_x=cx, pivot_y=cy, rotate_deg=shape.rotation)
    return [BeginGroup(transform=transform), *commands, EndGroup()]


def _draw_filled(
    shape: object,
    geometry: GeomU,
    bbox_pts: tuple[float, float, float, float],
    panel: Panel | None,
) -> list[RenderCommand]:
    """One ``DrawShape`` for ``geometry``, or the lowered commands of a pattern fill."""
    opacity = getattr(shape, "opacity", 1.0)
    fill_attr = getattr(shape, "fill", None)
    if isinstance(fill_attr, PatternFill):
        where = f"{type(shape).__name__} id {getattr(shape, 'id', '?')!r}"
        return _lower_pattern_fill(
            fill_attr, geometry, bbox_pts, _resolve_stroke(shape), opacity, where=where,
        )
    fill, stroke = _resolve_paint_and_stroke(shape, bbox_pts, panel=panel)
    return [DrawShape(geometry=geometry, fill=fill, stroke=stroke, opacity=opacity)]


def _compile_rectangle(shape: Rectangle, panel: Panel) -> list[RenderCommand]:
    geometry = RectGeom(
        x=inches_to_points(panel.x + shape.x),
        y=inches_to_points(panel.y + shape.y),
        width=inches_to_points(shape.width),
        height=inches_to_points(shape.height),
    )
    return _draw_filled(shape, geometry, _shape_bbox_pts(shape, panel), panel)


def _compile_circle(shape: Circle, panel: Panel) -> list[RenderCommand]:
    geometry = CircleGeom(
        center=Point(
            x=inches_to_points(panel.x + shape.center_x),
            y=inches_to_points(panel.y + shape.center_y),
        ),
        radius=inches_to_points(shape.radius),
    )
    return _draw_filled(shape, geometry, _shape_bbox_pts(shape, panel), panel)


def _compile_triangle(shape: Triangle, panel: Panel) -> list[RenderCommand]:
    geometry = PolygonGeom(
        points=(
            Point(x=inches_to_points(panel.x + shape.x1), y=inches_to_points(panel.y + shape.y1)),
            Point(x=inches_to_points(panel.x + shape.x2), y=inches_to_points(panel.y + shape.y2)),
            Point(x=inches_to_points(panel.x + shape.x3), y=inches_to_points(panel.y + shape.y3)),
        ),
    )
    return _draw_filled(shape, geometry, _shape_bbox_pts(shape, panel), panel)


def _compile_star(shape: Star, panel: Panel) -> list[RenderCommand]:
    """Compute star vertices once, in the compiler.

    Emits a PolygonGeom with the resolved points so the backend never
    computes star geometry.
    """
    import math

    cx_pt = inches_to_points(panel.x + shape.center_x)
    cy_pt = inches_to_points(panel.y + shape.center_y)
    outer_pt = inches_to_points(shape.outer_radius)
    inner_pt = inches_to_points(shape.inner_radius)

    points: list[Point] = []
    n = shape.points
    for i in range(n * 2):
        angle = math.pi / 2 + i * math.pi / n
        radius = outer_pt if i % 2 == 0 else inner_pt
        points.append(Point(x=cx_pt + radius * math.cos(angle), y=cy_pt + radius * math.sin(angle)))

    return _draw_filled(
        shape, PolygonGeom(points=tuple(points)), _shape_bbox_pts(shape, panel), panel,
    )


def _compile_line(shape: Line, panel: Panel) -> RenderCommand:
    stroke = _resolve_stroke(shape)
    if stroke is None:
        # A line with no stroke is invisible; skip silently isn't an option,
        # so synthesize a 1-pt black stroke (matches the legacy default).
        stroke = Stroke(color=RGBA(r=0, g=0, b=0), width=1.0)
    return DrawShape(
        geometry=PolylineGeom(
            points=(
                Point(x=inches_to_points(panel.x + shape.start_x), y=inches_to_points(panel.y + shape.start_y)),
                Point(x=inches_to_points(panel.x + shape.end_x), y=inches_to_points(panel.y + shape.end_y)),
            ),
        ),
        stroke=stroke,
        opacity=shape.opacity,
    )


def _compile_svg_path(shape: SVGPath, panel: Panel) -> list[RenderCommand]:
    """Convert an ``SVGPath`` shape to IR commands.

    Pipeline:

    1. Parse the path's ``d`` string via :class:`SVGPathParser` into a
       flat list of :class:`PathCommand`.
    2. Translate each command into one or more :class:`PathOp` entries
       on the IR side — resolving relative coordinates against the
       running cursor, reflecting control points for ``S`` and ``T``,
       and re-emitting move-to-subpath-start on ``Z``.
    3. Apply ``shape.scale`` (path units → inches) and translate by
       ``shape.x + panel.x``, ``shape.y + panel.y`` (panel-relative
       inches), then convert to page-absolute points.
    4. If ``shape.rotation`` is non-zero, wrap the ``DrawShape`` in a
       ``BeginGroup`` carrying a pivot-rotate transform around the
       path's bounding-box center (matching the idiom used for image
       rotation in ``_compile_image``).

    Arcs (``A`` / ``a``) are not yet supported and raise
    :class:`UnsupportedFeatureError`. Real templates ship cubic +
    quadratic Beziers only; arc support is a follow-up.
    """
    from holiday_card.utils.svg_parser import SVGPathParser

    parser = SVGPathParser()
    raw_commands = parser.parse(shape.path_data)

    ops_local, bbox_local = _path_commands_to_ops(raw_commands)
    if not ops_local:
        return []

    # Apply scale + translate + inches → points to each emitted point.
    offset_x_in = panel.x + shape.x
    offset_y_in = panel.y + shape.y
    scale = shape.scale

    def transform(px: float, py: float) -> Point:
        x_in = offset_x_in + px * scale
        y_in = offset_y_in + py * scale
        return Point(x=inches_to_points(x_in), y=inches_to_points(y_in))

    transformed_ops: list[PathOp] = []
    for op in ops_local:
        if op.op == "close":
            transformed_ops.append(op)
            continue
        new_points = tuple(transform(p.x, p.y) for p in op.points)
        transformed_ops.append(PathOp(op=op.op, points=new_points))

    xs = [p.x for op in transformed_ops for p in op.points]
    ys = [p.y for op in transformed_ops for p in op.points]
    path_bbox = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    draw = _draw_filled(shape, PathGeom(ops=tuple(transformed_ops)), path_bbox, None)

    if shape.rotation != 0:
        # Pivot at the bbox center, in absolute page-points.
        x_min, y_min, x_max, y_max = bbox_local
        cx_in = offset_x_in + (x_min + x_max) / 2 * scale
        cy_in = offset_y_in + (y_min + y_max) / 2 * scale
        transform_ir = Transform(
            pivot_x=inches_to_points(cx_in),
            pivot_y=inches_to_points(cy_in),
            rotate_deg=shape.rotation,
        )
        return [BeginGroup(transform=transform_ir), *draw, EndGroup()]
    return draw


def _path_commands_to_ops(
    raw: list,
) -> tuple[list[PathOp], tuple[float, float, float, float]]:
    """Convert parsed ``PathCommand`` list into IR ``PathOp`` list.

    Resolves relative commands, ``H``/``V`` shortcuts, ``S``/``T``
    smooth-curve control-point reflection, and ``Z`` close-with-implicit-
    move. Returns the ops plus a bounding box ``(x_min, y_min, x_max,
    y_max)`` in path-internal coords (useful for computing a rotation
    pivot before scale/translate are applied).
    """
    from holiday_card.utils.svg_parser import SVGCommand

    cx, cy = 0.0, 0.0  # current cursor
    sx, sy = 0.0, 0.0  # subpath start (for Z close)
    last_cubic_control: tuple[float, float] | None = None
    last_quad_control: tuple[float, float] | None = None
    ops: list[PathOp] = []
    seen_xs: list[float] = []
    seen_ys: list[float] = []

    def add_point(x: float, y: float) -> Point:
        seen_xs.append(x)
        seen_ys.append(y)
        return Point(x=x, y=y)

    for cmd in raw:
        c = cmd.command
        params = cmd.params

        if c in (SVGCommand.MOVE, SVGCommand.MOVE_REL):
            # M/m takes pairs: first pair is move, subsequent are line-tos.
            rel = c == SVGCommand.MOVE_REL
            for i in range(0, len(params), 2):
                x, y = params[i], params[i + 1]
                if rel:
                    x += cx
                    y += cy
                if i == 0:
                    ops.append(PathOp(op="move", points=(add_point(x, y),)))
                    sx, sy = x, y
                else:
                    ops.append(PathOp(op="line", points=(add_point(x, y),)))
                cx, cy = x, y
            last_cubic_control = None
            last_quad_control = None

        elif c in (SVGCommand.LINE, SVGCommand.LINE_REL):
            rel = c == SVGCommand.LINE_REL
            for i in range(0, len(params), 2):
                x, y = params[i], params[i + 1]
                if rel:
                    x += cx
                    y += cy
                ops.append(PathOp(op="line", points=(add_point(x, y),)))
                cx, cy = x, y
            last_cubic_control = None
            last_quad_control = None

        elif c in (SVGCommand.HORIZONTAL, SVGCommand.HORIZONTAL_REL):
            rel = c == SVGCommand.HORIZONTAL_REL
            for x in params:
                if rel:
                    x = cx + x
                ops.append(PathOp(op="line", points=(add_point(x, cy),)))
                cx = x
            last_cubic_control = None
            last_quad_control = None

        elif c in (SVGCommand.VERTICAL, SVGCommand.VERTICAL_REL):
            rel = c == SVGCommand.VERTICAL_REL
            for y in params:
                if rel:
                    y = cy + y
                ops.append(PathOp(op="line", points=(add_point(cx, y),)))
                cy = y
            last_cubic_control = None
            last_quad_control = None

        elif c in (SVGCommand.CUBIC_BEZIER, SVGCommand.CUBIC_BEZIER_REL):
            rel = c == SVGCommand.CUBIC_BEZIER_REL
            for i in range(0, len(params), 6):
                x1, y1, x2, y2, x, y = params[i:i + 6]
                if rel:
                    x1 += cx
                    y1 += cy
                    x2 += cx
                    y2 += cy
                    x += cx
                    y += cy
                ops.append(PathOp(op="cubic", points=(
                    add_point(x1, y1),
                    add_point(x2, y2),
                    add_point(x, y),
                )))
                cx, cy = x, y
                last_cubic_control = (x2, y2)
            last_quad_control = None

        elif c in (SVGCommand.CUBIC_BEZIER_SMOOTH, SVGCommand.CUBIC_BEZIER_SMOOTH_REL):
            rel = c == SVGCommand.CUBIC_BEZIER_SMOOTH_REL
            for i in range(0, len(params), 4):
                x2, y2, x, y = params[i:i + 4]
                if rel:
                    x2 += cx
                    y2 += cy
                    x += cx
                    y += cy
                # First control point: reflection of previous cubic's
                # second control point through the current point (per
                # SVG spec). If previous wasn't a cubic, reuse current.
                if last_cubic_control is None:
                    x1, y1 = cx, cy
                else:
                    x1 = 2 * cx - last_cubic_control[0]
                    y1 = 2 * cy - last_cubic_control[1]
                ops.append(PathOp(op="cubic", points=(
                    add_point(x1, y1),
                    add_point(x2, y2),
                    add_point(x, y),
                )))
                cx, cy = x, y
                last_cubic_control = (x2, y2)
            last_quad_control = None

        elif c in (SVGCommand.QUADRATIC_BEZIER, SVGCommand.QUADRATIC_BEZIER_REL):
            rel = c == SVGCommand.QUADRATIC_BEZIER_REL
            for i in range(0, len(params), 4):
                x1, y1, x, y = params[i:i + 4]
                if rel:
                    x1 += cx
                    y1 += cy
                    x += cx
                    y += cy
                ops.append(PathOp(op="quadratic", points=(
                    add_point(x1, y1),
                    add_point(x, y),
                )))
                cx, cy = x, y
                last_quad_control = (x1, y1)
            last_cubic_control = None

        elif c in (SVGCommand.QUADRATIC_BEZIER_SMOOTH, SVGCommand.QUADRATIC_BEZIER_SMOOTH_REL):
            rel = c == SVGCommand.QUADRATIC_BEZIER_SMOOTH_REL
            for i in range(0, len(params), 2):
                x, y = params[i:i + 2]
                if rel:
                    x += cx
                    y += cy
                if last_quad_control is None:
                    x1, y1 = cx, cy
                else:
                    x1 = 2 * cx - last_quad_control[0]
                    y1 = 2 * cy - last_quad_control[1]
                ops.append(PathOp(op="quadratic", points=(
                    add_point(x1, y1),
                    add_point(x, y),
                )))
                cx, cy = x, y
                last_quad_control = (x1, y1)
            last_cubic_control = None

        elif c in (SVGCommand.ARC, SVGCommand.ARC_REL):
            raise UnsupportedFeatureError(
                "SVG path arc commands (A/a) are not yet supported by the "
                "compiler. No shipped template uses arcs; raising rather "
                "than silently dropping. Track: follow-up PR."
            )

        elif c in (SVGCommand.CLOSE, SVGCommand.CLOSE_REL):
            ops.append(PathOp(op="close"))
            cx, cy = sx, sy
            last_cubic_control = None
            last_quad_control = None

    bbox = (
        min(seen_xs) if seen_xs else 0.0,
        min(seen_ys) if seen_ys else 0.0,
        max(seen_xs) if seen_xs else 0.0,
        max(seen_ys) if seen_ys else 0.0,
    )
    return ops, bbox


def _resolve_paint_and_stroke(
    shape: object,
    bbox_pts: tuple[float, float, float, float] | None = None,
    panel: Panel | None = None,
) -> tuple[PaintU | None, Stroke | None]:
    """Convert ``shape.fill`` / ``shape.fill_color`` / ``shape.stroke_*`` into
    IR paint (``PaintU``) + ``Stroke`` (or ``None`` for no fill/stroke).

    Solid, linear-gradient and radial-gradient fills convert to their
    ``PaintU`` member; pattern fills never reach here, because
    :func:`_draw_filled` lowers them (:func:`_lower_pattern_fill`).
    Gradients need the shape's bounding box (in points, page-absolute)
    to resolve relative gradient coordinates into absolute ones —
    callers that intend to use a gradient fill must pass ``bbox_pts``.
    Solid-only shapes (lines, things without a fill) can omit it.
    """
    fill_attr = getattr(shape, "fill", None)
    fill_color_attr = getattr(shape, "fill_color", None)

    fill: PaintU | None
    if fill_attr is not None:
        from holiday_card.core.models import (  # local: keep top-of-file tidy
            LinearGradientFill,
            RadialGradientFill,
            SolidFill,
        )

        if isinstance(fill_attr, SolidFill):
            fill = SolidPaint(color=_hex_to_rgba(fill_attr.color))
        elif isinstance(fill_attr, LinearGradientFill):
            if bbox_pts is None:
                raise UnsupportedFeatureError(
                    "LinearGradientFill requires a bounding box from the caller "
                    f"(shape {type(shape).__name__})"
                )
            fill = _linear_gradient_to_paint(fill_attr, bbox_pts)
        elif isinstance(fill_attr, RadialGradientFill):
            if panel is None:
                raise UnsupportedFeatureError(
                    "RadialGradientFill requires panel context from the caller "
                    f"(shape {type(shape).__name__})"
                )
            fill = _radial_gradient_to_paint(fill_attr, panel)
        else:
            raise UnsupportedFeatureError(
                f"Fill style {type(fill_attr).__name__} is not yet supported by the compiler."
            )
    elif fill_color_attr:
        fill = SolidPaint(color=_hex_to_rgba(fill_color_attr))
    else:
        fill = None

    return (fill, _resolve_stroke(shape))


def _resolve_stroke(shape: object) -> Stroke | None:
    stroke_color_attr = getattr(shape, "stroke_color", None)
    stroke_width_attr = getattr(shape, "stroke_width", 0.0)
    if stroke_color_attr and stroke_width_attr > 0:
        return Stroke(color=_hex_to_rgba(stroke_color_attr), width=stroke_width_attr)
    return None


def _linear_gradient_to_paint(
    fill: object,
    bbox_pts: tuple[float, float, float, float],
) -> LinearGradientPaint:
    """Convert a ``LinearGradientFill`` (model) to ``LinearGradientPaint`` (IR).

    The model carries an *angle in degrees* (0° = horizontal,
    pointing right; 90° = vertical, pointing up). The IR carries
    explicit ``start`` and ``end`` points in absolute page-points.
    We resolve the angle against the shape's bounding box: the
    gradient line crosses the center of the bbox at the given
    angle, with the endpoints at the bbox edges along that axis.
    """
    import math

    from holiday_card.core.models import LinearGradientFill
    assert isinstance(fill, LinearGradientFill)
    x, y, w, h = bbox_pts
    cx = x + w / 2
    cy = y + h / 2
    # Half-diagonal projected onto the gradient axis — gives the
    # endpoints as the points where the perpendicular to the
    # gradient line tangent to the bbox would be.
    rad = math.radians(fill.angle)
    half_w = w / 2
    half_h = h / 2
    # Project the bbox half-extents onto the gradient direction.
    dx = math.cos(rad)
    dy = math.sin(rad)
    extent = abs(dx) * half_w + abs(dy) * half_h
    start = Point(x=cx - dx * extent, y=cy - dy * extent)
    end = Point(x=cx + dx * extent, y=cy + dy * extent)
    stops = tuple(
        GradientStop(position=s.position, color=_hex_to_rgba(s.color))
        for s in fill.stops
    )
    return LinearGradientPaint(start=start, end=end, stops=stops)


def _radial_gradient_to_paint(
    fill: object,
    panel: Panel,
) -> RadialGradientPaint:
    """Convert a ``RadialGradientFill`` (model) to ``RadialGradientPaint`` (IR).

    The model carries ``center_x`` / ``center_y`` / ``radius`` in
    panel-relative inches (the convention shipped templates use).
    The compiler translates to page-absolute points by adding the
    panel offset and converting inches → points.
    """
    from holiday_card.core.models import RadialGradientFill
    assert isinstance(fill, RadialGradientFill)
    cx_pt = inches_to_points(panel.x + fill.center_x)
    cy_pt = inches_to_points(panel.y + fill.center_y)
    radius_pt = inches_to_points(fill.radius)
    stops = tuple(
        GradientStop(position=s.position, color=_hex_to_rgba(s.color))
        for s in fill.stops
    )
    return RadialGradientPaint(
        center=Point(x=cx_pt, y=cy_pt), radius=radius_pt, stops=stops
    )


# Pattern lowering (#74, D13): no backend tiles a pattern itself.
_MIN_PATTERN_PERIOD_PT = 2.0
_MAX_PATTERN_PRIMITIVES = 20_000
_GRID_LINE_PT = 1.0


def _lower_pattern_fill(
    fill: PatternFill,
    geometry: GeomU,
    bbox_pts: tuple[float, float, float, float],
    stroke: Stroke | None,
    opacity: float,
    *,
    where: str = "pattern fill",
) -> list[RenderCommand]:
    """Lower a ``PatternFill`` to a clip plus solid primitives.

    Emits ``BeginClip(geometry)`` → ``BeginGroup`` (rotation about the
    bbox centre, the shape's ``opacity``) → a background rect in
    ``colors[0]`` → primitives in ``colors[1]`` (none when there is only
    one colour: they would be invisible) → ``EndGroup`` → ``EndClip`` →
    the stroke, if any, drawn over the clip boundary. The group is always
    emitted: it isolates the primitives, so opacity composites once and a
    raster backend draws them onto one layer.

    Semantics (``period = spacing × scale``, in points; ``bbox_pts`` is
    ``(x, y, width, height)``). Tiles are anchored at the bbox top-left
    corner and laid out downwards, so the first stripe hangs from the top:

    - **stripes:** a horizontal band ``period/2`` tall at the top of each tile.
    - **dots:** a circle of radius ``period/4`` at each tile centre.
    - **grid:** one vertical and one horizontal 1 pt line per tile, on its
      left and top edges.
    - **checkerboard:** squares of side ``period/2`` at the tile's top-left
      and bottom-right.
    - **rotation:** about the bbox centre. A rotated pattern covers the
      bbox's circumscribed square, so no corner is lost.

    Raises ``UnsupportedFeatureError`` (D4) when the period is below 2 pt
    or the lowering would emit more than 20 000 primitives.
    """
    import math

    x, y, w, h = bbox_pts
    period = inches_to_points(fill.spacing * fill.scale)
    if period < _MIN_PATTERN_PERIOD_PT:
        raise UnsupportedFeatureError(
            f"{where}: pattern period {period:.2f} pt (spacing {fill.spacing}\" × "
            f"scale {fill.scale}) is below the {_MIN_PATTERN_PERIOD_PT:g} pt minimum"
        )
    cx, cy = x + w / 2, y + h / 2
    if fill.rotation:
        half = math.hypot(w, h) / 2
        cover = RectGeom(x=cx - half, y=cy - half, width=2 * half, height=2 * half)
        transform = Transform(pivot_x=cx, pivot_y=cy, rotate_deg=fill.rotation)
    else:
        cover = RectGeom(x=x, y=y, width=w, height=h)
        transform = Transform()

    colors = [_hex_to_rgba(c) for c in fill.colors]
    background, foreground = colors[0], colors[1] if len(colors) > 1 else colors[0]
    shapes: list[GeomU] = []
    if foreground != background:
        shapes = _pattern_primitives(
            fill.pattern_type.value, period, left=x, top=y + h, cover=cover, where=where,
        )

    out: list[RenderCommand] = [
        BeginClip(geometry=geometry),
        BeginGroup(transform=transform, opacity=opacity),
        DrawShape(geometry=cover, fill=SolidPaint(color=background)),
    ]
    out.extend(DrawShape(geometry=g, fill=SolidPaint(color=foreground)) for g in shapes)
    out.extend([EndGroup(), EndClip()])
    if stroke is not None:
        out.append(DrawShape(geometry=geometry, stroke=stroke, opacity=opacity))
    return out


def _pattern_primitives(
    kind: str, period: float, *, left: float, top: float, cover: RectGeom, where: str,
) -> list[GeomU]:
    """The foreground primitives of one pattern over ``cover`` (see
    :func:`_lower_pattern_fill`). Tile ``(i, j)`` spans
    ``[left + i·p, left + (i+1)·p] × [top − (j+1)·p, top − j·p]``."""
    import math

    eps = 1e-9
    x0, y0 = cover.x, cover.y
    x1, y1 = x0 + cover.width, y0 + cover.height
    cols = range(math.floor((x0 - left) / period + eps), math.ceil((x1 - left) / period - eps))
    rows = range(math.floor((top - y1) / period + eps), math.ceil((top - y0) / period - eps))
    count = {
        "stripes": len(rows),
        "dots": len(cols) * len(rows),
        "grid": len(cols) + len(rows),
        "checkerboard": 2 * len(cols) * len(rows),
    }[kind]
    if count > _MAX_PATTERN_PRIMITIVES:
        raise UnsupportedFeatureError(
            f"{where}: {kind} pattern with a {period:.2f} pt period would emit "
            f"{count} primitives over {cover.width:.1f}×{cover.height:.1f} pt "
            f"(limit {_MAX_PATTERN_PRIMITIVES})"
        )

    half = period / 2
    out: list[GeomU] = []
    if kind == "stripes":
        for j in rows:
            out.append(RectGeom(x=x0, y=top - j * period - half, width=x1 - x0, height=half))
    elif kind == "dots":
        for j in rows:
            for i in cols:
                centre = Point(x=left + i * period + half, y=top - j * period - half)
                out.append(CircleGeom(center=centre, radius=period / 4))
    elif kind == "grid":
        for i in cols:
            out.append(RectGeom(x=left + i * period, y=y0, width=_GRID_LINE_PT, height=y1 - y0))
        for j in rows:
            out.append(RectGeom(
                x=x0, y=top - j * period - _GRID_LINE_PT, width=x1 - x0, height=_GRID_LINE_PT,
            ))
    else:  # checkerboard
        for j in rows:
            for i in cols:
                tx, ty = left + i * period, top - j * period
                out.append(RectGeom(x=tx, y=ty - half, width=half, height=half))
                out.append(RectGeom(x=tx + half, y=ty - period, width=half, height=half))
    return out


def _shape_bbox_pts(
    shape: object, panel: Panel,
) -> tuple[float, float, float, float]:
    """Return the shape's bounding box in page-absolute points.

    Used by gradient resolution so the compiler can compute absolute
    gradient endpoints / radial centers without re-implementing each
    shape's geometry in the paint converter.

    Returns ``(x, y, width, height)`` where ``(x, y)`` is the
    bottom-left corner.
    """
    if isinstance(shape, Rectangle):
        return (
            inches_to_points(panel.x + shape.x),
            inches_to_points(panel.y + shape.y),
            inches_to_points(shape.width),
            inches_to_points(shape.height),
        )
    if isinstance(shape, Circle):
        cx_pt = inches_to_points(panel.x + shape.center_x)
        cy_pt = inches_to_points(panel.y + shape.center_y)
        r_pt = inches_to_points(shape.radius)
        return (cx_pt - r_pt, cy_pt - r_pt, 2 * r_pt, 2 * r_pt)
    if isinstance(shape, Triangle):
        xs = [
            inches_to_points(panel.x + shape.x1),
            inches_to_points(panel.x + shape.x2),
            inches_to_points(panel.x + shape.x3),
        ]
        ys = [
            inches_to_points(panel.y + shape.y1),
            inches_to_points(panel.y + shape.y2),
            inches_to_points(panel.y + shape.y3),
        ]
        return (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    if isinstance(shape, Star):
        cx_pt = inches_to_points(panel.x + shape.center_x)
        cy_pt = inches_to_points(panel.y + shape.center_y)
        outer_pt = inches_to_points(shape.outer_radius)
        return (cx_pt - outer_pt, cy_pt - outer_pt, 2 * outer_pt, 2 * outer_pt)
    if isinstance(shape, Line):
        x1 = inches_to_points(panel.x + shape.start_x)
        x2 = inches_to_points(panel.x + shape.end_x)
        y1 = inches_to_points(panel.y + shape.start_y)
        y2 = inches_to_points(panel.y + shape.end_y)
        return (
            min(x1, x2), min(y1, y2),
            max(abs(x2 - x1), 1.0), max(abs(y2 - y1), 1.0),
        )
    raise UnsupportedFeatureError(
        f"_shape_bbox_pts: unknown shape type {type(shape).__name__}"
    )


# ---------------------------------------------------------------------------
# Text compilation
# ---------------------------------------------------------------------------


def _compile_text(
    text: TextElement,
    panel: Panel,
    measurer: TextMeasurer,
    *,
    where: str,
) -> list[RenderCommand]:
    """Compile one text element, fitted to its box or refused.

    Only plain text that asks for ``truncate`` is not fitted (#199, #200).
    No text may cross the panel's sides (#214). ``where`` names the element
    in the refusal.
    """
    commands = _lay_out_text(text, panel, measurer)
    letter = text.letter_content is not None and not text.letter_content.is_empty()
    plain = not letter and text.rich_content is None
    if not (plain and text.overflow_strategy == OverflowStrategy.TRUNCATE):
        commands = _fit_text(text, panel, commands, measurer, plain=plain, where=where)
    _require_inside_panel_sides(text, panel, commands, measurer, where=where)
    return commands


def _require_inside_panel_sides(
    text: TextElement,
    panel: Panel,
    commands: list[RenderCommand],
    measurer: TextMeasurer,
    *,
    where: str,
) -> None:
    """Refuse text drawn past the panel's left or right edge (#214).

    Text wraps to its authored ``width``, which a template can set wider than
    the panel. Lines that still end on the panel are fine.
    """
    inks = [ink for _, ink in _ink_boxes(commands, measurer)]
    if not inks:
        return
    past = {
        "left": inches_to_points(panel.x) - min(ink[0] for ink in inks),
        "right": max(ink[2] for ink in inks) - inches_to_points(panel.x + panel.width),
    }
    side = max(past, key=lambda edge: past[edge])
    if past[side] <= _INK_TOLERANCE_PT:
        return
    fix = "Shorten it, or move the element's x."
    if text.width:
        fix = f"Reduce the element's width ({text.width:g} in) or move its x."
    raise TextOverflowError(
        f"text does not fit in {where}: it runs {_inches_up(past[side])} in past "
        f"the panel's {side} edge. {fix}"
    )


# Smallest size a letter is shrunk to (N5), and the default margin of a text box.
_MIN_READABLE_PT = 9
_BOX_MARGIN_IN = 0.5
# Kept free beside cover text, and beside a text that has no width of its own.
_NO_WIDTH_MARGIN_IN = 0.25
# How closely the balanced width of cover lines is searched.
_BALANCE_STEP_PT = 0.5


def _fit_text(
    text: TextElement,
    panel: Panel,
    commands: list[RenderCommand],
    measurer: TextMeasurer,
    *,
    plain: bool,
    where: str,
) -> list[RenderCommand]:
    """Keep ``commands``, or start higher, or shrink, or raise (N3, #199).

    ``commands`` is the element's normal layout. It is returned untouched
    when no word was lost and its ink is inside the box (N4). Otherwise each
    whole size down to the minimum is wrapped to the width, ignoring
    ``max_lines``, and moved up (never down) until its last line is in the
    box. Rotated text never moves and only has to stay on the panel.

    Cover text (plain, not on an inside panel) differs in four ways (#200):
    it shrinks to ``min_font_size`` even below 9 pt, stays put only if it is
    also inside the panel's sides, wraps before the panel edge whatever its
    ``width``, and gets balanced lines when it is laid out again.

    Raises:
        TextOverflowError: nothing fits at the smallest readable size.
    """
    inked = _ink_boxes(commands, measurer)
    if not inked:
        return commands

    panel_x, panel_y = inches_to_points(panel.x), inches_to_points(panel.y)
    panel_box = (
        panel_x, panel_y,
        panel_x + inches_to_points(panel.width), panel_y + inches_to_points(panel.height),
    )
    rotated = text.rotation != 0
    cover = plain and panel.position not in (
        PanelPosition.INSIDE_LEFT, PanelPosition.INSIDE_RIGHT
    )
    limit_in = text.width or _room_beside_anchor(text, panel)
    if cover:
        limit_in = min(limit_in, _room_beside_anchor(text, panel))
    limit = inches_to_points(limit_in)
    if rotated:
        box = today = panel_box
    else:
        bottom, top = _vertical_box(text, panel, [run for run, _ in inked], measurer)
        share = {"left": 0.0, "center": 0.5, "right": 1.0}[text.alignment.value]
        anchor = inches_to_points(panel.x + text.x)
        left = anchor - share * limit
        box = (left, bottom, left + limit, top)
        today = (panel_box[0], bottom, panel_box[2], top)
        if text.width:
            width = inches_to_points(text.width)
            left = anchor - share * width
            right = left + width
            if cover:
                left, right = max(left, panel_box[0]), min(right, panel_box[2])
            today = (left, bottom, right, top)

    # Only plain text can lose words: to ``max_lines`` or an ellipsis.
    complete = not plain or (
        " ".join(run.text for run, _ in inked).split() == text.content.split()
    )
    if complete and _ink_inside(inked, today):
        return commands

    def lay_out(size: int, width_in: float = limit_in) -> list[RenderCommand]:
        resized = text.model_copy(update={
            "font_size": size, "min_font_size": size,
            "width": max(width_in, 1e-6),  # 0 would mean "no width": one word per line
            "overflow_strategy": OverflowStrategy.WRAP, "max_lines": None,
        })
        return _lay_out_text(resized, panel, measurer)

    def rise_of(candidate: list[RenderCommand]) -> float:
        lowest = min(ink[1] for _, ink in _ink_boxes(candidate, measurer))
        return 0.0 if rotated else max(0.0, box[1] - lowest)

    def balanced(size: int, best: list[RenderCommand]) -> list[RenderCommand]:
        """``best`` laid out in the narrowest width that gives as many lines."""
        too_narrow, wide_enough = 0.0, limit
        while wide_enough - too_narrow > _BALANCE_STEP_PT:
            middle = (too_narrow + wide_enough) / 2
            narrower = lay_out(size, middle / 72)
            if len(narrower) == len(best):
                best, wide_enough = narrower, middle
            else:
                too_narrow = middle
        return best

    readable = text.min_font_size if cover else max(_MIN_READABLE_PT, text.min_font_size)
    smallest = min(text.font_size, readable)
    if limit_in > 0:
        for size in range(text.font_size, smallest - 1, -1):
            candidate = lay_out(size)
            rise = rise_of(candidate)
            if not _ink_inside(_ink_boxes(candidate, measurer), box, rise):
                continue
            if cover and not rotated:
                candidate = balanced(size, candidate)
                rise = rise_of(candidate)
            return _raise_text(candidate, rise)

    if rotated:
        reason = f"it runs off the panel when rotated {text.rotation:g} degrees"
    else:
        reason = _overflow_reason(_ink_boxes(lay_out(smallest), measurer), box, panel_y)
    raise TextOverflowError(
        f"text does not fit in {where}: at {smallest} pt {reason}. "
        "Shorten it, or use a template with more room."
    )


def _room_beside_anchor(text: TextElement, panel: Panel) -> float:
    """Inches a text with no width may use before it nears the panel edge."""
    to_left = text.x - _NO_WIDTH_MARGIN_IN
    to_right = panel.width - text.x - _NO_WIDTH_MARGIN_IN
    room = {
        "left": to_right, "center": 2 * min(to_left, to_right), "right": to_left,
    }[text.alignment.value]
    return max(0.0, room)


def _vertical_box(
    text: TextElement, panel: Panel, runs: list[TextRun], measurer: TextMeasurer
) -> tuple[float, float]:
    """The box's bottom and top in points.

    An unset edge is 0.5" inside the panel, widened to hold a line at the
    template's own ``y`` in every font ``runs`` use, so text that prints
    today never moves for the margin alone (N4).
    """
    metrics = [
        measurer.ascent_descent(font_id, text.font_size)
        for font_id in {run.font_id for run in runs}
    ]
    baseline = inches_to_points(panel.y + text.y)
    if text.box_bottom is not None:
        bottom = inches_to_points(panel.y + text.box_bottom)
    else:
        bottom = min(
            inches_to_points(panel.y + _BOX_MARGIN_IN),
            baseline + min(descent for _, descent in metrics),
        )
    if text.box_top is not None:
        top = inches_to_points(panel.y + text.box_top)
    else:
        top = max(
            inches_to_points(panel.y + panel.height - _BOX_MARGIN_IN),
            baseline + max(ascent for ascent, _ in metrics),
        )
    return bottom, top


def _raise_text(commands: list[RenderCommand], rise: float) -> list[RenderCommand]:
    if rise == 0:
        return commands
    return [
        cmd.model_copy(update={"run": cmd.run.model_copy(update={
            "origin": Point(x=cmd.run.origin.x, y=cmd.run.origin.y + rise),
        })})
        if isinstance(cmd, DrawText) else cmd
        for cmd in commands
    ]


def _overflow_reason(
    inked: list[tuple[TextRun, _Box]], box: _Box, panel_y: float
) -> str:
    """The measurement that failed, for a layout that does not fit ``box``."""
    lines: dict[float, list[tuple[TextRun, _Box]]] = {}
    for run, ink in inked:
        lines.setdefault(run.origin.y, []).append((run, ink))
    width, widest = max(
        (
            (max(ink[2] for _, ink in line) - min(ink[0] for _, ink in line),
             "".join(run.text for run, _ in line).strip())
            for line in lines.values()
        ),
        key=lambda measured: measured[0],
    )
    if width > box[2] - box[0] + _INK_TOLERANCE_PT:
        if len(widest) > 40:
            widest = widest[:37] + "..."
        return (
            f"a line is {_inches_up(width)} in wide and the space is "
            f"{_inches_down(box[2] - box[0])} in: '{widest}'"
        )
    ink_top = max(ink[3] for _, ink in inked)
    height = ink_top - min(ink[1] for _, ink in inked)
    if height > box[3] - box[1] + _INK_TOLERANCE_PT:
        return (
            f"it is {_inches_up(height)} in tall and the space is "
            f"{_inches_down(box[3] - box[1])} in"
        )
    # Short enough, but the template starts it above its own box.
    return (
        f"it reaches {_inches_up(ink_top - panel_y)} in and box_top is "
        f"{_inches_down(box[3] - panel_y)} in"
    )


# A size rounds up and a space down, so a near miss never reads as equal.
def _inches_up(points: float) -> str:
    return f"{math.ceil(points / 7.2 - 1e-6) / 10:.1f}"


def _inches_down(points: float) -> str:
    return f"{math.floor(max(0.0, points) / 7.2 + 1e-6) / 10:.1f}"


def _lay_out_text(
    text: TextElement,
    panel: Panel,
    measurer: TextMeasurer,
) -> list[RenderCommand]:
    """Lay one text element out where it is, in a rotation group if needed.

    A non-zero ``text.rotation`` wraps the element's ``DrawText``
    commands in ``BeginGroup(Transform(...))`` / ``EndGroup`` pivoted at
    the text anchor ``(panel.x + text.x, panel.y + text.y)`` — the same
    pivot-rotate idiom shapes and images use.
    """
    commands = _compile_text_body(text, panel, measurer)
    if text.rotation == 0 or not commands:
        return commands
    pivot = Transform(
        pivot_x=inches_to_points(panel.x + text.x),
        pivot_y=inches_to_points(panel.y + text.y),
        rotate_deg=text.rotation,
    )
    return [BeginGroup(transform=pivot), *commands, EndGroup()]


def _styled_font_id(text: TextElement) -> str:
    # Plain + letter text: font_style picks the registered variant (degrades to regular).
    from holiday_card.core.markdown import font_id_for_run

    style = text.font_style
    return font_id_for_run(
        text.font_family or "Helvetica",
        bold=style in (FontStyle.BOLD, FontStyle.BOLD_ITALIC),
        italic=style in (FontStyle.ITALIC, FontStyle.BOLD_ITALIC),
    )


def _compile_text_body(
    text: TextElement,
    panel: Panel,
    measurer: TextMeasurer,
) -> list[RenderCommand]:
    """Run the overflow strategy and emit one ``DrawText`` per resulting line.

    Hard line breaks (``\\n`` in ``text.content``) split into separate
    visual lines before any width-based wrapping runs — so a poem or
    address keeps its author-intended structure even inside a width
    constraint. Empty content emits no commands (supports blank-inside
    cards).

    When ``text.rich_content`` is set, dispatch to the dedicated rich-
    text layout pass (``--inside-message-md`` / Christmas-letter mode).
    Rich content takes priority over ``text.content`` per the model's
    docstring contract, and ``text.font_style`` is ignored there: the
    per-run Markdown flags decide each run's style.

    ``text.font_style`` resolves the font_id via ``font_id_for_run``
    (e.g. Cormorant + italic → ``Cormorant-Italic``); families without
    the variant degrade to regular. Measurement and wrapping use the
    resolved font_id, since bold text is wider. Backends are responsible
    for resolving the font_id to a real font.
    """
    from holiday_card.core.text_utils import calculate_line_height  # local: small module

    if text.letter_content is not None and not text.letter_content.is_empty():
        return _compile_letter_content(text, panel, measurer)

    if text.rich_content is not None:
        return _compile_rich_text(text, panel, measurer)

    if not text.content.strip():
        return []  # blank-inside

    font_id = _styled_font_id(text)
    color = _color_to_rgba(text.color) if text.color else RGBA(r=0, g=0, b=0)
    align = text.alignment.value  # already "left"/"center"/"right" by enum

    # Hard line breaks first; width-based wrapping happens per-segment. A line
    # of only spaces is an empty line: wrapping returns nothing for it (#213).
    hard_segments = [line if line.strip() else "" for line in text.content.split("\n")]

    if text.width:
        final_size = text.font_size
        all_lines: list[str] = []
        for segment in hard_segments:
            if not segment:
                all_lines.append("")  # preserve blank lines for stanza spacing
                continue
            # Run the overflow strategy on this segment alone. We use a
            # transient TextElement so fit_text_element doesn't see the
            # joined-by-newline string.
            seg_element = text.model_copy(update={"content": segment})
            seg_size, seg_lines, _ = fit_text_element(measurer, seg_element, panel, font_id)
            # If any segment shrinks, the smallest size wins for the whole
            # block (avoids per-line size jitter in a stanza).
            final_size = min(final_size, seg_size)
            all_lines.extend(seg_lines)
        lines = all_lines
    else:
        final_size = text.font_size
        lines = hard_segments

    abs_x = inches_to_points(panel.x + text.x)
    abs_y = inches_to_points(panel.y + text.y)
    line_height = calculate_line_height(final_size)

    commands: list[RenderCommand] = []
    for i, line in enumerate(lines):
        if not line:
            continue  # blank line consumes vertical space below but emits nothing
        line_y = abs_y - (i * line_height)
        commands.append(
            DrawText(
                run=TextRun(
                    text=line,
                    origin=Point(x=abs_x, y=line_y),
                    font_id=font_id,
                    size_pt=float(final_size),
                    color=color,
                    align=align,  # type: ignore[arg-type]
                ),
            )
        )
    return commands


# ---------------------------------------------------------------------------
# Rich-text compilation (Markdown / Christmas-letter mode)
# ---------------------------------------------------------------------------


def _compile_rich_text(
    text: TextElement,
    panel: Panel,
    measurer: TextMeasurer,
) -> list[RenderCommand]:
    """Lay out a ``RichTextContent`` block into ``DrawText`` commands.

    Walks paragraphs → hard lines → wrapped lines → styled segments,
    emitting one ``DrawText`` per styled segment. Bold runs use the
    bold font_id (``font_id_for_run``).

    ``text.alignment`` applies to the whole line, never to its
    segments. A line in one style keeps the element's ``align`` and
    anchor. A line of several segments is emitted as ``align="left"``
    runs laid end to end: with ``W`` the summed segment widths, the
    first starts at the anchor (left), ``W / 2`` before it (center)
    or ``W`` before it (right).

    Wrapping is greedy by word against ``text.width``. Hard line
    breaks (single newlines in the source) split inside paragraphs;
    blank lines in the source separate paragraphs and add
    ``text.paragraph_spacing * line_height`` of vertical space.
    """
    from holiday_card.core.markdown import font_id_for_run
    from holiday_card.core.text_utils import calculate_line_height

    assert text.rich_content is not None
    color = _color_to_rgba(text.color) if text.color else RGBA(r=0, g=0, b=0)
    align = text.alignment.value
    font_family = text.font_family or "Helvetica"
    font_size = text.font_size
    line_height = calculate_line_height(font_size)
    paragraph_gap = line_height * text.paragraph_spacing

    abs_x = inches_to_points(panel.x + text.x)
    abs_y = inches_to_points(panel.y + text.y)
    max_width_pt = (
        inches_to_points(text.width) if text.width else float("inf")
    )

    commands: list[RenderCommand] = []
    cursor_y = abs_y
    for p_index, paragraph in enumerate(text.rich_content.paragraphs):
        if p_index > 0:
            cursor_y -= paragraph_gap
        for hard_line in paragraph.hard_lines:
            wrapped_lines = _wrap_styled_runs(
                hard_line, max_width_pt, font_family, font_size, measurer,
            )
            for wrapped in wrapped_lines:
                font_ids = [
                    font_id_for_run(font_family, bold=run.bold, italic=run.italic)
                    for run in wrapped
                ]
                widths = [
                    measurer.string_width(run.text, font_id, font_size)
                    for run, font_id in zip(wrapped, font_ids, strict=True)
                ]
                start_x, run_align = abs_x, align
                if len(wrapped) > 1:
                    run_align = "left"
                    if align == "center":
                        start_x -= sum(widths) / 2
                    elif align == "right":
                        start_x -= sum(widths)
                offset = 0.0
                for run, font_id, width in zip(wrapped, font_ids, widths, strict=True):
                    commands.append(
                        DrawText(
                            run=TextRun(
                                text=run.text,
                                origin=Point(x=start_x + offset, y=cursor_y),
                                font_id=font_id,
                                size_pt=float(font_size),
                                color=color,
                                align=run_align,  # type: ignore[arg-type]
                            ),
                        )
                    )
                    offset += width
                cursor_y -= line_height
    return commands


def _wrap_styled_runs(
    runs: list,
    max_width_pt: float,
    font_family: str,
    font_size: int,
    measurer: TextMeasurer,
) -> list[list]:
    """Greedy word-wrap a sequence of styled runs into lines.

    A *word* is everything between two spaces in the source, across
    style changes: ``*March*.`` and ``un*believ*able`` are one word
    each, made of several styled pieces. Lines break only between
    words, and each piece is measured in its own font. A word wider
    than the line sits alone on its line and overflows.

    Spaces come only from the source. The space before a word opens
    that word's first piece (and is measured in its font); it is
    dropped when the word starts a new line after a wrap. Repeated
    spaces collapse to one. Only ``" "`` separates words, so a tab or
    a non-breaking space stays inside its word.

    Output is a list of lines; each line is a list of styled runs,
    with neighbouring pieces in the same style merged. Empty lines
    are filtered. With an infinite ``max_width_pt`` the source runs
    come back unchanged as one line.
    """
    from holiday_card.core.markdown import StyledRun, font_id_for_run

    if max_width_pt == float("inf"):
        return [runs]  # unconstrained — emit as one line

    def width_of(pieces: list[StyledRun]) -> float:
        return sum(
            measurer.string_width(
                piece.text,
                font_id_for_run(font_family, bold=piece.bold, italic=piece.italic),
                font_size,
            )
            for piece in pieces
        )

    # Words as (has a space before it, styled pieces without that space).
    words: list[tuple[bool, list[StyledRun]]] = []
    word_open = space_before = False
    for run in runs:
        for i, chunk in enumerate(run.text.split(" ")):
            if i > 0:  # crossed a space: the current word ends here
                word_open, space_before = False, True
            if not chunk:
                continue
            if not word_open:
                words.append((space_before, []))
                word_open, space_before = True, False
            words[-1][1].append(run.model_copy(update={"text": chunk}))

    lines: list[list[StyledRun]] = []
    current_line: list[StyledRun] = []
    current_width = 0.0
    for has_space, word in words:
        pieces = word
        if has_space:
            first = word[0].model_copy(update={"text": " " + word[0].text})
            pieces = [first, *word[1:]]
        width = width_of(pieces)
        if current_line and current_width + width > max_width_pt:
            lines.append(current_line)
            current_line, current_width = [], 0.0
            pieces, width = word, width_of(word)
        current_width += width
        for piece in pieces:
            last = current_line[-1] if current_line else None
            if last and (last.bold, last.italic) == (piece.bold, piece.italic):
                current_line[-1] = last.model_copy(update={"text": last.text + piece.text})
            else:
                current_line.append(piece)

    if current_line:
        lines.append(current_line)
    return lines


# ---------------------------------------------------------------------------
# Letter compilation (structured salutation / body / signoff / signature / P.S.)
# ---------------------------------------------------------------------------


# Vertical-spacing conventions for the inside-letter layout. Each is
# expressed as a multiple of the *body* line height so layout scales
# with the TextElement's font_size without per-call constants leaking
# out. The values match handwritten-letter visual rhythm:
#
# * Salutation → body: one blank line (paragraph break).
# * Body → signoff: one and a half blank lines (signoff lands lower
#   than a normal paragraph break to read as a closing).
# * Signoff → signature: tight, like a real handwritten letter where
#   "Love," and the name almost touch.
# * Signature → P.S.: two blank lines (P.S. is its own visual block).
#
# P.S. renders at 85% of the body font size — the conventional
# greeting-card "afterthought" feel.
_LETTER_GAP_AFTER_SALUTATION = 1.0
_LETTER_GAP_AFTER_BODY = 1.5
_LETTER_GAP_AFTER_SIGNOFF = 0.4
_LETTER_GAP_AFTER_SIGNATURE = 2.0
_POSTSCRIPT_SIZE_RATIO = 0.85


def _compile_letter_content(
    text: TextElement,
    panel: Panel,
    measurer: TextMeasurer,
) -> list[RenderCommand]:
    """Lay out a ``LetterContent`` instance into ``DrawText`` commands.

    The five parts (salutation, body, signoff, signature, postscript)
    are stacked top-to-bottom from the text element's origin with
    conventional gaps (see the ``_LETTER_GAP_*`` constants above).
    Every part respects ``text.width`` for greedy word-wrapping;
    embedded newlines in ``body`` split into hard line breaks before
    width-wrapping runs. Empty parts are skipped (no command emitted,
    no vertical space consumed) so the layout naturally collapses
    around whichever parts the user supplied.

    Font handling: every part uses ``text.font_family`` in
    ``text.font_style`` (resolved via ``font_id_for_run``) and
    ``text.font_size`` *except*:

    * The signature line uses ``letter.signature_font_family`` verbatim
      when set — the override exists for the handwritten-feel
      convention (``Caveat`` is the curated choice).
    * The P.S. renders at ``font_size * 0.85`` (rounded).
    """
    from holiday_card.core.text_utils import calculate_line_height, wrap_text

    assert text.letter_content is not None
    letter = text.letter_content
    color = _color_to_rgba(text.color) if text.color else RGBA(r=0, g=0, b=0)
    align = text.alignment.value
    font_family = _styled_font_id(text)
    body_size = text.font_size
    body_line_height = calculate_line_height(body_size)

    abs_x = inches_to_points(panel.x + text.x)
    abs_y = inches_to_points(panel.y + text.y)
    max_width_pt = inches_to_points(text.width) if text.width else float("inf")

    commands: list[RenderCommand] = []
    cursor_y = abs_y
    previous_emitted = False

    def emit_block(
        content: str,
        *,
        font_id: str,
        size: int,
        gap_before_lines: float,
    ) -> None:
        """Emit one logical letter part (possibly multi-line)."""
        nonlocal cursor_y, previous_emitted
        if not content:
            return
        if previous_emitted:
            cursor_y -= body_line_height * gap_before_lines
        line_height = calculate_line_height(size)
        # Hard line breaks split first; width-wrap each segment.
        hard_segments = content.split("\n")
        rendered_lines: list[str] = []
        for segment in hard_segments:
            if not segment.strip():
                rendered_lines.append("")
                continue
            if max_width_pt == float("inf"):
                rendered_lines.append(segment)
            else:
                rendered_lines.extend(
                    wrap_text(measurer, segment, font_id, size, max_width_pt)
                )
        for line in rendered_lines:
            if line:
                commands.append(
                    DrawText(
                        run=TextRun(
                            text=line,
                            origin=Point(x=abs_x, y=cursor_y),
                            font_id=font_id,
                            size_pt=float(size),
                            color=color,
                            align=align,  # type: ignore[arg-type]
                        ),
                    )
                )
            cursor_y -= line_height
        previous_emitted = True

    # Salutation
    emit_block(
        letter.salutation,
        font_id=font_family,
        size=body_size,
        gap_before_lines=0.0,  # first block, no gap above
    )
    # Body
    emit_block(
        letter.body,
        font_id=font_family,
        size=body_size,
        gap_before_lines=_LETTER_GAP_AFTER_SALUTATION,
    )
    # Signoff
    emit_block(
        letter.signoff,
        font_id=font_family,
        size=body_size,
        gap_before_lines=_LETTER_GAP_AFTER_BODY,
    )
    # Signature — distinct font allowed
    signature_font = letter.signature_font_family or font_family
    emit_block(
        letter.signature,
        font_id=signature_font,
        size=body_size,
        gap_before_lines=_LETTER_GAP_AFTER_SIGNOFF,
    )
    # P.S. at 85% size
    postscript_size = max(6, round(body_size * _POSTSCRIPT_SIZE_RATIO))
    emit_block(
        letter.postscript,
        font_id=font_family,
        size=postscript_size,
        gap_before_lines=_LETTER_GAP_AFTER_SIGNATURE,
    )

    return commands


# ---------------------------------------------------------------------------
# Image compilation (ImageElement → DrawImage with optional clip + rotation)
# ---------------------------------------------------------------------------


def _compile_image(image: ImageElement, panel: Panel) -> list[RenderCommand]:
    """Convert an ``ImageElement`` to IR commands.

    Layout sequence (outer → inner):

    * If ``image.rotation`` is non-zero, wrap everything in a
      ``BeginGroup`` / ``EndGroup`` carrying a pivot-rotate transform
      around the image center (same idiom as panel rotation; see the
      ``Transform`` semantics in ``render_ir.py``).
    * If ``image.resolved_fit`` is ``"cover"`` (the default for a photo
      slot, #98) and the image's aspect differs from the element rect's,
      the ``DrawImage`` rect grows to the image's aspect about the same
      centre and a ``BeginClip`` of the element rect crops the overflow,
      so no backend has to crop.
    * If ``image.clip_mask`` is set, wrap the ``DrawImage`` in
      ``BeginClip`` / ``EndClip`` with the geometry resolved from
      the ClipMask type. Clip-mask coords are panel-relative inches
      (matching the convention real templates ship — see
      ``templates/christmas/photo-ornament.yaml``).
    * Emit the ``DrawImage`` carrying an ``ImageRef`` with the
      absolute file path, the rectangle in page-points, and the format
      and pixel size from ``probe_image`` (which refuses anything that
      is not a whole PNG/JPEG — raises ``ImageSourceError``).

    Deferred for v1 (raise ``UnsupportedFeatureError`` if encountered):

    * ``image.effects`` — Pillow image effects (sepia / grayscale /
      vignette / blur). Need a pre-rendering pass on the source bytes.
    * ``image.frame_style`` != ``PhotoFrameStyle.NONE`` — frame
      treatments need an outline pass.
    * ``image.width`` or ``image.height`` is ``None`` — auto-sizing
      from the source image's natural dimensions needs a Pillow probe.
    """
    from holiday_card.core.models import PhotoFrameStyle  # local: enum only used here

    if image.effects is not None:
        raise UnsupportedFeatureError(
            f"ImageElement.effects (sepia/grayscale/vignette/blur) not yet "
            f"supported by the compiler (element id {image.id!r}). "
            f"Track: Wave 2 follow-up PR (image effects)."
        )
    if image.frame_style != PhotoFrameStyle.NONE:
        raise UnsupportedFeatureError(
            f"ImageElement.frame_style={image.frame_style.value!r} not yet "
            f"supported by the compiler (element id {image.id!r}). "
            f"Track: Wave 2 follow-up PR (image frames)."
        )
    if image.width is None or image.height is None:
        raise UnsupportedFeatureError(
            f"ImageElement requires explicit width and height in v1 "
            f"(element id {image.id!r}). "
            f"Auto-sizing from natural image dimensions is a follow-up."
        )

    # The loader (templates) or CLI (--image) already made the path absolute;
    # a relative one here is a bug, and cwd is never a fallback (D1/D5).
    source = Path(image.source_path)
    if not source.is_absolute():
        raise ImageSourceError(
            f"ImageElement.source_path {image.source_path!r} is relative "
            f"(element id {image.id!r}); template images are resolved against "
            f"the template file at load time"
        )
    probed = probe_image(source)

    # Image rect in page-points (panel-relative inches → absolute points).
    x_pt = inches_to_points(panel.x + image.x)
    y_pt = inches_to_points(panel.y + image.y)
    width_pt = inches_to_points(image.width)
    height_pt = inches_to_points(image.height)

    slot_rect = RectGeom(x=x_pt, y=y_pt, width=width_pt, height=height_pt)
    draw_rect = slot_rect
    if image.resolved_fit == "cover":
        draw_rect = _cover_rect(slot_rect, probed.width_px, probed.height_px)
    image_ref = ImageRef(
        source=str(probed.path),
        rect=draw_rect,
        format=probed.format,
        width_px=probed.width_px,
        height_px=probed.height_px,
        preserve_aspect=image.preserve_aspect,
    )
    draw = DrawImage(image=image_ref, opacity=image.opacity)

    # Inner layer: a cover crop to the element rect, then the optional clip mask.
    clips: list[GeomU] = []
    if draw_rect != slot_rect:
        clips.append(slot_rect)
    if image.clip_mask is not None:
        clips.append(_clip_mask_to_geom(image.clip_mask, panel))
    inner: list[RenderCommand] = [
        *(BeginClip(geometry=g) for g in clips),
        draw,
        *(EndClip() for _ in clips),
    ]

    # Outer layer: optional rotation group around the image center.
    if image.rotation != 0:
        cx_pt = x_pt + width_pt / 2
        cy_pt = y_pt + height_pt / 2
        transform = Transform(
            pivot_x=cx_pt,
            pivot_y=cy_pt,
            rotate_deg=image.rotation,
        )
        return [BeginGroup(transform=transform), *inner, EndGroup()]
    return inner


def _cover_rect(slot: RectGeom, width_px: int, height_px: int) -> RectGeom:
    """``slot`` grown to the image's aspect so the image covers it, same centre (#98).

    Returns ``slot`` itself when the aspects already match (within 1e-6 pt),
    so a cover-fit image that needs no crop compiles exactly like contain.
    """
    scale = max(slot.width / width_px, slot.height / height_px)
    width, height = width_px * scale, height_px * scale
    if abs(width - slot.width) < 1e-6 and abs(height - slot.height) < 1e-6:
        return slot
    return RectGeom(
        x=slot.x + (slot.width - width) / 2,
        y=slot.y + (slot.height - height) / 2,
        width=width,
        height=height,
    )


def _clip_mask_to_geom(
    clip: CircleClipMask | RectangleClipMask | EllipseClipMask | StarClipMask,
    panel: Panel,
) -> GeomU:
    """Convert a :class:`ClipMask` discriminated-union member to IR geometry.

    Coordinate convention: shipped templates put clip-mask coords in
    panel-relative inches (verified against
    ``templates/christmas/photo-ornament.yaml`` and
    ``holiday-masterpiece.yaml``). The model's docstring says "relative
    to image" but no shipped template uses it that way; following the
    template behavior is the load-bearing constraint.

    Returns one of ``CircleGeom`` / ``RectGeom`` / ``EllipseGeom`` /
    ``PolygonGeom``.
    """
    import math

    if isinstance(clip, CircleClipMask):
        return CircleGeom(
            center=Point(
                x=inches_to_points(panel.x + clip.center_x),
                y=inches_to_points(panel.y + clip.center_y),
            ),
            radius=inches_to_points(clip.radius),
        )
    if isinstance(clip, RectangleClipMask):
        return RectGeom(
            x=inches_to_points(panel.x + clip.x),
            y=inches_to_points(panel.y + clip.y),
            width=inches_to_points(clip.width),
            height=inches_to_points(clip.height),
        )
    if isinstance(clip, EllipseClipMask):
        return EllipseGeom(
            center=Point(
                x=inches_to_points(panel.x + clip.center_x),
                y=inches_to_points(panel.y + clip.center_y),
            ),
            rx=inches_to_points(clip.radius_x),
            ry=inches_to_points(clip.radius_y),
        )
    if isinstance(clip, StarClipMask):
        cx_pt = inches_to_points(panel.x + clip.center_x)
        cy_pt = inches_to_points(panel.y + clip.center_y)
        outer_pt = inches_to_points(clip.outer_radius)
        inner_pt = inches_to_points(clip.inner_radius)
        n = clip.points
        # Match ``_compile_star``'s angular convention (π/2 + i*π/n)
        # so a clip-mask star and a Star shape with the same params
        # render in the same orientation.
        points: list[Point] = []
        for i in range(n * 2):
            angle = math.pi / 2 + i * math.pi / n
            radius = outer_pt if i % 2 == 0 else inner_pt
            points.append(Point(
                x=cx_pt + radius * math.cos(angle),
                y=cy_pt + radius * math.sin(angle),
            ))
        return PolygonGeom(points=tuple(points))
    raise UnsupportedFeatureError(
        f"Unknown ClipMask type {type(clip).__name__}."
    )


# ---------------------------------------------------------------------------
# Fold lines
# ---------------------------------------------------------------------------


def _emit_fold_lines(fold_type: FoldType, ctx: CompileContext) -> list[RenderCommand]:
    width = inches_to_points(ctx.page_width_inches)
    height = inches_to_points(ctx.page_height_inches)
    # ``half_fold`` is the legacy spelling of the 4-up quarter fold (#58):
    # a single-sided letter sheet needs both folds.
    if fold_type in (FoldType.HALF_FOLD, FoldType.QUARTER_FOLD):
        mid_x = width / 2
        mid_y = height / 2
        return [
            DrawFoldLine(start=Point(x=0, y=mid_y), end=Point(x=width, y=mid_y)),
            DrawFoldLine(start=Point(x=mid_x, y=0), end=Point(x=mid_x, y=height)),
        ]
    if fold_type == FoldType.TRI_FOLD:
        third_x = width / 3
        return [
            DrawFoldLine(start=Point(x=third_x, y=0), end=Point(x=third_x, y=height)),
            DrawFoldLine(start=Point(x=2 * third_x, y=0), end=Point(x=2 * third_x, y=height)),
        ]
    return []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _color_to_rgba(color: Color) -> RGBA:
    return RGBA(r=color.r, g=color.g, b=color.b)


def _hex_to_rgba(hex_color: str) -> RGBA:
    color = Color.from_hex(hex_color)
    return _color_to_rgba(color)
