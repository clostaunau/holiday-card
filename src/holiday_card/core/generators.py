"""Card generation orchestration.

This module provides the CardGenerator class that coordinates
template loading, content customization, and PDF rendering.
"""

import warnings
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

__all__ = [
    "CardGenerator",
    "PhotoSlotError",
    "Renderer",
    "fill_photo_slots",
    "unfilled_photo_slots",
]

from holiday_card.core.ai_provenance import is_ai_asset, photo_slot_refusal
from holiday_card.core.compiler import compile_card
from holiday_card.core.export_targets import ExportTarget, get_target
from holiday_card.core.images import (
    LowResolutionImageError,
    LowResolutionWarning,
    PlaceholderPhotoWarning,
    check_print_resolution,
    describe_finding,
    is_placeholder_photo,
    probe_image,
)
from holiday_card.core.letter import LetterContent
from holiday_card.core.markdown import RichTextContent
from holiday_card.core.models import (
    Card,
    FoldType,
    Panel,
    Template,
    TextElement,
    Theme,
)
from holiday_card.core.per_panel import (
    build_per_panel_card,
    build_per_panel_context,
)
from holiday_card.core.render_ir import RenderCommand, ai_imagery_labels
from holiday_card.core.templates import load_template
from holiday_card.core.themes import load_theme


@runtime_checkable
class Renderer(Protocol):
    """Any backend the generator can dispatch to (PDF, SVG, PNG, …).

    Core knows backends only through this Protocol (#75); the concrete
    classes are imported lazily where the generator builds a default.
    """

    @property
    def file_extension(self) -> str:
        """Suffix of the files it writes, e.g. ``".pdf"``."""
        ...

    @property
    def color_space(self) -> str:
        """``"srgb"`` or ``"cmyk"``."""
        ...

    def render(self, commands: list[RenderCommand], output_path: Path) -> None:
        """Write ``commands`` to ``output_path``."""
        ...


def _pdf_renderer(color_space: Literal["srgb", "cmyk"] = "srgb") -> Renderer:
    # Composition root (#75): the one core module that may import a backend,
    # and only here, lazily.
    from holiday_card.renderers.reportlab_backend import IRReportLabRenderer

    return IRReportLabRenderer(color_space=color_space)

# The four canonical panel filenames for per-panel layout. Order matches
# the natural panel reading order on a half-fold card (front, back,
# inside-left, inside-right). Position-name → filename-stem mapping
# avoids leaking the underscore-style enum values to the file system
# while staying recognizable.
_PER_PANEL_FILENAMES: dict[str, str] = {
    "front": "front",
    "back": "back",
    "inside_left": "inside-left",
    "inside_right": "inside-right",
}

# Inside panels in priority order for targeting. ``inside_right`` comes
# first because that's where most shipped templates place the "message"
# element — it's the right-side page when the card is opened (natural
# reading position for English left-to-right). Templates that put a
# message on inside_left still get picked up by the search.
_INSIDE_PANEL_POSITIONS: tuple[str, ...] = ("inside_right", "inside_left")


def _find_or_add_inside_target(card: Card) -> tuple[Panel, int]:
    """Locate the ``TextElement`` that should receive an inside-panel
    message (plain text, Markdown rich content, or structured letter).

    Priority:

    1. Element with ``id="message"`` on any inside panel (searched
       inside_right first, then inside_left — the order most templates
       use).
    2. First text element on any inside panel.
    3. Auto-added Lato element on ``inside_left`` (the fallback for
       templates that ship no inside text at all).

    Returns the panel and the element's index in its ``text_elements``.
    Callers swap in :meth:`TextElement.with_inside_content`'s validated
    copy at that index (#81).
    """
    # Pass 1: look for the named "message" element.
    for position in _INSIDE_PANEL_POSITIONS:
        for panel in card.panels:
            if panel.position.value != position:
                continue
            for index, text in enumerate(panel.text_elements):
                if text.id == "message":
                    return panel, index
    # Pass 2: first text element on any inside panel.
    for position in _INSIDE_PANEL_POSITIONS:
        for panel in card.panels:
            if panel.position.value != position:
                continue
            if panel.text_elements:
                return panel, 0
    # Pass 3: auto-add to inside_left. Lato is the curated friendly sans
    # — a safe default when the template designer left no text slot.
    for panel in card.panels:
        if panel.position.value == "inside_left":
            new_text = TextElement(
                content="",
                x=0.5,
                y=panel.height - 0.5,
                width=panel.width - 1.0,
                font_family="Lato",
                font_size=12,
            )
            panel.text_elements = [*panel.text_elements, new_text]
            return panel, len(panel.text_elements) - 1
    raise RuntimeError(
        "Card has no inside_left panel — cannot apply inside content. "
        "All shipped templates declare both inside_left and inside_right."
    )


def _set_inside_content(
    card: Card,
    *,
    content: str = "",
    rich: RichTextContent | None = None,
    letter: LetterContent | None = None,
) -> None:
    """Swap the inside target for a validated copy with one surface set."""
    panel, index = _find_or_add_inside_target(card)
    texts = list(panel.text_elements)
    texts[index] = texts[index].with_inside_content(content=content, rich=rich, letter=letter)
    panel.text_elements = texts


class PhotoSlotError(ValueError):
    """The photos given don't fit the template's photo slots."""


def _enforce_print_resolution(
    commands: Sequence[RenderCommand], *, allow_low_res: bool,
) -> None:
    """Refuse (or, with ``allow_low_res``, warn about) images below the print
    minimum; warn about images below the recommended PPI (#66, D4)."""
    # One line per distinct image and size: a photo repeated across slots or
    # per-panel files is reported once.
    findings = list({describe_finding(f): f for f in check_print_resolution(commands)}.values())
    failures = [f for f in findings if f.level == "fail"]
    if failures and not allow_low_res:
        raise LowResolutionImageError(failures)
    for finding in findings:
        warnings.warn(describe_finding(finding), LowResolutionWarning, stacklevel=3)


def _slot_name(k: int) -> str:
    return "photo" if k == 1 else f"photo-{k}"


def _probe_photo(path: Path) -> Path:
    """Probe ``path`` as a photo; an AI asset is refused (rail 8, #144)."""
    probed = probe_image(path).path
    if is_ai_asset(probed):
        raise photo_slot_refusal(probed)
    return probed


def fill_photo_slots(card: Card, photos: Sequence[Path]) -> None:
    """Put the k-th photo into every image element whose slot is the k-th slot.

    Slot 1 is ``photo``, slot k is ``photo-k``. Only ``source_path`` changes;
    geometry, clip and z-order stay the template's, and unfilled slots keep
    their placeholder. Each photo may live anywhere (D5) but must pass
    :func:`probe_image`. Nothing is changed unless every photo is accepted.

    Raises:
        PhotoSlotError: The template has no slots, or fewer slots than photos.
        ImageSourceError: A photo is missing or not a readable PNG/JPEG.
        AIProvenanceError: A photo is an AI asset, marked or legacy (rail 8).
    """
    if not photos:
        return
    elements = [e for p in card.panels for e in p.image_elements if e.slot is not None]
    slots = {e.slot for e in elements}
    if not slots:
        raise PhotoSlotError(f"{card.template_id} has no photo slot")
    if len(photos) > len(slots):
        raise PhotoSlotError(
            f"{card.template_id} has {len(slots)} photo slot(s); "
            f"got {len(photos)} --image values"
        )
    by_slot = {_slot_name(k): str(_probe_photo(p)) for k, p in enumerate(photos, 1)}
    for element in elements:
        if element.slot in by_slot:
            element.source_path = by_slot[element.slot]


def unfilled_photo_slots(card: Card) -> list[str]:
    """Sorted, distinct slot names whose image is still the bundled placeholder.

    Judged by the image's content, not by whether a photo was passed. An
    element without a ``slot`` is the template author's own, so it never counts.
    """
    return sorted({
        e.slot
        for p in card.panels
        for e in p.image_elements
        if e.slot is not None and is_placeholder_photo(Path(e.source_path))
    })


class CardGenerator:
    """Orchestrates card generation from template to PDF output.

    Coordinates template loading, customization, and rendering via the
    Wave 2 IR pipeline (``Card → compile_card → Renderer``). The default
    backend is ``IRReportLabRenderer`` (PDF); pass ``renderer=SVGRenderer()``
    for SVG output. New backends plug in here.
    """

    def __init__(
        self,
        templates_dir: Path | None = None,
        renderer: Renderer | None = None,
    ) -> None:
        """Initialize the card generator.

        Args:
            templates_dir: Path to templates directory. Uses default if None.
            renderer: Backend to render with. Defaults to PDF
                (``IRReportLabRenderer``); pass ``SVGRenderer()`` for SVG.
        """
        self.templates_dir = templates_dir
        self.renderer = renderer or _pdf_renderer()

    def create_card(
        self,
        template_id: str,
        message: str | None = None,
        output_path: Path | None = None,
        theme_id: str | None = None,
        fold_type: FoldType | None = None,
        photos: Sequence[Path] | None = None,
        inside_message: str | None = None,
    ) -> Card:
        """Load ``template_id`` and build a card from it.

        See :meth:`create_card_from_template` for the arguments and errors;
        this adds ``TemplateNotFoundError`` / ``TemplateLoadError`` from the
        loader.
        """
        template = load_template(template_id, self.templates_dir)
        return self.create_card_from_template(
            template,
            message=message,
            output_path=output_path,
            theme_id=theme_id,
            fold_type=fold_type,
            photos=photos,
            inside_message=inside_message,
        )

    def create_card_from_template(
        self,
        template: Template,
        *,
        message: str | None = None,
        output_path: Path | None = None,
        theme_id: str | None = None,
        fold_type: FoldType | None = None,
        photos: Sequence[Path] | None = None,
        inside_message: str | None = None,
    ) -> Card:
        """Build a card from an already-loaded template.

        Args:
            template: The template to copy panels from.
            message: Optional front greeting. ``""`` is a deliberate blank;
                ``None`` keeps the template's text.
            output_path: Output file path recorded on the card.
            theme_id: Theme to apply (``template.default_theme_id`` if None).
            fold_type: Fold type override (``template.fold_type`` if None).
            photos: Photos for the template's photo slots, in slot order
                (see :func:`fill_photo_slots`).
            inside_message: Optional inside message; ``""`` clears the
                template's inside text.

        Returns:
            Created Card object.

        Raises:
            PhotoSlotError: ``photos`` don't fit the template's slots.
            ImageSourceError: A photo is missing or not a PNG/JPEG.
            ThemeNotFoundError: ``theme_id`` names no known theme.
        """
        card = Card(
            name=f"{template.name} - {datetime.now().strftime('%Y-%m-%d')}",
            template_id=template.id,
            fold_type=fold_type or template.fold_type,
            theme_id=theme_id or template.default_theme_id,
            bleed=template.bleed,
            panels=self._copy_panels(template.panels),
            output_path=output_path,
        )

        # Empty string is a valid intentional value (a blank-cover
        # deliberate choice), so we distinguish None ("not provided")
        # from "" ("intentionally empty").
        if message is not None:
            self._apply_front_message(card, message)

        # Apply inside message — same None-vs-empty distinction. ""
        # actively clears the template's default inside text (used by
        # --blank-inside).
        if inside_message is not None:
            self._apply_inside_message(card, inside_message)

        if photos:
            fill_photo_slots(card, photos)

        # Apply theme if specified
        if theme_id:
            self._apply_theme(card, load_theme(theme_id))

        return card

    def _copy_panels(self, panels: list[Panel]) -> list[Panel]:
        """Create copies of template panels for the card.

        Args:
            panels: Template panels to copy.

        Returns:
            List of copied panels.
        """
        return [panel.model_copy(deep=True) for panel in panels]

    def _apply_front_message(self, card: Card, message: str) -> None:
        """Apply a greeting message to the front panel.

        Args:
            card: Card to modify.
            message: Greeting message to apply.
        """
        # Find the front panel
        for panel in card.panels:
            if panel.position.value == "front":
                # Look for a text element with id "greeting" or use the first one
                for text in panel.text_elements:
                    if text.id == "greeting":
                        text.content = message
                        return
                # Fall back to first text element
                if panel.text_elements:
                    panel.text_elements[0].content = message
                    return
                # No text element, add one. "Lato" is a curated font
                # shipped in fonts/curated/ — friendly geometric sans
                # that works as a default cover greeting across voices.
                panel.text_elements = [
                    *panel.text_elements,
                    TextElement(
                        content=message,
                        x=panel.width / 2,
                        y=panel.height / 2,
                        width=panel.width - 0.5,  # Leave margins
                        font_family="Lato",
                        font_size=24,
                    ),
                ]
                return

    def apply_inside_letter(self, card: Card, letter: LetterContent) -> None:
        """Apply a structured :class:`LetterContent` to the inside panel.

        Targets the template's existing "message" text element wherever
        it lives (inside_left or inside_right); falls back to the first
        inside-panel text element; finally auto-adds a Lato element to
        inside_left if no inside text exists. Used by the CLI's
        ``--salutation`` / ``--signoff`` / ``--signature`` / ``--ps``
        flag set.

        An entirely empty ``LetterContent`` is a no-op (consistent
        with ``is_empty()`` returning True).
        """
        if letter.is_empty():
            return
        _set_inside_content(card, letter=letter)

    def apply_inside_rich_content(self, card: Card, rich: RichTextContent) -> None:
        """Apply Markdown-derived ``RichTextContent`` to the inside panel.

        Mirrors :meth:`apply_inside_letter`'s targeting: reuses the
        template's existing "message" element (which lives on
        inside_right for most shipped templates) so the user's Markdown
        renders in the font and position the template intended. Used
        by the CLI's ``--inside-message-md`` flag.
        """
        _set_inside_content(card, rich=rich)

    def _apply_inside_message(self, card: Card, message: str) -> None:
        """Apply a plain-text inside message to the template's existing
        message element (wherever it lives), or auto-add to inside_left
        if none exists.
        """
        _set_inside_content(card, content=message)

    def _apply_theme(self, card: Card, theme: Theme) -> None:
        """Apply a color theme to the card.

        Updates panel colors and text colors based on the theme.

        Args:
            card: Card to modify.
            theme: Theme to apply.
        """
        for panel in card.panels:
            # Apply background color based on panel position
            if panel.position.value == "front":
                panel.background_color = theme.primary
            elif panel.position.value == "back":
                panel.background_color = theme.background
            else:
                # Inside panels use background color
                panel.background_color = theme.background

            # Update text colors
            for text in panel.text_elements:
                if panel.position.value == "front":
                    # Use contrasting color for front panel text
                    text.color = theme.background
                else:
                    text.color = theme.text

    def generate(
        self,
        card: Card,
        output: Path,
        target: ExportTarget | str = "letter",
        *,
        emit_fold_lines: bool | None = None,
        allow_low_res: bool = False,
    ) -> list[Path]:
        """Render a card to one or more files based on the export target.

        Dispatches on ``target.layout``:

        * ``imposition`` — emit one file at ``output``. ``output`` is
          treated as a file path; its parent directory is created.
        * ``per-panel`` — emit one file per panel inside ``output``.
          ``output`` is treated as a directory; it (and its parents)
          are created. Per-panel filenames are
          ``{position}.{ext}`` (e.g. ``front.pdf``,
          ``inside-left.pdf``).

        ``emit_fold_lines`` overrides the target's default
        (``letter``: True; per-panel: False). The CLI surfaces this
        as ``--with-fold-marks`` / ``--no-fold-marks``. None means
        "use the target default."

        PDF output for a target with ``checks_print_resolution`` checks
        every placed image's effective PPI on the compiled IR (#66) before
        anything is written: below ``MIN_PRINT_PPI`` raises
        ``LowResolutionImageError`` (``allow_low_res`` downgrades it to a
        warning), below ``RECOMMENDED_PRINT_PPI`` emits a
        ``LowResolutionWarning`` via :mod:`warnings`.

        A card whose photo slots still hold the bundled placeholder emits
        one ``PlaceholderPhotoWarning`` per call naming them, for every
        renderer and target (#195). It is still rendered.

        Returns the list of written paths, in panel-iteration order.
        Single-file mode returns a one-element list for uniform handling
        by callers.
        """
        if isinstance(target, str):
            target = get_target(target)
        fold_marks = (
            emit_fold_lines
            if emit_fold_lines is not None
            else target.fold_marks_default
        )
        renderer = self._renderer_for(target)
        check_ppi = (
            target.checks_print_resolution and renderer.file_extension == ".pdf"
        )
        if unfilled := unfilled_photo_slots(card):
            warnings.warn(
                f"placeholder image still in photo slot(s): {', '.join(unfilled)}. "
                f"Add your photos with -i/--image, repeated once per slot in order "
                f"(photo, photo-2, …)",
                PlaceholderPhotoWarning,
                stacklevel=2,
            )
        if target.layout == "imposition":
            return [self._generate_imposition(
                card, output, target, fold_marks, renderer,
                check_ppi=check_ppi, allow_low_res=allow_low_res,
            )]
        if target.layout == "per-panel":
            return self._generate_per_panel(
                card, output, target, fold_marks, renderer,
                check_ppi=check_ppi, allow_low_res=allow_low_res,
            )
        raise ValueError(f"unknown layout {target.layout!r} on target {target.name!r}")

    def _renderer_for(self, target: ExportTarget) -> Renderer:
        """Return the renderer to use for ``target``.

        Color-space and PDF/X policies on the target only apply to PDF
        output. For an SVG / PNG renderer the configured instance is
        returned unchanged — those backends ignore ``target.color_space``
        and ``target.pdfx`` because there's no analogous concept. For
        the PDF backend, when ``target.color_space`` is ``"cmyk"`` and
        the configured renderer is still in sRGB mode, swap in a fresh
        CMYK-mode renderer so the same generator instance can serve
        both sRGB (``letter``) and CMYK (``moo-a6``) targets without
        the caller having to track it.
        """
        if (
            self.renderer.file_extension == ".pdf"
            and target.color_space == "cmyk"
            and self.renderer.color_space != "cmyk"
        ):
            return _pdf_renderer(color_space="cmyk")
        return self.renderer

    def _finish_pdf(
        self, path: Path, target: ExportTarget, commands: list[RenderCommand],
    ) -> None:
        """Disclose embedded AI imagery in, and PDF/X-upgrade, a rendered PDF.

        No-op for non-PDF outputs. A PDF/X target goes through
        ``_maybe_apply_pdfx``; any other PDF that embeds AI imagery gets the
        disclosure XMP (#145). A PDF without either is left byte-identical
        and pikepdf is never imported. Failures propagate (D4).
        """
        if path.suffix.lower() != ".pdf":
            return
        labels = ai_imagery_labels(commands)
        if target.pdfx is not None:
            self._maybe_apply_pdfx(path, target, ai_imagery=labels)
        elif labels is not None:
            from holiday_card.renderers.pdf_metadata import write_disclosure_xmp
            write_disclosure_xmp(path, ai_imagery=labels)

    def _maybe_apply_pdfx(
        self, path: Path, target: ExportTarget, *, ai_imagery: str | None = None,
    ) -> None:
        """Post-process ``path`` to PDF/X-1a if the target requires it.

        No-op for non-PDF outputs and for targets without ``pdfx``.
        Imports the post-processor lazily so the pikepdf dependency is
        only loaded when actually needed. ``ai_imagery`` (the IR's labels)
        adds the disclosure keys to the XMP. The finished file is then
        preflighted; any violation raises ``PDFXConformanceError`` (D4).
        """
        if target.pdfx is None or path.suffix.lower() != ".pdf":
            return
        from holiday_card.renderers import pdfx_preflight
        from holiday_card.renderers.pdfx_postprocess import apply_pdfx1a
        apply_pdfx1a(path, pdfx_version=target.pdfx, ai_imagery=ai_imagery)
        violations = pdfx_preflight.preflight_pdfx1a(path)
        if violations:
            raise pdfx_preflight.PDFXConformanceError(path, violations)

    def _generate_imposition(
        self,
        card: Card,
        output_path: Path,
        target: ExportTarget,
        emit_fold_lines: bool,
        renderer: Renderer,
        *,
        check_ppi: bool,
        allow_low_res: bool,
    ) -> Path:
        from holiday_card.core.compiler import CompileContext  # local: avoid top-level cycle risk

        if target.geometry is None:
            raise ValueError(
                f"target {target.name!r} has layout='imposition' but no geometry"
            )
        ctx = CompileContext(
            geometry=target.geometry,
            emit_fold_lines=emit_fold_lines,
            flatten_transparency=target.pdfx is not None,
        )
        commands = compile_card(card, ctx)
        if check_ppi:
            _enforce_print_resolution(commands, allow_low_res=allow_low_res)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        renderer.render(commands, output_path)
        self._finish_pdf(output_path, target, commands)
        return output_path

    def _generate_per_panel(
        self,
        card: Card,
        output_dir: Path,
        target: ExportTarget,
        emit_fold_lines: bool,
        renderer: Renderer,
        *,
        check_ppi: bool,
        allow_low_res: bool,
    ) -> list[Path]:
        ext = renderer.file_extension  # ".pdf" / ".svg" / ".png"
        # Compile every panel before writing anything, so a compile error
        # (e.g. an unknown font) leaves no half-written directory behind.
        compiled: list[tuple[str, list[RenderCommand]]] = []
        for panel in card.panels:
            per_card = build_per_panel_card(card, panel)
            ctx = build_per_panel_context(panel, target)
            # Per-panel mode: respect the override if the user explicitly
            # passed --with-fold-marks. Otherwise build_per_panel_context's
            # default (False) wins because there's no fold to mark.
            if emit_fold_lines and not ctx.emit_fold_lines:
                from dataclasses import replace
                ctx = replace(ctx, emit_fold_lines=True)
            stem = _PER_PANEL_FILENAMES.get(panel.position.value, panel.position.value)
            compiled.append((stem, compile_card(per_card, ctx)))
        if check_ppi:
            _enforce_print_resolution(
                [cmd for _, commands in compiled for cmd in commands],
                allow_low_res=allow_low_res,
            )
        output_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for stem, commands in compiled:
            out = output_dir / f"{stem}{ext}"
            renderer.render(commands, out)
            self._finish_pdf(out, target, commands)
            written.append(out)
        return written
