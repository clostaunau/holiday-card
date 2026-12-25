"""Measurement constants and conversion utilities for print-accurate PDF generation.

All measurements use inches as the primary unit, converted to PDF points (72 pts/inch)
only at render time. This ensures print accuracy per Constitution Principle IV.

The :class:`PageGeometry` dataclass models a printable page as four
nested boxes (sheet → bleed/media → trim → safe), the same model used by
PDF/X and every commercial RIP. Backends consume the precomputed point
tuples; the compiler converts inches → points exactly once via
``inches_to_points``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# Page dimensions (US Letter)
PAGE_WIDTH: float = 8.5  # inches
PAGE_HEIGHT: float = 11.0  # inches

# Safety margins
SAFE_MARGIN: float = 0.25  # inches - minimum margin from all edges

# Default bleed extension past the trim edge: the common US commercial-print
# figure, used by ``per-panel-pdf``. A target for a printer that publishes its
# own size sets its own bleed (``MOO_A6_BLEED_MM``). Cards opt into a different
# value via Card.bleed / Panel.bleed.
DEFAULT_BLEED: float = 0.125  # inches

MM_PER_INCH: float = 25.4

# MOO A6 greeting card, per panel, from MOO's design guidelines (both pages
# read 2026-12-24):
#   UK https://www.moo.com/uk/greeting-cards/design-guidelines
#      bleed area 109 x 152 mm, trim 105 x 148 mm, safe area 101 x 144 mm
#   US https://www.moo.com/us/greeting-cards/design-guidelines
#      bleed area 4.21 x 5.98 in (106.9 x 151.9 mm), trim 4.13 x 5.83 in,
#      safe area 3.97 x 5.69 in
# The two disagree on bleed width: 109 mm (UK) or 107 mm (US, and the UK
# page's size tile). These are the UK figures: 2 mm on every side.
MOO_A6_TRIM_MM: tuple[float, float] = (105.0, 148.0)
MOO_A6_BLEED_MM: float = 2.0

# PDF conversion
POINTS_PER_INCH: float = 72.0  # PDF points per inch

# Line widths (in points)
FOLD_LINE_WIDTH: float = 0.5  # points
CUT_LINE_WIDTH: float = 1.0  # points

# Image quality
MIN_DPI: int = 150  # print minimum; core.images.MIN_PRINT_PPI is this value (#66)

# Fold type dimensions (folded sizes in inches)
HALF_FOLD_WIDTH: float = PAGE_HEIGHT / 2  # 5.5 inches when folded
HALF_FOLD_HEIGHT: float = PAGE_WIDTH  # 8.5 inches

QUARTER_FOLD_WIDTH: float = PAGE_WIDTH / 2  # 4.25 inches when folded
QUARTER_FOLD_HEIGHT: float = PAGE_HEIGHT / 2  # 5.5 inches

TRI_FOLD_PANEL_WIDTH: float = PAGE_WIDTH / 3  # ~2.83 inches per panel
TRI_FOLD_HEIGHT: float = PAGE_HEIGHT  # 11 inches


# How a per-panel target maps a panel onto its fixed trim (D8). ``native``
# keeps the panel's own size; ``fill`` scales by ``max`` and crops the
# overflow; ``letterbox`` scales by ``min`` and leaves paper bands.
PanelFit = Literal["native", "fill", "letterbox"]

# Tolerance for "panel edge touches page trim edge" comparisons. Inches
# come from YAML and may have small float drift after arithmetic; 0.001"
# is well below print precision (a typical inkjet dot is ~0.005").
EDGE_TOUCH_EPSILON: float = 1e-3


def inches_to_points(inches: float) -> float:
    """Convert inches to PDF points.

    Args:
        inches: Measurement in inches.

    Returns:
        Measurement in PDF points (72 points = 1 inch).
    """
    return inches * POINTS_PER_INCH


def points_to_inches(points: float) -> float:
    """Convert PDF points to inches.

    Args:
        points: Measurement in PDF points.

    Returns:
        Measurement in inches.
    """
    return points / POINTS_PER_INCH


def validate_within_page(x: float, y: float, width: float, height: float) -> bool:
    """Check if a rectangle fits within the page bounds with safe margins.

    Args:
        x: X position in inches from left edge.
        y: Y position in inches from bottom edge.
        width: Width in inches.
        height: Height in inches.

    Returns:
        True if rectangle fits within safe area, False otherwise.
    """
    if x < SAFE_MARGIN or y < SAFE_MARGIN:
        return False
    if x + width > PAGE_WIDTH - SAFE_MARGIN:
        return False
    return not y + height > PAGE_HEIGHT - SAFE_MARGIN


def validate_within_panel(
    x: float,
    y: float,
    width: float,
    height: float,
    panel_width: float,
    panel_height: float
) -> bool:
    """Check if a rectangle fits within a panel with safe margins.

    Args:
        x: X position in inches from panel left edge.
        y: Y position in inches from panel bottom edge.
        width: Width in inches.
        height: Height in inches.
        panel_width: Panel width in inches.
        panel_height: Panel height in inches.

    Returns:
        True if rectangle fits within panel safe area, False otherwise.
    """
    if x < SAFE_MARGIN or y < SAFE_MARGIN:
        return False
    if x + width > panel_width - SAFE_MARGIN:
        return False
    return not y + height > panel_height - SAFE_MARGIN


def mm_to_inches(mm: float) -> float:
    """Convert millimetres to inches, unrounded."""
    return mm / MM_PER_INCH


@dataclass(frozen=True)
class PageGeometry:
    """Print-pipeline page geometry: sheet → bleed/media → trim → safe.

    Models a single printable page as four nested rectangles, matching
    the PDF/X box model and what every commercial RIP expects to find:

    * **Sheet** — the physical paper the press feeds (e.g. US Letter
      8.5×11). Every current geometry has ``sheet == trim``; only a
      multi-up imposition would make the sheet larger.
    * **Trim** — the finished card after cutting. Coordinates inside the
      compiler/IR are expressed relative to the trim box's bottom-left
      corner.
    * **Bleed (== Media for now)** — the trim box extended outward by
      ``bleed_in`` on every side. Background fills must reach this edge
      so cutter wobble doesn't expose white paper. ``MediaBox == BleedBox``
      until a slug area is added (see ``slug_in``, currently always 0).
    * **Safe / Art** — the trim box inset by ``safe_margin_in``.
      Important content (text, faces, logos) must stay inside this
      rectangle to survive aggressive cutter trim.

    All ``*_box_pts`` properties return ``(x, y, width, height)`` in
    PDF points, with the **media box** as the canvas — i.e. the bleed
    extension shifts the trim box origin to ``(bleed_pts, bleed_pts)``.
    Backends draw to media-box coords and consult these tuples to
    declare PDF /MediaBox /TrimBox /BleedBox /ArtBox or to size SVG /
    PNG canvases.
    """

    sheet_width_in: float
    sheet_height_in: float
    trim_width_in: float
    trim_height_in: float
    bleed_in: float = 0.0
    safe_margin_in: float = SAFE_MARGIN

    @classmethod
    def us_letter(cls, bleed_in: float = 0.0) -> PageGeometry:
        """US Letter (8.5×11) sheet == trim, with the requested bleed.

        The default is **no bleed** (D7, #59): this geometry backs the
        ``letter`` export target, which is for home printers, so the
        MediaBox must be a true 8.5×11 page or the print dialog will
        "fit to page" and shrink the sheet. Pass ``bleed_in=DEFAULT_BLEED``
        (0.125") to model a commercial-print page with bleed.
        """
        return cls(
            sheet_width_in=PAGE_WIDTH,
            sheet_height_in=PAGE_HEIGHT,
            trim_width_in=PAGE_WIDTH,
            trim_height_in=PAGE_HEIGHT,
            bleed_in=bleed_in,
        )

    @classmethod
    def moo_a6(cls) -> PageGeometry:
        """One panel of MOO's A6 folded card: 105×148 mm trim, 2 mm bleed.

        The page of the ``moo-a6`` export target (#196). The figures and
        their source are at ``MOO_A6_TRIM_MM``; the inch values are not
        rounded, so the PDF boxes are MOO's millimetres. The safe margin
        stays at ``SAFE_MARGIN``, stricter than MOO's 2 mm.
        """
        width_in, height_in = (mm_to_inches(mm) for mm in MOO_A6_TRIM_MM)
        return cls(
            sheet_width_in=width_in,
            sheet_height_in=height_in,
            trim_width_in=width_in,
            trim_height_in=height_in,
            bleed_in=mm_to_inches(MOO_A6_BLEED_MM),
        )

    @property
    def bleed_pts(self) -> float:
        return inches_to_points(self.bleed_in)

    @property
    def safe_margin_pts(self) -> float:
        return inches_to_points(self.safe_margin_in)

    @property
    def trim_width_pts(self) -> float:
        return inches_to_points(self.trim_width_in)

    @property
    def trim_height_pts(self) -> float:
        return inches_to_points(self.trim_height_in)

    @property
    def media_box_pts(self) -> tuple[float, float, float, float]:
        """``(x, y, width, height)`` of the MediaBox — the canvas the
        backends draw onto. Always anchored at ``(0, 0)``.
        """
        b = self.bleed_pts
        return (0.0, 0.0, self.trim_width_pts + 2 * b, self.trim_height_pts + 2 * b)

    @property
    def trim_box_pts(self) -> tuple[float, float, float, float]:
        """``(x, y, width, height)`` of the TrimBox in media-box coords.

        Origin is ``(bleed, bleed)`` so that IR coordinates (which are
        in trim-relative coords with bottom-left origin) land correctly
        once the backend translates by ``+bleed``.
        """
        b = self.bleed_pts
        return (b, b, self.trim_width_pts, self.trim_height_pts)

    @property
    def bleed_box_pts(self) -> tuple[float, float, float, float]:
        """The bleed extent. Equal to MediaBox until a slug area is
        added (no current need, but the box stays distinct in the API
        so PDF/X-aware code keeps working as the model grows).
        """
        return self.media_box_pts

    @property
    def art_box_pts(self) -> tuple[float, float, float, float]:
        """``(x, y, width, height)`` of the ArtBox / safe area in
        media-box coords. The safe margin is inset from the trim edge
        on all sides.
        """
        b = self.bleed_pts
        m = self.safe_margin_pts
        return (b + m, b + m, self.trim_width_pts - 2 * m, self.trim_height_pts - 2 * m)


def panel_fit_scale(
    panel_width_in: float,
    panel_height_in: float,
    geometry: PageGeometry | None,
    fit: PanelFit,
) -> float:
    """The uniform scale that fits a panel onto ``geometry``'s trim (D8 / D14).

    ``max`` of the two axis ratios under ``fill``, ``min`` under
    ``letterbox``, and 1 under ``native``.

    Raises:
        ValueError: ``fill`` / ``letterbox`` with no ``geometry`` to fit into.
    """
    if fit == "native":
        return 1.0
    if geometry is None:
        raise ValueError(f"panel_fit={fit!r} needs a geometry to fit into")
    ratios = (
        geometry.trim_width_in / panel_width_in,
        geometry.trim_height_in / panel_height_in,
    )
    return max(ratios) if fit == "fill" else min(ratios)


def fitted_panel_background_in(
    panel_width_in: float,
    panel_height_in: float,
    geometry: PageGeometry | None,
    fit: PanelFit,
    bleed_in: float,
) -> tuple[float, float]:
    """Placed size, in inches, of a panel's background rect on the page (#168).

    The panel scaled by :func:`panel_fit_scale`, plus ``bleed_in`` on both
    sides of each axis whose scaled length reaches the trim (every axis
    under ``fill`` and ``native``; only the fitted one under ``letterbox``).
    This is the compiler's fitted bleed rect after the fit scale, so an
    image baked at this size × 300 PPI prints at 300 PPI.
    """
    s = panel_fit_scale(panel_width_in, panel_height_in, geometry, fit)
    w, h = panel_width_in * s, panel_height_in * s
    if geometry is None or fit == "native":
        return w + 2 * bleed_in, h + 2 * bleed_in
    reaches_x = w >= geometry.trim_width_in - EDGE_TOUCH_EPSILON
    reaches_y = h >= geometry.trim_height_in - EDGE_TOUCH_EPSILON
    return (
        w + (2 * bleed_in if reaches_x else 0.0),
        h + (2 * bleed_in if reaches_y else 0.0),
    )
