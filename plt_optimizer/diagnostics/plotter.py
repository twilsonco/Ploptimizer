"""Diagnostic plotting functionality for PLT-Optimizer.

This module provides visualization tools to render parsed HPGL/PLT data,
including color-coded path visualization based on cumulative distance traveled.
"""

from __future__ import annotations

import io
import logging
import math
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Protocol, Tuple, cast

import matplotlib
import matplotlib.path as matplotlib_path
from PIL import Image

# Use 'Agg' (non-interactive) backend by default to avoid Tcl/Tk initialization issues
# in headless environments (e.g., PyInstaller frozen executables on Windows).
# This must be set before importing pyplot.
if getattr(sys, "frozen", False) or sys.platform == "win32":
    matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib import font_manager, transforms
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import PathPatch, Rectangle
from matplotlib.ticker import FormatStrFormatter, MultipleLocator

from plt_optimizer.core.models import (
    ArcSegment,
    Coordinate,
    PLTDocument,
    Segment,
    StrokePath,
)
from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.diagnostics.stroke_geometry import StrokePolygon, expand_cutting_polygons
from plt_optimizer.utils.geometry import calculate_cumulative_distances

logger = logging.getLogger(__name__)

# One plotter unit is HPGL's default 0.025 mm step, i.e. 1/1016 inch (see
# plt_optimizer.core.units); multiply units by this for inches.
PLT_UNITS_TO_INCHES = 1 / HPGL_UNITS_PER_INCH

# Floating-point equality is never used directly (AGENTS.md §1); this is the
# tolerance below which an axis span counts as degenerate (a point, a vertical
# or a horizontal run).
_ZERO_TOL = 1e-9


def _safe_range(lo: float, hi: float, default_floor: float = 1.0) -> float:
    """Compute axis range with sensible fallback for degenerate spans.

    Uses ``math.isclose`` to avoid direct floating-point equality per project
    standards (AGENTS.md §1). Falls back to 10% of the larger endpoint
    magnitude when both endpoints are within tolerance of each other but
    meaningfully non-zero. When both endpoints are within tolerance of zero,
    falls back to ``default_floor`` to keep the axis from collapsing.

    Args:
        lo: Lower bound (in inches).
        hi: Upper bound (in inches).
        default_floor: Range to return when both endpoints are within
            ``ZERO_TOL`` of zero. Defaults to 1.0 inch.

    Returns:
        A strictly positive range suitable for computing symmetric padding.
    """
    zero_tol = _ZERO_TOL
    if not math.isclose(lo, hi, rel_tol=0.0, abs_tol=zero_tol):
        return hi - lo
    magnitude = max(abs(lo), abs(hi))
    if math.isclose(magnitude, 0.0, rel_tol=0.0, abs_tol=zero_tol):
        return default_floor
    return magnitude * 0.1


def _axis_padding(lo: float, hi: float, pad_inches: float) -> float:
    """Empty inches to leave between the ink and one end of an axis.

    The padding is a fixed margin, deliberately *not* a fraction of the content
    range: the historical plotter pad was 10% of the range on each side, so a
    24 in plate lost 2.4 in per side and every proof page wasted the same 30.6%
    of its area whatever it depicted.

    A degenerate extent (a point, a vertical or a horizontal run) frames
    nothing, so it keeps the :func:`_safe_range` floor instead of collapsing the
    axis to a zero-width strip.

    Args:
        lo: Lower ink extent in inches.
        hi: Upper ink extent in inches.
        pad_inches: Requested padding per side in inches (``>= 0``; 0.0 frames
            the ink exactly).

    Returns:
        Padding in inches, always strictly positive.
    """
    if hi - lo <= _ZERO_TOL:
        return _safe_range(lo, hi) * 0.1
    return pad_inches


def _arc_to_points(arc: ArcSegment, num_segments: int = 32) -> List[Coordinate]:
    """Sample points along an arc for linear approximation.

    Args:
        arc: The arc segment to sample.
        num_segments: Number of line segments to use for approximation.

    Returns:
        List of Coordinates sampled along the arc from start to end.
    """
    theta_start = math.atan2(arc.start.y - arc.center.y, arc.start.x - arc.center.x)
    delta_theta = arc.sweep_angle * math.pi / 180 / num_segments
    radius = arc.radius

    points: List[Coordinate] = []
    for i in range(num_segments + 1):
        theta = theta_start + i * delta_theta
        x = arc.center.x + radius * math.cos(theta)
        y = arc.center.y + radius * math.sin(theta)
        points.append(Coordinate(x, y))

    return points


# Default figure size in inches (16:9 aspect ratio suitable for wide tables)
DEFAULT_FIGURE_SIZE = (16, 9)

# Mean advance width of the default DejaVu Sans face, in em. A title's budget is
# counted in characters, so one number stands in for the metrics of a mixed-case
# string (matplotlib ships no text-measurement canvas at draw time). Measured on
# the face matplotlib ships: lower-case prose averages ~0.55em, but digits and
# capitals run ~0.64em, so the ratio is set for the wider case.
TITLE_CHAR_WIDTH_RATIO = 0.62

# The budget is trimmed by this factor: character widths vary with the text, and
# a title that lands a word short of the axes edge is right, not short.
TITLE_SAFETY_MARGIN = 0.95

# A typographic point in inches: font sizes arrive in points, figures in inches.
POINTS_PER_INCH = 72.0


def _title_fontsize_pt(fontsize: object = None) -> float:
    """Resolve a title font size in points, accepting a named ``axes.titlesize``.

    Args:
        fontsize: A size in points (anything with a numeric value, as the
            matplotlib stubs type an artist's size), or ``None`` for the active
            rcParam, which matplotlib styles as a name such as ``"large"``.

    Returns:
        The size in points.
    """
    if fontsize is not None:
        try:
            return float(cast(Any, fontsize))
        except (TypeError, ValueError):
            pass
    raw = plt.rcParams["axes.titlesize"]
    try:
        return float(cast(Any, raw))
    except (TypeError, ValueError):
        scale = font_manager.font_scalings.get(str(raw), 1.2)
        return scale * float(plt.rcParams["font.size"])


def max_title_chars(fig: Figure, *, fontsize: Optional[float] = None) -> int:
    """Count the characters a title fits above this figure's axes.

    The budget comes from the figure's own geometry, so a caller rendering a
    smaller ``figure_size`` gets a smaller budget: the axes' share of the figure
    width, divided by the mean glyph advance at the title's size, trimmed by
    :data:`TITLE_SAFETY_MARGIN`.

    Args:
        fig: The figure whose first axes the title sits above.
        fontsize: Title size in points; the active ``axes.titlesize`` if omitted.

    Returns:
        The characters available on one title line (at least 1).
    """
    size = _title_fontsize_pt(fontsize)
    axes_width_fraction = fig.axes[0].get_position().width if fig.axes else 1.0
    advance_inches = size * TITLE_CHAR_WIDTH_RATIO / POINTS_PER_INCH
    return max(
        1, int(axes_width_fraction * fig.get_figwidth() / advance_inches * TITLE_SAFETY_MARGIN)
    )


def wrap_title(text: str, max_chars: int) -> str:
    """Wrap a title at word boundaries, honouring the newlines it already has.

    Args:
        text: The title text.
        max_chars: Characters per line. A non-positive budget leaves the text
            alone (a figure whose width cannot be measured).

    Returns:
        The title with its lines broken between words. A word longer than the
        budget keeps a line to itself rather than being cut mid-word, and an
        empty segment of the text stays an empty line.
    """
    if max_chars <= 0 or not text.strip():
        return text
    lines: List[str] = []
    for segment in text.split("\n"):
        current = ""
        for word in segment.split():
            if not current:
                current = word
            elif len(current) + 1 + len(word) <= max_chars:
                current = f"{current} {word}"
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return "\n".join(lines)


def set_title_fitted(ax: Axes, fig: Figure, title: str) -> None:
    """Set a title, wrapped to the width of the axes it labels.

    A proof title names the job, the plate, the cutter, the material and - for a
    plate that exists because of a tool-option split - the commands it engraves
    with, which on a narrow figure is wider than the plot beneath it. The title
    is wrapped at word boundaries to the axes' own width, so it never runs past
    the drawing it belongs to.

    Args:
        ax: The axes to title.
        fig: The figure owning the axes (its geometry sets the budget).
        title: The title text.
    """
    artist = ax.set_title(title)
    artist.set_text(
        wrap_title(title, max_title_chars(fig, fontsize=_title_fontsize_pt(artist.get_fontsize())))
    )


# Tick spacing in inches: major ticks/gridlines every 1 inch, minor ticks
# every 0.5 inch (minor ticks are unlabeled by default).
TICK_INTERVAL_INCHES = 1.0
MINOR_TICK_INTERVAL_INCHES = 0.5

# Simple-mode stroke styling per toolpath kind. Purely structural toolpaths
# (borders + drill holes) keep the original thick, semi-transparent black
# strokes; text-only or mixed (text + borders + holes) toolpaths render
# thin, fully opaque strokes.
SIMPLE_STRUCTURAL_LINEWIDTH = 2.0
SIMPLE_STRUCTURAL_ALPHA = 0.3
SIMPLE_LINEWIDTH = 0.4
SIMPLE_ALPHA = 1.0

# Physical-stroke rendering: structural (border/hole) layers keep the
# semi-transparent underlay look of simple mode's structural strokes so they
# stay visually distinct from the text ink drawn at full opacity.
PHYSICAL_STRUCTURAL_ALPHA = SIMPLE_STRUCTURAL_ALPHA

# Default raster resolution of :func:`figure_to_image` (dots per inch), the
# screen figure's dpi ignored. 150 matches ``save_figure``'s PNG export.
RASTER_DPI = 150


def _polygon_exterior_bounds(
    polygons: Sequence[StrokePolygon],
) -> Tuple[float, float, float, float]:
    """Compute the (min_x, min_y, max_x, max_y) bounds of StrokePolygon rings.

    Args:
        polygons: StrokePolygon objects (inch-coordinate rings) from
            :func:`~plt_optimizer.diagnostics.stroke_geometry.expand_cutting_polygons`.

    Returns:
        The inclusive bounds in inches.

    Raises:
        PlotterError: If ``polygons`` is empty.
    """
    xs: List[float] = []
    ys: List[float] = []
    for polygon in polygons:
        for x, y in polygon.exterior:
            xs.append(x)
            ys.append(y)
    if not xs:
        raise PlotterError("Cannot compute bounds of an empty polygon set")
    return min(xs), min(ys), max(xs), max(ys)


@dataclass(frozen=True)
class PhysicalStrokeLayer:
    """One width-tagged stroke layer for :func:`plot_physical_strokes`.

    Attributes:
        segments: Ordered segments in plotter units (the layer's toolpath;
            rapid/pen-up segments are ignored by the expansion).
        width_inches: Physical stroke (cutter) diameter in inches.
        alpha: Fill opacity for the layer's polygons (1.0 = text ink, the
            semi-transparent :data:`PHYSICAL_STRUCTURAL_ALPHA` for border
            and hole underlays).
        label: Caller-facing layer description (e.g. ``"0.030 txt"``).
            Metadata only -- the clean physical render draws no legend.
        facecolor: Matplotlib color name of the engraved ink (default
            ``"black"``; the colored proof previews pass the resolved
            text/material color).
    """

    segments: Sequence[Segment]
    width_inches: float
    alpha: float = 1.0
    label: str = ""
    facecolor: str = "black"


@dataclass(frozen=True)
class PhysicalFillLayer:
    """One enclosed-area fill layer for :func:`plot_physical_strokes`.

    Fills render *beneath* every stroke layer, so a proof preview can show
    the material background (the region a label's closed border encloses)
    under the colored text ink.

    Attributes:
        polygons: Enclosed-area polygons in inch coordinates (see
            :func:`~plt_optimizer.diagnostics.stroke_geometry.closed_path_polygons`).
        color: Matplotlib color name of the fill.
        alpha: Fill opacity (1.0 = solid).
        label: Caller-facing layer description. Metadata only -- the clean
            render draws no legend.
    """

    polygons: Sequence[StrokePolygon]
    color: str
    alpha: float = 1.0
    label: str = ""


def _apply_inch_tick_layout(ax: Axes) -> None:
    """Configure fixed inch-based tick spacing on both axes.

    Major ticks (and the major gridlines drawn from them) are placed at
    whole-inch multiples via ``MultipleLocator`` and labeled as integers;
    minor ticks are placed at half-inch multiples and left unlabeled (the
    default ``NullFormatter``). This keeps every diagnostic plot on a
    predictable 1-inch drafting grid regardless of axis range, instead of
    the auto-scaled fractional intervals ``AutoLocator`` would pick.

    Args:
        ax: The matplotlib Axes to configure.
    """
    for axis in (ax.xaxis, ax.yaxis):
        axis.set_major_locator(MultipleLocator(TICK_INTERVAL_INCHES))
        axis.set_major_formatter(FormatStrFormatter("%.0f"))
        axis.set_minor_locator(MultipleLocator(MINOR_TICK_INTERVAL_INCHES))


def _show_figure(fig: Figure) -> None:
    """Display ``fig`` interactively, but only when the backend can.

    ``plt.show()`` on a non-interactive canvas (Agg, pdf, svg, ps -- every
    backend whose ``required_interactive_framework`` is ``None``) cannot open a
    window: matplotlib raises ``NonGuiException`` internally and converts it to
    a ``UserWarning`` on every platform except headless Linux. Headless renders
    (the watch/optimize plots, the generate pipeline previews, the whole test
    suite) therefore ask for a display that cannot exist, so the show is
    skipped. GUI backends (``macosx``, ``TkAgg``, ``QtAgg``, ...) report the
    framework they need and show normally.

    Args:
        fig: The figure the caller asked to display.
    """
    # getattr default keeps this working on matplotlib versions predating the
    # attribute; a missing attribute means "no interactive framework".
    if getattr(fig.canvas, "required_interactive_framework", None) is not None:
        plt.show()


class PlotterError(Exception):
    """Exception raised when plotting operations fail.

    Attributes:
        message: Human-readable error description.
    """

    def __init__(self, message: str) -> None:
        """Initialize a PlotterError."""
        self.message = message
        super().__init__(message)


def plot_plt_document(
    document: PLTDocument,
    output_path: Optional[Path] = None,
    title: str = "PLT Toolpath Visualization",
    show_plot: bool = False,
    figure_size: Tuple[float, float] = DEFAULT_FIGURE_SIZE,
    rapid_travel_inches: Optional[float] = None,
    simple_mode: bool = False,
    is_structural: bool = False,
    gridlines: bool = True,
    show_axes: bool = True,
    show_title: bool = True,
    axis_padding_inches: float = 0.0,
) -> Figure:
    """Plot a complete PLT document with color-coded path segments.

    This function renders the toolpath with colors mapped to cumulative
    distance traveled, making it easy to identify:
    - Where cutting starts (typically blue/cooler colors)
    - The sequential progression of the toolpath
    - Where cutting ends (typically red/hotter colors)
    - Rapid air travel moves (shown in gray/dashed)

    Args:
        document: The parsed PLTDocument to visualize.
        output_path: Optional path to save the figure. Format inferred from extension.
        title: Title for the plot window/figure.
        show_plot: If True, display the figure interactively via ``plt.show()``.
            On a non-interactive backend (Agg, pdf, svg, ps) nothing can be
            displayed, so the show is skipped rather than warning.
        figure_size: Figure dimensions in inches as (width, height).
        rapid_travel_inches: Optional pre-calculated rapid travel distance in inches.
            If provided, uses this value in the summary text box instead of
            computing it from document.rapid_distance(). This ensures consistency
            with any external calculation passed via title string.
        simple_mode: If True, render only tool-down segments in thick black lines,
            omitting all rapid travel (tool-up) visualization. Useful for clean
            outlines of the actual cutting toolpath. No artist carries a legend
            label in this mode, so no legend is drawn.
        is_structural: If True, the document carries a purely structural
            toolpath (borders + drill holes); simple-mode strokes render thick
            and semi-transparent (``linewidth=2.0``, ``alpha=0.3``). If False
            (the default), simple-mode strokes render thin and fully opaque
            (``linewidth=1.0``, ``alpha=1.0``). Text-only and mixed
            (text + borders + holes) documents use the default. Has no effect
            outside simple mode.
        gridlines: If True (the default), draw the major (1 in) and minor
            (0.5 in) drafting gridlines. If False, the fixed inch-based tick
            layout is kept (ticks and labels are unchanged) while both grid
            layers are suppressed, giving a clean background for exports.
        show_axes: If True (the default), draw the axis chrome: inch axis
            labels, the fixed inch-based tick layout, the legend (when any
            artist carries a label), and the frame spines. If False, both axes
            are hidden (no ticks, tick labels, axis labels, or legend) and all
            four spines are removed, leaving only the drawing (plus
            title/gridlines per their own flags) -- the clean-render mode the
            font showcases use.
        show_title: If True (the default), set ``title`` as the figure title.
            If False, no title is drawn (the chrome-free showcase mode wants
            nothing but the engraved geometry).
        axis_padding_inches: Empty inches between the ink and each edge of the
            plot, on both axes (0.0, the default, frames the ink exactly). A
            fixed margin, never a fraction of the content range - see
            :func:`_axis_padding` for the degenerate-extent floor.

    Returns:
        The matplotlib Figure object.

    Raises:
        PlotterError: If plotting fails.
    """
    try:
        fig, ax = plt.subplots(figsize=figure_size)

        all_segments: List[Segment] = []
        segment_is_cutting: List[bool] = []

        for path in document.stroke_paths:
            for seg in path.segments:
                all_segments.append(seg)
                segment_is_cutting.append(seg.is_cutting)

        if not all_segments:
            ax.text(
                0.5,
                0.5,
                "No segments to plot",
                ha="center",
                va="center",
                transform=ax.transAxes,
                fontsize=14,
            )
            return fig

        # Calculate cumulative distances for color mapping
        coord_pairs = [(seg.start, seg.end) for seg in all_segments]
        cum_distances = calculate_cumulative_distances(coord_pairs)

        if cum_distances:
            max_distance = cum_distances[-1] if cum_distances else 1.0
        else:
            max_distance = 1.0

        # Normalize distances to [0, 1] for colormap
        norm_distances = [d / max_distance if max_distance > 0 else 0.0 for d in cum_distances]

        # Calculate axis limits from all segments with the configured padding
        if all_segments:
            all_x = [seg.start.x * PLT_UNITS_TO_INCHES for seg in all_segments] + [
                seg.end.x * PLT_UNITS_TO_INCHES for seg in all_segments
            ]
            all_y = [seg.start.y * PLT_UNITS_TO_INCHES for seg in all_segments] + [
                seg.end.y * PLT_UNITS_TO_INCHES for seg in all_segments
            ]
            x_min, x_max = min(all_x), max(all_x)
            y_min, y_max = min(all_y), max(all_y)

            # Fixed inches of margin per side (0.0 = frame the ink exactly).
            padding_x = _axis_padding(x_min, x_max, axis_padding_inches)
            padding_y = _axis_padding(y_min, y_max, axis_padding_inches)

            ax.set_xlim(x_min - padding_x, x_max + padding_x)
            # Invert y-axis so y increases downward (screen/display convention)
            # With y_max at bottom and y_min at top, y+ points down
            ax.set_ylim(y_max + padding_y, y_min - padding_y)

        # Plot each segment individually for better visibility and axis handling
        # First, plot all rapid moves (dotted gray lines) unless in simple_mode
        if not simple_mode:
            for i, seg in enumerate(all_segments):
                if not seg.is_cutting:  # Rapid travel
                    if isinstance(seg, ArcSegment):
                        arc_points = _arc_to_points(seg)
                        xs = [p.x * PLT_UNITS_TO_INCHES for p in arc_points]
                        ys = [p.y * PLT_UNITS_TO_INCHES for p in arc_points]
                        ax.plot(
                            xs,
                            ys,
                            color="gray",
                            linewidth=0.2,
                            linestyle="dotted",
                            alpha=0.7,
                            label="Rapid Travel (PU)" if i == 0 else "",
                        )
                    else:
                        ax.plot(
                            [seg.start.x * PLT_UNITS_TO_INCHES, seg.end.x * PLT_UNITS_TO_INCHES],
                            [
                                seg.start.y * PLT_UNITS_TO_INCHES,
                                seg.end.y * PLT_UNITS_TO_INCHES,
                            ],
                            color="gray",
                            linewidth=0.15,
                            linestyle="dotted",
                            alpha=0.7,
                            label="Rapid Travel (PU)" if i == 0 else "",
                        )

            # Plot tool-up (rapid) connections between strokes as dashed gray lines
            paths = document.stroke_paths
            for i in range(len(paths) - 1):
                curr_path = paths[i]
                next_path = paths[i + 1]

                if not curr_path.segments or next_path.pen_up_position is None:
                    continue

                last_seg = curr_path.segments[-1]
                start_x = last_seg.end.x * PLT_UNITS_TO_INCHES
                start_y = last_seg.end.y * PLT_UNITS_TO_INCHES
                end_x = next_path.pen_up_position.x * PLT_UNITS_TO_INCHES
                end_y = next_path.pen_up_position.y * PLT_UNITS_TO_INCHES

                ax.plot(
                    [start_x, end_x],
                    [start_y, end_y],
                    color="gray",
                    linewidth=0.15,
                    linestyle="dashed",
                    alpha=0.7,
                    label="Rapid Travel (PU)" if i == 0 else "",
                )

        # Then, plot all cutting moves with plasma colormap or black in simple_mode
        for i, seg in enumerate(all_segments):
            if seg.is_cutting:  # Cutting
                if simple_mode:
                    color: Any = "black"
                    if is_structural:
                        linewidth = SIMPLE_STRUCTURAL_LINEWIDTH
                        alpha = SIMPLE_STRUCTURAL_ALPHA
                    else:
                        linewidth = SIMPLE_LINEWIDTH
                        alpha = SIMPLE_ALPHA
                else:
                    color_val = norm_distances[i]
                    cmap = plt.colormaps["plasma"]
                    color = cmap(color_val)
                    linewidth = 0.3
                    alpha = 0.9

                if isinstance(seg, ArcSegment):
                    arc_points = _arc_to_points(seg)
                    xs = [p.x * PLT_UNITS_TO_INCHES for p in arc_points]
                    ys = [p.y * PLT_UNITS_TO_INCHES for p in arc_points]
                    ax.plot(
                        xs,
                        ys,
                        color=color,
                        linewidth=linewidth,
                        alpha=alpha,
                        label="Cutting Path" if i == 2 and not simple_mode else "",
                    )
                else:
                    ax.plot(
                        [seg.start.x * PLT_UNITS_TO_INCHES, seg.end.x * PLT_UNITS_TO_INCHES],
                        [seg.start.y * PLT_UNITS_TO_INCHES, seg.end.y * PLT_UNITS_TO_INCHES],
                        color=color,
                        linewidth=linewidth,
                        alpha=alpha,
                        label="Cutting Path" if i == 2 and not simple_mode else "",
                    )

        # Add colorbar for cutting paths (skip in simple_mode)
        if not simple_mode and any(seg.is_cutting for seg in all_segments):
            # Create a dummy plot to create colorbar
            cbar = plt.colorbar(plt.cm.ScalarMappable(cmap=plt.cm.plasma), ax=ax, shrink=0.8)
            cbar.set_label("Cumulative Distance (%)", rotation=270, labelpad=15)

        # Mark start and end points
        first_seg = all_segments[0]
        last_seg = all_segments[-1]

        if not simple_mode:
            ax.plot(
                first_seg.start.x * PLT_UNITS_TO_INCHES,
                first_seg.start.y * PLT_UNITS_TO_INCHES,
                marker="o",
                markersize=6,
                color="green",
                zorder=10,
                label="Start",
            )
            ax.plot(
                last_seg.end.x * PLT_UNITS_TO_INCHES,
                last_seg.end.y * PLT_UNITS_TO_INCHES,
                marker="s",
                markersize=6,
                color="red",
                zorder=10,
                label="End",
            )

        # Configure axes
        if show_title:
            set_title_fitted(ax, fig, title)
        if show_axes:
            ax.set_xlabel("Width (inches)")
            ax.set_ylabel("Height (inches)")
            # Fixed drafting grid: major ticks/gridlines every inch, minor every 0.5in
            _apply_inch_tick_layout(ax)
            # Only draw the legend when the axes carry labeled artists: simple
            # mode suppresses every label, and legend() with no labeled artists
            # warns and draws an empty frame.
            if ax.get_legend_handles_labels()[1]:
                ax.legend(loc="upper right")
        else:
            # Clean-render mode: no ticks, tick labels, axis labels, legend,
            # or frame -- just the drawing inside its padded limits.
            ax.get_xaxis().set_visible(False)
            ax.get_yaxis().set_visible(False)
            for spine in ax.spines.values():
                spine.set_visible(False)
        if gridlines:
            ax.grid(True, alpha=0.3)
            ax.grid(which="minor", alpha=0.15)

        # Equal aspect ratio for accurate visualization
        ax.set_aspect("equal", adjustable="box")

        # Add summary text (distances in PLT units, convert to inches for display)
        cutting_dist = document.cutting_distance() * PLT_UNITS_TO_INCHES
        # Use provided rapid_travel_inches if available, otherwise calculate from document
        rapid_dist = (
            rapid_travel_inches
            if rapid_travel_inches is not None
            else (document.rapid_distance() * PLT_UNITS_TO_INCHES)
        )

        if not simple_mode:
            summary_text = (
                f"Total Segments: {len(all_segments)}\n"
                f"Cutting Distance: {cutting_dist:,.2f} in\n"
                f"Rapid Travel: {rapid_dist:,.2f} in"
            )
            ax.text(
                0.02,
                0.98,
                summary_text,
                transform=ax.transAxes,
                verticalalignment="top",
                fontsize=9,
                bbox={"boxstyle": "round", "facecolor": "wheat", "alpha": 0.5},
            )

        plt.tight_layout()

        # Save if output path provided
        if output_path is not None:
            save_figure(fig, output_path)

        if show_plot:
            _show_figure(fig)

        return fig

    except Exception as e:
        raise PlotterError(f"Plotting failed: {e}") from e


def plot_stroke_path(
    path: StrokePath,
    output_path: Optional[Path] = None,
    title: str = "Stroke Path",
    show_plot: bool = False,
) -> Figure:
    """Plot a single stroke path.

    Args:
        path: The stroke path to visualize.
        output_path: Optional path to save the figure.
        title: Title for the plot.
        show_plot: If True, display interactively.

    Returns:
        The matplotlib Figure object.
    """
    # Create minimal document and delegate
    doc = PLTDocument(stroke_paths=[path])
    return plot_plt_document(
        doc,
        output_path=output_path,
        title=title,
        show_plot=show_plot,
    )


class JobOverlayBoxLike(Protocol):
    """One label's provenance rectangle, as a caller wants it drawn on a proof.

    Structural (duck-typed) on purpose: the boxes are built by
    :func:`plt_optimizer.generate.jobset.job_overlay_boxes`, whose dataclass
    :class:`~plt_optimizer.generate.jobset.JobOverlayBox` satisfies this
    protocol. ``generate`` may not import ``diagnostics`` (matplotlib is
    import-guarded and absent on the Windows 7 target), and ``diagnostics``
    has no reason to know the jobset model - the geometry contract is all
    the two sides need to share.

    Attributes:
        x: Left edge in inches (plot/assembly space).
        y: Bottom edge in inches.
        width: Box width in inches.
        height: Box height in inches.
        label: Legend text for this box.
        color: Matplotlib colour token (e.g. ``"tab:blue"``).
        style: Matplotlib dash pattern (e.g. ``"--"``, ``"-."``, ``":"``).
        line_width: Edge width in points.
    """

    @property
    def x(self) -> float: ...

    @property
    def y(self) -> float: ...

    @property
    def width(self) -> float: ...

    @property
    def height(self) -> float: ...

    @property
    def label(self) -> str: ...

    @property
    def color(self) -> str: ...

    @property
    def style(self) -> str: ...

    @property
    def line_width(self) -> float: ...


def plot_physical_strokes(
    layers: Sequence[PhysicalStrokeLayer],
    output_path: Optional[Path] = None,
    title: str = "Physical Stroke Widths",
    show_plot: bool = False,
    figure_size: Tuple[float, float] = DEFAULT_FIGURE_SIZE,
    gridlines: bool = True,
    show_axes: bool = True,
    show_title: bool = True,
    fills: Sequence[PhysicalFillLayer] = (),
    background_color: Optional[str] = None,
    overlay_boxes: Sequence[JobOverlayBoxLike] = (),
    axis_padding_inches: float = 0.0,
) -> Figure:
    """Plot toolpath strokes at their true engraved (cutter) widths.

    Every layer's cutting segments are expanded into constant-width
    polygons -- the physical ink corridor a cutter of ``width_inches``
    engraves -- and filled in the layer's ``facecolor`` (black by default),
    so each stroke measures its real cutter diameter on the inch axes at any
    zoom or export scale (unlike ``simple_mode`` centerline strokes, whose
    linewidth in points is display-only). Rapid travel, colorbar, start/end
    markers, and the summary box are omitted; the axes keep the fixed inch
    drafting grid.

    Args:
        layers: Width-tagged stroke layers to render (see
            :class:`PhysicalStrokeLayer`). Layers with no cutting geometry
            or a non-positive width contribute nothing.
        output_path: Optional path to save the figure (format inferred
            from the extension, see :func:`save_figure`).
        title: Title for the plot window/figure.
        show_plot: If True, display the figure interactively via ``plt.show()``.
            On a non-interactive backend (Agg, pdf, svg, ps) nothing can be
            displayed, so the show is skipped rather than warning.
        figure_size: Figure dimensions in inches as (width, height).
        gridlines: If True (the default), draw the major (1 in) and minor
            (0.5 in) drafting gridlines.
        show_axes: If True (the default), draw the axis chrome (inch axis
            labels, fixed inch-based ticks, frame). If False, hide all
            ticks, labels, and spines -- the clean-render mode.
        show_title: If True (the default), set ``title`` as the plot title.
        fills: Enclosed-area background fills (see
            :class:`PhysicalFillLayer`) drawn *beneath* every stroke layer --
            the colored proof previews pass the material background under the
            text ink. Fills with no polygons contribute nothing.
        background_color: Optional page/axes background color (e.g. the
            proof previews' configured grey). ``None`` (the default) keeps
            matplotlib's white figure.
        overlay_boxes: Provenance rectangles drawn over the ink, one per
            LABEL and drawn inboard of each label's own border (see
            :func:`~plt_optimizer.generate.jobset.job_overlay_boxes`), each
            with a dashed coloured edge (see
            :class:`JobOverlayBoxLike`; a jobset plate proof passes a box for
            every label on the sheet, so each label reads as belonging to a
            job, and the legend collapses to one row per job). ``()`` (the
            default) draws nothing and adds no legend - single-job proofs are
            unchanged.
        axis_padding_inches: Empty inches between the ink and each edge of the
            plot, on both axes (0.0, the default, frames the ink exactly). The
            overlay boxes and the expanded ink envelope are inside the extents,
            so they are framed by the same margin.

    Returns:
        The matplotlib Figure object.

    Raises:
        PlotterError: If plotting fails.
    """
    try:
        fig, ax = plt.subplots(figsize=figure_size)
        if background_color is not None:
            fig.patch.set_facecolor(background_color)
            ax.set_facecolor(background_color)

        rendered: List[Tuple[PhysicalStrokeLayer, List[StrokePolygon]]] = []
        for layer in layers:
            polygons = expand_cutting_polygons(layer.segments, layer.width_inches)
            if polygons:
                rendered.append((layer, polygons))

        rendered_fills = [fill for fill in fills if fill.polygons]

        if not rendered and not rendered_fills:
            ax.text(
                0.5,
                0.5,
                "No strokes to plot",
                ha="center",
                va="center",
                transform=ax.transAxes,
                fontsize=14,
            )
            return fig

        # Background fills first (z-order under the ink): each ring becomes
        # a MOVETO/LINETO subpath; the compound path's even-odd fill renders
        # interior rings as holes (``matplotlib_path`` is the explicit
        # ``matplotlib.path`` import - the root package binds it as a side
        # effect only, which pyright cannot see).
        for fill in rendered_fills:
            for polygon in fill.polygons:
                rings = (polygon.exterior, *polygon.interiors)
                path = matplotlib_path.Path.make_compound_path(
                    *(
                        matplotlib_path.Path(
                            ring,
                            [matplotlib_path.Path.MOVETO]
                            + [matplotlib_path.Path.LINETO] * (len(ring) - 1),
                        )
                        for ring in rings
                    )
                )
                ax.add_patch(
                    PathPatch(
                        path,
                        facecolor=fill.color,
                        edgecolor="none",
                        alpha=fill.alpha,
                    )
                )

        # Fill each layer's expanded polygons as true-width ink silhouettes.        # Each ring becomes a MOVETO/LINETO subpath; the compound path's
        # even-odd fill renders interior rings as holes.
        for layer, polygons in rendered:
            for polygon in polygons:
                rings = (polygon.exterior, *polygon.interiors)
                path = matplotlib_path.Path.make_compound_path(
                    *(
                        matplotlib_path.Path(
                            ring,
                            [matplotlib_path.Path.MOVETO]
                            + [matplotlib_path.Path.LINETO] * (len(ring) - 1),
                        )
                        for ring in rings
                    )
                )
                ax.add_patch(
                    PathPatch(
                        path,
                        facecolor=layer.facecolor,
                        edgecolor="none",
                        alpha=layer.alpha,
                    )
                )

        # Axis limits from the polygon bounds (the ink envelope, half the
        # cutter width wider than the centerlines) with the configured padding,
        # y inverted to the device convention (+y down) like plot_plt_document.
        all_x: List[float] = []
        all_y: List[float] = []
        for _, polygons in rendered:
            min_x, min_y, max_x, max_y = _polygon_exterior_bounds(polygons)
            all_x.extend([min_x, max_x])
            all_y.extend([min_y, max_y])
        for fill in rendered_fills:
            min_x, min_y, max_x, max_y = _polygon_exterior_bounds(list(fill.polygons))
            all_x.extend([min_x, max_x])
            all_y.extend([min_y, max_y])
        for box in overlay_boxes:
            all_x.extend([box.x, box.x + box.width])
            all_y.extend([box.y, box.y + box.height])
        x_min, x_max = min(all_x), max(all_x)
        y_min, y_max = min(all_y), max(all_y)
        padding_x = _axis_padding(x_min, x_max, axis_padding_inches)
        padding_y = _axis_padding(y_min, y_max, axis_padding_inches)
        ax.set_xlim(x_min - padding_x, x_max + padding_x)
        ax.set_ylim(y_max + padding_y, y_min - padding_y)

        if show_title:
            set_title_fitted(ax, fig, title)
        if show_axes:
            ax.set_xlabel("Width (inches)")
            ax.set_ylabel("Height (inches)")
            _apply_inch_tick_layout(ax)
        else:
            ax.get_xaxis().set_visible(False)
            ax.get_yaxis().set_visible(False)
            for spine in ax.spines.values():
                spine.set_visible(False)
        if gridlines:
            ax.grid(True, alpha=0.3)
            ax.grid(which="minor", alpha=0.15)

        ax.set_aspect("equal", adjustable="box")

        # Per-job provenance overlay: a dashed coloured rectangle per LABEL
        # (boxes repeat a job's colour across its own labels), above the ink,
        # with one legend row per job. Drawn before the layout pass so the
        # legend claims its own space.
        if overlay_boxes:
            proxies = []
            keyed: set[str] = set()
            for box in overlay_boxes:
                ax.add_patch(
                    Rectangle(
                        (box.x, box.y),
                        box.width,
                        box.height,
                        fill=False,
                        linestyle=box.style,
                        edgecolor=box.color,
                        linewidth=box.line_width,
                        zorder=6,
                    )
                )
                # One legend row per job: the boxes are per-label, so a job
                # with a dozen labels on the sheet would otherwise print its
                # colour a dozen times.
                if box.label in keyed:
                    continue
                keyed.add(box.label)
                proxies.append(
                    Line2D(
                        [],
                        [],
                        color=box.color,
                        # A named dash pattern (see JOB_LEGEND_STYLES); the
                        # cast is for the stub's Literal union, not a runtime
                        # claim - matplotlib accepts the string verbatim.
                        linestyle=cast(Any, box.style),
                        label=box.label,
                    )
                )
            ax.legend(handles=proxies, loc="upper right", fontsize="small", framealpha=0.9)

        plt.tight_layout()

        if output_path is not None:
            save_figure(fig, output_path)

        if show_plot:
            _show_figure(fig)

        return fig

    except Exception as e:
        raise PlotterError(f"Plotting failed: {e}") from e


def save_figure(fig: Figure, path: Path) -> None:
    """Save a matplotlib figure to file.

    Args:
        fig: The figure to save.
        path: Destination path. Format inferred from extension (.png, .pdf,
            .svg/.svgz, .jpg/.jpeg).

    Raises:
        PlotterError: If saving fails.
    """
    try:
        # On Windows, paths like "/nonexistent/..." are silently converted to
        # drive-relative paths (e.g. "\nonexistent\...") which can cause
        # mkdir to succeed when it should fail. Detect this case and raise
        # an error before attempting to save.
        path_str = str(path)
        looks_rooted = path_str.startswith("/") or path_str.startswith("\\")
        is_truly_absolute = path.is_absolute()
        if looks_rooted and not is_truly_absolute:
            # The path looks absolute but isn't truly absolute on this platform.
            if not path.parent.exists():
                raise OSError(
                    f"Cannot save figure to '{path}': "
                    f"parent directory '{path.parent}' does not exist "
                    f"and the path is not absolute on this platform."
                )

        # Ensure parent directory exists
        path.parent.mkdir(parents=True, exist_ok=True)

        # Infer format from extension
        ext = path.suffix.lower()
        if ext == ".pdf":
            fig.savefig(path, format="pdf", bbox_inches="tight")
        elif ext in (".svg", ".svgz"):
            fig.savefig(path, format="svg", bbox_inches="tight")
        elif ext in (".jpg", ".jpeg"):
            # JPEG has no alpha channel: flatten onto white so the raster is
            # never a black-filled surprise on dark-mode viewers.
            fig.savefig(
                path,
                format="jpg",
                dpi=300,
                facecolor="white",
                bbox_inches="tight",
                pil_kwargs={"quality": 92},
            )
        else:
            # Default to PNG with high DPI
            fig.savefig(path, format="png", dpi=150, bbox_inches="tight")

    except Exception as e:
        raise PlotterError(f"Failed to save figure: {e}") from e


def tight_content_box(
    fig: Figure,
    dpi: int = RASTER_DPI,
    *,
    pad_px: int = 8,
) -> Optional[transforms.BboxBase]:
    """Return the pixels of the figure's drawn content, at export ``dpi``.

    Matplotlib returns the tight bounding box (title, axis labels, ticks, legend,
    ink -- never a pixel of drawn content is left out) in **figure units** on
    3.8+, wrapped in a ``TransformedBbox``: treating the raw numbers as display
    pixels yields a box 100x too small, which collapses a cropped panel to a ~30
    px thumbnail. The figure's own unit->inch transform is therefore applied
    explicitly, then scaled by ``dpi / fig.dpi`` because the canvas is at the
    figure's screen dpi when measured and the box crops a raster drawn at the
    export dpi. The box is inflated 1 % and by ``pad_px`` so sub-pixel rounding
    at the export dpi can never clip drawn content.

    A canvas-less figure (built with ``Figure()`` directly) and a vector-only
    backend (``pdf``, ``svg``) have no raster renderer to measure with, so an Agg
    canvas is attached for the measurement: the warning against replacing a
    canvas is about live GUI figures (Cocoa aborts), and every interactive
    backend matplotlib ships derives from Agg and never reaches this path.

    Args:
        fig: The rendered figure.
        dpi: Dots per inch of the raster the box will crop.
        pad_px: Pixels of margin added on every side of the tight box.

    Returns:
        The content box in the raster's pixel space (bottom-up origin), or
        ``None`` when the figure has no drawable content (a plotting stub).

    Raises:
        PlotterError: If measuring fails.
    """
    try:
        tight_inches = tight_figure_box(fig, dpi, pad_px=pad_px)
        if tight_inches is None:
            return None
        # One measurement, two views: the box is in inches, and pixels are
        # inches * the export dpi. Scaling by ``fig.dpi`` (the old route through
        # ``fig.dpi_scale_trans``) ties the crop to the display's device pixel
        # ratio; ``Bbox.expanded`` is out of the question here because it grows a
        # box by an ABSOLUTE amount, not a factor.
        scale = transforms.Affine2D().scale(float(dpi))
        return tight_inches.transformed(scale)
    except Exception as e:
        raise PlotterError(f"Measuring the figure's content box failed: {e}") from e


def tight_figure_box(
    fig: Figure,
    dpi: int = RASTER_DPI,
    *,
    pad_px: float = 8.0,
) -> Optional[transforms.Bbox]:
    """The figure's drawn-content box in **inches**, for an export at ``dpi``.

    This is the canvas-independent half of the panel crop, and the box
    :func:`figure_to_image_tight` exports with. It is deliberately expressed in
    inches and never reads :meth:`Figure.get_dpi`:
    ``_set_device_pixel_ratio`` rewrites ``figure.dpi`` to ``ratio * dpi`` and a
    High-DPI canvas re-applies that from inside its own ``draw()``, so any box
    derived through ``figure.dpi`` moves with the display - measured, a box
    derived that way shrank the whole CES proof sheet by 1.464x (6415x2648 ->
    4378x1809) once the canvas stamped ``figure.dpi = 2 * dpi``.

    The tight box itself is measured with a renderer built at ``dpi`` (text
    metrics move by a few pixels with the renderer's dpi), and ``pad_px`` is
    padding *at that dpi*, so :func:`tight_content_box` is exactly this box
    scaled by ``dpi`` and the two views of one measurement cannot drift.

    Args:
        fig: The rendered figure.
        dpi: Dots per inch of the export this box crops/pads; sets the padding
            and the measuring renderer, not the returned units.
        pad_px: Pixels of margin added on every side, measured at ``dpi``.

    Returns:
        The content box in inches (bottom-up origin), or ``None`` when the
        figure has no drawable content (a plotting stub).

    Raises:
        PlotterError: If measuring fails.
    """
    try:
        canvas: Any = fig.canvas
        if not hasattr(canvas, "get_renderer"):
            from matplotlib.backends.backend_agg import FigureCanvasAgg

            canvas = FigureCanvasAgg(fig)
        canvas.draw()
        # The renderer factory builds from ``fig.dpi``, so the dpi is stamped
        # for the measurement and restored - the figure's own dpi is the
        # caller's business (their on-screen size), never this function's.
        #
        # ``get_tightbbox`` is documented to return the box **in inches** and
        # does exactly that on matplotlib 3.11; it must NOT be pushed through
        # ``fig.dpi_scale_trans`` (an ``Affine2D().scale(fig.dpi)``) as the
        # pixel-space view below does - stamping ``fig.dpi = dpi`` a few lines
        # above turns that transform into a ``dpi``x inflation, which is how a
        # 6x2in panel's box became ``Bbox(23, 22.5, 877.5, 277.5)``.
        screen_dpi = fig.get_dpi()
        fig.set_dpi(dpi)
        try:
            renderer = canvas.get_renderer()
            tight_inches = fig.get_tightbbox(renderer)
        finally:
            fig.set_dpi(screen_dpi)
        x0, y0 = float(tight_inches.x0), float(tight_inches.y0)
        x1, y1 = float(tight_inches.x1), float(tight_inches.y1)
        if x1 <= x0 or y1 <= y0:
            return None
        grow = (min(x1 - x0, y1 - y0) * 0.01 + max(0.0, pad_px)) / max(1, int(dpi))
        return transforms.Bbox([[x0 - grow, y0 - grow], [x1 + grow, y1 + grow]])
    except Exception as e:
        raise PlotterError(f"Measuring the figure's content box failed: {e}") from e


@contextmanager
def _pinned_pixel_ratio(canvas: Any, ratio: float = 1.0) -> Iterator[Any]:
    """Temporarily force a canvas's device pixel ratio, restoring it afterwards.

    Assigns the private attribute instead of calling
    ``_set_device_pixel_ratio``, which is what matplotlib's own rasteriser does
    (``FigureCanvasBase.print_figure`` wraps the render in
    ``cbook._setattr_cm(canvas, _device_pixel_ratio=1)``). The setter treats a
    ratio change as a display change: it rescales ``figure.dpi`` **and** asks
    the backend to resize/repaint, and on the Cocoa backend that resize aborts
    the process for an offscreen figure. A no-op on canvases without the
    attribute, so the raster path never depends on it.

    Args:
        canvas: The figure's canvas.
        ratio: Ratio to pin it at for the duration of the block.

    Yields:
        The same canvas, at the pinned ratio.
    """
    if not hasattr(canvas, "_device_pixel_ratio"):
        yield canvas
        return
    previous = canvas._device_pixel_ratio  # noqa: SLF001
    canvas._device_pixel_ratio = ratio  # noqa: SLF001
    try:
        yield canvas
    finally:
        canvas._device_pixel_ratio = previous  # noqa: SLF001


def _canvas_pixels(canvas: Any, width: int, height: int) -> Optional[bytes]:
    """Read a canvas's pixel buffer as ``width`` x ``height`` RGBA bytes.

    ``buffer_rgba()`` hands back a memoryview of 2, 3 or 4 bytes per pixel
    (RGBA, RGB, and the palette/GREY variants); the sizes are compared in bytes
    so a canvas that rasterises at a different scale is detected instead of
    being silently truncated - ``Image.frombytes`` accepts a buffer that is
    *longer* than the size it was given and keeps the leading pixels, which is
    exactly how a High-DPI raster turns into a zoom of its own top-left corner.

    Args:
        canvas: A canvas carrying the Agg raster API.
        width: Expected raster width in pixels.
        height: Expected raster height in pixels.

    Returns:
        The raw RGBA bytes, or ``None`` when the buffer's length matches no
        interpretation of that size (the caller falls back to a PNG render).
    """
    buffer = bytes(canvas.buffer_rgba())
    for stride in (4, 3, 2):
        if len(buffer) == width * height * stride:
            return (
                buffer
                if stride == 4
                else Image.frombytes("RGB", (width, height), buffer).tobytes("raw", "RGBA")
            )
    return None


def _measured_dpi(image: Image.Image, fig: Figure) -> tuple[float, float]:
    """The resolution space ``image`` occupies for ``fig``, as ``(x, y)`` dpi.

    Args:
        image: A rasterisation of ``fig``.
        fig: The figure ``image`` was rasterised from.

    Returns:
        Pixels per inch along each axis. Zero when the figure has no size.
    """
    size_in = fig.get_size_inches()
    if size_in[0] <= 0 or size_in[1] <= 0:
        return 0.0, 0.0
    return image.width / float(size_in[0]), image.height / float(size_in[1])


def figure_to_image(fig: Figure, dpi: int = RASTER_DPI, *, crop_tight: bool = False) -> Image.Image:
    """Rasterize a figure into an in-memory RGBA PIL image.

    The figure is drawn on **its own** canvas whenever that canvas can produce
    pixels: every interactive backend matplotlib ships (``macosx``, ``TkAgg``,
    ``QtAgg``, ``WXAgg``, the inline backends) derives from ``Agg`` and
    therefore carries the ``buffer_rgba`` raster API, so the headless render
    path works on a developer's GUI machine exactly as it does on the Windows
    plotter PC (where the module forces ``Agg``). Attaching a *second* canvas
    is deliberately avoided: replacing the canvas of a live GUI figure
    aborts the process on the Cocoa backend. A canvas with no pixel buffer (a
    vector-only backend such as ``pdf``/``svg``) falls back to an in-memory
    PNG round-trip, which every backend can write.

    The raster is rendered at the export ``dpi``, independent of the figure's
    screen dpi **and** of the display's device pixel ratio, and the figure's own
    dpi is restored afterwards, so the caller's on-screen size is untouched. A
    High-DPI canvas (Cocoa on macOS, GTK/Qt under a compositor; Windows is
    normally ratio 1) rasterises at ``dpi * ratio`` physical pixels while
    ``get_width_height()`` keeps reporting *logical* ones, so the buffer is read
    at its physical size and then normalised to the ``fig.get_size_inches() *
    dpi`` raster promised here - reading it at the reported size consumes the
    first ``1 / ratio**2`` of the buffer and turns the image into a ``ratio``x
    zoom of its own top-left corner, and a content box measured at the requested
    dpi then cuts that zoom. This is the rasterizer behind the generate
    pipeline's composite proof sheet (see
    :mod:`plt_optimizer.generate.proof_composite`), which crops with
    ``crop_tight=True`` so a panel's aspect ratio is the plate's, not the
    16:9 canvas the proofs are drawn on; panel and box must therefore live in one
    resolution space, and the contract is pinned by
    ``tests/test_proof_composite.py::TestPanelResolutionSpace``.

    Args:
        fig: The figure to rasterize.
        dpi: Raster resolution in dots per inch, so the image measures
            ``fig.get_size_inches() * dpi`` pixels.
        crop_tight: Crop the raster to :func:`tight_content_box`, i.e. to the
            drawn content, so the image's aspect ratio is the aspect ratio of
            what was drawn instead of the figure's canvas. A figure with no
            drawn content is returned uncropped.

    Returns:
        The rendered image in RGBA mode.

    Raises:
        PlotterError: If rasterizing fails.
    """
    try:
        # matplotlib ships no signatures for the canvas raster API, so the
        # strict-mode `no-untyped-call` gate rejects a typed binding; calling
        # through Any keeps the gate quiet (root §1).
        canvas: Any = fig.canvas
        if hasattr(canvas, "buffer_rgba"):
            screen_dpi = fig.get_dpi()
            with _pinned_pixel_ratio(canvas):
                fig.set_dpi(dpi)
                try:
                    canvas.draw()
                    # The Agg buffer is PHYSICAL pixels; ``get_width_height()``
                    # returns LOGICAL ones (``int(bbox.max / device_pixel_ratio)``),
                    # so the physical accessor is the only size that matches the
                    # buffer. Pinned at ratio 1 the two coincide.
                    width, height = canvas.get_width_height(physical=True)
                    pixels = _canvas_pixels(canvas, width, height)
                    if pixels is None:
                        return _png_raster(fig, dpi=dpi, crop_tight=crop_tight)
                    image = Image.frombytes("RGBA", (width, height), pixels)
                finally:
                    fig.set_dpi(screen_dpi)
            # Normalise to the raster promised above. A canvas that re-asserts
            # the OS ratio inside ``draw()`` (Cocoa does, on every draw) defeats
            # the pin, and leaving ``ratio``x pixels in place makes the
            # ``-i``/``-S`` caps that are tuned around ``proof_panel_dpi``
            # resample the plate artwork away at the sheet stage.
            size_in = fig.get_size_inches()
            target_w = float(size_in[0]) * dpi
            target_h = float(size_in[1]) * dpi
            wanted = (max(1, int(round(target_w))), max(1, int(round(target_h))))
            # A canvas truncates ``size_inches * dpi`` to a whole pixel, so a
            # sub-pixel difference IS that rounding, not a resolution change.
            # Resampling it would blur the panel and break byte-identity with
            # the ratio-1 output the Windows/PyInstaller build has always
            # produced (pinned by the pre-fix/fixed render battery).
            if abs(image.width - target_w) > 1.0 or abs(image.height - target_h) > 1.0:
                logger.debug(
                    "plotter: canvas rasterised %dx%d at %d dpi (device pixel ratio %s); "
                    "resampling to the requested %dx%d",
                    image.width,
                    image.height,
                    dpi,
                    getattr(canvas, "device_pixel_ratio", "?"),
                    wanted[0],
                    wanted[1],
                )
                image = image.resize(wanted, Image.Resampling.LANCZOS)
            return _crop_to_content(fig, image, dpi=dpi) if crop_tight else image

        # Vector-only canvas: rasterize through an in-memory PNG.
        return _png_raster(fig, dpi=dpi, crop_tight=crop_tight)
    except Exception as e:
        raise PlotterError(f"Rasterizing figure failed: {e}") from e


def figure_to_image_tight(
    fig: Figure,
    dpi: int = RASTER_DPI,
    *,
    facecolor: str = "#FFFFFF",
) -> Image.Image:
    """Rasterize a figure's drawn content through matplotlib's **export path**.

    This is how the generate pipeline renders a proof panel. It uses the same
    machinery that already produces the pipeline's correct plate PDFs -
    :meth:`~matplotlib.backend_bases.FigureBase.print_figure` with an explicit
    ``bbox_inches`` - which pins the device pixel ratio to 1 and renders into a
    fresh ``RendererAgg`` sized by that box. It therefore cannot inherit the
    canvas's display state, unlike :func:`figure_to_image`, whose result is read
    out of the live canvas's pixel buffer.

    Two measured traps shape this function:

    * **A buffer's byte count cannot identify the raster.** ``w * h * 4`` equals
      ``h * w * 4``, so a transposed decode is silent - the size comes from the
      requested box, and matplotlib floors it (``int(bbox.width * dpi)``), so we
      floor identically instead of rounding.
    * **A box derived through ``figure.dpi`` is not canvas-proof.** A High-DPI
      canvas rewrites ``figure.dpi`` from inside ``draw()``; a box built that way
      shrank a whole CES proof sheet by 1.464x. :func:`tight_figure_box` is in
      inches and never reads it.

    A canvas that cannot serve the raw export (a vector-only backend) falls back
    to an in-memory PNG at the same box, which is byte-equivalent on the Agg
    path.

    Args:
        fig: The figure to rasterize.
        dpi: Raster resolution in dots per inch for the exported box.
        facecolor: Background the content is composited onto; the proof sheet
            wants white, matching the plate PDFs.

    Returns:
        The exported content as an RGB image.

    Raises:
        PlotterError: If the export fails.
    """
    try:
        box = tight_figure_box(fig, dpi)
        if box is None:
            # Nothing measurable: export the whole canvas rather than fail a job
            # over a figure with no drawn content.
            width_in, height_in = fig.get_size_inches()
            box = transforms.Bbox([[0.0, 0.0], [max(width_in, 1e-3), max(height_in, 1e-3)]])
        # print_figure sizes the raster with int(bbox.width * dpi) - floored, not
        # rounded - and Image.frombytes accepts any w/h whose product matches the
        # buffer, so the box is the only trustworthy source of the shape.
        width = max(1, int(box.width * dpi))
        height = max(1, int(box.height * dpi))

        payload = io.BytesIO()
        # ``backend="agg"``: matplotlib builds a private ``FigureCanvasAgg``,
        # pins its device pixel ratio to 1 and stamps ``figure.dpi`` for the
        # duration of the export (``print_figure`` in backend_bases.py). The
        # exported SIZE is correct with or without it - measured, with
        # ``bbox_inches`` the raster is sized from the dpi argument, and a canvas
        # that leaves ``figure.dpi`` doubled after a draw does not change it
        # (that was a probe artifact, not production behaviour). It is passed
        # for what happens on the way there: without it the export draws on the
        # figure's live canvas, so on a Retina display the content is rasterised
        # at ``dpi * ratio`` and then resampled down by ``print_figure``'s final
        # resize, and a window-system canvas can be resized mid-export. Drawing
        # on our own ratio-1 canvas skips both, and the proof sheet never
        # touches the display.
        fig.savefig(
            payload,
            format="raw",
            dpi=dpi,
            facecolor=facecolor,
            bbox_inches=box,
            backend="agg",
        )
        payload.seek(0)
        data = payload.getvalue()
        if len(data) != width * height * 4:
            logger.warning(
                "plotter: raw export returned %d bytes, expected %d for %dx%d at %d dpi; "
                "using the PNG export instead",
                len(data),
                width * height * 4,
                width,
                height,
                dpi,
            )
            return _png_raster(fig, dpi=dpi, crop_tight=False, bbox_inches=box).convert("RGB")

        image = Image.frombytes("RGBA", (width, height), data)
        if facecolor and facecolor != "none":
            # Composite over the requested background: the raw buffer carries
            # alpha, and the collage/JPEG stage downstream wants opaque RGB.
            background = Image.new("RGBA", image.size, facecolor)
            image = Image.alpha_composite(background, image)
        return image.convert("RGB")
    except Exception as e:
        raise PlotterError(f"Rasterizing figure failed: {e}") from e


def _png_raster(
    fig: Figure,
    *,
    dpi: int,
    crop_tight: bool,
    bbox_inches: Optional[transforms.BboxBase] = None,
) -> Image.Image:
    """Rasterize ``fig`` through an in-memory PNG (vector-only canvases).

    ``FigureCanvasBase.print_figure`` pins the device pixel ratio to 1 for its
    own saves, so this path already yields ``dpi`` pixels per inch.

    Args:
        fig: The figure to rasterize.
        dpi: Raster resolution in dots per inch.
        crop_tight: Crop to :func:`tight_content_box`.
        bbox_inches: Export box in inches, passed straight to ``savefig``; when
            given it replaces ``crop_tight`` (the box is already the content).

    Returns:
        The rendered image in RGBA mode.
    """
    buffer = io.BytesIO()
    if bbox_inches is not None:
        fig.savefig(buffer, format="png", dpi=dpi, bbox_inches=bbox_inches, backend="agg")
    else:
        fig.savefig(buffer, format="png", dpi=dpi, backend="agg")
    buffer.seek(0)
    image = Image.open(buffer).convert("RGBA")
    if bbox_inches is not None:
        return image
    return _crop_to_content(fig, image, dpi=dpi) if crop_tight else image


def _crop_to_content(fig: Figure, image: Image.Image, *, dpi: int) -> Image.Image:
    """Crop ``image`` to the figure's drawn content box.

    The box is measured in the raster's own resolution space: :func:
    `tight_content_box` rescales the tight box by ``dpi / fig.get_dpi()``, which
    is only valid when ``fig.get_dpi()`` is the dpi ``image`` was made at, so the
    raster's implied dpi is checked against ``dpi`` and the box is re-measured
    from a renderer built at the raster's own dpi whenever they disagree.

    Args:
        fig: The figure ``image`` was rasterized from.
        image: The full-canvas raster.
        dpi: The dpi ``image`` was rendered at (the dpi the content box is
            measured at, so pixels and box agree).

    Returns:
        The cropped image, or ``image`` itself when the figure has no content
        box or the box is degenerate.
    """
    box = tight_content_box(fig, dpi)
    dpi_x, dpi_y = _measured_dpi(image, fig)
    if (
        box is not None
        and dpi > 0
        and (abs(dpi_x - dpi) > 0.005 * dpi or abs(dpi_y - dpi) > 0.005 * dpi)
    ):
        measured = max(1, int(round(min(dpi_x, dpi_y))))
        logger.warning(
            "plotter: raster came back at %.1fx%.1f dpi, not the requested %d dpi; "
            "measuring the content box at %d dpi so the crop cannot zoom the content",
            dpi_x,
            dpi_y,
            dpi,
            measured,
        )
        box = tight_content_box(fig, measured)
    if box is None:
        return image
    # Display coordinates have their origin at the canvas' BOTTOM left; PIL
    # boxes measure from the top, so the y edges swap (and the box is flipped).
    left = max(0, int(math.floor(box.x0)))
    right = min(image.width, int(math.ceil(box.x1)))
    bottom = max(0, int(math.floor(box.y0)))
    top = min(image.height, int(math.ceil(box.y1)))
    if right - left < 2 or top - bottom < 2:
        return image
    return image.crop((left, image.height - top, right, image.height - bottom))


def close_figure(fig: Figure) -> None:
    """Release a figure the caller is finished with.

    The generate pipeline renders one proof per plate (and, for a jobset, one
    per plate per job) inside a single process, and the pyplot state machine
    keeps every figure it created alive, so a proof loop that never closes its
    figures holds a whole jobset's worth of renders in RAM.

    Args:
        fig: The figure to dispose of. A figure pyplot no longer knows about is
            ignored.
    """
    plt.close(fig)


def create_path_diagram(
    coordinates: Sequence[Coordinate],
    cutting_mask: Sequence[bool],
    output_path: Optional[Path] = None,
    title: str = "Toolpath Diagram",
) -> Figure:
    """Create a simple path diagram without full document parsing.

    This is a convenience function for quickly visualizing coordinate sequences
    without building a complete PLTDocument.

    Args:
        coordinates: Sequence of (x, y) coordinates.
        cutting_mask: Boolean sequence indicating if each segment is cutting.
        output_path: Optional path to save the figure.
        title: Title for the plot.

    Returns:
        The matplotlib Figure object.
    """
    if len(coordinates) < 2:
        raise PlotterError("Need at least 2 coordinates to plot")

    if len(cutting_mask) != len(coordinates) - 1:
        raise PlotterError(
            f"cutting_mask length ({len(cutting_mask)}) must match "
            f"coordinates length ({len(coordinates)}) minus 1"
        )

    fig, ax = plt.subplots(figsize=DEFAULT_FIGURE_SIZE)

    # Extract x, y for all points
    xs = [c.x for c in coordinates]
    ys = [c.y for c in coordinates]

    # Calculate cumulative distances
    cum_dist = [0.0]
    total = 0.0
    for i in range(1, len(coordinates)):
        dx = coordinates[i].x - coordinates[i - 1].x
        dy = coordinates[i].y - coordinates[i - 1].y
        total += (dx * dx + dy * dy) ** 0.5
        cum_dist.append(total)

    # Normalize for coloring
    max_d = cum_dist[-1] if cum_dist else 1.0
    norm_dist = [d / max_d if max_d > 0 else 0.0 for d in cum_dist]

    # Plot each segment
    cmap = plt.colormaps["plasma"]

    for i in range(len(coordinates) - 1):
        color_val = (norm_dist[i] + norm_dist[i + 1]) / 2
        is_cutting = cutting_mask[i]

        line_style = "-" if is_cutting else "--"
        color = cmap(color_val) if is_cutting else "lightgray"

        ax.plot(
            [coordinates[i].x, coordinates[i + 1].x],
            [coordinates[i].y, coordinates[i + 1].y],
            color=color,
            linewidth=2 if is_cutting else 1,
            linestyle=line_style,
            alpha=0.9 if is_cutting else 0.5,
        )

    # Mark start/end
    ax.plot(xs[0], ys[0], "go", markersize=12, zorder=10, label="Start")
    ax.plot(xs[-1], ys[-1], "rs", markersize=12, zorder=10, label="End")

    ax.set_xlabel("Width (inches)")
    ax.set_ylabel("Height (inches)")
    set_title_fitted(ax, fig, title)
    # Fixed drafting grid: major ticks/gridlines every inch, minor every 0.5in
    _apply_inch_tick_layout(ax)
    ax.legend()
    ax.grid(True, alpha=0.3)
    ax.grid(which="minor", alpha=0.15)
    ax.set_aspect("equal", adjustable="box")

    plt.tight_layout()

    if output_path is not None:
        save_figure(fig, output_path)

    return fig
