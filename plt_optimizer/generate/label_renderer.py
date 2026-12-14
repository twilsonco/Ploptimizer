"""Independent label rendering engine.

Renders individual labels to HPGL/PLT format with measured bounds.
Each label is rendered in isolation at local coordinates (0, 0), exported
with full postprocessing, and then bounds are extracted for packing.

This module eliminates the need for complex coordinate transformations
and postprocessing that was causing edge cases (e.g., label 3 centering bug).
"""

from __future__ import annotations

import logging
import math
import re
import tempfile
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import numpy as np
import vpype as vp

from plt_optimizer.core.units import HPGL_UNITS_PER_INCH, inches_to_units, units_to_inches
from plt_optimizer.generate.arc_fit import (
    ARC_FIT_DEV_TOL_INCHES,
    BORDER_ARC_FIT_MAX_ARCS,
    EllipseArc,
    FittedSegment,
    SuperellipseArc,
    fit_ellipse_arc,
    fit_superellipse_arc,
)
from plt_optimizer.generate.collision.balance import (
    BalanceCircle,
    BalanceGeometry,
    balance_shift,
    top_and_bottom_line_ink,
)
from plt_optimizer.generate.collision.detection import (
    LabelRenderError,
    collision_line_desc,
    detect_text_hole_collisions,
    flush_siblings_to_switched_edge,
    format_unresolvable_collision,
    log_collisions,
    resolve_via_compression,
    resolve_via_edge_margin,
    resolve_via_margin_adjustment,
    resolve_via_spacing_reduction,
    resolve_via_spacing_spread,
    resolve_via_vertical_shift,
    switch_edge_aligned_to_center,
)
from plt_optimizer.generate.collision.holes import hole_escape_axes, render_holes_hpgl
from plt_optimizer.generate.collision.shapes import (
    rounded_rect_corner,
    uses_ellipse_boundary,
)
from plt_optimizer.generate.collision.spacing_policy import select_spacing_policy
from plt_optimizer.generate.descender_adjust import (
    DescenderFix,
    GlyphBox,
    GlyphGap,
    apply_ramp,
    colliding_partners,
    measure_glyph_gaps,
    merge_ramps,
    ramp_for,
    ramp_for_measured,
    ramp_ink,
    ramps_changed,
    recip_ink,
    reciprocal_scale_y,
    required_gap,
    worst_glyph_deficit,
)
from plt_optimizer.generate.font_registry import (
    FontNotFoundError,
    FontRef,
    plt_font_is_symbol,
    resolve_font,
)
from plt_optimizer.generate.ftext_renderer import (
    FtextRenderError,
    glyph_groups_for_line,
    render_text_line_ftext,
    render_text_line_ftext_with_words,
)
from plt_optimizer.generate.geometry import (
    Ink,
    InkGrid,
    Point,
    Polyline,
    arc_swept_bounds,
    ink_gap,
    ink_grid_for,
)
from plt_optimizer.generate.markup import (
    TOOLPATH_MARKER,
    UNSET_SPACE_FRACTION,
    Run,
    serialize_runs,
    split_brackets,
)
from plt_optimizer.generate.plt_font_renderer import (
    PltFontRenderError,
    render_text_line_plt_font,
    render_text_line_plt_font_with_glyphs,
    render_text_line_plt_font_with_words,
)
from plt_optimizer.generate.resolution import (
    ResolvedLabel,
    ResolvedTextLine,
    RoundedRectCorner,
    baseline_block_height,
    baseline_offsets,
    compute_horizontal_offset,
    compute_horizontal_scale,
    fit_baseline_spacing_to_margins,
    fit_line_spacing_to_margins,
    glyph_render_plan,
    inline_pitch_charges,
    rounded_rect_content_inset,
    scale_cutter_ladder,
)
from plt_optimizer.generate.text_geometry import (
    ARC_FLATTEN_CHORD_TOL_INCHES,
    ArcSeg,
    LineSeg,
    Stroke,
    TextBlock,
    TextSegment,
    block_from_linecollection,
)
from plt_optimizer.generate.tool_options import ToolPenKey
from plt_optimizer.generate.underline import runs_from_flags, underline_segments

logger = logging.getLogger(__name__)

# Layer assignments (pen 2/3 must match vectorize.py structural pens)
LAYER_TEXT: int = 1
LAYER_BOUNDARY: int = 2
LAYER_HOLES: int = 3


# PLT document framing (EngraveLab reference parity). The header is
# ``IN;PA;`` -- tool option headers (VS/ZO/...) are inserted after ``IN;``
# by ``tool_options.prepend_tool_option_headers``, so the header always
# terminates with ``PA;`` before geometry starts. The footer is the bare
# pen-deselect ``SP;`` (no DF/PS0, no SP0 reset, no trailing IN, no ``%``).
# In-memory content is a compact one-line stream; the per-cutter write sites
# (``vectorize._write_plt``) reflow it to the reference tool's layout -- one
# command per line, a bare ``PD;``/``PU;`` glued to its arc, CRLF terminators,
# single trailing newline -- via ``core.hpgl_lines.format_hpgl_lines``.
PLT_HEADER: str = "IN;PA;"
PLT_FOOTER: str = "SP;"


# Iteration cap for the descending-character relief loop. Each pass is
# monotone (every glyph ramp grows, every spacing grows), so the loop
# converges well inside this; the cap is a guard against float noise
# oscillating around the convergence tolerance.
_DESCENDER_MAX_PASSES: int = 8

# Gap comparison tolerance for the relief's abort gate: a gap exactly equal to
# the required clearance is safe (tangency). AGENTS.md forbids ``==`` on floats.
# 1e-6in is the emission floor (a thousandth of a plotter unit): the true 2D
# ink distance grows sub-linearly with the vertical spacing (a diagonal pair
# gains less than the spacing it grows by), so the fixpoint's finite passes
# leave a sub-plotter-unit residual that must never abort the job.
_DESCENDER_GAP_TOLERANCE: float = 1e-6

# Reporting radius for the relief's final gap_after measurement: the InkGrid
# cell (and therefore the cheap measurement radius) is at least this, so
# reported gaps never print as ``inf`` for glyphs that merely sit far apart.
_GAP_REPORT_RADIUS: float = 0.25

# Emission floor for the relief's ink model, in inches: half a plotter unit
# (coordinates emit as integer units, 1 inch = ``HPGL_UNITS_PER_INCH``). Glyph
# ink below this depth does not exist in the emitted PLT, so the relief must
# not treat it as a descender -- a sub-unit sliver is font-data noise, and
# chasing it relieves glyphs that do not descend and aborts the job on sub-unit
# deficits. Real descenders are two orders of magnitude deeper.
_INK_EMISSION_FLOOR: float = 0.5 / HPGL_UNITS_PER_INCH

# Sentinel glyph index for the bottom border's virtual glyph box (the border
# is not a rendered character, so it never collides with a real glyph index).
_BORDER_GLYPH_INDEX: int = -1

# Shortfall tolerance for the bottom-border report, in inches: one plotter
# unit. The border ramp converges asymptotically (relieving a glyph shrinks
# the block's bottom extent, which re-centres the block DOWNWARD and undoes
# part of the relief, so each pass closes only part of the deficit), leaving a
# sub-plotter-unit residual. Emitted coordinates are integer plotter units, so
# a shortfall that small is not a collision in the engraved output and must not
# be reported.
_BORDER_SHORTFALL_TOLERANCE: float = 2 * _INK_EMISSION_FLOOR

# Bisection granularity for the relief's spacing growth (the stacked block
# height is non-decreasing in the spacings, so the admissible growth factor is
# found by bisection -- the same shape as ``fit_baseline_spacing_to_margins``).
_SPACING_GROWTH_MAX_ITERATIONS: int = 100
_SPACING_GROWTH_TOLERANCE: float = 1e-9

# Doubling steps used to bracket the spacing growth that clears a gap's ink
# distance (the growth a laterally-offset pair needs is bounded by the
# required clearance, so a handful of doublings always reach it).
_SPACING_GROWTH_MAX_DOUBLINGS: int = 40


class _LineEntry(NamedTuple):
    """A rendered text line's collision/compression-relevant record.

    Attributes:
        line_index: Index of the line in ``ResolvedLabel.content``.
        line_text: The line's text (for collision reports).
        bounds: ``(x_min, y_min, x_max, y_max)`` in label-local coordinates.
        compression_scale: Effective horizontal scale applied to the line,
            i.e. the collision-avoidance scale multiplied by the
            margin-overflow scale (both ``1.0`` when untouched). ``1.0``
            means the line rendered at its natural width; values below
            report how far the emitted geometry was squeezed.
        line_spacing: Effective vertical gap *below* this line, in inches
            (the render-time, margin-clamped spacing actually used for
            stacking). ``None`` on the last renderable line, which has no
            gap after it.
        stroke_layers: The engraving ``(cutter diameter, color)`` layer of
            every stroke of this
            line, in stroke order (see :func:`_stroke_layer_map`). The
            per-layer pen split groups strokes by this array, so a ``<b>``
            bold run and each ``<scale:N>`` run land on their own tool's pen
            and each ``<tc:color>`` run lands on its own color's pen.
            Empty when the line has no markup (no per-stroke variation).
        stroke_widths: The engraved stroke WIDTH (inches) of every stroke of
            this line, in stroke order (see :func:`_stroke_width_map`). The
            PDF previews draw each stroke at its own engraved width so a
            ``<cb:D>`` span is visible inside a pen its neighbours share (and
            the span's narrower neighbours keep their own width). Empty only
            when the glyph partition does not cover the line (the previews
            then fall back to the pen's single width).
        space_slack: Inches of line slack the ``<space>`` gaps consumed, 0.0 for
            an unmarked line. Reporting only (see
            :attr:`RenderedLabel.space_slack_by_line`).
        space_gap: The gap width this line ENGRAVES, inches (0.0 for
            ``<space:0>``, whose gap is collapsed). Reporting only -- the key to
            the gap-first hierarchy: the slack cannot show it, because a tight
            line has no slack to spend and every gap reads 0.000in.
    """

    line_index: int
    line_text: str
    bounds: Tuple[float, float, float, float]
    compression_scale: float = 1.0
    line_spacing: Optional[float] = None
    stroke_layers: Tuple[Tuple[float, str], ...] = ()
    stroke_widths: Tuple[float, ...] = ()
    space_slack: float = 0.0
    space_gap: float = 0.0


@dataclass(frozen=True)
class _RenderedLine:
    """One text line's first-pass render, consumed by the positioning phases.

    Attributes:
        line_index: Index of the line in ``ResolvedLabel.content``.
        block: The rendered (collision-compressed) block, baseline at
            ``y = 0``, left edge at its natural ``min_x``.
        rendered_height: The block's ink height in inches.
        line_spacing: The line's requested spacing below it, inches.
        max_h_compress: The line's compression budget, [0, 1].
        text_h_alignment: The line's resolved horizontal alignment.
        word_groups: Per-word stroke indices (``None`` in line mode).
        collision_scale: The collision-avoidance horizontal scale applied.
        glyph_groups: Per-glyph stroke indices.
        stroke_layers: Per-stroke engraving ``(cutter, color)`` layers (the
            pen split).
        stroke_widths: Per-stroke engraved widths (inches) for the previews
            (see :func:`_stroke_width_map`); ``()`` when the line's glyph
            partition does not cover it.
        display_text: The line's text as engraved -- the composed
            ``"marker text"`` for a list line, else ``plain_text`` (names the
            glyph partition for the descender relief and the reports).
        toolpath_offset: The authored ``(translate_x, translate_y)`` of an
            imported ``toolpath`` item in inches (``(0.0, 0.0)`` for every text
            line and for an item with no offset). Pass C rides the placed line
            by it AFTER alignment and the baseline ladder, in LABEL axes (+x
            right, +y down as viewed) -- baking it into the block earlier would
            be undone by the horizontal centering, which anchors on the ink.
        indent_left: The inches this line's indent column takes off its
            alignment box -- see :func:`_line_indent_offset` (``0.0`` for a
            marker line, the full column for a list continuation line, and for a
            line outside a list the column only when it is left-aligned).
            Subtracted from the compression and alignment budgets and added back
            at placement.
        align_group_id: The list block's alignment group (``-1`` outside a
            list), shared by every line of one list so the renderer aligns
            the list as one block with one flush marker column.
        space_slack: The inches of line slack consumed by ``<space>`` gap
            expansion (0.0 for a line with no marker, and for a marker line
            whose box was already full). Consumed by the layout report so an
            overflowing ``<space>`` line is explainable from the report alone.
        space_box_width: The WIDTH of the box a ``<space>`` line fills, i.e. its
            natural ink plus the gap growth (0.0 = not expanded, so the
            placement pass anchors the line's INK exactly as it always has). A
            leading gap is an INSET, not ink: the expanded block's ink width is
            unchanged by it, so an ink-anchored placement centers/right-aligns
            the ink and the leading gap collapses against the left margin --
            invisible. Pass C places the BOX, then rides the ink in by
            ``space_leading``.
        space_gap: The gap width this line ENGRAVES, in inches -- the cursor step
            a marker run takes in the final scaled frame (0.0 for a line with no
            marker, and for ``<space:0>``, whose gap is collapsed). Reporting
            only: the geometry is baked into ``block``. This is what distinguishes
            a ``<space:0>`` line from its ``<space>`` twin in the layout report --
            ``compression_scale`` alone shows the scale the INK is cut at, and in
            the tight regime the cutter floor saturates it, so every tight line
            reads the same while the gaps themselves differ.
    """

    line_index: int
    block: TextBlock
    rendered_height: float
    line_spacing: float
    max_h_compress: float
    text_h_alignment: str
    word_groups: Optional[List[Tuple[str, List[int]]]]
    collision_scale: float
    glyph_groups: Tuple[Tuple[int, ...], ...]
    stroke_layers: Tuple[Tuple[float, str], ...]
    display_text: str
    indent_left: float = 0.0
    align_group_id: int = -1
    stroke_widths: Tuple[float, ...] = ()
    space_slack: float = 0.0
    space_box_width: float = 0.0
    space_leading: float = 0.0
    space_gap: float = 0.0
    toolpath_offset: Tuple[float, float] = (0.0, 0.0)


def _effective_h_alignment(
    declared: str,
    line_index: int,
    collision_center_by_line: Collection[int],
) -> str:
    """The alignment a line is actually placed with.

    Collision avoidance can force a line to centre (``collision_center_by_line``
    overrides the cascaded ``text_h_alignment``). Every rule that reads a line's
    alignment for placement goes through here, so the switch is applied once.
    """
    return "center" if line_index in collision_center_by_line else declared


def _line_indent_offset(line: ResolvedTextLine, alignment: str) -> float:
    """The inches a line's indent column takes off its ALIGNMENT box.

    The box every alignment works in spans ``[h_margin, h_margin + available]``
    (that is what :func:`~plt_optimizer.generate.layout.compute_horizontal_offset`
    implements, and it is the law :attr:`_RenderedLine.space_box_width` states:
    the box is the label's margin box). An inset on the box's LEFT edge is
    therefore a LEFT-aligned device: it narrows the box -- and with it the slack
    budget ``<space>`` expands into, the slot widths, and the normalizer -- only
    when the line anchors left. Three cases:

    * A **marker** line contributes ``0.0``: the composed block already carries
      the list's marker column, so its box is measured from the text column.
    * A **list continuation** line (``align_group_id >= 0``) contributes its full
      column for every alignment: the group's marker owns the space to its left
      and the group is aligned as one unit (Pass B measures it, Pass C places
      it), which is what keeps a centred list's rows aligned with each other.
    * A line **outside a list** contributes its column only when it is
      left-aligned. Its ``indent_left`` is a bare left inset, so a centred or
      right-aligned line is placed in the whole margin area: charging the inset
      to the box's left edge moves the box centre by ``-offset / 2`` and shrinks
      it from the RIGHT, which lands a centred line's left-most ink (and
      ``<space>``'s fill) inside the left margin.
    """
    if line.marker_text:
        return 0.0
    if line.align_group_id >= 0:
        return line.indent_left
    return line.indent_left if alignment == "left" else 0.0


class TextChunkMode(str, Enum):
    """Granularity at which rendered text becomes an optimization node.

    Attributes:
        LINE: One chunk per rendered text line (default). Fewer optimizer
            nodes; the whole line's strokes travel together.
        WORD: One chunk per whitespace-delimited word. Exact stroke
            membership per word and tighter rapid-travel routing.
    """

    LINE = "line"
    WORD = "word"


#: Cache of the first-pass line renders (raw pre-compression block + word +
#: glyph groups), keyed by ``(line, chunk_mode, check_glyph_coverage)`` (the
#: line is a frozen, hashable dataclass, so a content clone never hits a
#: stale entry). The Phase-3 collision sweep re-renders a label up to 17
#: times, changing ONLY the label-level ``collision_compress_by_line`` map,
#: so every step's first-pass glyph walk (``_render_line_block``) is
#: byte-identical; the cache makes it run once per line per (mode, coverage)
#: instead of once per render. Values are the raw renders BEFORE
#: ``_apply_collision_compress`` (frozen ``TextBlock``s, shared safely; the
#: per-step X scale is applied downstream on every render as before).
_LineBlockCache = Dict[
    Tuple[ResolvedTextLine, TextChunkMode, bool],
    Tuple[TextBlock, Optional[List[Tuple[str, List[int]]]], Tuple[Tuple[int, ...], ...]],
]


@dataclass(frozen=True)
class TextChunkRecord:
    """One optimizable chunk of rendered text, in label-local coordinates.

    A chunk is a whole text line (``word_index`` is ``None``) or a single
    whitespace-delimited word within a line. Records carry the chunk's exact
    stroke geometry so the plate-space optimizer can build one routing node
    per chunk without re-parsing emitted HPGL or classifying geometry.

    Geometry is arc-native: :attr:`blocks` preserve ``AA`` arcs end-to-end
    (PLT-extracted fonts), so the emitted cut file keeps native arcs. The
    :attr:`contours` property exposes the legacy polyline view (arcs
    flattened) for vertex-level consumers and tests.

    Attributes:
        line_index: Index of the chunk's text line in ``ResolvedLabel.content``.
        word_index: Index of the word within the line's whitespace split, or
            ``None`` for a whole-line chunk.
        word_text: The word's text (empty string for whole-line chunks).
        pen: HPGL pen number the chunk is emitted on (its cutter's pen).
        blocks: The chunk's strokes as arc-native :class:`TextBlock` objects
            (one per rendered source block), label-local inches with ``+y``
            up (pre-export frame; transformed to the device frame by the
            plate-space export pipeline).
        bounds: ``(x_min, y_min, x_max, y_max)`` of :attr:`blocks` (swept-
            analytic: arcs contribute their swept extent, never a full circle).
        glyph_groups: Stroke indices into the flattened :attr:`blocks`
            sequence, one tuple per rendered character in text order (spaces
            contribute no strokes and no group). Populated when the renderer
            can partition the line's strokes per character exactly; empty
            when the partition is unavailable (degenerate fonts, dropped
            contours). Consumed by the plate-space intra-chunk glyph sweep,
            which reverses whole glyphs (stroke order + tracing direction)
            to cut intra-chunk rapid travel.
        stroke_widths: The engraved stroke WIDTH (inches) of every stroke of
            the flattened :attr:`blocks` sequence (aligned with the
            ``blocks`` stroke order; see
            :func:`plt_optimizer.generate.label_renderer._stroke_width_map`).
            The PDF previews look each stroke up (in device space) to draw it
            at its true engraved width, so a ``<cb:D>`` span is visible
            inside a pen its neighbours share (and the span's neighbours keep
            their own width). Empty when the line's glyph partition does not
            cover it (the previews then fall back to the pen's single width).
    """

    line_index: int
    word_index: Optional[int]
    word_text: str
    pen: int
    blocks: Tuple[TextBlock, ...]
    bounds: Tuple[float, float, float, float]
    glyph_groups: Tuple[Tuple[int, ...], ...] = ()
    stroke_widths: Tuple[float, ...] = ()

    @property
    def contours(self) -> Tuple[np.ndarray, ...]:
        """Polyline view of :attr:`blocks` (arcs flattened, faithful chains).

        Returns:
            One complex vertex array per stroke, in block order.
        """
        return tuple(
            np.asarray(line) for block in self.blocks for line in block.to_vpype_polylines()
        )


@dataclass(frozen=True)
class RenderedLabel:
    """A label rendered to HPGL format with measured bounds.

    Attributes:
        source_label: The original ResolvedLabel that was rendered. When
            text-hole collision avoidance adjusted the label (reduced
            ``hole_margin`` and/or applied per-line ``collision_compress_by_line``),
            this is the *adjusted* label so downstream consumers (packing, plate
            vectorization) stay consistent with the emitted PLT.
        plt_content: Raw HPGL text content (without postprocessing).
        x_min: Minimum x-coordinate in inches.
        y_min: Minimum y-coordinate in inches.
        x_max: Maximum x-coordinate in inches.
        y_max: Maximum y-coordinate in inches.
        width: Actual rendered width in inches (x_max - x_min).
        height: Actual rendered height in inches (y_max - y_min).
        has_collisions: True when the final rendered output still contains
            at least one text/hole pair closer than the stroke-aware
            collision threshold (collision avoidance disabled or not fully
            effective). Labels successfully resolved by Phases 2/3 report
            False even though avoidance was triggered, and their jobs
            proceed. This is the flag the job-level gate aborts on.
        collision_detected: True when any text/hole collision was detected
            during rendering, even if collision avoidance (Phases 2/3)
            successfully resolved it. This is an observational flag: a
            repaired collision logs a WARNING and the job proceeds, so the
            job-level gate :func:`assert_no_collisions` aborts on
            :attr:`has_collisions` (unresolved collisions) rather than on
            this flag.
        text_chunks: Per-chunk rendered text geometry (line- or word-level,
            per the label's chunk mode) in label-local inches with ``+y`` up.
            Consumed by the plate-space optimizer, which transforms these
            into device coordinates and builds one routing node per chunk
            (skipping the parser/profiler entirely). Empty for labels with no
            rendered text.
        compression_by_line: Mapping of line index to the *effective*
            horizontal scale applied while rendering, i.e. the
            collision-avoidance scale (Phase 3) multiplied by the
            margin-overflow scale (``max_h_compress`` compression). Only
            lines compressed below ``1.0`` are included; an empty dict
            (the default) means every line rendered at its natural width.
            Reporting-only: nothing downstream consumes it for geometry.
        line_spacing_by_line: Mapping of line index to the *effective*
            vertical gap below that line, in inches -- the render-time
            spacing actually used for stacking, after
            :func:`fit_line_spacing_to_margins` clamped it to preserve the
            vertical margins. Keyed by the line the gap sits *below*; the
            last renderable line has no entry (n-1 gaps for n lines).
            All gaps are included, so the requested-vs-effective delta is
            computed by consumers against the source label's per-line
            ``line_spacing``. Reporting-only (single-line labels yield an
            empty dict): nothing downstream consumes it for geometry.
        space_slack_by_line: Mapping of line index to the inches of line slack
            the ``<space>`` gap markers consumed on that line, in inches -- the
            normalized width every marked gap on the line took (``0.0`` when the
            line's gaps kept their minimum, e.g. a line with no slack to give).
            Keyed only by lines that carry a ``<space>`` marker, so an empty dict
            means the job uses no dynamic space. Reporting-only: the geometry is
            already baked into ``plt_content`` / ``text_chunks``.
        space_gap_by_line: Mapping of line index to the gap width that line
            ENGRAVES, in inches (``0.0`` for a ``<space:0>`` whose gap is
            collapsed). Keyed by the same lines as ``space_slack_by_line``.
            Reporting-only. This is the half of the gap-first hierarchy the slack
            cannot show: in the tight regime no line has slack to spend, so every
            ``x 0.000in`` reads the same while the gaps themselves differ -- and a
            collapsed gap is exactly why that line's text is less compressed.
        descender_adjustments_by_line: Mapping of line index to the
            descending-character reliefs applied to that line's glyphs by the
            automatic descending-character adjustment (vertical downscale +
            raise of the individual glyphs measured close to a glyph on the
            following line). Only lines with at least one relief are
            included, so the common case is an empty dict. Reporting-only:
            the geometry itself is already baked into ``plt_content`` /
            ``text_chunks``.
        band_center_offset_inches: Offset from the text block's ink center to
            its baseline-to-capline band center, in inches (``+y`` up, render
            frame; ``> 0`` when descenders hang below the lowest baseline).
            Non-zero only when the label centers by band
            (``ResolvedLabel.center_text_by_band``): the centering step lowers
            its target by this amount so the band, not the ink, lands on the
            inner-area center. Consumers that reproduce the vertical placement
            (text-hole collision detection, the plate-space text transform)
            must apply the same offset, so it travels with the render.
    """

    source_label: ResolvedLabel
    plt_content: str
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    width: float
    height: float
    has_collisions: bool = False
    collision_detected: bool = False
    text_chunks: Tuple[TextChunkRecord, ...] = ()
    compression_by_line: dict[int, float] = field(default_factory=dict)
    space_slack_by_line: dict[int, float] = field(default_factory=dict)
    space_gap_by_line: dict[int, float] = field(default_factory=dict)
    line_spacing_by_line: dict[int, float] = field(default_factory=dict)
    descender_adjustments_by_line: dict[int, Tuple[DescenderFix, ...]] = field(default_factory=dict)
    band_center_offset_inches: float = 0.0


def render_label_to_plt(
    label: ResolvedLabel,
    pen_map: Optional[dict[tuple[float, str], int]] = None,
    *,
    check_glyph_coverage: bool = True,
    collision_avoidance: bool = True,
    tool_pens: Optional[Mapping[ToolPenKey, int]] = None,
) -> RenderedLabel:
    """Render a label independently to HPGL format and extract bounds.

    Renders the label at local coordinates (origin at bottom-left, no translation).
    Exports to temporary file with postprocessing to ensure coordinates are
    correct and expressed in integer plotter units
    (``HPGL_UNITS_PER_INCH`` units = 1 inch).

    ``collision_avoidance=False`` (the measurement-probe mode used by the
    ``h_compress_global`` and cutter-downsize pre-passes) runs detection only:
    the phases below never fire, so ``compression_by_line`` reports the label's
    pure **typography** (margin-fit) scales. Collision-avoidance compression is
    re-derived by every pipeline pass; baking it into a shared typography
    decision double-charges it in the final render.

    Text-hole collision avoidance runs in six phases, on the axes the label's
    holes leave open (see
    :func:`plt_optimizer.generate.collision.holes.hole_escape_axes`): a hole on
    the top/bottom edge is cleared on the Y axis and a hole on the left/right
    edge on the X axis, so a label with nothing but top/bottom holes never
    squeezes its glyph widths -- sliding text sideways cannot move it off a hole
    that spans the row. A (line, hole)
    pair collides when its geometric gap falls below the stroke-aware
    threshold ``0.5 * (hole_cutter + text_cutter) +
    hole_text_collision_distance`` (see :func:`collision_threshold`), so
    near misses that would make the engraved strokes bleed together are
    caught too:

    1. **Detection** (always): rendered text bounds are checked against
       every drill hole; each collision is recorded on the returned
       :attr:`RenderedLabel.collision_detected` (and
       :attr:`RenderedLabel.has_collisions` when unresolved).
    1b. **Inter-line spread** (gated on side holes ONLY and an even line
       count, no budget knob): the same label-level factor
       (``collision_spacing_scale``, here above 1.0) GROWS every inter-line gap
       so the middle two lines step off mid-height and a GAP takes the hole
       band -- the parity that lets a side-hole label be cleared vertically at
       all. Tried ahead of every phase below and capped by the room inside the
       content band (the block never enters a margin). Reverted whole when no
       spread clears the collisions, so a label the spread cannot help keeps the
       spacing it asked for and the ladder below runs on the untouched label.
    2. **Hole-margin reduction** (opt-in via ``min_hole_margin``): holes
       are moved toward the label edge (margin reduced toward the floor)
       until the text clears them. Works on both axes -- a top hole's margin
       is a vertical distance.
    2b. **Vertical block slide** (gated on a top/bottom/corner hole, no budget
       knob): the whole text block slides off the dominant side
       (``collision_vertical_shift_inches``, positive = downward) by the
       closed-form slide that clears the collision, capped by a far-side hole
       starting to collide and by the content band's slack (the block never
       enters a margin). Glyph widths and inter-line gaps are untouched.
       Re-runs to a fixed point like Phase 3.
    2c. **Inter-line packing** (gated on a top/bottom/corner hole and on the
       label having a gap to pack): one label-level factor
       (``collision_spacing_scale``) shrinks every inter-line gap toward the
       cascaded ``min_line_spacing`` floor until the collisions clear. The last
       vertical knob, tried when the holes are at their floor and the block is
       pinned by the band and the far-side holes. The direction the same factor
       takes for a side-hole label is Phase 1b above; which of the two a label
       is offered is decided by
       :func:`plt_optimizer.generate.collision.spacing_policy.select_spacing_policy`.
    3. **Edge-margin slide** (opt-in via ``max_h_compress``, and only when a
       left/right/corner hole exists): a
       ``left``/``right``-aligned line colliding with a hole on its
       anchored side slides off that margin (its edge margin increases,
       capped by a far-side hole starting to collide; the content-area box
       is NOT a cap -- a slide that overflows the box is absorbed by
       margin-fit compression, Pass A reserving the slide's room;
       ``align_margin_adjust_global`` makes same-alignment siblings match
       the increase, and a receiver whose budget cannot absorb the
       overflow fails the job). The slide re-runs to a fixed point: the
       shared shift is the tightest need among the colliding lines, so a
       line needing marginally more is cleared by the next round instead of
       escalating to the switch below. Compression cannot free such a line
       -- its anchored end stays pinned -- so the slide is tried first.
    4. **Alignment switch + horizontal compression** (opt-in via
       ``max_h_compress``, and only when a left/right/corner hole exists):
       a colliding line that is still edge-aligned
       (its slide budget is exhausted, i.e. holes collide on both sides)
       switches to ``center``, then text is compressed horizontally
       (stacked on top of any Phase 2/2b/2c/3 adjustment) until the collisions
       clear. When ``align_margin_adjust_global`` is enabled and a switch
       happened, the unswitched same-alignment lines are then flushed so
       their anchored edges line up with the switched lines' final edges
       (a flushed line whose far end no longer fits is compressed; a
       receiver whose budget cannot absorb the overflow fails the job).

    Severity follows the outcome. A collision that an enabled phase
    resolves logs its detections at WARNING and the render proceeds
    (``collision_detected=True``, ``has_collisions=False``). A collision
    that no enabled phase can clear logs its detections plus full
    diagnostics (label id, offending text lines, holes, and clearance
    shortfalls) at ERROR and flags ``has_collisions=True``: only
    unresolved collisions are unacceptable output, and the job-level gate
    :func:`assert_no_collisions` aborts the run with
    :class:`LabelRenderError` once every label has been rendered, so all
    offending labels report before the job stops.

    Args:
        label: The ResolvedLabel to render (text, borders, holes).
        pen_map: Optional mapping of ``(text cutter diameter, text color)``
            to HPGL pen number (see
            :func:`plt_optimizer.generate.resolution.build_cutter_pen_map`).
            Each text line is emitted on the pen of its cutter/color layer
            so per-cutter PLT files can be split out after assembly, and
            lines sharing a cutter but differing in ``text_color`` land on
            distinct pens. ``None`` (the default) renders all text on the
            historical text pen (``SP1``), preserving back-compatible
            single-pen output. Boundary lines always use ``SP2`` and drill
            holes ``SP3``.
        check_glyph_coverage: When True (the default), a TrueType font
            missing a glyph for a text line fails the render with
            :class:`LabelRenderError` (see
            :func:`plt_optimizer.generate.ftext_renderer.render_text_line_ftext`).
            The font-showcase tool sets it False: rendering the ``.notdef``
            box *is* the coverage information a showcase reports.
        collision_avoidance: When True (the default), the avoidance phases below
            run and resolve collisions. When False (the measurement-probe mode),
            detection still marks ``collision_detected`` but no phase fires:
            the render is pure typography, so the sharing pre-passes never bake
            a collision-avoidance scale into a typography decision.

    Returns:
        RenderedLabel with rendered PLT content and measured bounds. When
        collision avoidance adjusted the label, ``source_label`` is the
        adjusted clone (so packing/vectorization stay consistent with the
        emitted PLT). ``collision_detected`` is True whenever any overlap
        was found (even if resolved); ``has_collisions`` is True only when
        the final render still overlaps a drill hole (avoidance disabled or
        not fully effective).

    Raises:
        ValueError: If bounds cannot be extracted from rendered PLT.
    """
    # One first-pass line-block cache per collision-resolution sequence: the
    # initial render, the Phase-2 re-render, every Phase-3 sweep step, the
    # verification render, and the diagnostics render all share the same text
    # lines (the phases change only label-level fields), so each line's
    # glyph walk runs once per (chunk mode, coverage) instead of once per
    # render. See ``_LineBlockCache``.
    line_block_cache: _LineBlockCache = {}
    rendered, line_entries = _render_label_once(
        label,
        pen_map=pen_map,
        tool_pens=tool_pens,
        check_glyph_coverage=check_glyph_coverage,
        line_block_cache=line_block_cache,
    )
    # The rendered bounds sit in the render frame; the centering step that
    # places them in the label lowers its target by this offset, so every
    # collision check against these bounds must subtract it too.
    band_offset = rendered.band_center_offset_inches

    # Phase-4 tail helper, shared by every successful (collision-free) return.
    # With ``align_margin_adjust_global`` enabled, a line whose alignment the
    # avoidance switched to ``center`` (in this pass or an earlier pipeline
    # pass) leaves its unswitched same-alignment siblings at the old shared
    # margin, so the anchored edges are no longer flush. Runs the flush sweep,
    # verifies it with a full re-render, and returns the flushed render;
    # ``None`` when there is nothing to flush or the flush cannot clear (the
    # caller keeps the unflushed layout). It runs on the CLEAN path too: a
    # later pipeline pass (e.g. the cutter-downsize re-measure) moves the
    # switched lines' final edges, so the flush must be re-applied to the
    # geometry that is actually emitted.
    def _apply_edge_flush(
        resolved_label: ResolvedLabel,
        resolved_rendered: RenderedLabel,
        resolved_entries: Sequence[_LineEntry],
        flush_line_desc: str = "",
    ) -> Optional[RenderedLabel]:
        if not (
            resolved_label.align_margin_adjust_global and resolved_label.collision_center_by_line
        ):
            return None
        flushed_label = flush_siblings_to_switched_edge(
            resolved_label,
            resolved_entries,
            render=lambda sweep_label: _render_text_local_with_bounds(
                sweep_label, line_block_cache=line_block_cache
            ),
            band_center_offset_inches=resolved_rendered.band_center_offset_inches,
            line_desc=flush_line_desc,
        )
        if flushed_label is None:
            return None
        flushed_rendered, flushed_entries = _render_label_once(
            flushed_label,
            pen_map=pen_map,
            tool_pens=tool_pens,
            check_glyph_coverage=check_glyph_coverage,
            line_block_cache=line_block_cache,
        )
        flush_collisions = detect_text_hole_collisions(
            flushed_label, flushed_entries, flushed_rendered.band_center_offset_inches
        )
        if flush_collisions:
            logger.debug(
                "Label %s: edge-margin flush onto the center-switched line(s) "
                "would collide (%s) on lines %s; keeping the unflushed layout.",
                resolved_label.id,
                "; ".join(
                    f"line {c.line_index} vs {c.hole_location} gap={c.gap:.4f}"
                    for c in flush_collisions
                ),
                sorted({c.line_index for c in flush_collisions}),
            )
            return None
        return replace(flushed_rendered, collision_detected=True)

    collisions = detect_text_hole_collisions(label, line_entries, band_offset)
    if not collisions:
        return _apply_edge_flush(label, rendered, line_entries) or rendered
    if not collision_avoidance:
        # Probe mode: detection is observational only. No phase fires, so the
        # render (and its compression_by_line) is pure typography.
        return replace(rendered, collision_detected=True)

    # ---- Phase 1: collision detected -- attempt resolution ----
    # Per-collision logging is deferred until the outcome is known:
    # WARNING when an avoidance phase resolves the collisions, ERROR when
    # they remain unresolved (only unresolved collisions are unacceptable).
    detected_collisions = collisions
    base_label: ResolvedLabel = label
    line_desc = collision_line_desc(collisions)

    # ---- Phase 1b: spread the inter-line gaps off the side holes ----
    # The first line of defense for a label whose holes sit on the left/right
    # edges ONLY and whose line count is even: growing every gap proportionally
    # steps the middle two lines off mid-height, where those holes sit, so a
    # GAP takes the hole band and every line is then free to mind only the label
    # margins. Nothing else about the typography moves -- no hole margin is
    # spent, no glyph is squeezed, no line is slid. Gated on the holes AND the
    # parity (an odd line count always leaves a line on the band, so spreading
    # cannot help it), and capped by the room inside the content band, so text
    # never leaves the margins. A spread that cannot clear the holes on its own
    # is REVERTED: the ladder below runs on the label as specified, because
    # there is no reason to widen the gaps if widening them does not avoid the
    # holes.
    if select_spacing_policy(label).spread_first:
        spread_label = resolve_via_spacing_spread(
            label,
            render=lambda sweep_label: _render_text_local_with_bounds(
                sweep_label, line_block_cache=line_block_cache
            ),
            band_center_offset_inches=band_offset,
            line_desc=line_desc,
        )
        if spread_label is not None:
            # Verify the spread in the full render (the sweep measures the text
            # renderer's bounds, the export emits the real ones).
            spread_rendered, spread_entries = _render_label_once(
                spread_label,
                pen_map=pen_map,
                tool_pens=tool_pens,
                check_glyph_coverage=check_glyph_coverage,
                line_block_cache=line_block_cache,
            )
            if not detect_text_hole_collisions(
                spread_label, spread_entries, spread_rendered.band_center_offset_inches
            ):
                log_collisions(label, detected_collisions, level=logging.WARNING)
                flushed = _apply_edge_flush(spread_label, spread_rendered, spread_entries)
                return flushed or replace(spread_rendered, collision_detected=True)
            # Cleared in the sweep, not in the full render: revert (see above).

    # ---- Phase 2: reduce hole_margin toward min_hole_margin ----
    if label.min_hole_margin is not None:
        margin_label = resolve_via_margin_adjustment(
            label, line_entries, line_desc=line_desc, band_center_offset_inches=band_offset
        )
        if margin_label is not None:
            log_collisions(label, detected_collisions, level=logging.WARNING)
            resolved_rendered, resolved_entries = _render_label_once(
                margin_label,
                pen_map=pen_map,
                tool_pens=tool_pens,
                check_glyph_coverage=check_glyph_coverage,
                line_block_cache=line_block_cache,
            )
            flushed = _apply_edge_flush(margin_label, resolved_rendered, resolved_entries)
            return flushed or replace(resolved_rendered, collision_detected=True)
        # Margin alone cannot clear the collision; continue from the floor
        # margin so Phase 3 compression stacks on top of the maximum
        # allowed margin reduction.
        floor = max(0.0, label.min_hole_margin)
        if floor < label.hole_margin:
            base_label = replace(label, hole_margin=floor)
            collisions = detect_text_hole_collisions(base_label, line_entries, band_offset)
            logger.debug(
                "Label %s: Phase 2 margin adjustment failed. "
                "Reduced hole_margin from %.4fin to %.4fin floor. "
                "Remaining collisions after margin reduction: %d",
                label.id,
                label.hole_margin,
                floor,
                len(collisions),
            )

    axes = hole_escape_axes(label)

    # ---- Phase 2b: slide the text block off its top/bottom holes ----
    # A hole on the top (bottom) edge is escaped only on the Y axis: sliding a
    # line sideways, centering it, or squeezing its glyph widths moves the ink
    # PARALLEL to the constraint and buys no clearance. This is the vertical
    # twin of Phase 3's edge-margin slide -- analytical, capped by a far-side
    # hole starting to collide and by the content band's slack -- and it is
    # gated on the holes, NOT on the max_h_compress budget: a label with
    # top/bottom holes gets its vertical escape even with compression disabled.
    # A band with no slack (a block that already fills its box) caps the slide
    # below one device unit, the resolver reports no progress, and the packing
    # phase below takes over -- it is the one knob that shrinks the band itself.
    # Re-run to a fixed point (the slide is capped, so the tightest line
    # catches up on the next round) then verified with a full re-render.
    if axes.vertical:
        for _ in range(len(base_label.content) + 1):
            shift_label = resolve_via_vertical_shift(
                base_label,
                line_entries,
                band_center_offset_inches=band_offset,
                line_desc=line_desc,
            )
            if shift_label is None:
                break
            shift_rendered, shift_entries = _render_label_once(
                shift_label,
                pen_map=pen_map,
                tool_pens=tool_pens,
                check_glyph_coverage=check_glyph_coverage,
                line_block_cache=line_block_cache,
            )
            shift_collisions = detect_text_hole_collisions(
                shift_label, shift_entries, shift_rendered.band_center_offset_inches
            )
            base_label = shift_label
            line_entries = shift_entries
            band_offset = shift_rendered.band_center_offset_inches
            collisions = shift_collisions
            if not shift_collisions:
                log_collisions(label, detected_collisions, level=logging.WARNING)
                flushed = _apply_edge_flush(shift_label, shift_rendered, shift_entries)
                return flushed or replace(shift_rendered, collision_detected=True)

        # ---- Phase 2c: pack the inter-line gaps ----
        # The last vertical knob: holes at their floor, the block pinned by the
        # band and the far-side holes, the only room left is BETWEEN the lines.
        # Floored by the cascaded min_line_spacing, and inert on a single-line
        # label (it has no gap to pack).
        spacing_label = resolve_via_spacing_reduction(
            base_label,
            render=lambda sweep_label: _render_text_local_with_bounds(
                sweep_label, line_block_cache=line_block_cache
            ),
            band_center_offset_inches=band_offset,
            line_desc=line_desc,
        )
        if spacing_label is not None:
            # Verify the packing in the full render (the sweep measures the
            # text renderer's bounds, the export emits the real ones) and keep
            # the packed state for the phases -- and the diagnostics -- below.
            packed_rendered, packed_entries = _render_label_once(
                spacing_label,
                pen_map=pen_map,
                tool_pens=tool_pens,
                check_glyph_coverage=check_glyph_coverage,
                line_block_cache=line_block_cache,
            )
            packed_collisions = detect_text_hole_collisions(
                spacing_label, packed_entries, packed_rendered.band_center_offset_inches
            )
            base_label = spacing_label
            line_entries = packed_entries
            band_offset = packed_rendered.band_center_offset_inches
            collisions = packed_collisions
            if not packed_collisions:
                log_collisions(label, detected_collisions, level=logging.WARNING)
                flushed = _apply_edge_flush(spacing_label, packed_rendered, packed_entries)
                return flushed or replace(packed_rendered, collision_detected=True)

    # ---- Phase 3: slide edge-aligned lines off their near-side holes ----
    # Compression cannot free a left/right-aligned line from a hole on its
    # anchored side (the anchored edge stays pinned at the margin), so an
    # edge-aligned collision first increases that line's edge margin. Gated on
    # the same max_h_compress budget as Phase 4: a job with compression
    # disabled behaves exactly as before this phase existed. Gated on the holes
    # too: with nothing but top/bottom holes the X axis is no escape, so the
    # horizontal ladder is locked and the vertical ladder above is the whole
    # story (a collision it cannot clear fails the job, per the axis rule).
    budget = min((line.max_h_compress for line in label.content), default=0.0)
    attempted_scale: Optional[float] = None
    if budget > 0.0 and axes.horizontal:
        # Phase 3 iterates to a fixed point: with ``align_margin_adjust_global``
        # the shared shift is the tightest need among the colliding lines, so a
        # line needing MORE stays colliding after the first slide. Re-running
        # the slide lets it catch up (every line ends at the largest need)
        # instead of escalating to the Phase-4 center switch -- which would
        # move that line's anchored edge and drag the whole flush group with
        # it. Each round fully clears (or caps out) the tightest colliding
        # line, so len(content) rounds suffice; the bound is a safety net.
        for _ in range(len(base_label.content) + 1):
            edge_label = resolve_via_edge_margin(
                base_label,
                line_entries,
                band_center_offset_inches=band_offset,
                line_desc=line_desc,
            )
            if edge_label is None:
                break
            edge_rendered, edge_entries = _render_label_once(
                edge_label,
                pen_map=pen_map,
                tool_pens=tool_pens,
                check_glyph_coverage=check_glyph_coverage,
                line_block_cache=line_block_cache,
            )
            edge_collisions = detect_text_hole_collisions(
                edge_label, edge_entries, edge_rendered.band_center_offset_inches
            )
            base_label = edge_label
            line_entries = edge_entries
            band_offset = edge_rendered.band_center_offset_inches
            collisions = edge_collisions
            if not edge_collisions:
                log_collisions(label, detected_collisions, level=logging.WARNING)
                flushed = _apply_edge_flush(edge_label, edge_rendered, edge_entries)
                return flushed or replace(edge_rendered, collision_detected=True)
        # The slide only partially cleared the collisions (a far-side hole
        # caps the line that still collides); Phase 4 stacks on top of it.

        # ---- Phase 4: switch edge-aligned lines to center + compress ----
        compressed_label = resolve_via_compression(
            base_label,
            budget,
            render=lambda sweep_label: _render_text_local_with_bounds(
                sweep_label, line_block_cache=line_block_cache
            ),
            line_desc=line_desc,
            band_center_offset_inches=band_offset,
        )
        if compressed_label is not None:
            # Verify that the compression actually cleared collisions in the
            # final render. The compression sweep uses _render_text_local_with_bounds
            # which may produce different bounds than the final _render_label_once,
            # so we must re-check with the actual rendered geometry.
            resolved_rendered, resolved_line_entries = _render_label_once(
                compressed_label,
                pen_map=pen_map,
                tool_pens=tool_pens,
                check_glyph_coverage=check_glyph_coverage,
                line_block_cache=line_block_cache,
            )
            final_collisions = detect_text_hole_collisions(
                compressed_label, resolved_line_entries, resolved_rendered.band_center_offset_inches
            )
            if not final_collisions:
                log_collisions(label, detected_collisions, level=logging.WARNING)
                # Phase-4 tail: flush the unswitched same-alignment siblings
                # onto the switched lines' final anchored edges (no-op unless
                # sharing is on and a switch is present).
                flushed = _apply_edge_flush(
                    compressed_label, resolved_rendered, resolved_line_entries
                )
                return flushed or replace(resolved_rendered, collision_detected=True)
            # Compression found a scale that cleared collisions in the sweep,
            # but the final render still has collisions. Log at DEBUG level
            # since we'll report the full error diagnostics below.
            if compressed_label.collision_compress_by_line:
                scales = list(compressed_label.collision_compress_by_line.values())
                avg_scale = sum(scales) / len(scales) if scales else 1.0
                logger.debug(
                    "Label %s: Compression sweep found per-line scales (avg %.3f) but final render "
                    "still has %d collision(s).",
                    label.id,
                    avg_scale,
                    len(final_collisions),
                )
            collisions = final_collisions
            base_label = compressed_label
        # Report the state at the most aggressive scale tried, so the
        # measured gaps match what the sweep actually evaluated.
        attempted_scale = max(0.0, 1.0 - min(budget, 1.0))
        # For diagnostics, create per-line compression map with the floor scale
        # (on top of the same alignment switch the sweep applied, so the
        # measured gaps match what the sweep actually evaluated).
        per_line_floor_compress = dict.fromkeys(range(len(base_label.content)), attempted_scale)
        final_label = replace(
            switch_edge_aligned_to_center(base_label, collisions),
            collision_compress_by_line=per_line_floor_compress,
        )
        final_band: List[float] = []
        _, final_entries = _render_text_local_with_bounds(
            final_label,
            check_glyph_coverage=check_glyph_coverage,
            band_center_offset=final_band,
            line_block_cache=line_block_cache,
        )
        collisions = detect_text_hole_collisions(
            final_label,
            final_entries,
            final_band[0] if final_band else band_offset,
        )
        base_label = final_label

    # ---- Unresolvable: collisions are unacceptable output ----
    # Log the detections plus full diagnostics at ERROR level and flag the
    # render. The job-level gate (assert_no_collisions) aborts the run once
    # every label has been rendered, so all offending labels report first.
    log_collisions(label, detected_collisions, level=logging.ERROR)
    logger.error("%s", format_unresolvable_collision(base_label, collisions, attempted_scale))
    return replace(rendered, has_collisions=True, collision_detected=True)


def _chunk_mode_of(label: ResolvedLabel) -> TextChunkMode:
    """Resolve the label's text chunk mode, tolerating unknown values.

    Args:
        label: The resolved label carrying ``text_chunk_mode`` (a
            :class:`~plt_optimizer.generate.schema.TextChunkMode` value or
            its string form).

    Returns:
        The matching :class:`TextChunkMode`; unknown values fall back to
        ``LINE`` (the backward-compatible default).
    """
    raw = getattr(label, "text_chunk_mode", None) or TextChunkMode.LINE.value
    try:
        return TextChunkMode(str(raw))
    except ValueError:  # pragma: no cover - schema validates the enum
        return TextChunkMode.LINE


def _render_label_once(
    label: ResolvedLabel,
    pen_map: Optional[dict[tuple[float, str], int]] = None,
    *,
    check_glyph_coverage: bool = True,
    line_block_cache: Optional[_LineBlockCache] = None,
    tool_pens: Optional[Mapping[ToolPenKey, int]] = None,
) -> Tuple[RenderedLabel, List[_LineEntry]]:
    """Render a single label to PLT without collision resolution.

    Args:
        label: The ResolvedLabel to render (text, borders, holes).
        pen_map: Optional ``(cutter, color)-to-pen`` mapping for per-cutter
            text layers (see :func:`render_label_to_plt`). ``None`` puts
            all text on the historical text pen (``SP1``).
        check_glyph_coverage: When True (the default), a TrueType font
            missing a glyph fails the render.
        line_block_cache: Optional first-pass line-block cache shared across
            the renders of one collision-resolution sequence (see
            :data:`_LineBlockCache`).

    Returns:
        Tuple of the :class:`RenderedLabel` (with ``has_collisions`` left
        at its default) and the per-line rendered bounds used by
        :func:`detect_text_hole_collisions`.
    """
    # Render text layers, one arc-native block tuple per cutter pen (SP1
    # only when no pen_map is supplied, preserving the historical
    # single-pen output).
    descender_fixes: List[DescenderFix] = []
    band_center_offset: List[float] = []
    text_pens, line_entries, chunk_records = _render_text_lines_by_pen(
        label,
        pen_map,
        chunk_mode=_chunk_mode_of(label),
        check_glyph_coverage=check_glyph_coverage,
        descender_fixes=descender_fixes,
        band_center_offset=band_center_offset,
        line_block_cache=line_block_cache,
        tool_pens=tool_pens,
    )

    # Render boundary as native HPGL to keep it as one continuous polyline
    # (avoiding vpype LineCollection fragmentation)
    boundary_hpgl = _render_boundary_hpgl(label)

    # Render drill holes as native HPGL arc commands
    holes_hpgl = render_holes_hpgl(label)

    # NOTE: Both boundary and drill holes are emitted as native HPGL, not via
    # vpype's LineCollection. This avoids fragmentation where vpype would
    # split a continuous polyline (e.g. an ellipse with 64 vertices) into
    # 64 separate line segments. Arcs are preserved end-to-end, and the
    # parser creates efficient single-path structures.

    # The gap-balance rule measures ink, not bounding boxes: hand the centering
    # step the engraved strokes of the block's top and bottom lines. Lines are
    # the chunk records' ``line_index`` groups (in WORD chunk mode several
    # records share one line, so the groups are concatenated), and WORD mode
    # leaves a line's ungrouped remainder as its own record -- both land in the
    # same group here, which is why this is keyed by ``line_index`` rather than
    # by record order.
    ink_by_line: dict[int, List[Ink]] = {}
    for record in chunk_records:
        ink_by_line.setdefault(record.line_index, []).extend(
            block.as_ink() for block in record.blocks
        )
    top_line_ink, bottom_line_ink = top_and_bottom_line_ink(
        [tuple(poly for ink in inks for poly in ink) for inks in ink_by_line.values()]
    )

    # Export to temporary file with postprocessing
    with tempfile.NamedTemporaryFile(mode="w", suffix=".plt", delete=False) as f:
        temp_path = Path(f.name)

    try:
        _export_to_plt_with_postprocessing(
            vp.Document(),
            temp_path,
            label,
            text_pens=set(text_pens),
            text_blocks=text_pens,
            band_center_offset_inches=band_center_offset[0] if band_center_offset else 0.0,
            boundary_hpgl=boundary_hpgl,
            holes_hpgl=holes_hpgl,
            top_line_ink=top_line_ink,
            bottom_line_ink=bottom_line_ink,
        )
        plt_content = temp_path.read_text().strip()

        # Extract bounds from rendered PLT
        x_min, y_min, x_max, y_max = extract_bounds_from_plt(plt_content)

        # Effective per-line horizontal scales (collision x margin),
        # reporting-only. Lines left at natural width (scale 1.0) are
        # omitted so the common case stays an empty dict.
        compression_by_line = {
            entry.line_index: entry.compression_scale
            for entry in line_entries
            if entry.compression_scale < 1.0
        }

        # Effective per-line vertical gaps (render-time, margin-clamped
        # spacing below each line), reporting-only. All gaps are recorded
        # -- keyed by the upper line's content index -- so consumers can
        # diff them against the requested spacing. The last renderable
        # line has no gap (``None``) and is omitted.
        line_spacing_by_line = {
            entry.line_index: entry.line_spacing
            for entry in line_entries
            if entry.line_spacing is not None
        }

        # Per-line descending-character reliefs (vertical downscale + raise of
        # the glyphs measured close to the line below), reporting-only. Only
        # lines with at least one relief are included.
        descender_adjustments_by_line: dict[int, Tuple[DescenderFix, ...]] = {}
        for fix in descender_fixes:
            descender_adjustments_by_line.setdefault(fix.line_index, ())
            descender_adjustments_by_line[fix.line_index] = (
                *descender_adjustments_by_line[fix.line_index],
                fix,
            )

        # The report reads the consumed slack per line off the entries Pass C
        # returns; only lines that carry a marker are keyed (an unmarked line
        # has nothing to report, and 0.0 on a marked one is a real measurement).
        space_slack_by_line = {
            entry.line_index: entry.space_slack
            for entry in line_entries
            if entry.space_slack > 0.0 or _dynamic_space_fractions(label.content[entry.line_index])
        }
        # The two numbers the gap-first hierarchy moves, keyed by the same marked
        # lines: the gap the line ENGRAVES (0.0 for a collapsed ``<space:0>``).
        # The relay's ``scale`` is the COLLISION request and its ``x Yin`` is the
        # fill -- both read the same for ``<space:0>`` and ``<space>`` in the
        # tight regime, which is why a gap-first line looked no less compressed
        # than its plain twin. The engraved gap is the number that separates them.
        space_gap_by_line = {
            entry.line_index: entry.space_gap
            for entry in line_entries
            if entry.line_index in space_slack_by_line
        }

        rendered = RenderedLabel(
            source_label=label,
            plt_content=plt_content,
            x_min=x_min,
            y_min=y_min,
            x_max=x_max,
            y_max=y_max,
            width=x_max - x_min,
            height=y_max - y_min,
            text_chunks=tuple(chunk_records),
            compression_by_line=compression_by_line,
            space_slack_by_line=space_slack_by_line,
            space_gap_by_line=space_gap_by_line,
            line_spacing_by_line=line_spacing_by_line,
            descender_adjustments_by_line=descender_adjustments_by_line,
            band_center_offset_inches=band_center_offset[0] if band_center_offset else 0.0,
        )
        return rendered, line_entries
    finally:
        temp_path.unlink(missing_ok=True)


class ArcExtent(NamedTuple):
    """One ``AA`` arc recovered from HPGL content, in plotter units.

    Attributes:
        cx: Arc center X.
        cy: Arc center Y.
        radius: Distance from the arc's start (the pen position when the
            ``AA`` was emitted) to its center.
        start_angle: Angle of the arc's start point around the center, in
            degrees.
        sweep_angle: Signed sweep angle in degrees (HPGL ``AA`` convention).
    """

    cx: int
    cy: int
    radius: int
    start_angle: float
    sweep_angle: float

    def swept_bounds(self) -> Tuple[float, float, float, float]:
        """Return the ``(x_min, y_min, x_max, y_max)`` of the *swept* arc.

        Single-line glyph fonts approximate near-straight strokes with
        huge-radius best-fit arcs, so the arc's full circle dwarfs the actual
        cut. Measuring only the swept extent keeps those glyphs' footprints
        tight, while a full-revolution arc (a drill hole's four quarter
        arcs) still yields its whole circle.
        """
        return arc_swept_bounds(
            float(self.cx), float(self.cy), float(self.radius), self.start_angle, self.sweep_angle
        )


def _collect_hpgl_geometry(
    content: str,
) -> Tuple[List[Tuple[int, int]], List[ArcExtent]]:
    """Extract all point coordinates and arc definitions from HPGL content.

    Parses ``PA``/``PU``/``PD`` coordinate pairs and ``AA`` (arc absolute)
    commands. Arcs are returned as :class:`ArcExtent` records whose radius is
    the distance from the arc center to the current pen position at the time
    of the command, together with the start angle and signed sweep needed to
    measure the *swept* extent (see :meth:`ArcExtent.swept_bounds`).

    Args:
        content: Raw HPGL text content.

    Returns:
        Tuple of ``(points, arcs)`` where ``points`` is a list of ``(x, y)``
        pairs and ``arcs`` is a list of :class:`ArcExtent` records.
    """
    points: List[Tuple[int, int]] = []
    arcs: List[ArcExtent] = []

    current_x = 0
    current_y = 0

    # A command token starts with two letters; capture the mnemonic and the
    # parameter string separately so AA parameters (which include a trailing
    # angle) are not mistaken for coordinate pairs. The angle may carry a
    # decimal point (font glyph sweeps are stored to 3 decimals).
    for match in re.finditer(r"(PA|PU|PD|AA)([\d,\.\-]+)", content):
        cmd = match.group(1)
        parts = [p for p in match.group(2).split(",") if p != ""]

        if cmd == "AA":
            # AA takes (center_x, center_y, angle); radius is implicit from
            # the current pen position.
            if len(parts) >= 3:
                try:
                    cx, cy = int(float(parts[0])), int(float(parts[1]))
                    sweep = float(parts[2])
                except ValueError:  # pragma: no cover - malformed numeric token
                    continue
                radius = math.hypot(current_x - cx, current_y - cy)
                start_angle = math.degrees(math.atan2(current_y - cy, current_x - cx))
                arcs.append(
                    ArcExtent(
                        cx=cx,
                        cy=cy,
                        radius=int(round(radius)),
                        start_angle=start_angle,
                        sweep_angle=sweep,
                    )
                )
                # Advance the pen to the arc's end point. Chained arcs (the
                # border ellipse/rounded-rect chains, and EngraveLab's
                # ``PD;AA`` glyph runs) each start where the previous ended;
                # leaving the pen on the arc START would measure the next
                # arc's radius from the wrong point, over-measuring a
                # contiguous chain's swept extent (a 40-arc ellipse border
                # overshoots its box by ~0.4in). The end is derived with the
                # core parser's ``AA`` geometry and rounded to integer units
                # (the emission floor), matching how PU/PD positions are read.
                end_angle = math.radians(start_angle) + math.radians(sweep)
                current_x = int(round(cx + radius * math.cos(end_angle)))
                current_y = int(round(cy + radius * math.sin(end_angle)))
            continue

        try:
            values = [int(float(p)) for p in parts]
        except ValueError:  # pragma: no cover - malformed numeric token
            continue

        for i in range(0, len(values) - 1, 2):
            current_x, current_y = values[i], values[i + 1]
            points.append((current_x, current_y))

    return points, arcs


def _transform_hpgl_coordinates(
    content: str,
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    translate_x: int = 0,
    translate_y: int = 0,
    flip_y_span: Optional[int] = None,
    flip_y_axis: bool = False,
) -> str:
    """Apply an affine transform to every coordinate in HPGL content.

    Handles ``PA``/``PU``/``PD`` coordinate pairs and ``AA`` arc commands.
    For arcs, the center is transformed like any point and the sweep angle
    sign is inverted when the Y axis is mirrored (``flip_y_axis``), which
    preserves the circle's orientation under the reflection.

    Args:
        content: Raw HPGL text content.
        scale_x: Multiplicative scale applied to X coordinates.
        scale_y: Multiplicative scale applied to Y coordinates.
        translate_x: Additive offset applied to X coordinates (plotter units).
        translate_y: Additive offset applied to Y coordinates (plotter units).
        flip_y_span: When set, Y coordinates are mirrored across the
            centerline implied by this total span (``y' = span - y``) before
            any translation. Used by the device-convention Y inversion.
        flip_y_axis: When True, arc sweep angles are negated. Should be set
            together with ``flip_y_span``.

    Returns:
        Transformed HPGL content.
    """

    def _map_y(y: float) -> float:
        if flip_y_span is not None:
            y = flip_y_span - y
        return y * scale_y + translate_y

    def _map_x(x: float) -> float:
        return x * scale_x + translate_x

    def _transform(match: re.Match[str]) -> str:
        cmd = match.group(1)
        parts = [p for p in match.group(2).split(",") if p != ""]
        try:
            values = [float(p) for p in parts]
        except ValueError:  # pragma: no cover - malformed numeric token
            return match.group(0)

        if cmd == "AA":
            if len(values) < 3:  # pragma: no cover - malformed arc
                return match.group(0)
            cx = _map_x(values[0])
            cy = _map_y(values[1])
            angle = -values[2] if flip_y_axis else values[2]
            # Coordinates follow the integer plotter-unit contract, but the
            # sweep keeps its decimals (font glyph sweeps carry 3): huge
            # radius arcs make even half a degree of rounding a visible
            # positional error. Integral sweeps (drill holes) emit bare
            # integers, keeping hole output bit-identical.
            angle_text = str(int(angle)) if angle == int(angle) else f"{angle:.3f}"
            return f"AA{int(round(cx))},{int(round(cy))},{angle_text}"

        out: List[str] = []
        for i, value in enumerate(values):
            mapped = _map_x(value) if i % 2 == 0 else _map_y(value)
            out.append(str(int(round(mapped))))
        return f"{cmd}{','.join(out)}"

    return re.sub(r"(PA|PU|PD|AA)([\d,\.\-]+)", _transform, content)


def extract_bounds_from_plt(plt_content: str) -> Tuple[float, float, float, float]:
    """Extract coordinate bounds from HPGL PLT content.

    Parses PA, PU (Pen Up), and PD (Pen Down) commands to find the
    minimum and maximum coordinates. Converts from plotter units
    (``HPGL_UNITS_PER_INCH`` units = 1 inch) to inches.

    Args:
        plt_content: Raw HPGL text content.

    Returns:
        Tuple of (x_min, y_min, x_max, y_max) in inches.

    Raises:
        ValueError: If no valid coordinates found in PLT content.
    """
    x_coords: list[float] = []
    y_coords: list[float] = []

    points, arcs = _collect_hpgl_geometry(plt_content)

    for x, y in points:
        x_coords.append(x)
        y_coords.append(y)

    # Arcs contribute their *swept* extent (not the full circle) so
    # huge-radius best-fit glyph arcs measure tight while drill holes
    # (four quarter arcs) still cover their whole circle.
    for arc in arcs:
        x_min_a, y_min_a, x_max_a, y_max_a = arc.swept_bounds()
        x_coords.extend((x_min_a, x_max_a))
        y_coords.extend((y_min_a, y_max_a))

    if not x_coords or not y_coords:
        raise ValueError("No valid coordinates found in PLT content")

    # Convert from plotter units (HPGL_UNITS_PER_INCH units = 1 inch) to inches
    x_min = units_to_inches(min(x_coords))
    x_max = units_to_inches(max(x_coords))
    y_min = units_to_inches(min(y_coords))
    y_max = units_to_inches(max(y_coords))

    return x_min, y_min, x_max, y_max


def _export_to_plt_with_postprocessing(
    doc: vp.Document,
    output_path: Path,
    label: ResolvedLabel,
    text_pens: Optional[Iterable[int]] = None,
    text_blocks: Optional[Mapping[int, Sequence[TextBlock]]] = None,
    band_center_offset_inches: float = 0.0,
    boundary_hpgl: str = "",
    holes_hpgl: str = "",
    top_line_ink: Ink = (),
    bottom_line_ink: Ink = (),
) -> None:
    """Export vpype Document to PLT for a single label.

    Each label is rendered independently. Instead of using vpype's write_hpgl()
    which applies complex coordinate transformations, we manually generate HPGL
    commands from the LineCollection to preserve coordinate fidelity.

    Process:
    1. Extract coordinates directly from vpype LineCollection (units are inches)
       and convert them losslessly to integer plotter units
       (``HPGL_UNITS_PER_INCH`` per inch). Arc-native
       text layers arrive as :class:`TextBlock` tuples (``text_blocks``) and
       emit their ``AA`` arcs verbatim.
    2. Emit native HPGL for boundary (rectangle/ellipse) and holes (drill circles)
       to preserve polyline continuity and avoid fragmentation.
    3. Center the text pen(s) vertically within label bounds (one shared
       delta across every text pen so multi-cutter text blocks stay aligned).
    4. Invert the Y-axis to device convention for upright display.

    No uniform scaling is applied because ``_linecollection_to_hpgl`` already
    produces coordinates at nominal scale; rescaling would distort footprints.

    Args:
        doc: The vpype Document to export (text layers only; boundary/holes
            are supplied separately as native HPGL).
        output_path: Destination PLT file (or its parent when synthetic).
        label: The label being rendered (used to get expected dimensions).
        text_pens: Pen numbers carrying text geometry (one per cutter pen
            when a pen map is in use). Defaults to the historical single
            text pen (``SP1``). Boundary (``SP2``) and hole (``SP3``) pens
            are never centered.
        text_blocks: Optional mapping of text pen number to the positioned
            arc-native blocks emitted on that pen (see
            :func:`_render_text_lines_by_pen`). When supplied, those pens
            emit native PU/PD/AA instead of vpype layers.
        band_center_offset_inches: Offset for band centering (see
            :func:`_center_text_layer_vertically`).
        boundary_hpgl: Native HPGL commands for the label boundary (rectangle
            or ellipse), emitted on ``SP2``. Empty string for degenerate labels.
        holes_hpgl: Native HPGL commands for drill holes (circles as arcs),
            emitted on ``SP3``. Empty string when the label has no holes.
        top_line_ink: The top text line's engraved strokes in the renderer's
            own inch frame, handed to the gap-balance solve so it measures ink
            rather than the block's swept box (see
            :func:`_center_text_layer_vertically`). Ink is the only metric --
            an empty line makes the solve decline rather than measure a box.
        bottom_line_ink: The same for the bottom text line.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Manually generate HPGL from the boundary polylines and the arc-native
    # text blocks. Drill holes are emitted as native HPGL arcs (pen 3)
    # alongside them.
    hpgl_content = _linecollection_to_hpgl(
        doc,
        boundary_hpgl=boundary_hpgl,
        holes_hpgl=holes_hpgl,
        text_blocks=text_blocks,
    )

    # Write to file
    output_path.write_text(hpgl_content, encoding="utf-8")

    # NOTE: No uniform scaling is applied here. ``_linecollection_to_hpgl``
    # already converts vpype inches directly to plotter units (HPGL_UNITS_PER_INCH
    # units), so the boundary rectangle spans exactly [0,w]x[0,h]. Rescaling
    # against combined text+boundary bounds would compress geometry whenever
    # ftext glyph descenders extend below y=0, distorting label footprints and
    # causing overlapping borders after bin-packing.

    # Center the text pen(s) vertically within label bounds
    center_pens: frozenset[int] = (
        frozenset({LAYER_TEXT}) if text_pens is None else frozenset(text_pens)
    )
    _center_text_layer_vertically(
        output_path,
        label,
        text_pens=center_pens,
        band_center_offset_inches=band_center_offset_inches,
        # The hole-diameter centering shift plus the Phase-2b collision slide:
        # both lower the expected center, and the collision checks measure the
        # sum (see collision.detection._frame_shift_y), so the emitted geometry
        # must apply it exactly once, here.
        hole_aware_vertical_shift_inches=(
            label.hole_aware_vertical_shift_inches + label.collision_vertical_shift_inches
        ),
        # Gap-balanced centering is opt-in per label (and the shop default): the
        # rule itself declines on every label it does not address, so passing
        # the label's flag is the whole gate.
        balance=bool(label.balanced_centering),
        top_line_ink=top_line_ink,
        bottom_line_ink=bottom_line_ink,
    )

    # Invert Y-axis to device convention so rendered labels display upright.
    # ftext emits glyphs in plotter convention (+y up), but the plotting /
    # HPGL device convention uses +y downward. Without this flip the text is
    # upside-down when visualized (see debug_visualize_text_only.py).
    _flip_y_coordinates_in_plt(output_path)


def _linecollection_to_hpgl(
    doc: vp.Document,
    boundary_hpgl: str = "",
    holes_hpgl: str = "",
    text_blocks: Optional[Mapping[int, Sequence[TextBlock]]] = None,
) -> str:
    """Convert vpype Document to raw HPGL commands.

    Manually generates HPGL from LineCollections instead of using vpype's
    write_hpgl() to preserve coordinate fidelity. vpype's export applies
    complex coordinate transformations that distort text height.

    Coordinates are converted from inches (vpype units) to plotter units
    (``HPGL_UNITS_PER_INCH`` units = 1 inch).

    Args:
        doc: The vpype Document containing line collections for each pen (text
            layers only; boundary and holes are supplied separately).
        boundary_hpgl: Native HPGL for the label boundary (rectangle/ellipse),
            emitted on ``SP2``. Empty string for degenerate labels.
        holes_hpgl: Native HPGL for drill holes (circles as arcs), emitted on
            ``SP3``. Empty string when the label has no holes.
        text_blocks: Optional mapping of text pen number to arc-native
            :class:`TextBlock` tuples (see :func:`_render_text_lines_by_pen`).
            Those pens emit ``PU``/``PD``/``AA`` directly (arcs preserved,
            polyline strokes bit-identical to the historical
            ``PU{first};PD{rest}`` batching); pens present in BOTH this map
            and ``doc`` are emitted from the map only.

    Returns:
        Raw HPGL/PLT content as a string.
    """
    lines = [
        "IN",  # Initialize
        "PA",  # Header terminator (EngraveLab reference framing)
    ]

    # Track if we've added any content to know if we need footer
    has_content = False
    skipped_first_pu0_0 = False  # Track if we've skipped the initial PU0,0

    block_pens = {pen for pen, blocks in (text_blocks or {}).items() if blocks}

    # Process every pen carrying geometry, in ascending pen order: arc-native
    # text blocks (pen 1 and per-cutter pens 4+, see build_cutter_pen_map) and
    # polyline document layers (2 the boundary); drill holes are emitted
    # separately as native arcs under SP3.
    for pen_num in sorted(set(doc.layers) | block_pens):
        blocks = text_blocks.get(pen_num) if text_blocks is not None else None
        if blocks:
            # Arc-native text layer: every stroke emits PU-led (PU/PD/AA), so
            # the layer never starts with a bare PD and the origin-skip
            # optimization below is a boundary-rectangle concern only.
            if not any(not stroke.is_empty for block in blocks for stroke in block.strokes):
                continue
            has_content = True
            lines.append(f"SP{pen_num}")
            for block in blocks:
                for stroke in block.strokes:
                    if stroke.is_empty:
                        continue
                    lines.append(stroke.to_hpgl())
            continue

        lc = doc.layers.get(pen_num)
        if lc is None or lc.is_empty():
            continue

        # Select this pen
        lines.append(f"SP{pen_num}")
        has_content = True

        # Extract segments from LineCollection
        for segment in lc:
            # `# pyright: ignore` — the LineCollection stubs type every element
            # as a non-empty array; matplotlib hands back None holes in practice
            # (and the ftext adapter below has the same defensive shape).
            if segment is None or len(segment) == 0:  # pyright: ignore[reportUnnecessaryComparison]
                continue

            # Convert from inches to plotter units (device scale)
            points = []
            for point in segment:
                x_plotter = inches_to_units(point.real)
                y_plotter = inches_to_units(point.imag)
                points.append((x_plotter, y_plotter))

            if not points:
                continue

            # Start with PU (pen up) to first point
            x, y = points[0]

            # Skip the redundant initial pen-up when a segment genuinely begins
            # at the origin. This avoids emitting an extra "PU0,0;" that would be
            # duplicated by assembly. Crucially, we must NOT drop any vertices:
            # closed shapes (e.g. boundary rectangles) begin AND end at the
            # origin, so dropping points[0] here would remove a real corner and
            # leave an open outline.
            if not skipped_first_pu0_0 and x == 0 and y == 0:
                skipped_first_pu0_0 = True
                # Emit ALL points (including the leading origin vertex) as PD so
                # closed loops remain geometrically closed. The pen-up to (0,0)
                # is omitted here because assembly supplies it.
                pd_coords = ",".join(f"{px},{py}" for px, py in points)
                lines.append(f"PD{pd_coords}")
            else:
                lines.append(f"PU{x},{y}")

                # Draw to remaining points with PD (pen down)
                if len(points) > 1:
                    pd_coords = ",".join(f"{x},{y}" for x, y in points[1:])
                    lines.append(f"PD{pd_coords}")

    # Boundary (pen 2) is emitted as native polyline commands rather than
    # via vpype LineCollection, to preserve continuity (avoiding fragmentation
    # of ellipses and large polygons).
    if boundary_hpgl:
        lines.append("SP2")
        lines.append(boundary_hpgl)
        has_content = True

    # Drill holes (pen 3) are emitted as native arc commands rather than
    # polylines, so they arrive pre-rendered instead of via the document.
    if holes_hpgl:
        lines.append("SP3")
        lines.append(holes_hpgl)
        has_content = True

    # End sequence - no PU command in footer, let assembly add it
    if has_content:
        lines.append("SP")

    result = ";".join(lines) + ";"
    return result


def _section_x_coords(section: str) -> List[int]:
    """Collect every X extent in one pen section (points + swept arcs).

    The mirror of :func:`_center_text_layer_vertically`'s local Y collector:
    the horizontal span of a section's *swept* geometry, which the gap
    measurements need because a rounded label's border closes in on the left
    and right, so a block's corners are what come near.
    """
    section_points, section_arcs = _collect_hpgl_geometry(section)
    xs: List[int] = [x for x, _y in section_points]
    for arc in section_arcs:
        x_min, _y_min, x_max, _y_max = arc.swept_bounds()
        xs.append(int(math.floor(x_min)))
        xs.append(int(math.ceil(x_max)))
    return xs


def _arc_to_polyline(arc: ArcExtent) -> Tuple[Tuple[float, float], ...]:
    """Return an ``AA`` arc's swept outline as a polyline, in inches.

    The hole-side and border-side gaps are measured with
    :func:`~plt_optimizer.generate.collision.geometry.polyline_gap`, which walks
    polyline segments; a full circle closes on itself, and an arc is sampled
    finely enough that the chord error is far below one plotter unit.
    """
    steps = max(8, int(math.ceil(abs(arc.sweep_angle) / (math.pi / 24))))
    radius = arc.radius / HPGL_UNITS_PER_INCH
    cx = arc.cx / HPGL_UNITS_PER_INCH
    cy = arc.cy / HPGL_UNITS_PER_INCH
    return tuple(
        (
            cx + radius * math.cos(arc.start_angle + arc.sweep_angle * i / steps),
            cy + radius * math.sin(arc.start_angle + arc.sweep_angle * i / steps),
        )
        for i in range(steps + 1)
    )


def _section_polylines_in_inches(section: str) -> List[Tuple[Tuple[float, float], ...]]:
    """Return one pen section's drawn paths, in inches.

    Consecutive ``PA``/``PD`` points form a polyline (a label border emits its
    four corners as one path); each ``AA`` arc forms its own, so a border's
    swept ink is the set of paths that actually engrave.

    Only valid for a pen whose coordinates are all pen-down draws (the text
    layer). A **border** must go through :func:`_section_border_ink_in_inches`,
    which knows rapid moves from engraved ones.
    """
    points, arcs = _collect_hpgl_geometry(section)
    paths: List[Tuple[Tuple[float, float], ...]] = [
        tuple((x / HPGL_UNITS_PER_INCH, y / HPGL_UNITS_PER_INCH) for x, y in points)
    ]
    if len(paths[0]) < 2:
        paths.pop(0)
    paths.extend(_arc_to_polyline(arc) for arc in arcs)
    return paths


def _section_border_ink_in_inches(section: str) -> List[Tuple[Tuple[float, float], ...]]:
    """Return one boundary pen section's **engraved** ink, in inches.

    Two kinds of engraved path, walked in emission order:

    * every ``AA`` arc, sampled by :func:`_arc_to_polyline` (a round label is
      four quadrants; a rounded rectangle is four corner arcs plus edge runs);
    * every **pen-down** line run -- a ``PA``/``PD`` that carries coordinates
      while the pen is down, started from the position the pen was left at.

    The raw point list is **not** ink, which is what makes this separate from
    :func:`_section_polylines_in_inches`. A border emits one
    ``PU x,y;PD;AA cx,cy,sweep`` group per arc, so the ``PU`` positions are
    *rapid* moves onto each arc's start. Connecting them into a polyline
    fabricates a phantom inscribed polygon -- a diamond through the four
    cardinal points of a round label -- that the text block always crosses,
    which pins the border-side gap at exactly ``0.0`` and silently disables
    every gap rule on a round label.

    Args:
        section: One pen section's HPGL body (the boundary layer).

    Returns:
        Ink paths in inches, label-local, +y up.
    """
    u = HPGL_UNITS_PER_INCH
    _points, arcs = _collect_hpgl_geometry(section)
    paths: List[Tuple[Tuple[float, float], ...]] = [_arc_to_polyline(arc) for arc in arcs]

    stroke: List[Tuple[float, float]] = []
    pen_down = False
    pos: Optional[Tuple[float, float]] = None

    def _flush() -> None:
        if len(stroke) > 1:
            paths.append(tuple(stroke))
        stroke.clear()

    for match in re.finditer(r"(PA|PU|PD|AA)([\d,\.\-]*)", section):
        cmd = match.group(1)
        values = [p for p in match.group(2).split(",") if p != ""]
        if cmd == "AA":
            # An arc engraves on its own (recorded above); the pen is left on
            # its END, so a line run that follows starts there, not at the
            # arc's start. Same geometry the collector uses.
            if len(values) >= 3 and pos is not None:
                try:
                    cx = int(float(values[0])) / u
                    cy = int(float(values[1])) / u
                    sweep = float(values[2])
                except ValueError:  # pragma: no cover - malformed numeric token
                    continue
                radius = math.hypot(pos[0] - cx, pos[1] - cy)
                end = math.atan2(pos[1] - cy, pos[0] - cx) + math.radians(sweep)
                pos = (cx + radius * math.cos(end), cy + radius * math.sin(end))
            continue
        coords: List[Tuple[float, float]] = []
        for i in range(0, len(values) - 1, 2):
            try:
                coords.append((int(float(values[i])) / u, int(float(values[i + 1])) / u))
            except ValueError:  # pragma: no cover - malformed numeric token
                break
        if not coords:
            # ``PD;`` with no coordinates: a pure pen-state change (the
            # emitter's arc preamble).
            pen_down = cmd == "PD"
            continue
        if cmd == "PU":
            _flush()
            pen_down = False
            pos = coords[-1]
            continue
        if cmd == "PD":
            pen_down = True
        if pen_down:
            if not stroke and pos is not None:
                stroke.append(pos)
            stroke.extend(coords)
        pos = coords[-1]
    _flush()
    return paths


def _section_circles_in_inches(section: str) -> List[Tuple[float, float, float]]:
    """Return one pen section's arc circles ``(cx, cy, radius)``, in inches.

    A drill hole emits as a full circle (one ``AA`` arc, or a few contiguous
    ones), so the section's arcs are the holes -- already *engraved* radii, the
    cutter kerf included by the emitter that drew them.
    """
    _points, arcs = _collect_hpgl_geometry(section)
    return [
        (
            arc.cx / HPGL_UNITS_PER_INCH,
            arc.cy / HPGL_UNITS_PER_INCH,
            arc.radius / HPGL_UNITS_PER_INCH,
        )
        for arc in arcs
    ]


def _balance_shift_inches(
    label: ResolvedLabel,
    parts: Sequence[str],
    text_pens: Set[int],
    block_x_min: float,
    block_y_min: float,
    block_x_max: float,
    block_y_max: float,
    lift_units: float,
    top_line_ink: Ink = (),
    bottom_line_ink: Ink = (),
) -> float:
    """Return the gap-balancing shift for a one-sided-hole label, in inches.

    The renderer's thin adapter to
    :func:`plt_optimizer.generate.collision.balance.balance_shift`, which owns
    the rule (side selection, adjacency, band clamp, travel cap, no-op guards).
    This function only reads the label's own emitted geometry -- the drill
    circles on the hole pen, the border ink on the boundary pen -- and converts
    plotter units to the label-local inches the solve works in.

    Positive moves the block up, in the same direction as
    ``hole_aware_vertical_shift_inches`` moves it down.

    Args:
        label: The label being placed.
        parts: The pen-sectioned HPGL stream (see
            :func:`_center_text_layer_vertically`'s split).
        text_pens: Pens carrying the text block (unused by the solve: the block
            box is passed in, already measured over those pens).
        block_x_min: Swept left edge of the text block, plotter units, in the
            pre-centering frame of ``parts``.
        block_y_min: Swept bottom edge of the text block in that frame.
        block_x_max: Swept right edge of the text block in that frame.
        block_y_max: Swept top edge of the text block in that frame.
        lift_units: The legacy centering shift about to be applied to the text
            pens, in plotter units. The block is measured where that shift
            leaves it: the border ink and the drill circles are already
            label-local, so measuring the pre-centering ink against them is off
            by the whole centering shift.
        top_line_ink: The engraved strokes of the block's top text line
            (label-local inches, ``+y`` up, pre-centering frame), lifted here
            by ``lift_units``. The gaps are measured on this ink -- a bounding
            box reads the block's corners, which on a round label stick out
            past every stroke. Ink is the only metric: an empty line makes the
            solve decline rather than measure a box.
        bottom_line_ink: The same for the block's bottom text line.

    Returns:
        The shift to add to the block's placement (inches); ``0.0`` for any
        label this rule does not address (holes on both sides, no lone vertical
        hole, no border ink, a block that centering cannot balance).
    """
    u = HPGL_UNITS_PER_INCH
    # The rule measures what the plotter cuts, so it reads the label's own
    # emitted geometry: the drill circles on the hole pen (radii the emitter
    # already widened by the cutter kerf) and the border ink on the boundary
    # pen. Both are label-local, +y up, in plotter units.
    holes: List[BalanceCircle] = []
    border_ink: List[Polyline] = []
    for i in range(1, len(parts), 2):
        try:
            pen_id = int(parts[i][2:-1])
        except ValueError:  # pragma: no cover - SP token always numeric
            continue
        if pen_id == LAYER_HOLES:
            holes.extend(
                BalanceCircle(cx, cy, radius)
                for cx, cy, radius in _section_circles_in_inches(parts[i + 1])
            )
        elif pen_id == LAYER_BOUNDARY:
            border_ink.extend(_section_border_ink_in_inches(parts[i + 1]))

    # The stroke ink arrives in the pre-centering frame (the renderer's own
    # inches, +y up) and must be lifted by the centering move to sit where the
    # block actually lands -- the same lift the block's faces get above.
    lift_in = lift_units / u
    solve = balance_shift(
        label,
        BalanceGeometry(
            block_bottom=(block_y_min + lift_units) / u,
            block_top=(block_y_max + lift_units) / u,
            block_x_min=block_x_min / u,
            block_x_max=block_x_max / u,
            holes=tuple(holes),
            border_ink=tuple(border_ink),
            top_line_ink=tuple(tuple((x, y + lift_in) for x, y in poly) for poly in top_line_ink),
            bottom_line_ink=tuple(
                tuple((x, y + lift_in) for x, y in poly) for poly in bottom_line_ink
            ),
            legacy_travel_inches=lift_in,
        ),
    )
    return 0.0 if solve is None else solve.delta


def _center_text_layer_vertically(
    file_path: Path,
    label: ResolvedLabel,
    text_pens: Iterable[int] = (LAYER_TEXT,),
    band_center_offset_inches: float = 0.0,
    hole_aware_vertical_shift_inches: float = 0.0,
    balance: bool = False,
    top_line_ink: Ink = (),
    bottom_line_ink: Ink = (),
) -> None:
    """Center the text pen(s) vertically within label bounds after scaling.

    After export and scaling, the text coordinates need to be shifted
    vertically to center them within the label. This function:

    1. Extracts Y coordinates from every text pen section (union across all
       pens in ``text_pens``; borders/holes are never moved)
    2. Calculates the expected center position
    3. Applies one shared Y adjustment to every text pen section

    A single shared delta (computed from the union of all text-pen
    coordinates) keeps multi-cutter text blocks vertically aligned with
    each other -- centering each pen independently would shift lines of
    different cutters apart.

    This is the **authoritative** vertical placement of the text: the renderer
    centers the block on ``y = 0`` in its own frame, and this function moves
    that block to its final position in the label, so any centering rule must
    be applied here (a rule applied only to the render frame is silently
    undone by this shift).

    Args:
        file_path: Path to the PLT file (after scaling).
        label: The label being rendered (for dimensions and margins).
        text_pens: Pen numbers carrying text geometry. Defaults to the
            historical single text pen (``SP1``).
        band_center_offset_inches: Offset from the ink center to the
            baseline-to-capline band center in the render frame (inches, ``> 0``
            when descenders hang below). When band centering is active the band
            -- not the ink -- must land on the inner-area center, so the target
            is lowered by this amount. ``0.0`` (the default) centers the ink,
            the historical behavior.
        hole_aware_vertical_shift_inches: Vertical shift in inches to account
            for asymmetric top/bottom holes (positive = downward). Computed
            from ``label.hole_aware_vertical_shift_inches``. ``0.0`` (the
            default) applies no shift.
        balance: Evaluate gap-balanced centering for a label with a lone top
            (or bottom) hole, so the block's gap to that hole equals its gap to
            the opposite label border (see
            :func:`~plt_optimizer.generate.collision.balance.solve_balance`).
            ``False`` (the default) keeps the legacy margin-centering exactly.
            When ``True`` the rule still defers to the label's own
            ``balanced_centering`` flag, and it is inert on every label it does
            not address: holes on both sides, no vertical hole, no border ink to
            measure against, or a block that centering cannot balance.
        top_line_ink: The engraved strokes of the block's top text line in the
            pre-centering frame (label-local inches, ``+y`` up), as
            :func:`~plt_optimizer.generate.text_geometry.TextBlock.as_ink`
            returns them. The gaps are measured on this ink, so a label whose
            text is narrower than its block span balances on the ink the plotter
            actually cuts. Empty (the default) falls back to the block's swept
            box.
        bottom_line_ink: The same for the block's bottom text line; identical to
            ``top_line_ink`` on a one-line label.
    """
    pens = {int(pen) for pen in text_pens}
    content = file_path.read_text(encoding="utf-8")

    # Split the HPGL stream into pen sections:
    # [prefix, "SP1;", body, "SP2;", body, ...]
    section_pattern = r"(SP\d+;)"
    parts = re.split(section_pattern, content)

    def _section_y_coords(section: str) -> List[int]:
        """Collect every Y extent in one pen section (points + swept arcs).

        Arc (``AA``) commands contribute their *swept* Y extent so
        arc-bearing text (PLT-extracted fonts) centers on the real cut
        rather than on chord vertices.
        """
        section_points, section_arcs = _collect_hpgl_geometry(section)
        ys: List[int] = [y for _x, y in section_points]
        for arc in section_arcs:
            _x_min, y_min, _x_max, y_max = arc.swept_bounds()
            ys.append(int(math.floor(y_min)))
            ys.append(int(math.ceil(y_max)))
        return ys

    # Union of Y coordinates across all text pens centers the whole block.
    y_coords: List[int] = []
    x_coords: List[int] = []
    for i in range(1, len(parts), 2):
        try:
            pen_id = int(parts[i][2:-1])
        except ValueError:  # pragma: no cover - SP token always numeric
            continue
        if pen_id in pens:
            y_coords.extend(_section_y_coords(parts[i + 1]))
            x_coords.extend(_section_x_coords(parts[i + 1]))

    if not y_coords:
        # No text layer found
        return

    # Calculate text bounds (in plotter units, post-scaling)
    text_y_min = min(y_coords)
    text_y_max = max(y_coords)

    # Expected center position (in plotter units: HPGL_UNITS_PER_INCH per
    # inch). Band centering lowers the target by the ink-to-band offset so the
    # band, not the ink, lands on the inner-area center. Hole-aware shift
    # adjusts for asymmetric top/bottom holes.
    v_margin_units = label.v_margin * HPGL_UNITS_PER_INCH
    label_height_units = label.height * HPGL_UNITS_PER_INCH
    available_height_units = label_height_units - (2 * v_margin_units)
    expected_center_y = v_margin_units + available_height_units / 2.0
    expected_center_y -= band_center_offset_inches * HPGL_UNITS_PER_INCH
    expected_center_y -= hole_aware_vertical_shift_inches * HPGL_UNITS_PER_INCH
    # Current center of text
    current_center_y = (text_y_min + text_y_max) / 2.0

    # Calculate adjustment
    y_adjustment = expected_center_y - current_center_y

    if balance and label.balanced_centering and x_coords:
        # Gap-balanced centering. The block is measured where the legacy
        # centering above leaves it (that shift is applied to the whole file in
        # one move), because the border ink and the holes are already in this
        # label-local frame -- measuring the pre-centering ink against them is
        # off by the whole centering shift.
        y_adjustment += (
            _balance_shift_inches(
                label,
                parts,
                pens,
                min(x_coords),
                text_y_min,
                max(x_coords),
                text_y_max,
                y_adjustment,
                top_line_ink=top_line_ink,
                bottom_line_ink=bottom_line_ink,
            )
            * HPGL_UNITS_PER_INCH
        )

    if abs(y_adjustment) < 0.1:
        # Already centered
        return

    logger.debug(
        f"_center_text_layer_vertically: {file_path.name} - "
        f"text pens={sorted(pens)} "
        f"text Y=[{text_y_min}, {text_y_max}] (center={current_center_y:.1f}), "
        f"expected center={expected_center_y:.1f}, "
        f"adjustment={y_adjustment:.1f} plotter units"
    )

    def adjust_coords_in_pen(coord_match: re.Match[str]) -> str:
        """Shift the Y coordinates of one coordinate or arc command.

        ``PA``/``PU``/``PD`` carry alternating X,Y pairs (odd indices shift).
        ``AA`` carries ``(center_x, center_y, sweep)``: the center Y shifts,
        the center X and the (possibly decimal) sweep are preserved verbatim
        so arc geometry stays exact.
        """
        cmd = coord_match.group(1)
        coord_parts = coord_match.group(2).split(",")

        try:
            adjusted_parts = []
            for i, part in enumerate(coord_parts):
                if cmd == "AA" and i >= 2:  # sweep angle: never shifted
                    adjusted_parts.append(part)
                    continue
                val = int(float(part))
                if i % 2 == 1:  # Y coordinate (odd index)
                    adjusted_val = int(round(val + y_adjustment))
                    adjusted_parts.append(str(adjusted_val))
                else:  # X coordinate
                    adjusted_parts.append(part)
            return f"{cmd}{','.join(adjusted_parts)}"
        except (ValueError, IndexError):
            return coord_match.group(0)

    # Apply the shared adjustment to every text pen section (points + arcs).
    coord_pattern_in_pen = r"(PA|PU|PD|AA)([\d,\.\-]+)"
    for i in range(1, len(parts), 2):
        try:
            pen_id = int(parts[i][2:-1])
        except ValueError:  # pragma: no cover - SP token always numeric
            continue
        if pen_id in pens:
            parts[i + 1] = re.sub(coord_pattern_in_pen, adjust_coords_in_pen, parts[i + 1])

    modified_content = "".join(parts)

    file_path.write_text(modified_content, encoding="utf-8")


def _flip_y_coordinates_in_plt(file_path: Path) -> None:
    """Invert Y-axis coordinates to device (HPGL/display) convention.

    ftext emits glyphs in plotter convention with +y pointing up from the
    baseline. The plotting and HPGL device conventions use +y downward, so
    without this flip rendered text appears upside-down when visualized.

    Mirrors every Y coordinate across the vertical centerline of all content:
        y_flipped = (min_y + max_y) - y

    This keeps bounds non-negative after translation-to-origin and preserves
    label height while correcting orientation. Applies uniformly to all pen
    layers so text, borders, and holes stay aligned.

    Args:
        file_path: Path to the PLT file (after scaling/centering).
    """
    content = file_path.read_text(encoding="utf-8")

    # Extract ALL coordinates and arcs across every layer. Arc extents are
    # included (swept, not full circle) so the mirror centerline accounts for
    # the real cut, keeping holes and glyph arcs aligned with text and borders.
    points, arcs = _collect_hpgl_geometry(content)
    all_y: list[int] = [y for _x, y in points]
    for arc in arcs:
        _x_min_a, y_min_a, _x_max_a, y_max_a = arc.swept_bounds()
        all_y.extend((int(math.floor(y_min_a)), int(math.ceil(y_max_a))))

    if not all_y:
        return

    min_y = min(all_y)
    max_y = max(all_y)

    # Mirror across the vertical centerline (y' = span - y). Arc centers are
    # mirrored like any point and their sweep angles are negated so the
    # reflected circles keep their orientation.
    modified_content = _transform_hpgl_coordinates(
        content, flip_y_span=min_y + max_y, flip_y_axis=True
    )
    file_path.write_text(modified_content, encoding="utf-8")

    logger.debug(
        f"_flip_y_coordinates_in_plt: {file_path.name} - "
        f"mirrored Y across centerline (min_y={min_y}, max_y={max_y})"
    )


# ============================================================================
# Local rendering functions (render at 0,0 without translation)
# ============================================================================


def compress_line_to_width(
    line_block: TextBlock,
    available_width: float,
    max_h_compress: float,
    label_id: str,
    line_text: Optional[str] = None,
    *,
    preserve_arcs: bool = True,
    natural_width: Optional[float] = None,
) -> TextBlock:
    """Uniformly compress a rendered text line horizontally to fit the margin box.

    Margin precedence for width: when the rendered line is wider than the
    label's inner content area (``available_width``), every X coordinate is
    scaled toward the line's left edge by a uniform factor (Y is untouched),
    so glyphs, kerning, and inter-character spacing all compress together
    (uniform line compression). The scale is bounded by ``max_h_compress``
    via :func:`compute_horizontal_scale`; lines that already fit, or labels
    where compression is disabled (``max_h_compress == 0.0``), are returned
    unchanged.

    Arcs cannot survive the non-uniform X scale exactly, so a compressed
    line's arcs are refit with a chain of circular ``AA`` arcs (bounded
    deviation, see :meth:`TextBlock.compress_x`) when ``preserve_arcs`` (the
    default), keeping the line arc-native; only arcs the refit cannot bound
    flatten to polylines, with a WARNING naming the label/line. Pass
    ``preserve_arcs=False`` to restore the historical polygonized output.

    Args:
        line_block: The rendered text block for a single text line.
        available_width: Inner content width in inches (label width minus
            both margins).
        max_h_compress: Maximum compression fraction in ``[0.0, 1.0]``.
        label_id: Identifier used in log messages.
        line_text: Optional rendered text of the line, included in log
            messages so warnings identify the offending line.
        preserve_arcs: Refit the compressed arcs with circular arcs (the
            default); ``False`` polygonizes them.
        natural_width: Width the fit is MEASURED AGAINST (see
            :func:`compute_horizontal_scale`); defaults to the block's own
            rendered width. A ``<space>`` line whose minima collapse renders
            WIDER than it is naturally -- the collapsed gaps are ink the line
            never paints, and ink the text gets to keep -- so the fit divides by
            the NATURAL width, not the rendered one. That is what lets a
            ``<space:0>`` line compress LESS than its bare-``<space>`` twin while
            both stay inside the same box.

    Returns:
        The original block when no compression is needed or allowed,
        otherwise a new horizontally compressed block.
    """
    bounds = line_block.bounds()
    if bounds is None:
        return line_block
    min_x, _min_y, max_x, _max_y = bounds
    rendered_width = max_x - min_x

    scale = compute_horizontal_scale(
        rendered_width, available_width, max_h_compress, natural_width=natural_width
    )
    if scale >= 1.0:
        return line_block

    compressed_width = rendered_width * scale
    line_desc = f" {line_text!r}" if line_text is not None else ""
    if compressed_width > available_width + 1e-9:
        logger.warning(
            "Label %s: text line%s compressed to %.1f%% (%.3fin -> %.3fin) but "
            "still exceeds the available inner width (%.3fin); increase "
            "max_h_compress, widen the label, or reduce margin.",
            label_id,
            line_desc,
            scale * 100.0,
            rendered_width,
            compressed_width,
            available_width,
        )
    else:
        logger.warning(
            "Label %s: text line%s horizontally compressed to fit margin "
            "(%.3fin -> %.3fin, scale %.3f).",
            label_id,
            line_desc,
            rendered_width,
            compressed_width,
            scale,
        )

    # Uniform X scaling anchored at the line's left edge; Y coordinates are
    # untouched so glyph height and vertical stacking are unaffected. The
    # caller re-centers the compressed line horizontally afterwards.
    context = f"of label {label_id}{line_desc}" if line_desc else f"of label {label_id}"
    return line_block.compress_x(scale, context=context, preserve_arcs=preserve_arcs)


def _apply_collision_compress(
    line_block: TextBlock,
    scale: float,
    context: str = "",
    *,
    preserve_arcs: bool = True,
) -> TextBlock:
    """Uniformly scale a rendered line horizontally by a collision-avoidance factor.

    Unlike :func:`compress_line_to_width` (which only engages when a line
    overflows the inner content area), this applies an unconditional uniform
    X scale produced by the text-hole collision resolution sweep. Y is
    untouched and the line's left edge is kept fixed; the caller re-aligns
    the compressed line afterwards. Arcs on a compressed line are refit with
    circular arcs (bounded deviation) when ``preserve_arcs``, and flatten
    (with a WARNING) only when the refit declines them.

    Args:
        line_block: The rendered text block for a single text line.
        scale: Uniform horizontal scale in ``(0.0, 1.0]``. ``1.0`` returns
            the block unchanged.
        context: Optional description for the arc-flattening WARNING.

    Returns:
        The original block when ``scale >= 1.0`` or bounds are
        unavailable, otherwise a new horizontally scaled block.
    """
    if scale >= 1.0:
        return line_block
    return line_block.compress_x(scale, context=context, preserve_arcs=preserve_arcs)


def _validated_glyph_groups(
    pairs: Optional[Sequence[Tuple[str, Sequence[int]]]],
    stroke_count: int,
) -> Tuple[Tuple[int, ...], ...]:
    """Validate a per-glyph stroke partition against the rendered stroke count.

    The partition is usable only when every stroke belongs to exactly one
    glyph group (the union of the groups is exactly ``range(stroke_count)``).
    Compression and translation preserve stroke counts 1:1, so a partition
    valid on the raw render stays valid on the positioned block.

    Args:
        pairs: ``(char, stroke_indices)`` pairs in text order, or ``None``.
        stroke_count: Number of strokes in the rendered block.

    Returns:
        One index tuple per glyph, in text order. Empty tuple when the
        partition is missing or does not cover every stroke exactly once.
    """
    if not pairs:
        return ()
    flat = [index for _char, indices in pairs for index in indices]
    if sorted(flat) != list(range(stroke_count)):
        return ()
    return tuple(tuple(indices) for _char, indices in pairs)


def _dynamic_space_fractions(line: ResolvedTextLine) -> Tuple[float, ...]:
    """Return the per-character ``<space>`` minimum widths of one resolved line.

    The gate mirrors :func:`_underline_render_gate`: a line with no parsed
    markup yields ``()`` and keeps the historical render path (bit-identical
    output, no extra kwargs on any renderer call). The widths are DERIVED from
    :attr:`ResolvedTextLine.styled_runs` (the property does the same), so a
    pre-pass that rewrites the line's text keeps every marker on its own gap.

    Args:
        line: The resolved text line.

    Returns:
        One minimum width per engraved character (aligned with ``plain_text``,
        in fractions of one normal space advance). A character WITHOUT a marker
        carries :data:`~plt_optimizer.generate.markup.UNSET_SPACE_FRACTION`
        (negative -- ``<space:0>`` is a legal marker whose minimum is ``0.0``, so
        no non-negative value can mean "unmarked"); a marker carries its own
        width (``>= 0.0``). A non-empty tuple marks a line that wants a
        dynamic-space render.
    """
    if not line.styled_runs:
        return ()
    if not any(run.style.has_dynamic_space for run in line.styled_runs):
        return ()
    return tuple(
        style.dynamic_space for run in line.styled_runs for style in (run.style,) * len(run.text)
    )


def _space_slot_indices(
    text: str,
    fractions: Sequence[float],
    glyph_count: int,
) -> Tuple[int, ...]:
    """Map a line's ``<space>`` markers onto its glyph partition.

    Both renderers EXCLUDE spaces from the per-glyph stroke partition (the PLT
    walk emits no strokes for a space, the TTF partition slices by per-glyph
    contour counts, which are ``0`` for a space -- see :func:`_glyph_chars`),
    so the partition's ``i``-th group is the ``i``-th NON-SPACE character. A
    marker is itself a space, so it never owns a group: it sits BETWEEN two
    glyphs, at the slot index of the first glyph to its right -- a marker in
    front of the first glyph (``<space>world``) therefore has slot ``0``, the
    LEADING inset that shifts every glyph and makes the tag the equivalent of
    right-alignment. A marker that
    trails every glyph has no such glyph (the text ends with it) and gets
    ``glyph_count``, which is how a trailing ``<space>`` still counts as a slot
    (its slack pulls the text to the left margin) without shifting any glyph
    right.

    Args:
        text: The rendered line's text (``plain_text`` order).
        fractions: Per-character minimum widths aligned with ``text`` (the
            full width, spaces included, from :func:`_dynamic_space_fractions`);
            a positive value marks a gap, ``0.0`` an ordinary character.
        glyph_count: Number of groups in the partition.

    Returns:
        The slot index of every marker, in text order; ``()`` when ``flags``
        does not cover ``text`` 1:1 (an unknown partition -- the caller then
        declines to expand).
    """
    if len(fractions) != len(text):
        return ()
    slots: List[int] = []
    glyphs_seen = 0
    pending = 0  # Consecutive markers not yet assigned a slot.
    for fraction, char in zip(fractions, text):
        if fraction != UNSET_SPACE_FRACTION and char != " ":
            # A ``<space:X>`` MINIMUM written on a non-space character: the
            # renderers draw that character (it owns a group) and advance by its
            # own width, so it reserves no gap. Counting it as a slot would
            # break the 1:1 marker/slot pairing and silently decline the whole
            # line's expansion.
            continue
        if fraction != UNSET_SPACE_FRACTION:
            pending += 1  # A marker: it owns no glyph, it widens the gap.
            continue
        # A glyph: every marker waiting to its left takes THIS group's index as
        # their slot (0 for a marker in front of the first glyph -- the leading
        # inset, which shifts the whole line rightwards).
        slots.extend([glyphs_seen] * pending)
        pending = 0
        glyphs_seen += 1
    slots.extend([glyph_count] * pending)  # Trailing marker(s): past the ink.
    return tuple(slots)


def _space_char_shifts(
    slots: Sequence[int],
    glyph_count: int,
    weights: Sequence[float],
) -> Tuple[float, ...]:
    """Split a line's per-slot width across its ``<space>`` markers.

    Each slot carries a signed WIDTH (:func:`_apply_space_expand` builds it as
    the slot's share of the line's fill plus the room its ``<space:X>`` minimum
    needs beyond the natural one-space gap). A slot moves only the glyphs to its
    RIGHT: a glyph whose index is AT or right of slot *k* rides the summed
    widths of the gaps up to and including *k*, so ``hello<space>world`` leaves
    ``hello`` exactly where the natural render put it and pushes ``world`` right
    by the fill (ink-left rides the left margin, ink-right the right), a leading
    ``<space>world`` rides the whole width rightwards (the TODO's right-alignment
    equivalence), and ``a<space>b<space>c`` lands three flush columns. The total
    is exact by construction (one telescoping prefix sum over the widths), so no
    1e-15 drift accumulates at any depth.

    Args:
        slots: The glyph-partition index of every marker, left to right (from
            :func:`_space_slot_indices`); a trailing marker is ``glyph_count``.
        glyph_count: Number of glyph groups in the rendered block.
        weights: The signed width of every slot, same order as ``slots``.

    Returns:
        The X shift of every glyph index (``glyph_count`` entries).
    """
    shifts = [0.0] * glyph_count
    if not slots:
        return tuple(shifts)
    # prefix[k] = the sum of the widths of slots 0..k-1, so the glyphs sitting
    # between slot k-1 and slot k all share prefix[k]: every gap opens to the
    # RIGHT of its left neighbour, which is what keeps the ink's left edge fixed
    # and lands the ink's right edge on the box.
    prefix = [0.0]
    for width in weights:
        prefix.append(prefix[-1] + width)
    total = prefix[-1]
    if total == 0.0:
        return tuple(shifts)
    for k, slot in enumerate(slots):
        shift = prefix[k]
        start = slots[k - 1] if k else 0
        for i in range(max(start, 0), min(slot, glyph_count)):
            shifts[i] = shift
    # Everything after the LAST marker: every slot sits to its LEFT, so the
    # glyph rides +total (a trailing gap pushes the TEXT right, which keeps it
    # on the left margin -- the box grows behind it).
    last = slots[-1]
    if last < glyph_count:
        for i in range(max(last, 0), glyph_count):
            shifts[i] = total
    return tuple(shifts)


def _space_slot_gaps(
    fractions: Sequence[float],
    fill_inches: float,
    space_advance_inches: float,
    text: str = "",
    space_gap_scale: float = 1.0,
) -> List[float]:
    """Return every ``<space>`` slot's final GAP WIDTH, in inches.

    The minimum ``X`` is a FLOOR, never a pre-shrink, and the two regimes fall
    out of the line's FILL:

    * **Roomy** (``fill > 0``) -- every marked gap starts at ONE normal space
      advance and absorbs fill in proportion to that baseline, so
      ``GG<space:0>GG`` engraves exactly like ``GG<space>GG``; a minimum below
      ``1.0`` is inert here, it only bites when the line is tight. A minimum
      above ``1.0`` carries its own baseline, so ``a<space>b<space:3>c`` still
      splits the fill 1:3;
    * **Tight** (``fill <= 0``, which is every compressed line) -- the minima
      ARE the gaps: ``X < 1`` contracts the gap below a normal space, which is
      the ``RELIEF`` a compressed line asks for (the natural render charged a
      full advance for that gap, so the ink lands inside the box the text was
      squeezed into), and ``X > 1`` keeps its floor and WINS OVER THE TEXT (the
      line overflows -- Pass A reserves the same figure, ``(X - 1) * advance``
      per marker, out of the text's room first).

    Shared by :func:`_apply_space_expand` (which shifts the glyphs) and the
    placement pass (which needs the same numbers to locate the ink inside the
    widened box), so the two can never drift.

    Args:
        fractions: Per-character minimum widths (negative = unmarked, see
            :func:`_dynamic_space_fractions`).
        fill_inches: The line's FILL (inches); ``<= 0`` selects the tight
            regime, where every gap stands at its own minimum.
        space_advance_inches: One normal space advance of this line.
        text: The line's text, aligned with ``fractions``. Pass it to count the
            slots exactly as :func:`_space_slot_indices` does (a minimum written
            on a non-space character is skipped there, so leaving ``text`` empty
            would make the two functions disagree and decline the line).

    Returns:
        The gap width of every marker, in text order (``[]`` with no marker).
    """
    if text:
        marker_widths = [
            fraction
            for fraction, char in zip(fractions, text)
            if fraction != UNSET_SPACE_FRACTION and char == " "
        ]
    else:
        marker_widths = [f for f in fractions if f != UNSET_SPACE_FRACTION]
    if not marker_widths:
        return []
    # The gaps are built in the line's NOMINAL units and the caller scales the
    # whole block by ``1 / space_gap_scale`` afterwards (the collision / margin
    # fit is applied AFTER the expansion, to the expanded ink). A gap of ``g``
    # nominal therefore ENGRAVES ``g * space_gap_scale``, which is what makes a
    # relieved gap shrink along with its glyphs: a gap left at the nominal
    # advance engraves a full space in the middle of a squeezed line, and the
    # line overflows its box by exactly that advance.
    scale = space_gap_scale if space_gap_scale > 1e-9 else 1.0
    if fill_inches <= 0.0:
        # Tight: the minima stand alone. Sub-1.0 floors relieve the compression,
        # over-1.0 floors overflow the box; the text pays for the latter, never
        # the reverse.
        return [width * space_advance_inches * scale for width in marker_widths]
    # Roomy: the baseline is one normal advance, so a floor of 0.5 (or 0) asks
    # for nothing extra and shares the fill like a plain <space> does.
    weights = [max(width, 1.0) for width in marker_widths]
    total_baseline = sum(weights)
    room = fill_inches / scale
    return [weight * space_advance_inches + room * weight / total_baseline for weight in weights]


def _space_slot_advances(
    slots: Sequence[int],
    glyph_count: int,
    gaps: Sequence[float],
    space_advance_inches: float,
) -> Tuple[float, float, float]:
    """Split a widened line's gap widths into ``(leading, ink, box)`` inches.

    Every gap REPLACES the one normal advance the natural render already paid
    for it (the walk advances the cursor for a space and emits no ink), so a
    slot's geometry is its DELTA, ``gap - advance``:

    * ``leading`` -- the delta of the slots in front of the first glyph (slot
      ``0``): the ink's inset inside the box it fills, which the placement pass
      needs because it anchors the BOX (an ink-anchored placement would slide a
      leading ``<space>`` back to the left margin and make it invisible).
    * ``ink`` -- the deltas of the slots that sit BETWEEN glyphs: the only room
      that widens the measured ink (a slot at ``glyph_count`` is behind the
      last glyph, so its delta opens bare space and pulls nothing).
    * ``box`` -- every delta: the width the line's box reaches. It is
      ``ink + leading + the trailing deltas``, i.e. the ink plus the bare
      whitespace on both sides, which is exactly what the box spans.

    Args:
        slots: The glyph-partition index of every marker, left to right (from
            :func:`_space_slot_indices`); a trailing marker is ``glyph_count``.
        glyph_count: Number of glyph groups in the rendered block.
        gaps: The gap width of every slot, same order as ``slots`` (from
            :func:`_space_slot_gaps`).
        space_advance_inches: One normal space advance -- the width every gap
            replaces.

    Returns:
        ``(leading_inches, ink_growth_inches, box_growth_inches)``.
    """
    deltas = [gap - space_advance_inches for gap in gaps]
    leading = sum(d for slot, d in zip(slots, deltas) if slot == 0)
    ink = sum(d for slot, d in zip(slots, deltas) if 0 < slot < glyph_count)
    return leading, ink, sum(deltas)


def _space_slot_weights(
    fractions: Sequence[float],
    fill_inches: float,
    space_advance_inches: float,
    text: str = "",
    space_gap_scale: float = 1.0,
) -> List[float]:
    """Return every ``<space>`` slot's cursor DELTA, in inches.

    The gap widths of :func:`_space_slot_gaps` minus the one normal advance the
    natural render already paid for the slot: a bare ``<space>`` in a full box
    has delta ``0`` (its gap IS the advance it replaces), ``<space:0>`` has
    ``-advance`` (the ink behind the marker slides up), and a slot absorbing
    ``1in`` of fill has ``1in - advance``. Glyph indices after the slot ride
    that delta; see :func:`_apply_space_expand`.

    Args:
        fractions: Per-character minimum widths (negative = unmarked).
        fill_inches: The line's fill (inches), shared by the slots in proportion
            to their minima.
        space_advance_inches: One normal space advance.
        text: The line's text, aligned with ``fractions`` (see
            :func:`_space_slot_gaps`).

    Returns:
        The delta of every marker, in text order (``[]`` with no marker).
    """
    return [
        gap - space_advance_inches
        for gap in _space_slot_gaps(
            fractions, fill_inches, space_advance_inches, text, space_gap_scale
        )
    ]


def _space_box_geometry(
    text: str,
    fractions: Sequence[float],
    glyph_groups: Sequence[Tuple[int, ...]],
    weights: Sequence[float],
) -> Tuple[float, float]:
    """Split the slot deltas into ``(leading inset, box growth)`` inches.

    A slot in front of the first glyph (``<space>world``) opens an INSET inside
    the box: the ink does not grow, so a placement anchored on the ink's left
    edge would slide the gap back to the left margin and engrave nothing. Every
    other slot -- between glyphs, or behind the last one -- grows the box, and
    the box is what the placement pass anchors.

    Args:
        text: The line's ``plain_text``, aligned with ``fractions``.
        fractions: Per-character minimum widths (negative = unmarked).
        glyph_groups: The natural render's per-glyph stroke partition.
        weights: The slot deltas, in text order (from :func:`_space_slot_weights`).

    Returns:
        ``(leading_inches, box_growth_inches)``.
    """
    slots = _space_slot_indices(text, fractions, len(glyph_groups))
    paired = list(zip(slots, weights))
    leading = sum(weight for slot, weight in paired if slot == 0)
    return leading, sum(weight for _slot, weight in paired)


def _space_gap_relief(
    text: str,
    fractions: Sequence[float],
    space_advance_inches: float,
) -> float:
    """Inches a line's ``<space:X>`` minima RELIEVE from its own text width.

    The hierarchy the ``<space>`` tag exists to express: **a tight line pays for
    its margins with its gaps before it pays with its glyphs.** The natural
    render charges ONE full advance for every marked gap (that is what a space
    costs), so a minimum ``X < 1`` contracts that gap below a normal space
    advance and the line ends up NARROWER than its plain-text natural width by
    ``(1 - X) * advance`` per marked slot. Compression budgets and alignment
    boxes are measured against the natural width, which charges the full
    advance; without this term a ``<space:0.3>`` line is made to compress 0.7
    space widths it never needed to, and a ``<space:0>`` never reaches the point
    where the TEXT pays. That is the second rung: once every gap sits at its
    floor, the glyphs give the rest of the width, down to the line's
    ``max_h_compress`` limit.

    ``X >= 1`` contributes nothing -- that slack is the expansion's
    ``extra`` reservation (see the ``space_extra`` capture in
    :func:`_render_positioned_lines`), a separate term: a minimum ABOVE one
    advance is width the gap claims from the text, never width handed back.

    Args:
        text: The line's ``plain_text``, aligned with ``fractions``.
        fractions: Per-character minimum widths (negative = unmarked).
        space_advance_inches: One normal space advance at the line's height.

    Returns:
        The total relief in inches (``0.0`` with no sub-1.0 minimum).
    """
    relief = 0.0
    for index, char in enumerate(text):
        if char != " " or index >= len(fractions):
            continue
        fraction = fractions[index]
        if fraction != UNSET_SPACE_FRACTION and fraction < 1.0:
            relief += (1.0 - fraction) * space_advance_inches
    return relief


def _apply_space_expand(
    block: TextBlock,
    glyph_groups: Sequence[Tuple[int, ...]],
    fractions: Sequence[float],
    fill_inches: float,
    text: str,
    space_advance_inches: float,
    space_gap_scale: float = 1.0,
) -> TextBlock:
    """Widen a rendered line's ``<space>`` gaps, in place.

    Each slot's final width comes from :func:`_space_slot_gaps` (its minimum,
    plus the share of the line's FILL proportional to that minimum), and every
    glyph
    rides the prefix sum of the widths to its left (see
    :func:`_space_char_shifts`): the ink's left edge stays where the natural
    render put it, its right edge lands on the box, and a leading gap slides the
    whole line rightwards (the TODO's right-alignment equivalence).

    A pure translate keeps ``AA`` arcs native (no refit, no flattening) and
    leaves the prefix byte-identical, so the pen layers, the stroke widths, the
    word groups and the glyph partition are untouched.

    Args:
        block: The rendered (natural) line block.
        glyph_groups: Its per-glyph stroke partition.
        fractions: Per-character minimum widths (negative = unmarked).
        fill_inches: The line's fill, shared by the slots in proportion to their
            minima.
        text: The line's ``plain_text``, aligned with ``fractions``.
        space_advance_inches: One normal space advance of this line.
        space_gap_scale: The line's compression factor, applied to the TIGHT
            minima so a relieved gap shrinks with its glyphs (see
            :func:`_space_slot_gaps`).

    Returns:
        The widened block (``block`` itself when there is nothing to do).
    """
    slots = _space_slot_indices(text, fractions, len(glyph_groups))
    weights = _space_slot_weights(
        fractions, fill_inches, space_advance_inches, text, space_gap_scale
    )
    if not slots or len(slots) != len(weights):
        return block
    shifts = _space_char_shifts(slots, len(glyph_groups), weights)
    if not any(abs(shift) > 1e-12 for shift in shifts):
        return block
    strokes = list(block.strokes)
    for group, shift in zip(glyph_groups, shifts):
        if abs(shift) <= 1e-12:
            continue
        for index in group:
            strokes[index] = strokes[index].translate(shift, 0.0)
    return TextBlock(strokes=tuple(strokes))


def _marker_body_box(
    box: float,
    natural_text: float,
    column: float,
) -> Tuple[float, float]:
    """Shrink a marker line's box and natural ink to its BODY's columns.

    A list line's block carries the marker glyph in its own column; the dynamic
    space belongs to the body, so both the box it fills and the ink width it is
    measured against lose that column (the marker's ink width plus the list gap).

    Args:
        box: The composed line's alignment box (inches).
        natural_text: The composed line's natural ink width (inches).
        column: The marker column width (inches).

    Returns:
        ``(body_box_inches, body_natural_text_inches)``, never negative.
    """
    return max(0.0, box - column), max(0.0, natural_text - column)


def _word_local_glyph_groups(
    glyph_groups: Tuple[Tuple[int, ...], ...],
    word_indices: Sequence[int],
) -> Tuple[Tuple[int, ...], ...]:
    """Re-express line-level glyph groups in one word's stroke frame.

    Glyph groups never cross a word boundary (the renderers build words
    contiguously), so a glyph belongs to the word owning its indices; the
    indices are remapped into the word's local stroke order.

    Args:
        glyph_groups: Line-level glyph groups (indices into the line's
            strokes).
        word_indices: The word's stroke indices, in stroke order.

    Returns:
        Glyph groups with indices into ``word_indices`` (the word block's
        stroke order). Glyphs with no index in this word are skipped.
    """
    local_of = {index: pos for pos, index in enumerate(word_indices)}
    groups: List[Tuple[int, ...]] = []
    for indices in glyph_groups:
        local = [local_of[i] for i in indices if i in local_of]
        if local:
            groups.append(tuple(local))
    return tuple(groups)


def _v_center_shifts(
    line: ResolvedTextLine,
    rendered: Tuple[
        TextBlock,
        Optional[List[Tuple[str, List[int]]]],
        Tuple[Tuple[int, ...], ...],
    ],
) -> Optional[Tuple[float, ...]]:
    """Return the pass-1 ``<vc>`` centering shifts for one rendered line.

    The measurement half of the vertical-centering **two-pass render**: pass 1
    (the plain render) is measured per glyph, and each selected character
    (the ``<vc>`` span or the cascading ``v_center_chars`` set) gets the pure
    vertical translate that lands its ink centre on the **cap-band midline**
    ``toolpath_text_height / 2`` above the baseline:

    ``shift = cap / 2 - (y_min + y_max) / 2``

    ``[y_min, y_max]`` is the glyph's own centerline ink box (the
    :func:`_cached_glyph_boxes` partition, which never sees decoration
    strokes). The engraved silhouette is the centerline box swept by
    ``cutter / 2`` symmetrically, so the centerline centre is the engraved
    centre -- the cutter cancels out of the centering. The shift composes
    onto the existing ``baseline_shifts`` entry (the ``<sup>``/``<sub>``
    shift + the engraved-baseline raise), so the FINAL ink is centred and
    unselected characters are untouched.

    Args:
        line: The resolved line carrying a vertical-centering selection.
        rendered: The pass-1 ``(block, word_groups, glyph_groups)`` triple.

    Returns:
        One shift in inches per character of ``plain_text`` (0.0 for every
        unselected character), or ``None`` when nothing measurable moved
        (no partition, no selection, a zero cap height, or every selected
        glyph already centred within :data:`_INK_EMISSION_FLOOR`) -- the
        caller then keeps the pass-1 render.
    """
    flags = line.v_center_flags
    _block, _words, glyph_groups = rendered
    if not flags or not glyph_groups:
        return None
    cap = line.toolpath_text_height
    if cap <= 0.0:
        return None
    text = line.plain_text
    boxes = _cached_glyph_boxes(_block, glyph_groups, text)
    if len(boxes) != len(glyph_groups):
        # A degenerate partition (an empty/ink-less group): the glyph-index
        # mapping below is only exact when every group produced a box.
        return None
    midline = 0.5 * cap
    # Glyph k is the k-th non-space character (the renderers' partition
    # contract, see _glyph_chars).
    positions = [index for index, char in enumerate(text) if char != " "]
    shifts: List[float] = [0.0] * len(text)
    moved = False
    for box in boxes:
        if box.glyph_index >= len(positions):
            continue  # pragma: no cover - the partition is built from the text
        index = positions[box.glyph_index]
        if index >= len(flags) or not flags[index]:
            continue
        _x_min, y_min, _x_max, y_max = box.bounds
        shift = midline - 0.5 * (y_min + y_max)
        if abs(shift) <= _INK_EMISSION_FLOOR:
            continue  # already centred within the emission grid
        shifts[index] = shift
        moved = True
    if not moved:
        return None
    return tuple(shifts)


def _render_line_core(
    line: ResolvedTextLine,
    chunk_mode: TextChunkMode,
    *,
    check_glyph_coverage: bool = True,
    skip_decorations: bool = False,
    space_fractions: Sequence[float] = (),
    space_expand_inches: float = 0.0,
    space_gap_scale: float = 1.0,
) -> Tuple[
    TextBlock,
    Optional[List[Tuple[str, List[int]]]],
    Tuple[Tuple[int, ...], ...],
]:
    """Render one resolved text line, running the ``<vc>`` two-pass when needed.

    Thin wrapper over :func:`_render_line_core_once` implementing the
    vertical-centering (**``<vc>`` / ``v_center_chars``**) measurement loop: a
    line with no selection renders exactly ONCE (the historical call shape,
    bit-identical output); a selected line renders pass 1, measures the
    per-glyph ink boxes (:func:`_v_center_shifts`), and re-renders with the
    raise/lower composed onto the renderers' ``baseline_shifts`` array. The
    loop is bounded at two passes by construction (the shift array is
    computed from pass 1 only, never fed back into a third measurement).

    Args:
        line: The resolved text line.
        chunk_mode: When ``WORD``, request per-word stroke groups.
        check_glyph_coverage: Forwarded to the render (TTF glyph coverage).
        skip_decorations: Forwarded (the segment-composition caller applies
            the whole-line decorations once on the composed block).
        space_fractions: Per-character ``<space>`` minimum widths (see
            :func:`_dynamic_space_fractions`); empty = no expansion.
        space_expand_inches: The line's FILL -- the inches of alignment-box room
            beyond its natural ink, shared by the gaps in proportion to their
            minima. ``0.0`` leaves every gap at its own minimum.

    Returns:
        ``(block, word_groups, glyph_groups)`` -- see
        :func:`_render_line_core_once`.

    Raises:
        PltFontRenderError: If a PLT font lacks a glyph.
        FtextRenderError: If a TrueType font lacks a glyph.
    """
    result = _render_line_core_once(
        line,
        chunk_mode,
        check_glyph_coverage=check_glyph_coverage,
        skip_decorations=skip_decorations,
        space_fractions=space_fractions,
        space_expand_inches=space_expand_inches,
        space_gap_scale=space_gap_scale,
    )
    if not line.has_v_center:
        return result
    shifts = _v_center_shifts(line, result)
    if shifts is None:
        return result
    return _render_line_core_once(
        line,
        chunk_mode,
        check_glyph_coverage=check_glyph_coverage,
        skip_decorations=skip_decorations,
        vc_shifts=shifts,
        space_fractions=space_fractions,
        space_expand_inches=space_expand_inches,
        space_gap_scale=space_gap_scale,
    )


def _render_line_core_once(
    line: ResolvedTextLine,
    chunk_mode: TextChunkMode,
    *,
    check_glyph_coverage: bool = True,
    skip_decorations: bool = False,
    vc_shifts: Optional[Tuple[float, ...]] = None,
    space_fractions: Sequence[float] = (),
    space_expand_inches: float = 0.0,
    space_gap_scale: float = 1.0,
) -> Tuple[
    TextBlock,
    Optional[List[Tuple[str, List[int]]]],
    Tuple[Tuple[int, ...], ...],
]:
    """Render one resolved text line to an arc-native :class:`TextBlock`.

    Dispatches on the line's cascaded ``font``:

    - ``kind == "plt"``: PLT-extracted fonts render through
      :func:`~plt_optimizer.generate.plt_font_renderer.render_text_line_plt_font_with_words`;
      arcs stay arcs end-to-end. Word groups index the block's strokes and
      are exact by construction. A ``<f:...>`` run of an all-PLT line renders
      through the same walk via its ``font_names`` array (exact envelope
      kerning across the font switch).
    - ``kind == "ttf"``: TrueType fonts render through the ftext (matplotlib)
      path; the resulting LineCollection is adapted losslessly (it is
      polyline-only anyway) via :func:`block_from_linecollection`. ftext word
      groups index contours, which map 1:1 onto the adapted block's strokes.

    A line that mixes font FAMILIES (a PLT base with a TTF run, or the
    reverse) never reaches this function: :func:`_render_line_block`
    composes it from per-font segments, each rendered through a core call.

    Args:
        line: The resolved text line (font, height, cutter, spacing).
        chunk_mode: When ``WORD``, request per-word stroke groups.
        check_glyph_coverage: When True (the default), a TrueType font missing
            a glyph raises :class:`FtextRenderError`. The font-showcase tool
            sets it False to render ``.notdef`` boxes as coverage info.
        skip_decorations: When True, the ``<u>``/``<s>`` strokes are NOT
            appended (the segment-composition caller applies the whole-line
            decorations once on the composed block, so a run spanning two
            fonts stays one continuous stroke).
        vc_shifts: Per-character ``<vc>``/``v_center_chars`` centering shifts
        in inches (aligned with ``plain_text``), composed into the
        renderers' ``baseline_shifts`` array. ``None`` on a line carrying
        a vertical-centering selection triggers the **two-pass render**:
        pass 1 renders without the vc term, the per-glyph ink boxes are
        measured from it, and the raise/lower centring each selected
        glyph rides pass 2. ``None`` on a line with no selection (and any
        tuple on the second pass) keeps the historical single render,
        bit-identical output.
        space_fractions: Per-character ``<space>`` minimum widths (see
            :func:`_dynamic_space_fractions`); empty = no expansion, and every
            existing caller keeps the historical call shape.
        space_expand_inches: The line's FILL -- the inches of alignment-box room
            beyond its natural ink, shared by the gaps in proportion to their
            minima (see
            :func:`_space_slot_gaps`). ``0.0`` leaves every gap at its own
            minimum.

    Returns:
        ``(block, word_groups, glyph_groups)`` where ``word_groups`` is
        ``None`` in line mode (or when word grouping is unavailable) and
        otherwise lists one ``(word_text, stroke_indices)`` pair per
        whitespace-delimited segment, and ``glyph_groups`` lists one stroke-
        index tuple per rendered character in text order (empty tuple when
        the per-character partition is unavailable). Glyph groups are
        requested in both chunk modes: they drive the plate-space intra-chunk
        glyph direction sweep, which is independent of chunk granularity.

    Raises:
        PltFontRenderError: If a PLT font lacks a glyph (propagated from the
            PLT renderer; unknown font names are reported as
            :class:`PltFontRenderError` too).
        FtextRenderError: If a TrueType font lacks a glyph (propagated from
            the ftext renderer).
    """

    def _expand_decorated(
        rendered: Tuple[
            TextBlock,
            Optional[List[Tuple[str, List[int]]]],
            Tuple[Tuple[int, ...], ...],
        ],
    ) -> Tuple[
        TextBlock,
        Optional[List[Tuple[str, List[int]]]],
        Tuple[Tuple[int, ...], ...],
    ]:
        """Widen the line's ``<space>`` gaps before its decorations are drawn.

        Applied ahead of the underline/strikethrough builders on purpose: those
        measure the glyph boxes they span, so a decoration crossing a gap
        stretches across it (a word-level break is the decoration layer's own
        business, and a marker IS a space character).

        A NON-POSITIVE fill is not "nothing to do": it means the box has no room
        left to share, and the minima still stand on their own (see
        :func:`_space_slot_gaps` -- "the text pays, never the other way round"),
        so the call is gated on the markers alone. :func:`_apply_space_expand`
        returns the block untouched when every cursor delta is ~0 (a bare
        ``<space>`` with no fill is exactly the advance it replaces).
        """
        if not space_fractions:
            return rendered
        block, word_groups, glyph_groups = rendered
        return (
            _apply_space_expand(
                block,
                glyph_groups,
                space_fractions,
                space_expand_inches,
                render_text,
                space_advance,
                space_gap_scale,
            ),
            word_groups,
            glyph_groups,
        )

    try:
        ref = resolve_font(line.font)
    except FontNotFoundError as exc:
        raise PltFontRenderError(str(exc)) from exc

    # The rendered geometry always comes from the historical renderer call
    # (bit-identical output), and the per-glyph partition is recovered from
    # the same (text, font, metrics) inputs: the PLT walk is deterministic and
    # its glyph groups are exact by construction, and the TTF partition slices
    # the whole-line contours by cached per-glyph contour counts. Both are
    # validated against the rendered stroke count, so a stubbed/mismatched
    # renderer simply yields no glyph groups (no intra-chunk sweep).
    plt_kwargs: dict[str, Any] = {
        "target_height_inches": line.toolpath_text_height,
        "font_name": ref.name,
        # The ENGRAVED width (tool + kerf buffer): the renderer's glyph
        # advance adds a full cutter width between adjacent silhouettes, so
        # it must measure the ink the tool removes, not the nominal tool.
        "cutter_diameter": line.effective_cutter_diameter,
        "character_spacing": line.character_spacing,
        "space_width_fraction": line.space_width_fraction,
        "min_glyph_width_fraction": line.min_glyph_width_fraction,
        "kerning_window_fraction": line.kerning_window_fraction,
        "kerning_penetration_scale": line.kerning_penetration_scale,
        "kerning_recession_scale": line.kerning_recession_scale,
        "kerning_max_recession_fraction": line.kerning_max_recession_fraction,
        "kerning_min_gap_fraction": line.kerning_min_gap_fraction,
        "fallback_advance_fraction": line.fallback_advance_fraction,
    }
    # Small caps is a font-variant property: the cascaded sc_scale reaches the
    # renderers only for a "<base> SC" font, so every other line keeps the
    # renderer defaults and renders bit-identically.
    if ref.small_caps:
        plt_kwargs["lowercase_scale"] = line.sc_scale
    # Inline <sc> markup: the same transform, selected per character. The gate
    # is empty on a SC font (the line is already small caps) and on a symbol
    # font, so it never collides with the font-level branch above.
    small_caps_gate = _small_caps_render_gate(line, ref)
    if small_caps_gate is not None:
        sc_scale_value, sc_flags = small_caps_gate
        plt_kwargs["lowercase_scale"] = sc_scale_value
        plt_kwargs["lowercase_flags"] = sc_flags
    # <f:...> run fonts that are "<base> SC" variants apply small caps to their
    # OWN characters; the walk needs per-character flags for that (the
    # font-level branch above is whole-line). No-op without font runs, so every
    # pre-tag line keeps its historical call shape.
    plt_kwargs.update(_walk_small_caps_kwargs(line, ref, small_caps_gate))

    # Inline markup: the renderers always receive the PLAIN text (tags never
    # engrave) plus the per-character italic selection. A line without markup
    # keeps the historical call shape (no italic kwargs at all) and renders
    # bit-identically; italic_angle 0 is upright by contract (the shear is
    # skipped, italic runs engrave like plain text).
    render_text = line.plain_text
    # Manual kerning (kern_pos_string/kern_neg_string markers): the resolved
    # per-character cursor deltas ride both renderers as their own kwarg,
    # aligned with plain_text (markers are stripped at parse, so plain_text
    # carries one entry per engraved character). Empty on a line with no
    # marker, keeping every legacy call shape bit-identical.
    kern_shifts = line.kern_shifts_inches
    # Cap-line enforcement (strictly pre-markup): both renderers clamp the
    # overshooting alphanumeric glyphs to the capline FIRST, before the
    # small-caps / bold / scale / italic transforms. The kwarg is passed only
    # when enabled, so every opted-out line keeps the historical call shape.
    if line.enforce_cap_line:
        plt_kwargs["enforce_cap_line"] = True
    # Arc-preserving non-uniform transforms: the flag reaches the PLT renderer
    # only when the line opts OUT (False), so every default-True line keeps the
    # historical call shape and the renderer's own default (True).
    if not line.arc_preserve_compression:
        plt_kwargs["preserve_arcs"] = False
    italic_kwargs = _italic_render_kwargs(line)
    # One normal space advance of THIS line: the dynamic space's unit (the
    # renderers charge exactly this for a space character, so a bare `<space>`
    # in a full box costs the same as a plain space).
    space_advance = line.space_width_fraction * line.toolpath_text_height + line.character_spacing
    # Bold / scale markup: the flagged characters render with a per-glyph
    # cutter diameter and a baseline-anchored uniform scale (PLT: per-character
    # cutter diameters + glyph scales; TTF: per-character glyph scales). Empty
    # dict keeps the historical call shape for every markup-free line.
    plt_kwargs.update(_glyph_render_kwargs(line, plt=True, vc_shifts=vc_shifts))
    if kern_shifts:
        plt_kwargs["kern_shifts"] = kern_shifts

    if ref.kind == "plt":
        if chunk_mode is TextChunkMode.WORD:
            block, groups = render_text_line_plt_font_with_words(
                render_text, **plt_kwargs, **italic_kwargs
            )
            _walk, _word_pairs, glyph_pairs = render_text_line_plt_font_with_glyphs(
                render_text, **plt_kwargs, **italic_kwargs
            )
            decorated: Tuple[
                TextBlock,
                Optional[List[Tuple[str, List[int]]]],
                Tuple[Tuple[int, ...], ...],
            ] = (
                block,
                (groups or None),
                _validated_glyph_groups(glyph_pairs, len(block.strokes)),
            )
        else:
            block = render_text_line_plt_font(render_text, **plt_kwargs, **italic_kwargs)
            _walk, _word_pairs, glyph_pairs = render_text_line_plt_font_with_glyphs(
                render_text, **plt_kwargs, **italic_kwargs
            )
            decorated = (block, None, _validated_glyph_groups(glyph_pairs, len(block.strokes)))
        if skip_decorations:
            return _expand_decorated(decorated)
        return _apply_strikethrough(line, *_apply_underline(line, *_expand_decorated(decorated)))

    # TrueType family: the historical ftext path, adapted to TextBlock.
    ftext_kwargs: dict[str, Any] = {
        "target_height_inches": line.toolpath_text_height,
        "font_path": ref.path,
        "check_glyph_coverage": check_glyph_coverage,
    }
    if line.enforce_cap_line:
        ftext_kwargs["cap_line_enforced"] = True
    if ref.small_caps:
        ftext_kwargs["small_caps_scale"] = line.sc_scale
    # Inline <sc> markup (per-character selection) — the gate is inert on a SC
    # font, so the font-level kwargs above are never overwritten.
    if small_caps_gate is not None:
        sc_scale_value, sc_flags = small_caps_gate
        ftext_kwargs["small_caps_scale"] = sc_scale_value
        ftext_kwargs["small_caps_flags"] = sc_flags
    # The per-glyph contour-count probe must ask the font about the glyphs the
    # render actually drew, so it sees the same small-caps selection the
    # renderers got (font-level variant OR the inline tag's flags).
    sc_groups = ref.small_caps
    sc_group_flags: Optional[Tuple[bool, ...]] = None
    if small_caps_gate is not None:
        sc_groups = True
        sc_group_flags = small_caps_gate[1]
    if italic_kwargs:
        ftext_kwargs.update(italic_kwargs)
        # The native italic face (registry sibling probe) splices italic
        # glyphs; without it the shear fallback runs (PLT parity).
        if ref.italic_path is not None:
            ftext_kwargs["italic_face"] = ref.italic_path
    ftext_kwargs.update(_glyph_render_kwargs(line, plt=False, vc_shifts=vc_shifts))
    if kern_shifts:
        ftext_kwargs["kern_shifts"] = kern_shifts
    ttf_decorated: Tuple[
        TextBlock,
        Optional[List[Tuple[str, List[int]]]],
        Tuple[Tuple[int, ...], ...],
    ]
    if chunk_mode is TextChunkMode.WORD:
        filtered_lc, groups = render_text_line_ftext_with_words(render_text, **ftext_kwargs)
        block = block_from_linecollection(filtered_lc)
        # Contour indices map 1:1 onto strokes only when every contour
        # survived adaptation; otherwise fall back to whole-line chunking.
        if groups and len(block.strokes) == len(filtered_lc):
            pairs = glyph_groups_for_line(
                render_text,
                ref.path,
                len(filtered_lc),
                small_caps=sc_groups,
                small_caps_flags=sc_group_flags,
            )
            ttf_decorated = (
                block,
                groups,
                _validated_glyph_groups(pairs, len(block.strokes)),
            )
        else:
            ttf_decorated = (block, None, ())
    else:
        filtered_lc = render_text_line_ftext(render_text, **ftext_kwargs)
        block = block_from_linecollection(filtered_lc)
        # Glyph groups slice the whole-line contours by per-glyph contour
        # counts; valid only while every contour survived adaptation (1:1).
        if len(block.strokes) == len(filtered_lc):
            pairs = glyph_groups_for_line(
                render_text,
                ref.path,
                len(filtered_lc),
                small_caps=sc_groups,
                small_caps_flags=sc_group_flags,
            )
            ttf_decorated = (
                block,
                None,
                _validated_glyph_groups(pairs, len(block.strokes)),
            )
        else:
            ttf_decorated = (block, None, ())
    if skip_decorations:
        return _expand_decorated(ttf_decorated)
    return _apply_strikethrough(line, *_apply_underline(line, *_expand_decorated(ttf_decorated)))


def _slice_runs(runs: Tuple[Run, ...], start: int, end: int) -> Tuple[Run, ...]:
    """Clip styled runs to the plain-text range ``[start, end)``.

    The segment-composition helper: a ``<f:...>`` segment carries exactly the
    styling of its own characters, so the per-character arrays of its clone
    (cutters, scales, shifts, italic/small-caps flags) derive to the parent
    line's values at the same indices.

    Args:
        runs: The parent line's parsed runs.
        start: First plain-text index of the segment (inclusive).
        end: Last plain-text index of the segment (exclusive).

    Returns:
        The clipped runs (empty-text runs dropped).
    """
    clipped: List[Run] = []
    position = 0
    for run in runs:
        run_start = position
        run_end = position + len(run.text)
        position = run_end
        if run_end <= start or run_start >= end:
            continue
        lo = max(start, run_start) - run_start
        hi = min(end, run_end) - run_start
        clipped.append(Run(run.text[lo:hi], run.style))
    return tuple(clipped)


def _font_segments(line: ResolvedTextLine) -> List[Tuple[Optional[str], int, int]]:
    """Split a font-run line into maximal single-font segments.

    A segment is a maximal span of ``plain_text`` sharing one effective font
    (the ``<f:...>`` name, or ``None`` for the line's own font). Whitespace is
    additionally split into its own segments: a space carries no ink, breaks
    kerning (the walk's rule), and advances by the space width, so the
    composer never renders a space-only segment.

    An inline ``<toolpath>`` marker
    (:data:`~plt_optimizer.generate.markup.TOOLPATH_MARKER`) is split out the
    same way. It is NOT whitespace -- the parser chose a non-blank sentinel so
    ``strip`` and the space test cannot turn a slot into a gap -- so without
    this split it would ride inside a text segment, where no font can render
    it; split out, the composer places the referenced artwork at the cursor
    (see :func:`_inline_slot_segment_block`).

    Args:
        line: The resolved line carrying ``<f:...>`` runs.

    Returns:
        ``(font, start, end)`` triples in text order; ``font`` is ``None``
        for the line's own font.
    """
    fonts = line.font_runs
    text = line.plain_text
    segments: List[Tuple[Optional[str], int, int]] = []
    start = 0
    for index in range(1, len(text) + 1):
        if index < len(text) and fonts[index] == fonts[start]:
            if (text[index] == " ") == (text[start] == " "):
                if (text[index] == TOOLPATH_MARKER) == (text[start] == TOOLPATH_MARKER):
                    continue
        segments.append((fonts[start], start, index))
        start = index
    return segments


def _font_segment_line(
    line: ResolvedTextLine, font: Optional[str], start: int, end: int
) -> ResolvedTextLine:
    """Build the single-font clone of one ``<f:...>`` segment.

    The clone carries the segment's font as its own ``font`` (so
    :func:`_render_line_core` dispatches on it) and the segment's styling
    with the ``<f:...>`` tag stripped (the font is now the line's, so the tag
    would be redundant markup). Every other field is inherited, and all the
    per-character arrays derive from the clipped runs, so the segment renders
    with the parent's kerning knobs, spacing and styling.

    The run cutter contract (the ``<scale:N>`` precedent): the clone engraves
    with the ladder for the RUN font at the line's nominal height --
    :attr:`cutter_diameter` becomes the run's plain ladder cutter (the run
    font's multi-stroke boldness ladder included), ``toolpath_text_height``
    becomes ``nominal - run_cutter`` (so the run's cap renders at the same
    engraved height as the plain run), and ``bold_cutter_diameter`` becomes
    the run ladder's bold rung. The run's plain ladder cutter is CLAMPED to
    the line's own tool (the run changes only the font, so it never engraves
    wider than the text around it, and it follows the line through a
    compression-driven downsize) -- exactly like the parent's
    :attr:`ResolvedTextLine.per_char_cutters` derivation. The clone's derived
    per-character cutters then equal the parent's at the same indices
    (single-stroke run fonts exactly; a multi-stroke run font
    combined with ``<scale:N>``/``<sup>`` resolves the run's scaled cutter on
    the plain height ladder -- one-rung staleness, documented).

    Args:
        line: The parent resolved line.
        font: The segment's font (``None`` = the parent's ``font``).
        start: First plain-text index of the segment (inclusive).
        end: Last plain-text index of the segment (exclusive).

    Returns:
        The segment's resolved line (``plain_text`` == the segment's text).
    """
    left, right = split_brackets(line.html_brackets)
    stripped = tuple(
        Run(run.text, replace(run.style, font=None))
        for run in _slice_runs(line.styled_runs, start, end)
    )
    raw = serialize_runs(stripped, left, right, line.kern_pos_string, line.kern_neg_string)
    clone = line.with_markup(raw)
    if font is None:
        return clone
    run_plain, run_bold = scale_cutter_ladder(
        line,
        1.0,
        need_bold=any(run.style.bold for run in stripped),
        font=font,
        run_ladder=True,
        line_cutter=line.cutter_diameter,
    )
    # The ladder rungs are physical tools; the clone inherits the line's kerf
    # buffer, so its toolpath compensates for the width each rung engraves
    # (the clone's effective_cutter_diameter is `rung + line.cutter_buffer`).
    buffer = line.cutter_buffer
    return replace(
        clone,
        font=font,
        cutter_diameter=run_plain,
        toolpath_text_height=line.nominal_text_height - (run_plain + buffer),
        bold_cutter_diameter=run_bold if run_bold != run_plain else None,
        bold_toolpath_text_height=(
            line.nominal_text_height - (run_bold + buffer) if run_bold != run_plain else None
        ),
    )


def _segment_cutter(cutters: Tuple[float, ...], index: int, fallback: float) -> float:
    """Return the cutter of one plain-text index (the per-char array's rule)."""
    if not cutters or index >= len(cutters):
        return fallback
    return cutters[index]


def _inline_slot_segment_block(
    line: ResolvedTextLine,
    start: int,
    end: int,
) -> TextBlock:
    """Render one marker segment: every inline slot's art, side by side.

    The slot's art is the loaded geometry's own block (inches, ``+y`` up,
    scale and rotation already baked by
    :func:`~plt_optimizer.generate.toolpath.load_toolpath_geometry`), placed
    with its **bounding box centred on the baseline** and then shifted by
    ``translate_y`` (``+`` = down the label, the same sign convention as a
    toolpath content item). Its own width is its advance, so the art starts at
    ``x = 0`` and ends at ``x = width_inches`` -- the composer kerns the
    segment like any ink and advances the cursor by exactly the returned
    block's width.

    Args:
        line: The resolved line carrying the slots.
        start: First marker index of the segment (inclusive).
        end: Last marker index of the segment (exclusive).

    Returns:
        The composed art block (empty when every slot carries no ink).

    Raises:
        LabelRenderError: If a slot's file cannot be loaded.
    """
    strokes: List[Stroke] = []
    cursor = 0.0
    refs = line.per_char_toolpaths
    for index in range(start, end):
        ref = refs[index] if index < len(refs) else None
        if ref is None:  # pragma: no cover - marker segments carry refs
            continue
        try:
            # Imported inside the branch: importing `toolpath` at module scope
            # closes an import cycle through this module (the toolpath
            # content-item render below does the same).
            from plt_optimizer.generate.toolpath import (
                ToolpathError,
                load_toolpath_geometry,
            )

            geometry = load_toolpath_geometry(
                ref.path,
                scale=ref.scale,
                rotation_degrees=ref.rotation_degrees,
                translate_x=0.0,
                translate_y=ref.translate_y,
                base_dir=(
                    Path(line.toolpath_base_dir) if line.toolpath_base_dir is not None else None
                ),
                label_id=line.plain_text,
                index=index,
            )
        except ToolpathError as exc:
            raise LabelRenderError(
                f"text line ({line.text!r}) inline toolpath slot {index} "
                f"({ref.path!r}) cannot be rendered: {exc}"
            ) from exc
        block = geometry.block
        if block.is_empty():
            continue
        # Centred on the baseline: the block's bbox min sits at the origin, so
        # its centre is half its height; `translate_y` is a POSITIVE shift DOWN
        # the label, i.e. -y in this +y-up frame.
        dy = -(geometry.height_inches / 2.0) - geometry.translate_y
        strokes.extend(block.translate(cursor, dy).strokes)
        cursor += geometry.width_inches
    return TextBlock(strokes=tuple(strokes))


def _render_line_block_composed(
    line: ResolvedTextLine,
    chunk_mode: TextChunkMode,
    *,
    check_glyph_coverage: bool = True,
    space_fractions: Sequence[float] = (),
    space_expand_inches: float = 0.0,
    space_gap_scale: float = 1.0,
) -> Tuple[
    TextBlock,
    Optional[List[Tuple[str, List[int]]]],
    Tuple[Tuple[int, ...], ...],
]:
    """Render a line that mixes PLT and TTF fonts, one segment at a time.

    The PLT walk renders PLT geometry only and the TTF path shapes a whole
    line with ONE face, so a line whose ``<f:...>`` runs cross families
    composes here: each maximal single-font segment renders through
    :func:`_render_line_core` (decorations deferred) and is placed on a
    running cursor.

    The boundary advance is the **bounding-box rule**: the next segment's
    left edge sits at the previous ink's right edge plus the engraved-stroke
    floor ``0.5 * (cutter_left + cutter_right) + character_spacing +
    kerning_min_gap_inches`` -- the same clearance the PLT walk adds per pair,
    with
    the envelope offset replaced by the bbox gap. A TTF glyph carries no
    profile envelopes, so an exact silhouette kern across a TTF boundary is
    not computable; the bbox rule is conservative (never tighter than the
    geometry asks). An all-PLT line never reaches this function: its font
    switches kern **exactly** inside the walk (``font_names``).

    A run of spaces between segments advances by the walk's space width and
    breaks the clearance, mirroring the walk's space rule. Word groups
    concatenate with stroke offsets (a word split across two fonts yields two
    groups -- chunking granularity only); glyph groups concatenate exactly,
    so the descender relief's character mapping and the intra-chunk glyph
    sweep stay valid.

    Args:
        line: The resolved line carrying cross-family ``<f:...>`` runs.
        chunk_mode: When ``WORD``, request per-word stroke groups.
        check_glyph_coverage: Forwarded to the per-segment core render.

    Returns:
        ``(block, word_groups, glyph_groups)`` with the same semantics as
        :func:`_render_line_block`.
    """
    space_advance = (
        line.space_width_fraction * line.toolpath_text_height + line.character_spacing
    ) * space_gap_scale
    # clearance below is `0.5 * (previous + first)`, a pure ink-to-ink gap.
    cutters = line.effective_per_char_cutters
    strokes: List[Stroke] = []
    word_groups: List[Tuple[str, List[int]]] = []
    glyph_groups: List[Tuple[int, ...]] = []
    cursor = 0.0
    # Right edge of the ink placed so far (absolute); None = kerning broken
    # (start of the line, or a space in between).
    previous_right: Optional[float] = None
    previous_cutter = line.effective_cutter_diameter
    for font, start, end in _font_segments(line):
        segment_text = line.plain_text[start:end]
        if segment_text and set(segment_text) == {TOOLPATH_MARKER}:
            # An inline <toolpath> slot: ink, not a gap. It kerns like the
            # neighbouring glyphs and advances by its own width, and its
            # strokes join the line's block, so the descender relief, the
            # collision probe, the holes and the packing all see it as this
            # line's ink. It carries no glyph group: artwork is not a glyph
            # (no relief candidate, no per-character cutter), and every stroke
            # takes the line's own cutter and colour.
            block = _inline_slot_segment_block(line, start, end)
            bounds = block.bounds()
            if bounds is None:
                continue
            slot_cutter = _segment_cutter(cutters, start, line.effective_cutter_diameter)
            if previous_right is not None:
                cursor = (
                    previous_right
                    + 0.5 * (previous_cutter + slot_cutter)
                    + line.character_spacing
                    + line.kerning_min_gap_inches
                )
            offset = len(strokes)
            strokes.extend(block.translate(cursor, 0.0).strokes)
            # No GLYPH group: artwork is not a character, so it is not a relief
            # candidate and must not consume a per-character cutter/colour
            # slot. It IS a word group, so word spacing treats the slot as the
            # unbreakable token it is.
            word_groups.append((segment_text, list(range(offset, len(strokes)))))
            previous_right = cursor + bounds[2]
            previous_cutter = slot_cutter
            continue
        if segment_text.strip() == "":
            cursor = (
                previous_right if previous_right is not None else cursor
            ) + space_advance * len(segment_text)
            previous_right = None
            previous_cutter = line.effective_cutter_diameter
            continue
        clone = _font_segment_line(line, font, start, end)
        block, words, glyphs = _render_line_core(
            clone,
            chunk_mode,
            check_glyph_coverage=check_glyph_coverage,
            skip_decorations=True,
        )
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - non-blank segments carry ink
            continue
        first_cutter = _segment_cutter(cutters, start, line.effective_cutter_diameter)
        if previous_right is not None:
            cursor = (
                previous_right
                + 0.5 * (previous_cutter + first_cutter)
                + line.character_spacing
                + line.kerning_min_gap_inches
            )
        offset = len(strokes)
        # The clone's baseline_shifts carry its own engraved-baseline raise
        # ((run cutter - run cutter)/2 = 0 for plain characters); the parent's
        # frame raises every character by (run cutter - LINE cutter)/2, so the
        # composer adds the constant difference for the segment. The clone
        # inherits the line's kerf buffer, so the effective and physical
        # differences are identical; the effective pair states the intent (the
        # engraved baselines align).
        y_offset = (clone.effective_cutter_diameter - line.effective_cutter_diameter) / 2.0
        strokes.extend(block.translate(cursor, y_offset).strokes)
        previous_right = cursor + bounds[2]
        previous_cutter = _segment_cutter(cutters, end - 1, line.effective_cutter_diameter)
        if words is not None:
            word_groups.extend((word, [i + offset for i in indices]) for word, indices in words)
        glyph_groups.extend(tuple(i + offset for i in indices) for indices in glyphs)
    return (
        TextBlock(strokes=tuple(strokes)),
        word_groups if chunk_mode is TextChunkMode.WORD else None,
        tuple(glyph_groups),
    )


def _render_line_block(
    line: ResolvedTextLine,
    chunk_mode: TextChunkMode,
    *,
    check_glyph_coverage: bool = True,
    space_fractions: Sequence[float] = (),
    space_expand_inches: float = 0.0,
    space_gap_scale: float = 1.0,
) -> Tuple[
    TextBlock,
    Optional[List[Tuple[str, List[int]]]],
    Tuple[Tuple[int, ...], ...],
]:
    """Render one resolved text line, composing per-font segments when needed.

    The dispatch for the ``<f:...>`` inline font markup:

    * a line with no font run, or whose base font and every run font are PLT,
      renders through :func:`_render_line_core` -- the historical call shape,
      bit-identical output (the all-PLT font run flows through the walk's
      ``font_names`` array, where the envelope kerning is exact);
    * a line whose runs cross the PLT/TTF families renders through
      :func:`_render_line_block_composed`.

    Args:
        line: The resolved text line.
        chunk_mode: When ``WORD``, request per-word stroke groups.
        check_glyph_coverage: Forwarded to the renderer (TTF glyph coverage).
        space_fractions: Per-character ``<space>`` minimum widths (see
            :func:`_dynamic_space_fractions`); empty = no expansion, so every
            existing caller keeps the historical call shape.
        space_expand_inches: The line's FILL, shared by the gaps in proportion
            to their minima (see
            :func:`_render_line_core`).
        space_gap_scale: The line's compression factor, forwarded to the gap
            law so a TIGHT minimum shrinks with the glyphs (see
            :func:`_space_slot_gaps`).

    Returns:
        ``(block, word_groups, glyph_groups)`` -- see
        :func:`_render_line_core`.

    Raises:
        PltFontRenderError: If a PLT font lacks a glyph.
        FtextRenderError: If a TrueType font lacks a glyph.
    """
    # A slot line takes the composed walk: the marker has no glyph in any font,
    # so only the segment walker can place its artwork (see
    # :func:`_inline_slot_segment_block`). The composite path is the general one
    # -- the core is the single-family fast path -- so this only widens the
    # family of lines that take it, and only when a slot is present.
    if (line.has_font_runs or line.has_inline_toolpath) and "font_names" not in _font_names_kwargs(
        line
    ):
        block, words, glyphs = _render_line_block_composed(
            line, chunk_mode, check_glyph_coverage=check_glyph_coverage
        )
        if space_fractions:
            # The composite's glyph groups are exact (the composer concatenates
            # them per segment), so the same prefix-sum shift widens a
            # cross-family line's gaps; the decorations then span the widened
            # ink, as in the single-family core. Gated on the markers alone, not
            # on a positive fill -- see :func:`_render_line_core`.
            block = _apply_space_expand(
                block,
                glyphs,
                space_fractions,
                space_expand_inches,
                line.plain_text,
                line.space_width_fraction * line.toolpath_text_height + line.character_spacing,
                space_gap_scale,
            )
        return _apply_strikethrough(line, *_apply_underline(line, block, words, glyphs))
    return _render_line_core(
        line,
        chunk_mode,
        check_glyph_coverage=check_glyph_coverage,
        space_fractions=space_fractions,
        space_expand_inches=space_expand_inches,
        space_gap_scale=space_gap_scale,
    )


def _decoration_runs(
    line: ResolvedTextLine,
    flags: Tuple[bool, ...],
    *,
    breaks_spaces: bool,
) -> Tuple[Tuple[int, int], ...]:
    """Decompose per-character decoration flags into engraving runs.

    The shared pipeline behind both line decorations (the ``<u>`` underline
    and the ``<s>`` strikethrough): maximal runs of marked characters,
    optionally split at the spaces inside each run (``breaks_spaces``), and
    always split where the engraving LAYER changes (``<b>``/``<scale:N>``
    cutter boundaries, ``<tc:color>`` color boundaries, and ``<cb:D>`` buffer
    boundaries -- one stroke cannot be cut by two tools, ride two layers'
    pens, or encode two different kerf buffers in its Y position).

    Args:
        line: The resolved text line (plain text, per-character cutters).
        flags: Per-character decoration flags aligned with ``plain_text``.
        breaks_spaces: Split each maximal run at the spaces inside it.

    Returns:
        ``(first_char_index, last_char_index)`` inclusive pairs in text
        order, one per engraving run.
    """
    runs = runs_from_flags(flags)
    if breaks_spaces:
        runs = _split_runs_at_spaces(line.plain_text, runs)
    # An inline <toolpath> slot is ART, not a glyph: a decoration's endpoints
    # are measured from glyph bboxes, which a slot does not have, so the run
    # breaks at the slot (a slot-only run engraves no decoration at all).
    runs = _split_runs_at_markers(line.plain_text, runs)
    cutters = line.per_char_cutters
    colors = line.per_char_colors
    buffers = line.per_char_buffers
    if cutters and (
        len(set(cutters)) > 1
        or (colors and len(set(colors)) > 1)
        or (buffers and len(set(buffers)) > 1)
    ):
        runs = _split_runs_at_layer(runs, cutters, colors, buffers)
    return runs


def _underline_render_gate(line: ResolvedTextLine) -> Tuple[Tuple[int, int], ...]:
    """Return the underline runs of one resolved line, or ``()`` when unmarked.

    The gate mirrors :func:`_italic_render_kwargs`: a line without parsed
    markup, or with markup that carries no underline run, keeps the
    historical render path (no underline geometry at all).

    When ``underline_break_spaces`` is set, each maximal run is split at the
    spaces inside it, so every word gets its own underline spanning its own
    ink and the inter-word space stays bare. ``False`` (the default) keeps one
    continuous run across the spaces.

    A run is additionally split at every ``<b>`` boundary: the underline is cut
    with the run's own cutter, and a bold run's centerline sits deeper below
    the baseline (``bold_cutter + underline_offset_fraction * cap height``),
    so one underline cannot
    span both tools. A line with no bold run is never split here.

    Args:
        line: The resolved text line.

    Returns:
        ``(first_char_index, last_char_index)`` inclusive pairs per maximal
        underlined run (indices into ``plain_text``), or ``()``.
    """
    if not line.styled_runs:
        return ()
    if not any(run.style.underline for run in line.styled_runs):
        return ()
    flags = tuple(
        style.underline for run in line.styled_runs for style in (run.style,) * len(run.text)
    )
    return _decoration_runs(line, flags, breaks_spaces=line.underline_break_spaces)


def _strikethrough_render_gate(line: ResolvedTextLine) -> Tuple[Tuple[int, int], ...]:
    """Return the strikethrough runs of one resolved line, or ``()`` when unmarked.

    The ``<s>`` mirror of :func:`_underline_render_gate`: a line without
    parsed markup, or with markup that carries no struck run, keeps the
    historical render path (no strikethrough geometry at all). Runs split at
    the spaces inside each run when ``strikethrough_break_spaces`` is set
    (``False`` = one continuous stroke across the whole run, spaces included),
    and always at ``<b>``/``<scale:N>`` cutter boundaries -- each struck run
    engraves with its own tool's pen.

    Unlike the underline, a struck run is **never** broken by glyph ink:
    a descender punches through the stroke (the TODO's "like underline,
    except no breaks in the line").

    Args:
        line: The resolved text line.

    Returns:
        ``(first_char_index, last_char_index)`` inclusive pairs per maximal
        struck run (indices into ``plain_text``), or ``()``.
    """
    if not line.styled_runs:
        return ()
    if not any(run.style.strikethrough for run in line.styled_runs):
        return ()
    flags = tuple(
        style.strikethrough for run in line.styled_runs for style in (run.style,) * len(run.text)
    )
    return _decoration_runs(line, flags, breaks_spaces=line.strikethrough_break_spaces)


def _split_runs_at_layer(
    runs: Tuple[Tuple[int, int], ...],
    cutters: Tuple[float, ...],
    colors: Tuple[str, ...],
    buffers: Tuple[float, ...] = (),
) -> Tuple[Tuple[int, int], ...]:
    """Split each decorated run where the engraving layer or buffer changes.

    A decoration stroke is cut with its run's own tool and lands on its run's
    own ``(cutter, color)`` pen, so one stroke cannot span two layers. The
    layer changes at a ``<b>`` boundary (the plain tool vs. the bold rung), at
    a ``<scale:N>`` boundary (the effective-height cutter) and at a
    ``<tc:color>`` boundary (the stroke-color layer), so this is the general
    form of the bold-boundary split. When ``buffers`` is non-empty (a
    ``<cb:D>`` span is active), runs also split at buffer boundaries so each
    underline run carries a consistent kerf buffer for the Y encoding.

    Args:
        runs: The decorated runs (inclusive ``plain_text`` indices).
        cutters: Per-character cutter diameters aligned with ``plain_text``.
        colors: Per-character resolved colors aligned with ``plain_text``
            (``()`` = the line is single-color; only cutters split then).
        buffers: Per-character kerf buffers aligned with ``plain_text``
            (``()`` = the line uses a uniform scalar buffer; no extra split).

    Returns:
        The runs split at layer and buffer boundaries, in order.
    """
    split: List[Tuple[int, int]] = []
    for first, last in runs:
        start = first
        for index in range(first, last):
            cutter_changed = cutters[index] != cutters[index + 1]
            color_changed = bool(colors) and colors[index] != colors[index + 1]
            buffer_changed = bool(buffers) and buffers[index] != buffers[index + 1]
            if cutter_changed or color_changed or buffer_changed:
                split.append((start, index))
                start = index + 1
        split.append((start, last))
    return tuple(split)


def _run_cutter(line: ResolvedTextLine, first: int) -> float:
    """Return the **physical** tool the decorated run starting at ``first`` uses.

    Runs are split at layer boundaries (see :func:`_split_runs_at_layer`), so
    the first character's cutter decides the whole run's tool: the line's own
    cutter, its ``<b>`` bold rung, or the run's ``<scale:N>`` effective-height
    cutter.

    This is the TOOL, so it is what keys the ``(cutter, color)`` pen layer
    returned by :func:`_underline_run_layers` /
    :func:`_strikethrough_run_layers` (and therefore the per-cutter PLT file
    the decoration lands on). The width the run engraves -- used to place the
    underline and pad its gap cuts -- is :func:`_run_effective_cutter`.
    """
    cutters = line.per_char_cutters
    if cutters and first < len(cutters):
        return cutters[first]
    return line.cutter_diameter


def _run_effective_cutter(line: ResolvedTextLine, first: int) -> float:
    """Return the width the decorated run starting at ``first`` engraves.

    :func:`_run_cutter` widened by the kerf buffer at position ``first`` --
    the per-character `<cb:D>` override when active, else the line's
    scalar :attr:`~ResolvedTextLine.cutter_buffer` (see
    :func:`plt_optimizer.generate.resolution.effective_cutter_diameter`). The
    underline centerline sits one engraved width below the baseline -- so the
    ink gap under the text stays exactly ``underline_offset_inches`` whatever
    the buffer -- and its break cuts pad by half that width, because both
    measure ink. The pen layer keeps the physical tool.
    """
    buffers = line.per_char_buffers
    buf = buffers[first] if buffers and first < len(buffers) else line.cutter_buffer
    return _run_cutter(line, first) + buf


def _run_color(line: ResolvedTextLine, first: int) -> str:
    """Return the stroke-color layer the decorated run starting at ``first`` rides.

    The ``<tc:color>`` mirror of :func:`_run_cutter`: runs are split at layer
    boundaries (see :func:`_split_runs_at_layer`), so the first character's
    resolved color decides the whole run's layer -- the run's ``<tc:...>``
    color, else the line's own :attr:`ResolvedTextLine.text_color` (the
    per-character array is ``()`` on a single-color line).
    """
    colors = line.per_char_colors
    if colors and first < len(colors):
        return colors[first]
    return line.text_color


def _split_runs_at_spaces(
    plain_text: str,
    runs: Tuple[Tuple[int, int], ...],
) -> Tuple[Tuple[int, int], ...]:
    """Split each underlined run at the spaces, leaving the spaces bare.

    A space (and any run of spaces) terminates an underline, so each word of a
    multi-word run draws its own underline spanning its own ink. A run made
    entirely of spaces yields no sub-run (nothing to engrave).

    Args:
        plain_text: The line's markup-free text.
        runs: The maximal underlined runs (inclusive ``plain_text`` indices).

    Returns:
        The runs split at spaces, in order.
    """
    split: List[Tuple[int, int]] = []
    for first, last in runs:
        start: Optional[int] = None
        for index in range(first, last + 1):
            if plain_text[index] == " ":
                if start is not None:
                    split.append((start, index - 1))
                    start = None
            elif start is None:
                start = index
        if start is not None:
            split.append((start, last))
    return tuple(split)


def _split_runs_at_markers(
    plain_text: str,
    runs: Tuple[Tuple[int, int], ...],
) -> Tuple[Tuple[int, int], ...]:
    """Split decoration runs at every inline-toolpath slot.

    A slot engraves imported art and contributes no glyph bbox to the geometry
    a decoration is measured from, so a ``<u>``/``<s>`` run stops at the slot's
    edges - the slot itself is never underlined or struck through.

    Args:
        plain_text: The line's markup-free text, slot markers included.
        runs: The decoration runs (inclusive ``plain_text`` indices).

    Returns:
        The runs split at slot markers, in order.
    """
    split: List[Tuple[int, int]] = []
    for first, last in runs:
        start: Optional[int] = None
        for index in range(first, last + 1):
            if plain_text[index] == TOOLPATH_MARKER:
                if start is not None:
                    split.append((start, index - 1))
                    start = None
            elif start is None:
                start = index
        if start is not None:
            split.append((start, last))
    return tuple(split)


def _run_glyph_positions(
    plain_text: str,
    glyph_groups: Tuple[Tuple[int, ...], ...],
    first: int,
    last: int,
) -> List[int]:
    """Return the glyph indices a decoration run covers, in text order.

    A run's bounds are ``plain_text`` indices (spaces included), while
    ``glyph_groups`` is indexed by the non-space character order, so the walk
    counts glyphs as it scans the plain text.

    Args:
        plain_text: The line's markup-free text.
        glyph_groups: The per-glyph stroke partition of the rendered block.
        first: The run's first ``plain_text`` index (inclusive).
        last: The run's last ``plain_text`` index (inclusive).

    Returns:
        The non-empty glyph-group indices covered by the run.
    """
    positions: List[int] = []
    glyph_index = -1
    for text_index, char in enumerate(plain_text):
        if char == " ":
            continue
        glyph_index += 1
        if first <= text_index <= last and glyph_groups[glyph_index]:
            positions.append(glyph_index)
    return positions


def _run_span(
    boxes: Sequence[Tuple[float, float, float, float]],
    positions: Sequence[int],
) -> Tuple[float, float]:
    """Return the decorated run's ``(min bbox left, max bbox right)`` span."""
    return (
        min(boxes[position][0] for position in positions),
        max(boxes[position][2] for position in positions),
    )


def _underline_strokes(
    line: ResolvedTextLine,
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
    runs: Tuple[Tuple[int, int], ...],
) -> List[Stroke]:
    """Build the ``<u>`` underline strokes of one rendered line.

    Each maximal underlined run draws one centerline underline spanning its
    first glyph's bounding-box left edge to its last glyph's right edge, at
    ``effective cutter width + underline_offset_inches`` below the baseline
    (the run's tool plus the line's ``cutter_buffer`` kerf buffer, see
    :func:`_run_effective_cutter`, so the engraved underline's top edge
    floats exactly ``underline_offset_fraction * cap height`` below the
    engraved baseline stroke at any buffer). The break test is **strictly horizontal**
    and keyed to the underline's **centerline**: a glyph cuts a gap only where
    its ink crosses the centerline (inside a thin band of ``0.2 *
    underline_break_clearance_inches`` around it), so a descender's stem punches
    through the underline, a ``g``'s bowl that dips below without crossing the
    centerline keeps its underline, and a glyph merely standing beside it (a
    cap, a neighbour) never breaks it (see
    :mod:`plt_optimizer.generate.underline`).

    The centerline **position** and the **break band** are two distinct
    quantities. The position is ``cutter + offset`` below the baseline (the
    offset is the edge-to-edge air the user asked for). The band is a thin
    strip on the centerline, reaching ``0.2 * underline_break_clearance_inches``
    above and below it, and each cut is padded horizontally by ``0.5 * cutter
    + underline_break_clearance_inches`` (the half cutter is the glyph stroke's own
    half-width, the clearance the engraved air left at each edge). The offset
    must stay out of the trigger: were the band keyed off ``cutter + offset``,
    the offset would cancel out of the test (a glyph breaks the underline iff
    its ink dips below the baseline, at *any* offset), so raising
    ``underline_offset_fraction`` could never prevent a break -- the reported
    bug where
    caps punched gaps no matter how deep the underline was set.

    Args:
        line: The resolved text line (cutter, offset, plain text).
        block: The rendered line block (baseline at ``y = 0``, +y up).
        glyph_groups: The validated per-glyph stroke partition of ``block``.
        runs: The underlined character runs (from :func:`_underline_render_gate`).

    Returns:
        The underline strokes, in run order (empty when nothing is
        underlined, the run has no geometry, or gaps consume the whole span).
        A bold run's centerline sits
        ``bold_cutter + underline_offset_fraction * cap height`` below
        the baseline -- deeper, because the thicker tool's stroke starts lower
        (the runs are split at bold boundaries by the gate, so each run's
        strokes share one centerline Y).
    """
    if not runs or not glyph_groups:
        return []

    chars = _glyph_chars(line.plain_text)
    if len(chars) != len(glyph_groups):
        return []

    # Per-character geometry: the glyph's bbox (for the run span) and its ink
    # (for the gap cuts), both in the block's baseline frame.
    boxes: List[Tuple[float, float, float, float]] = []
    inks: List[Ink] = []
    for indices in glyph_groups:
        glyph_block = TextBlock(strokes=tuple(block.strokes[i] for i in indices))
        bounds = glyph_block.bounds()
        boxes.append(bounds if bounds is not None else (0.0, 0.0, 0.0, 0.0))
        inks.append(_glyph_ink(block, indices))
    line_ink: Ink = tuple(polyline for ink in inks for polyline in ink)

    strokes: List[Stroke] = []
    min_y_seen: Optional[float] = None
    for first, last in runs:
        # The run's glyph indices (see _run_glyph_positions: run bounds are
        # plain_text indices, glyph_groups is indexed by non-space characters).
        glyph_positions = _run_glyph_positions(line.plain_text, glyph_groups, first, last)
        if not glyph_positions:
            continue
        span = _run_span(boxes, glyph_positions)
        # Per-run engraved width: the underline is cut with the run's own tool,
        # so a bold run's centerline sits one bold cutter below the baseline and
        # a scaled run's one effective-height cutter below it (the runs are split
        # at cutter boundaries by the gate). The width includes the line's kerf
        # buffer, which keeps the ink gap under the text exactly
        # ``underline_offset_inches`` (the glyph's engraved baseline also sits
        # half an effective cutter below its centerline).
        cutter = _run_effective_cutter(line, first)
        line_y = -(cutter + line.underline_offset_inches)
        min_y_seen = line_y if min_y_seen is None else min(min_y_seen, line_y)
        segments = underline_segments(
            line_ink,
            span,
            line_y,
            cutter,
            line.underline_break_clearance_inches,
            min_length=_INK_EMISSION_FLOOR,
        )
        for x_min, x_max in segments:
            strokes.append(
                Stroke(
                    pen_up=complex(x_min, line_y),
                    segments=(LineSeg(complex(x_min, line_y), complex(x_max, line_y)),),
                )
            )
    if strokes:
        logger.info(
            "Underline: %d run(s), %d segment(s) on %r (y=%.4fin, clearance=%.4fin).",
            len(runs),
            len(strokes),
            line.plain_text,
            min_y_seen if min_y_seen is not None else 0.0,
            line.underline_break_clearance_inches,
        )
    return strokes


def _strikethrough_strokes(
    line: ResolvedTextLine,
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
    runs: Tuple[Tuple[int, int], ...],
) -> List[Stroke]:
    """Build the ``<s>`` strikethrough strokes of one rendered line.

    Each maximal struck run draws **one continuous** centerline stroke
    spanning its first glyph's bounding-box left edge to its last glyph's
    right edge, at :attr:`~plt_optimizer.generate.resolution.ResolvedTextLine.strikethrough_cap`
    inches **above** the baseline (``strikethrough_offset_fraction`` times
    the cap height, or
    the cap-band midline when unset).

    This is the underline's geometry with the break model deliberately
    removed: there is **no** gap cutting, no clearance and no trigger band, so
    a descender punches through the stroke and the line stays whole (the
    TODO's "like underline, except no breaks in the line"). The stroke is also
    uniform in Y for the whole line -- the height is a typography property,
    not a function of the run's cutter -- while the runs are still split at
    ``<b>``/``<scale:N>`` cutter boundaries by the gate, so each run's stroke
    rides its own tool's pen.

    Args:
        line: The resolved text line (strikethrough height, plain text).
        block: The rendered line block (baseline at ``y = 0``, +y up).
        glyph_groups: The validated per-glyph stroke partition of ``block``.
        runs: The struck character runs (from
            :func:`_strikethrough_render_gate`).

    Returns:
        The strikethrough strokes, in run order (empty when nothing is
        struck, the run has no geometry, or its span is narrower than the
        ink-emission floor).
    """
    if not runs or not glyph_groups:
        return []

    chars = _glyph_chars(line.plain_text)
    if len(chars) != len(glyph_groups):
        return []

    # Per-glyph bounding boxes only: the stroke never breaks, so unlike the
    # underline no glyph ink is needed here.
    boxes: List[Tuple[float, float, float, float]] = []
    for indices in glyph_groups:
        glyph_block = TextBlock(strokes=tuple(block.strokes[i] for i in indices))
        bounds = glyph_block.bounds()
        boxes.append(bounds if bounds is not None else (0.0, 0.0, 0.0, 0.0))

    line_y = line.strikethrough_cap
    strokes: List[Stroke] = []
    for first, last in runs:
        glyph_positions = _run_glyph_positions(line.plain_text, glyph_groups, first, last)
        if not glyph_positions:
            continue
        x_min, x_max = _run_span(boxes, glyph_positions)
        # A span narrower than half a plotter unit cannot exist in the emitted
        # geometry (the coordinates are integer units), so skip the stroke.
        if x_max - x_min < _INK_EMISSION_FLOOR:
            continue
        strokes.append(
            Stroke(
                pen_up=complex(x_min, line_y),
                segments=(LineSeg(complex(x_min, line_y), complex(x_max, line_y)),),
            )
        )
    if strokes:
        logger.info(
            "Strikethrough: %d run(s), %d stroke(s) on %r (y=%.4fin, unbroken).",
            len(runs),
            len(strokes),
            line.plain_text,
            line_y,
        )
    return strokes


def _append_decoration(
    block: TextBlock,
    word_groups: Optional[List[Tuple[str, List[int]]]],
    glyph_groups: Tuple[Tuple[int, ...], ...],
    strokes: List[Stroke],
) -> Tuple[TextBlock, Optional[List[Tuple[str, List[int]]]], Tuple[Tuple[int, ...], ...]]:
    """Append decoration strokes to a validated line render (shared splice).

    Both line decorations (the ``<u>`` underline and the ``<s>``
    strikethrough) splice their strokes the same way: appended **after** the
    glyph partition is validated, so ``glyph_groups`` stays the exact 1:1
    character partition (the descending-character relief maps characters to
    groups by index, and the intra-chunk glyph sweep treats a group as one
    glyph -- neither may see a decoration stroke as glyph ink).
    ``word_groups`` gains the new indices on its last non-empty word so
    WORD-mode chunking never drops the decoration.

    Args:
        block: The validated render (baseline at ``y = 0``, +y up).
        word_groups: Per-word stroke indices (``None`` in line mode).
        glyph_groups: Per-glyph stroke indices (empty when unavailable).
        strokes: The decoration strokes to append (non-empty).

    Returns:
        The ``(block, word_groups, glyph_groups)`` triple carrying the
        decoration.
    """
    first_index = len(block.strokes)
    decoration_indices = list(range(first_index, first_index + len(strokes)))
    extended = TextBlock(strokes=(*block.strokes, *strokes))
    if word_groups is not None:
        for _word_text, indices in reversed(word_groups):
            if indices:
                indices.extend(decoration_indices)
                break
    return extended, word_groups, glyph_groups


def _apply_underline(
    line: ResolvedTextLine,
    block: TextBlock,
    word_groups: Optional[List[Tuple[str, List[int]]]],
    glyph_groups: Tuple[Tuple[int, ...], ...],
) -> Tuple[TextBlock, Optional[List[Tuple[str, List[int]]]], Tuple[Tuple[int, ...], ...]]:
    """Append the ``<u>`` underline strokes to one rendered line.

    The underline strokes are appended **after** the glyph partition is
    validated, so ``glyph_groups`` stays the exact 1:1 character partition
    (the descending-character relief maps characters to groups by index, and
    the intra-chunk glyph sweep treats a group as one glyph -- neither may
    see the underline as glyph ink). ``word_groups`` gains the underline
    indices on its last non-empty word so WORD-mode chunking never drops the
    underline.

    A line without underline markup returns its inputs untouched, so every
    other line keeps bit-identical geometry.

    Args:
        line: The resolved text line.
        block: The validated render (baseline at ``y = 0``, +y up).
        word_groups: Per-word stroke indices (``None`` in line mode).
        glyph_groups: Per-glyph stroke indices (empty when unavailable).

    Returns:
        The ``(block, word_groups, glyph_groups)`` triple carrying the
        underline.
    """
    runs = _underline_render_gate(line)
    if not runs:
        return block, word_groups, glyph_groups
    strokes = _underline_strokes(line, block, glyph_groups, runs)
    if not strokes:
        return block, word_groups, glyph_groups
    return _append_decoration(block, word_groups, glyph_groups, strokes)


def _apply_strikethrough(
    line: ResolvedTextLine,
    block: TextBlock,
    word_groups: Optional[List[Tuple[str, List[int]]]],
    glyph_groups: Tuple[Tuple[int, ...], ...],
) -> Tuple[TextBlock, Optional[List[Tuple[str, List[int]]]], Tuple[Tuple[int, ...], ...]]:
    """Append the ``<s>`` strikethrough strokes to one rendered line.

    The ``<s>`` mirror of :func:`_apply_underline` (same splice, same
    guarantees -- see :func:`_append_decoration`). Applied **after** the
    underline in :func:`_render_line_block`, so a line carrying both
    decorations ends with the underline strokes and then the strike strokes;
    neither joins the glyph partition.

    A line without strikethrough markup returns its inputs untouched, so every
    other line keeps bit-identical geometry.

    Args:
        line: The resolved text line.
        block: The validated render (baseline at ``y = 0``, +y up), the
            underline already appended when the line has one.
        word_groups: Per-word stroke indices (``None`` in line mode).
        glyph_groups: Per-glyph stroke indices (empty when unavailable).

    Returns:
        The ``(block, word_groups, glyph_groups)`` triple carrying the
        strikethrough.
    """
    runs = _strikethrough_render_gate(line)
    if not runs:
        return block, word_groups, glyph_groups
    strokes = _strikethrough_strokes(line, block, glyph_groups, runs)
    if not strokes:
        return block, word_groups, glyph_groups
    return _append_decoration(block, word_groups, glyph_groups, strokes)


def _strikethrough_run_layers(
    line: ResolvedTextLine,
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
) -> Tuple[Tuple[float, float, float, str, float], ...]:
    """Return ``(x_min, x_max, cutter, color, engraved_width)`` per strike run.

    The pen split needs each strike stroke's tool and color layer, and --
    unlike the underline
    -- a strike centerline's Y encodes none: the height is a typography
    property (``strikethrough_cap``), identical for every run, so the depth
    cannot be inverted into a cutter the way
    ``-y - underline_offset_inches`` does
    for the underline. The stroke's **span** identifies its run instead, and
    the gate splits runs at layer boundaries, so the run's first character
    owns the tool and the layer (see :func:`_run_cutter` / :func:`_run_color`).
    The 5th slot carries the width the run ENGRAVES
    (:func:`_run_effective_cutter`) -- the per-stroke preview widths need it
    because the Y encodes no width for a strike.

    The spans are recomputed from the same ``glyph_groups`` partition of the
    same block, so they match :func:`_strikethrough_strokes` bit-for-bit.

    Args:
        line: The resolved text line.
        block: The line's block with the decorations appended.
        glyph_groups: The per-glyph stroke partition (decorations excluded).

    Returns:
        One ``(x_min, x_max, cutter, color, engraved_width)`` 5-tuple per
        emitted strike stroke, in run order (empty when the line has no
        strike geometry).
    """
    runs = _strikethrough_render_gate(line)
    if not runs or not glyph_groups:
        return ()
    if len(_glyph_chars(line.plain_text)) != len(glyph_groups):
        return ()
    boxes: List[Tuple[float, float, float, float]] = []
    for indices in glyph_groups:
        glyph_block = TextBlock(strokes=tuple(block.strokes[i] for i in indices))
        bounds = glyph_block.bounds()
        boxes.append(bounds if bounds is not None else (0.0, 0.0, 0.0, 0.0))
    spans: List[Tuple[float, float, float, str, float]] = []
    for first, last in runs:
        positions = _run_glyph_positions(line.plain_text, glyph_groups, first, last)
        if not positions:
            continue
        x_min, x_max = _run_span(boxes, positions)
        if x_max - x_min < _INK_EMISSION_FLOOR:
            continue
        spans.append(
            (
                x_min,
                x_max,
                _run_cutter(line, first),
                _run_color(line, first),
                _run_effective_cutter(line, first),
            )
        )
    return tuple(spans)


def _underline_run_layers(
    line: ResolvedTextLine,
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
) -> Tuple[Tuple[float, float, float, str, float], ...]:
    """Return ``(x_min, x_max, cutter, color, buffer)`` per underline RUN of ``line``.

    The underline stroke's Y encodes ``-(effective_cutter + offset)``, where
    ``effective_cutter = physical + buffer``. To recover the physical cutter
    from Y, the recovery site must subtract the **run's own buffer** (not the
    line's scalar), so each run carries its buffer here. The gate splits runs
    at buffer boundaries (see :func:`_decoration_runs`) so each run's buffer
    is consistent within the span. The X span identifies the color (which the
    Y encodes nothing about) and the buffer to use in the Y recovery (span
    lookup before the subtraction).

    Args:
        line: The resolved text line.
        block: The line's block with the decorations appended.
        glyph_groups: The per-glyph stroke partition (decorations excluded).

    Returns:
        One ``(x_min, x_max, cutter, color, buffer)`` 5-tuple per underline
        run with geometry, in run order (empty when the line has no underline).
    """
    runs = _underline_render_gate(line)
    if not runs or not glyph_groups:
        return ()
    if len(_glyph_chars(line.plain_text)) != len(glyph_groups):
        return ()
    boxes: List[Tuple[float, float, float, float]] = []
    for indices in glyph_groups:
        glyph_block = TextBlock(strokes=tuple(block.strokes[i] for i in indices))
        bounds = glyph_block.bounds()
        boxes.append(bounds if bounds is not None else (0.0, 0.0, 0.0, 0.0))
    per_char_bufs = line.per_char_buffers
    spans: List[Tuple[float, float, float, str, float]] = []
    for first, last in runs:
        positions = _run_glyph_positions(line.plain_text, glyph_groups, first, last)
        if not positions:
            continue
        x_min, x_max = _run_span(boxes, positions)
        buf = (
            per_char_bufs[first]
            if per_char_bufs and first < len(per_char_bufs)
            else line.cutter_buffer
        )
        spans.append((x_min, x_max, _run_cutter(line, first), _run_color(line, first), buf))
    return tuple(spans)


def _stroke_layer_map(
    line: ResolvedTextLine,
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
) -> Tuple[Tuple[float, str], ...]:
    """Return the engraving ``(cutter, color)`` layer of every stroke.

    The per-layer pen split needs one layer key per *stroke*, not per line.
    The glyph strokes come from the per-character cutter array (:attr:
    `ResolvedTextLine.per_char_cutters`) and the per-character color array
    (:attr:`ResolvedTextLine.per_char_colors`, ``()`` = the line is
    single-color) walked over the exact ``glyph_groups``
    partition (spaces own no group, mirroring :func:`_glyph_chars`). The
    ``<u>`` underline strokes are appended **after** that partition, so they
    are identified by their centerline depth: a run's centerline sits exactly
    ``cutter + underline_offset_inches`` below the baseline, and the gate splits
    runs
    at layer boundaries, so ``-y - underline_offset_inches`` recovers the tool
    exactly (no sampling, no tolerance guessing); the Y encodes no color, so
    the run's **span** identifies it (see :func:`_underline_run_layers`). The
    ``<s>`` strikethrough
    strokes (appended last) sit at a cutter-independent height, so they are
    identified by their span for BOTH tool and color -- see
    :func:`_strikethrough_run_layers`.

    Args:
        line: The resolved text line (per-character cutters, colors, offset).
        block: The line's block with the decorations appended, in the
            renderers' local frame (baseline ``y = 0``).
        glyph_groups: The per-glyph stroke partition (decorations excluded).

    Returns:
        One ``(cutter diameter, color)`` layer per stroke of ``block``, in
        stroke order; **empty**
        when the whole line engraves on the LINE's own layer (no markup, a
        bold run
        with no bold rung, scaled runs whose ladder cutter equals the
        line's, a line whose ``<tc:...>`` runs all name its own color) -- the
        caller treats that as "no split needed", exactly the
        historical single-pen fast path. A line uniformly wrapped in a
        FOREIGN color returns a uniform array of that layer (the caller
        routes the whole block to it, no split).
    """
    cutters = line.per_char_cutters
    if not cutters or not glyph_groups:
        return ()
    colors = line.per_char_colors
    line_color = line.text_color
    known = line.used_cutters
    strike_cap = line.strikethrough_cap if line.has_strikethrough else None
    strike_spans = (
        _strikethrough_run_layers(line, block, glyph_groups) if strike_cap is not None else ()
    )
    underline_spans = _underline_run_layers(line, block, glyph_groups)
    mapping: List[Optional[Tuple[float, str]]] = [None] * len(block.strokes)
    glyph_position = 0
    for char_index, (char, cutter) in enumerate(zip(line.plain_text, cutters)):
        if char == " ":
            continue
        if glyph_position >= len(glyph_groups):
            break
        color = colors[char_index] if colors else line_color
        for index in glyph_groups[glyph_position]:
            mapping[index] = (cutter, color)
        glyph_position += 1
    for index, stroke in enumerate(block.strokes):
        if mapping[index] is not None:
            continue
        if not stroke.segments:  # pragma: no cover - every stroke cuts
            mapping[index] = (line.cutter_diameter, line_color)
            continue
        start = stroke.segments[0].start
        y = start.imag
        # A strikethrough stroke: its height encodes no cutter, so match the
        # run by span (both sides are computed from this same block, so the
        # floats agree to the emitted precision).
        if strike_cap is not None:
            if abs(y - strike_cap) <= _INK_EMISSION_FLOOR:
                for x_min, x_max, cutter, color, _width in strike_spans:
                    if (
                        abs(start.real - x_min) <= _INK_EMISSION_FLOOR
                        and abs(stroke.segments[0].end.real - x_max) <= _INK_EMISSION_FLOOR
                    ):
                        mapping[index] = (cutter, color)
                        break
            if mapping[index] is not None:
                continue
        # An underline stroke: its centerline Y is -(engraved width + offset).
        # The round trip is not float-exact (0.06 + 0.05 back to 0.06 can land
        # one ulp off), which would key a spurious pen layer, so it snaps to the
        # closest cutter the line actually engraves with. The drawn width
        # includes the run's kerf buffer (see :func:`_underline_strokes` and
        # :func:`_run_effective_cutter`), which may be a per-character ``<cb:D>``
        # override instead of the line's scalar buffer. The gate splits runs at
        # buffer boundaries, so each run's buffer is consistent; the span lookup
        # below identifies the run (and its buffer) from the stroke's X position.
        # Using the run's buffer instead of the line's scalar keeps the recovery
        # exact even when the per-run buffer differs significantly from the line
        # buffer. Without the subtraction a large buffer could snap to a
        # neighbouring rung the run never uses. The color also comes from the run.
        run_buffer = line.cutter_buffer
        color = line_color
        for x_min, x_max, _run_cutter_value, run_color, span_buffer in underline_spans:
            if (
                start.real >= x_min - _INK_EMISSION_FLOOR
                and stroke.segments[0].end.real <= x_max + _INK_EMISSION_FLOOR
            ):
                color = run_color
                run_buffer = span_buffer
                break
        recovered = -y - line.underline_offset_inches - run_buffer
        cutter = min(known, key=lambda known_cutter: abs(known_cutter - recovered))
        mapping[index] = (cutter, color)
    resolved = tuple(
        layer if layer is not None else (line.cutter_diameter, line_color) for layer in mapping
    )
    if len(set(resolved)) <= 1 and resolved[0][1] == line_color:
        # No COLOR variation and at most one tool: the historical fast path
        # (a uniform non-line CUTTER routed the whole block to the line's own
        # pen before <tc:> existed, and still does -- bit-identical).
        return ()
    return resolved


def _stroke_width_map(
    line: ResolvedTextLine,
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
) -> Tuple[float, ...]:
    """Return the engraved stroke WIDTH (inches) of every stroke.

    The per-cutter pen split keys on the PHYSICAL tool, so a ``<cb:D>`` span
    shares its pen with the surrounding text and the per-pen preview width
    (the pen's widest engraved stroke) inflates every stroke on it. The PDF
    previews need the per-stroke engraved width to draw the ``<cb:D>`` delta.
    Every stroke of a pen-sharing line gets its own entry, not just the
    ``<cb:D>`` span's: the per-pen preview width is the pen's WIDEST engraved
    stroke, so a line that merely shares a tool with a buffered span would
    otherwise be drawn at the span's inflated width.

    The walk mirrors :func:`_stroke_layer_map` exactly (same partition, same
    decoration identification): glyph strokes take the character's
    :attr:`ResolvedTextLine.effective_per_char_cutters` entry; a
    strikethrough stroke takes its run's :func:`_run_effective_cutter` (the
    Y encodes no width, so the span identifies the run); an underline stroke
    INVERTS its centerline Y (``-(engraved width + offset)``) back into the
    width the stroke was drawn at (float-exact -- the same arithmetic built
    the Y, and unlike the layer map no snapping is needed because the width
    is continuous, not a discrete pen key).

    Args:
        line: The resolved text line.
        block: The line's block with the decorations appended, in the
            renderers' local frame (baseline ``y = 0``).
        glyph_groups: The per-glyph stroke partition (decorations excluded).

    Returns:
        One engraved width per stroke of ``block``, in stroke order; **empty**
        when the glyph partition does not cover the line exactly (the
        decoration widths cannot be keyed reliably -- the caller falls back to
        the per-pen width).
    """
    eff = line.effective_per_char_cutters
    cutters = line.per_char_cutters
    if not eff or not cutters or not glyph_groups:
        return ()
    if len(_glyph_chars(line.plain_text)) != len(glyph_groups):
        return ()
    line_eff = line.effective_cutter_diameter
    widths: List[Optional[float]] = [None] * len(block.strokes)
    glyph_position = 0
    for char_index, (char, _cutter) in enumerate(zip(line.plain_text, cutters)):
        if char == " ":
            continue
        if glyph_position >= len(glyph_groups):
            break
        for index in glyph_groups[glyph_position]:
            widths[index] = eff[char_index]
        glyph_position += 1
    strike_cap = line.strikethrough_cap if line.has_strikethrough else None
    strike_spans = (
        _strikethrough_run_layers(line, block, glyph_groups) if strike_cap is not None else ()
    )
    for index, stroke in enumerate(block.strokes):
        if widths[index] is not None:
            continue
        if not stroke.segments:  # pragma: no cover - every stroke cuts
            widths[index] = line_eff
            continue
        start = stroke.segments[0].start
        y = start.imag
        if strike_cap is not None and abs(y - strike_cap) <= _INK_EMISSION_FLOOR:
            for x_min, x_max, _cutter, _color, run_width in strike_spans:
                if (
                    abs(start.real - x_min) <= _INK_EMISSION_FLOOR
                    and abs(stroke.segments[0].end.real - x_max) <= _INK_EMISSION_FLOOR
                ):
                    widths[index] = run_width
                    break
            if widths[index] is None:
                widths[index] = line_eff
            continue
        # An underline stroke (the only remaining decoration): its centerline
        # Y is -(engraved width + offset), so the width inverts exactly. Any
        # other unpartitioned geometry (never below the baseline) keeps the
        # line's own engraved width -- the mirror of the layer map's
        # snap-to-known fallback.
        recovered = -y - line.underline_offset_inches
        widths[index] = recovered if recovered > 0.0 else line_eff
    return tuple(width if width is not None else line_eff for width in widths)


def _baseline_shift_inches(
    line: ResolvedTextLine,
    vc_shifts: Optional[Tuple[float, ...]] = None,
) -> Optional[Tuple[float, ...]]:
    """Return the per-character baseline shift in inches, or ``None`` when unset.

    The composition of the three per-character vertical translates, all riding
    the renderers' single ``baseline_shifts`` array:

    * the ``<sup>``/``<sub>`` baseline shift (cap-height units, from
      :attr:`ResolvedTextLine.sup_sub_shifts`) converted to inches by the
      line's ``toolpath_text_height`` (the per-font cap height -- the same
      basis as the baseline pitch);
    * the engraved-baseline alignment raise
      (:attr:`ResolvedTextLine.baseline_raises`), which lifts a character
      engraving with a cutter ``d`` other than the line's ``cutter`` by
      ``(d - cutter) / 2`` so its **engraved** baseline matches the plain
      run's (and, for a ``<b>`` run, its **engraved** capline too -- the two
      alignments reduce to the same half-decrease);
    * the ``<vc>``/``v_center_chars`` vertical-centering shift (inches, from
      the two-pass measurement in :func:`_v_center_shifts`), which raises or
      lowers each selected glyph so its ink centre lands on the cap-band
      midline. ``None`` (the default) contributes nothing.

    The PLT renderer bakes these shifts into each glyph's geometry (block +
    bbox + both envelopes) **before** kerning, so a pair's penetration is
    measured at the glyph's true engraved height; the TTF renderer applies
    them as a pure contour translate after shaping (TTF shaping owns the
    advances, so a shift never changes a TTF line's width).

    ``None`` when the line carries neither (the markup-free fast path, and a
    line whose markup engraves with one tool: the renderers keep the
    historical call shape, bit-identical output).

    Args:
        line: The resolved text line.
        vc_shifts: Optional per-character vertical-centering shifts in inches
            (aligned with ``plain_text``), added to the composed array.

    Returns:
        One shift in inches per character of ``plain_text``, or ``None``.
    """
    raises = line.baseline_raises
    sup_sub: Tuple[float, ...] = ()
    if line.has_sup_sub:
        cap = line.toolpath_text_height
        sup_sub = tuple(shift * cap for shift in line.sup_sub_shifts)
    if not sup_sub and not raises and not vc_shifts:
        return None
    shifts: List[float] = []
    for index in range(len(line.plain_text)):
        shift = sup_sub[index] if index < len(sup_sub) else 0.0
        shift += raises[index] if index < len(raises) else 0.0
        shift += vc_shifts[index] if vc_shifts is not None and index < len(vc_shifts) else 0.0
        shifts.append(shift)
    if all(shift == 0.0 for shift in shifts):
        return None
    return tuple(shifts)


def _glyph_render_kwargs(
    line: ResolvedTextLine,
    *,
    plt: bool,
    vc_shifts: Optional[Tuple[float, ...]] = None,
) -> dict[str, Any]:
    """Return the per-glyph (cutter, scale, shift) renderer kwargs for one resolved line.

    The unified gate for the ``<b>``, ``<scale:N>`` and ``<sup>``/``<sub>``
    markup: the geometry plan (:func:`resolution.glyph_render_plan`) carries
    each character's cutter diameter and baseline-anchored uniform scale, so
    a bold run, a scaled run, a bold+scaled run, and a bare ``<sup>``/
    ``<sub>`` run (whose downscale composes into the plan's scale) all flow
    through the same per-character arrays; the ``<sup>``/``<sub>`` baseline
    shift AND the engraved-baseline alignment raise (:func:`_baseline_shift_inches`)
    ride the extra ``baseline_shifts`` array (inches). Empty dict when the
    line carries none of these markup kinds -- the historical call shape,
    bit-identical output.

    Args:
        line: The resolved text line.
        plt: True for a PLT line (per-character ``cutter_diameters`` +
            ``glyph_scales``), False for a TTF line (``glyph_scales`` only
            -- the TTF pen advance stays with matplotlib shaping, and the
            cutter never changes the TTF geometry beyond the scale).
        vc_shifts: Optional per-character vertical-centering shifts (inches)
            composed into the ``baseline_shifts`` array (the second pass of
            the ``<vc>`` two-render loop, see :func:`_render_line_core`).

    Returns:
        ``{"cutter_diameters": ..., "glyph_scales": ...}`` for a PLT line,
        ``{"glyph_scales": ...}`` for a TTF line, or ``{}`` (also for a TTF
        line whose plan is all-unity -- the top-of-inventory bold fallback).
    """
    plan = glyph_render_plan(line)
    shifts = _baseline_shift_inches(line, vc_shifts)
    font_kwargs = _font_names_kwargs(line)
    if plan is None:
        if shifts is None:
            return font_kwargs
        return {"baseline_shifts": shifts, **font_kwargs}
    diameters, scales = plan
    if not plt and all(scale == 1.0 for scale in scales):
        # The all-unity fallback (e.g. top-of-inventory bold): no geometry
        # scale to pass, but a <sup>/<sub> shift still rides along.
        if shifts is None:
            return font_kwargs
        return {"baseline_shifts": shifts, **font_kwargs}
    if shifts is None:
        if plt:
            return {"cutter_diameters": diameters, "glyph_scales": scales, **font_kwargs}
        return {"glyph_scales": scales}
    if plt:
        return {
            "cutter_diameters": diameters,
            "glyph_scales": scales,
            "baseline_shifts": shifts,
            **font_kwargs,
        }
    return {"glyph_scales": scales, "baseline_shifts": shifts}


def _walk_small_caps_kwargs(
    line: ResolvedTextLine,
    ref: FontRef,
    small_caps_gate: Optional[Tuple[float, Tuple[bool, ...]]],
) -> dict[str, Any]:
    """Return the walk-level small-caps kwargs for ``<f:...>`` SC run fonts.

    A ``<f:Base+SC>`` run font is a small-caps VARIANT: its characters render
    the base font's capitals with ASCII lowercase shrunk by ``sc_scale``
    (top-down). The walk applies the variant transform per character, so the
    per-character selection is the union of:

    * the characters whose ``<f:...>`` font resolves to a PLT small-caps
      variant (the run's own variant, when the run is PLT), and
    * the inline ``<sc>`` gate's flags (merged in, so a line carrying both
      keeps the shipped inline behavior exactly -- the gate already owns
      ``lowercase_scale``/``lowercase_flags`` in that case).

    A character whose ``<f:...>`` font is a **symbol** font
    (``symbol_font`` in its catalog entry) is always excluded: a symbol font
    engraves symbols in its ASCII slots and has no lowercase to shrink, so
    the transform is inert there -- the same exemption the line-level gate
    applies (the gate is per-line, so the per-character exclusion is applied
    here).

    Empty dict when the line carries no font run, the base font is TTF (the
    segment composer handles that family), no run font is an SC variant, or
    the font-level variant already owns the whole-line transform
    (``ref.small_caps`` -- the run variant is inert there, the
    "already small caps" contract). ``scale`` is the cascaded ``sc_scale``.

    Args:
        line: The resolved text line.
        ref: The line's resolved font reference.
        small_caps_gate: The inline ``<sc>`` gate result (merged, never
            overridden -- the gate's flags win where both apply).

    Returns:
        ``{"lowercase_scale": ..., "lowercase_flags": (...)}`` when the walk's
        small-caps selection differs from the gate's, else ``{}``.
    """
    if not line.has_font_runs or ref.small_caps:
        return {}
    try:
        if resolve_font(line.font).kind != "plt":
            return {}
    except FontNotFoundError:  # pragma: no cover - render surfaces the error
        return {}
    gate_flags = small_caps_gate[1] if small_caps_gate is not None else ()
    flags: List[bool] = []
    changed = False
    for index, name in enumerate(line.font_runs):
        variant = False
        symbol = False
        if name is not None:
            try:
                run_ref = resolve_font(name)
            except FontNotFoundError:  # pragma: no cover - render surfaces it
                run_ref = None
            if run_ref is not None:
                variant = run_ref.small_caps
                symbol = plt_font_is_symbol(run_ref.name)
        gate_flag = gate_flags[index] if index < len(gate_flags) else False
        flag = (variant or gate_flag) and not symbol
        flags.append(flag)
        changed = changed or variant or flag != gate_flag
    if not changed:
        return {}
    return {"lowercase_scale": line.sc_scale, "lowercase_flags": tuple(flags)}


def _font_names_kwargs(line: ResolvedTextLine) -> dict[str, Any]:
    """Return the per-character ``font_names`` renderer kwarg, or ``{}``.

    The ``<f:...>`` gate for the **all-PLT** line: when the line's base font
    and every run font resolve to a PLT font, the whole line renders through
    the single PLT cursor walk, which fetches each character's geometry from
    its own font's catalog entry and kerns across a font switch **exactly**
    (every v2 library shares the design frame). The run cutters and centerline
    scales already ride :func:`_glyph_render_kwargs`' arrays.

    Empty dict when: the line carries no font run (the fast path,
    bit-identical); the base font is TTF, or any run font is TTF (a mixed
    PLT/TTF line composes per-font segments in :func:`_render_line_block`
    instead -- the walk renders PLT only); or a font name fails to resolve
    (the render call below surfaces the real error).

    Args:
        line: The resolved text line.

    Returns:
        ``{"font_names": (...)}`` for an all-PLT font-run line, else ``{}``.
    """
    if not line.has_font_runs:
        return {}
    try:
        if resolve_font(line.font).kind != "plt":
            return {}
        for run_font in set(line.font_runs):
            if run_font is not None and resolve_font(run_font).kind != "plt":
                return {}
    except FontNotFoundError:
        return {}
    return {"font_names": line.font_runs}


def _italic_render_kwargs(line: ResolvedTextLine) -> dict[str, Any]:
    """Return the italic renderer kwargs for one resolved line.

    Empty dict when the line carries no italic markup (the historical call
    shape, bit-identical output): no parsed markup, no italic run, or
    ``italic_angle == 0`` (upright by contract -- the shear is skipped and
    italic runs engrave like plain text).

    Args:
        line: The resolved text line.

    Returns:
        ``{"italic_tan": ..., "italic_flags": ...}`` for a PLT line, the
        same pair for a TTF line (the ``italic_face`` is added by the
        caller from the font registry), or ``{}``.
    """
    if not line.styled_runs:
        return {}
    if not any(run.style.italic for run in line.styled_runs):
        return {}
    if line.italic_angle <= 0.0:
        return {}
    flags = tuple(
        style.italic for run in line.styled_runs for style in (run.style,) * len(run.text)
    )
    return {"italic_tan": math.tan(math.radians(line.italic_angle)), "italic_flags": flags}


def _small_caps_render_gate(
    line: ResolvedTextLine,
    ref: FontRef,
) -> Optional[Tuple[float, Tuple[bool, ...]]]:
    """Return the active inline ``<sc>`` selection for one line, or ``None``.

    The single decision shared by the PLT renderer, the TTF renderer and the
    per-glyph contour-count probe (all three must agree, or the probe asks
    the font about glyphs the render never drew and the glyph groups are
    silently lost). It mirrors :func:`_italic_render_kwargs`: ``None`` when
    the line carries no parsed markup or no small-caps run (the historical
    call shape, bit-identical output). Two inertness rules beyond that:

    * a line whose font is **already** a small-caps variant (``<base> SC``)
      engraves every lowercase character as a shrunken capital, so the tag
      has no additional effect there -- the renderers keep the font-level
      whole-line selection (``lowercase_scale`` / ``small_caps_scale`` with
      no flags), bit-identical to the pre-tag behavior;
    * a **symbol font** (``symbol_font`` in its catalog entry, from the
      sample sheet's ``_sym`` file-name suffix) engraves symbols in its
      ASCII slots and is exempt from the `` SC`` variant because it has no
      lowercase to shrink -- the same reasoning applies inline, so the tag
      is a no-op.

    Args:
        line: The resolved text line.
        ref: The resolved font reference (variant + symbol-font exemptions).

    Returns:
        ``(sc_scale, per-character flags)`` when the tag engraves, else
        ``None``.
    """
    if not line.styled_runs or not line.has_small_caps:
        return None
    if ref.small_caps:
        return None
    if plt_font_is_symbol(ref.name):
        return None
    return line.sc_scale, line.small_caps_flags


def measure_line_natural_width(line: ResolvedTextLine) -> float:
    """Measure one resolved text line's natural rendered width in inches.

    Renders the line standalone (no label margins, no compression, no
    alignment -- the raw glyph run) and returns its bounding-box width.
    Consumed by the line-content reflow pre-pass
    (:mod:`plt_optimizer.generate.line_content`) to compare candidate word
    partitions; the measurement uses the same renderer dispatch as the label
    render path, so widths match what the label engraves.

    Args:
        line: The resolved text line to measure.

    Returns:
        The rendered width in inches (``0.0`` for a line with no geometry).

    Raises:
        LabelRenderError: If the line's font cannot render its text (missing
            glyph, unknown font), naming the line.
    """
    if line.toolpath is not None:
        # An imported item's width is its own (scaled, rotated) geometry --
        # there is no glyph run to measure and no font to consult.
        return line.toolpath.width_inches
    try:
        block, _word_groups, _glyph_groups = _render_line_block(line, TextChunkMode.LINE)
    except (PltFontRenderError, FtextRenderError) as exc:
        raise LabelRenderError(f"text line ({line.text!r}) cannot be rendered: {exc}") from exc
    bounds = block.bounds()
    if bounds is None:
        return 0.0
    return bounds[2] - bounds[0]


def measure_line_vertical_extents(line: ResolvedTextLine) -> tuple[float, float]:
    """Measure one resolved text line's ink extents around its baseline.

    Renders the line standalone (no label margins, no compression, no
    stacking -- the raw glyph run) and reads its bounding box in the
    renderer's baseline frame, where both font paths place the **baseline at
    y = 0** with ``+y`` up and descenders below it. This is the production
    :data:`~plt_optimizer.generate.resolution.LineExtentsProbe`: baseline
    spacing needs to know how far a line's glyphs reach below their baseline
    (which depends on the characters it contains) before the block is
    stacked.

    Args:
        line: The resolved text line to measure.

    Returns:
        ``(ascender, descender)`` in inches, both non-negative: the distance
        from the baseline to the top of the ink, and the depth of the ink
        hanging below the baseline. ``(0.0, 0.0)`` for a line with no
        geometry (blank text).

    Raises:
        LabelRenderError: If the line's font cannot render its text (missing
            glyph, unknown font), naming the line.
    """
    if line.toolpath is not None:
        # An imported item is a descender-free line: its ink is its own geometry
        # with its bottom edge on the baseline, so it rises by its full height
        # and hangs nothing below (see ``_render_positioned_lines``). Baseline
        # stacking and margin fitting size the line from these numbers, so the
        # item claims its true room instead of the font's.
        return (line.toolpath.height_inches, 0.0)
    try:
        block, _word_groups, _glyph_groups = _render_line_block(line, TextChunkMode.LINE)
    except (PltFontRenderError, FtextRenderError) as exc:
        raise LabelRenderError(f"text line ({line.text!r}) cannot be rendered: {exc}") from exc
    bounds = block.bounds()
    if bounds is None:
        return (0.0, 0.0)
    # Clamp at zero: a line whose ink sits entirely above the baseline has no
    # descender, and rounding noise must not manufacture one.
    return (max(0.0, bounds[3]), max(0.0, -bounds[1]))


class _BorderShortfall(NamedTuple):
    """A glyph the relief could not lift clear of the bottom border.

    Attributes:
        fix: The relief that was applied (the allowances fully spent, or
            partly -- the record of what the glyph received).
        gap: The glyph's final swept-ink distance from the border centreline,
            inches (clamped to the reporting radius).
        required: The clearance the engraved strokes must keep, inches.
    """

    fix: DescenderFix
    gap: float
    required: float


@dataclass(frozen=True)
class _DescenderRelief:
    """The outcome of one descending-character relief run.

    Everything is in the renderers' **local frame**: one block per renderable
    line with that line's baseline at ``y = 0`` (the frame the first render
    pass produces). The caller positions the returned blocks exactly like the
    ones it passed in, so the relief never re-does the alignment math.

    Attributes:
        blocks: The line blocks after every applied relief, in renderable-line
            order (identical objects to the input when nothing triggered).
        heights: Each line's ink height after the relief, inches (a relief
            scales a glyph about its baseline, so a line's ink height can
            shrink). Consumed by ink-box stacking.
        spacings: The inter-line spacings after any relief-driven growth.
        geometry: The refreshed per-line ``(pitch_basis, ascender, descender)``
            triples -- the relief changes how far each line's ink reaches
            around its baseline, and the stacking math depends on it.
        fixes: Every applied relief, in (line, glyph) order. A descending
            glyph's own relief and the top-down downscale of a following-line
            glyph that shared it are both records here, told apart by
            :attr:`DescenderFix.reciprocal`.
        residual: Per-gap clearance shortfall left after every allowance and
            all admissible spacing growth were spent, inches. Non-zero entries
            abort the job.
        border_shortfalls: Every glyph still within the required clearance of
            the bottom border after every allowance was spent. Reported as a
            WARNING, never an abort: spacing growth cannot help a border
            collision (growing the gap above the last line moves that line
            DOWN in the centred frame), so the ramp is the only lever and the
            engraved result is the best the allowances allow.
    """

    blocks: List[TextBlock]
    heights: List[float]
    spacings: List[float]
    geometry: List[Tuple[float, float, float]]
    fixes: List[DescenderFix]
    residual: List[float]
    border_shortfalls: List[_BorderShortfall] = field(default_factory=list)


def _marker_line_clone(line: ResolvedTextLine) -> ResolvedTextLine:
    """Return a copy of a list line whose text is just its marker.

    The marker engraves in the item's own typography (font, height, cutter,
    spacing, markup delimiters), so a text-swapped clone renders exactly the
    geometry the positioned marker occupies. The clone carries no marker
    metadata (it is not itself a list line), which keeps the composition
    single-pass.

    Args:
        line: The resolved list line carrying a non-empty ``marker_text``.

    Returns:
        The marker-only render clone.
    """
    marker_line = line.with_markup(line.marker_text)
    return replace(marker_line, marker_text="", align_group_id=-1, list_item=False)


def _compose_marker_block(
    marker_block: TextBlock,
    marker_glyphs: Tuple[Tuple[int, ...], ...],
    marker_words: Optional[List[Tuple[str, List[int]]]],
    text_block: TextBlock,
    text_glyphs: Tuple[Tuple[int, ...], ...],
    text_words: Optional[List[Tuple[str, List[int]]]],
    marker_text: str,
    indent_left: float,
) -> Tuple[
    TextBlock,
    Tuple[Tuple[int, ...], ...],
    Optional[List[Tuple[str, List[int]]]],
]:
    """Place a rendered marker left of a rendered line's text block.

    The marker keeps its own left edge at ``x = 0`` and the text starts at the
    hanging-indent column ``indent_left``, both on the shared baseline (the
    marker rides the item's first-line baseline and cap height, so no vertical
    shift is needed). The per-glyph and per-word partitions are concatenated
    with the text's indices offset past the marker's strokes, mirroring
    :func:`_render_line_block_composed` -- so the descender relief's character
    mapping (which keys on ``f"{marker_text} {plain_text}"``) and the
    intra-chunk glyph sweep stay exact.

    Args:
        marker_block: The rendered marker block (baseline ``y = 0``).
        marker_glyphs: The marker's per-glyph stroke partition.
        marker_words: The marker's per-word partition, or ``None``.
        text_block: The rendered text block (baseline ``y = 0``).
        text_glyphs: The text's per-glyph stroke partition.
        text_words: The text's per-word partition, or ``None``.
        marker_text: The marker's markup-free text (names its word group).
        indent_left: The text column in inches (marker column + gap).

    Returns:
        ``(composed_block, composed_glyph_groups, composed_word_groups)``.
    """
    offset = len(marker_block.strokes)
    composed = TextBlock(
        strokes=tuple(marker_block.strokes) + tuple(text_block.translate(indent_left, 0.0).strokes)
    )
    glyph_groups = marker_glyphs + tuple(
        tuple(index + offset for index in group) for group in text_glyphs
    )
    word_groups: Optional[List[Tuple[str, List[int]]]] = None
    if marker_words is not None or text_words is not None:
        word_groups = list(marker_words or [(marker_text, list(range(offset)))])
        word_groups.extend(
            (word, [index + offset for index in indices]) for word, indices in (text_words or [])
        )
    return composed, glyph_groups, word_groups


def _composed_stroke_layers(
    marker_line: ResolvedTextLine,
    marker_block: TextBlock,
    marker_glyphs: Tuple[Tuple[int, ...], ...],
    text_line: ResolvedTextLine,
    text_block: TextBlock,
    text_glyphs: Tuple[Tuple[int, ...], ...],
) -> Tuple[Tuple[Tuple[float, str], ...], Tuple[float, ...]]:
    """Return the engraving layer and width of every stroke of a composed line.

    The marker and the text are separate renders, each with its own per-stroke
    layer map (see :func:`_stroke_layer_map`) and per-stroke width map (see
    :func:`_stroke_width_map`); the composed block's strokes
    are the marker's followed by the text's, so the arrays concatenate. A
    single-layer half (an empty map) is filled with that half's own line
    ``(cutter, color)``,
    keeping the array total-length exact -- the pen split then routes the
    marker's strokes to the marker's tool and the text's to the text's. The
    width array concatenates the same way (see :func:`_stroke_width_map`).

    Args:
        marker_line: The marker-only render clone.
        marker_block: The rendered marker block.
        marker_glyphs: The marker's per-glyph stroke partition.
        text_line: The resolved list line (its text half).
        text_block: The rendered text block.
        text_glyphs: The text's per-glyph stroke partition.

    Returns:
        ``(layers, widths)``: one ``(cutter diameter, color)`` layer per
        stroke of the composed block (in stroke order), and the per-stroke
        engraved widths (``()`` only when NEITHER half's glyph partition
        covers its block -- the previews then fall back to the pen width).
    """
    marker_map = _stroke_layer_map(marker_line, marker_block, marker_glyphs)
    text_map = _stroke_layer_map(text_line, text_block, text_glyphs)
    marker_array = marker_map or ((marker_line.cutter_diameter, marker_line.text_color),) * len(
        marker_block.strokes
    )
    text_array = text_map or ((text_line.cutter_diameter, text_line.text_color),) * len(
        text_block.strokes
    )
    layers = tuple(marker_array) + tuple(text_array)
    marker_widths = _stroke_width_map(marker_line, marker_block, marker_glyphs)
    text_widths = _stroke_width_map(text_line, text_block, text_glyphs)
    if not marker_widths and not text_widths:
        return layers, ()
    marker_width_array = marker_widths or (marker_line.effective_cutter_diameter,) * len(
        marker_block.strokes
    )
    text_width_array = text_widths or (text_line.effective_cutter_diameter,) * len(
        text_block.strokes
    )
    return layers, tuple(marker_width_array) + tuple(text_width_array)


def _glyph_chars(text: str) -> List[str]:
    """Return the characters a rendered line's glyph partition covers.

    Both renderers exclude spaces from the per-glyph stroke partition (the PLT
    walk emits no strokes for a space, the TTF partition slices by per-glyph
    contour counts, which are ``0`` for a space), so the partition's ``i``-th
    group belongs to the ``i``-th non-space character.

    Args:
        text: The line's text.

    Returns:
        The non-space characters, in text order.
    """
    return [char for char in text if char != " "]


def _stroke_polyline(stroke: Stroke) -> Polyline:
    """Return one stroke's swept ink as a single polyline.

    Segments chain tip-to-tail, so a stroke is one continuous chain: each
    segment contributes its flattened vertices (a :class:`~plt_optimizer.generate.text_geometry.ArcSeg`
    flattens at the shared chord tolerance, a :class:`~plt_optimizer.generate.text_geometry.LineSeg`
    contributes its endpoints), with the shared junction vertex emitted once.
    Degenerate leftovers are harmless -- the distance primitives measure a
    zero-length segment as a point.

    Args:
        stroke: The stroke to flatten.

    Returns:
        The stroke's vertices, in the stroke's frame. Empty for a segment-less
        stroke (no ink).
    """
    points: List[Point] = []
    last: Optional[complex] = None
    for segment in stroke.segments:
        flattened = segment.flattened()
        if not flattened:
            continue
        start = 1 if last is not None and flattened[0] == last else 0
        points.extend((point.real, point.imag) for point in flattened[start:])
        last = flattened[-1]
    return tuple(points)


def _glyph_ink(block: TextBlock, indices: Sequence[int]) -> Ink:
    """Return every polyline one glyph engraves, in the block's frame.

    Args:
        block: The line's block (baseline at ``y = 0`` in the local frame).
        indices: The glyph's stroke indices into ``block.strokes``.

    Returns:
        One polyline per non-empty stroke. Empty when the glyph has no ink.
    """
    return tuple(
        polyline for polyline in (_stroke_polyline(block.strokes[i]) for i in indices) if polyline
    )


def _clip_below_baseline(polyline: Polyline) -> Polyline:
    """Clip a polyline to the ink hanging below the baseline's emission floor.

    The relief's rolling circle travels along the part of a descending glyph
    that hangs *into the gap below its line*, so the glyph's full ink is
    clipped just below its own baseline: the baseline is the line's ``y = 0``
    in the renderer's local frame. Runs crossing the floor contribute a vertex
    exactly on it, so the clipped chain keeps its real silhouette at the cut.

    The floor is :data:`_INK_EMISSION_FLOOR` (half a plotter unit): ink
    shallower than the emitted coordinate grid cannot collide in the engraved
    output, and counting it would relieve glyphs that do not descend.

    Args:
        polyline: The glyph's vertices, in the local frame.

    Returns:
        The clipped vertices (possibly empty, possibly a single point sitting
        on the floor).
    """
    floor = -_INK_EMISSION_FLOOR
    clipped: List[Point] = []
    previous: Optional[Point] = None
    for point in polyline:
        inside = point[1] <= floor
        if previous is not None and inside != (previous[1] <= floor):
            # Linear crossing of the floor: emit the intersection vertex.
            span = point[1] - previous[1]
            if span != 0.0:
                ratio = (floor - previous[1]) / span
                clipped.append((previous[0] + ratio * (point[0] - previous[0]), floor))
        if inside:
            clipped.append(point)
        previous = point
    return tuple(clipped)


def _sub_baseline_ink(ink: Ink) -> Ink:
    """Clip a glyph's ink to the part hanging below its baseline.

    Args:
        ink: The glyph's polylines, in the renderer's local frame.

    Returns:
        The clipped polylines, dropping the ones with no sub-baseline ink.
    """
    return tuple(clipped for clipped in (_clip_below_baseline(p) for p in ink) if clipped)


#: Bound on :func:`_glyph_boxes`'s memo. The relief rebuilds every line's
#: glyph boxes on each fixpoint pass, and the collision sweep re-renders
#: whole labels whose non-compressed lines are byte-identical; the label's
#: working set of distinct line blocks is small, so a modest LRU absorbs
#: the repeat pattern while bounding memory to a few lines' ink.
_GLYPH_BOX_CACHE_SIZE: int = 64


def _glyph_boxes(
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
    text: str,
) -> List[GlyphBox]:
    """Measure every glyph of one line in the renderer's baseline frame.

    Memoized by ``(block, glyph_groups, text)``: the boxes are a pure
    function of those (frozen, hashable) inputs, and the relief re-measures
    the SAME unchanged lines every fixpoint pass and every collision-sweep
    step (the sweep scales X only, on colliding lines). The memo stores the
    immutable tuple; a fresh list is returned per call, so callers own
    their result. See :func:`_cached_glyph_boxes`.

    Each glyph's ink box is the swept bounds of its own strokes (the same
    stroke-subset idiom the plate-space chunk records use), which is what makes
    the relief per-descending-character: a glyph's box reflects only its own
    silhouette, never its line's aggregate ink box. The block is in the local
    frame, so the baseline is ``y = 0`` and the descender depth is ``-y_min``.

    Each box also carries the glyph's **swept ink** (the stroke polylines) and
    that ink clipped below the baseline, so the relief measures true 2D
    swept-ink distance -- a circle of the required diameter rolled along the
    descending part -- instead of comparing boxes.

    Args:
        block: The line's block, baseline at ``y = 0``.
        glyph_groups: One stroke-index tuple per rendered character.
        text: The line's text (for the character names).

    Returns:
        One :class:`GlyphBox` per glyph group, in text order. Empty when no
        per-glyph partition is available (the relief is a no-op then).
    """
    # Deep coercion: a list-built partition (tests, hand-built callers) hashes
    # as nested tuples -- identical geometry, and the cold path is unchanged.
    return list(_cached_glyph_boxes(block, tuple(tuple(group) for group in glyph_groups), text))


@lru_cache(maxsize=_GLYPH_BOX_CACHE_SIZE)
def _cached_glyph_boxes(
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
    text: str,
) -> Tuple[GlyphBox, ...]:
    """Build the memoized glyph-box tuple for one ``(block, groups, text)``."""
    chars = _glyph_chars(text)
    if not glyph_groups or len(chars) != len(glyph_groups):
        return ()
    boxes: List[GlyphBox] = []
    for glyph_index, indices in enumerate(glyph_groups):
        if not indices:
            continue
        glyph_block = TextBlock(strokes=tuple(block.strokes[i] for i in indices))
        bounds = glyph_block.bounds()
        if bounds is None:  # pragma: no cover - empty groups are skipped above
            continue
        ink = _glyph_ink(block, indices)
        # Ink shallower than the emission floor is not a descender: it does
        # not exist in the emitted PLT, so it must not trigger the relief
        # (the ramp's basis is this depth, and ``descends`` gates the pair).
        descender = max(0.0, -bounds[1])
        if descender <= _INK_EMISSION_FLOOR:
            descender = 0.0
        boxes.append(
            GlyphBox(
                glyph_index=glyph_index,
                char=chars[glyph_index],
                bounds=bounds,
                descender=descender,
                ink=ink,
                sub_baseline_ink=_sub_baseline_ink(ink),
            )
        )
    return tuple(boxes)


def _line_cutter(label: ResolvedLabel, line_index: int) -> float:
    """Return the widest cutter one content line engraves with (0.0 if OOB).

    A ``<b>`` line engraves part of its ink with the thicker bold cutter, and a
    ``<scale:N>`` line with a large ``N`` engraves part with a cutter larger
    than the line's own, so the stroke-aware clearance floors use the line's
    **widest** tool. This is deliberately conservative: a plain descender on a
    wide-tool-carrying line asks for a touch more air than its own stroke
    strictly needs, which can never engrave a collision.

    The width is the **engraved** one (each tool plus the line's
    ``cutter_buffer_text`` kerf buffer), because every consumer of this value
    computes a stroke-to-stroke clearance floor.

    Args:
        label: The label being rendered.
        line_index: Index into ``label.content``.

    Returns:
        The line's largest engraved cutter width in inches.
    """
    if 0 <= line_index < len(label.content):
        return label.content[line_index].effective_max_cutter_diameter
    return 0.0  # pragma: no cover - renderable indices always address content


def _band_center_delta(
    offsets: Sequence[float],
    ascenders: Sequence[float],
    pitch_basis: Sequence[float],
    *,
    by_content: bool,
) -> float:
    """Return the shift from the ink-centered frame to the cap-band-centered frame.

    The **band** spans the lowest baseline to the highest capline; centering it
    (instead of the ink block) puts the visible text in the optical middle of
    the label and lets descenders hang into the bottom margin, where the
    descending-character relief handles them against the bottom border. The
    ink-centered frame already centers ``[min(b - d), max(b + a)]`` on ``y = 0``,
    so the band-centered frame is that frame shifted down by the band's own
    center in it.

    Args:
        offsets: Each line's baseline Y in the unshifted (first-baseline-at-0)
            frame, inches.
        ascenders: Ink extent above each line's baseline, inches.
        pitch_basis: Each line's cap height, inches.
        by_content: When ``True`` the band top is the tallest measured ink
            above the baseline (so a line of x-height letters sits lower); when
            ``False`` it is the cap height, a content-independent per-font
            constant.

    Returns:
        The band's center in the ink-centered frame, inches (``> 0`` when
        descenders hang below the lowest baseline).
    """
    if not offsets:
        return 0.0
    tops = (
        (b + a for b, a in zip(offsets, ascenders))
        if by_content
        else (b + p for b, p in zip(offsets, pitch_basis))
    )
    band_top = max(tops)
    band_bottom = min(offsets)
    return (band_top + band_bottom) / 2.0


def _baseline_table(
    pitch_basis: Sequence[float],
    ascenders: Sequence[float],
    descenders: Sequence[float],
    spacings: Sequence[float],
    *,
    center_by_band: bool = False,
    by_content: bool = True,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> List[float]:
    """Return each line's baseline Y in the block-centered frame.

    The shared baseline table: baselines descend by one pitch each from ``0``
    and the whole set shifts so the ink block (descenders included) centers on
    ``y = 0`` -- exactly the frame the renderer positions lines in. With
    ``center_by_band`` the block is shifted the extra amount that centers the
    baseline-to-capline band instead (see :func:`_band_center_delta`), which is
    what lets descenders hang into the bottom margin for the relief to fix.

    Args:
        pitch_basis: Each line's cap height (the pitch basis), inches.
        ascenders: Ink extent above each line's baseline, inches.
        descenders: Ink depth below each line's baseline, inches.
        spacings: Spacing below each line except the last, inches.
        center_by_band: Center the baseline-to-capline band, not the ink block.
        by_content: Band top from the measured ascender (``True``) or the cap
            height (``False``). Ignored unless ``center_by_band``.
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            `inline_pitch_charges`); empty = no slot on the label.

    Returns:
        One baseline Y per line, ``+y`` up, block-centered.
    """
    offsets = baseline_offsets(
        pitch_basis,
        spacings,
        toolpath_lines=toolpath_lines,
        inline_above=inline_above,
        inline_below=inline_below,
    )
    top_extent = max(b + a for b, a in zip(offsets, ascenders))
    bottom_extent = min(b - d for b, d in zip(offsets, descenders))
    shift = (top_extent + bottom_extent) / 2.0
    if center_by_band:
        shift += _band_center_delta(
            [offset - shift for offset in offsets],
            ascenders,
            pitch_basis,
            by_content=by_content,
        )
    return [offset - shift for offset in offsets]


def _inkbox_baseline_table(
    blocks: Sequence[TextBlock],
    spacings: Sequence[float],
    *,
    pitch_basis: Sequence[float] = (),
    center_by_band: bool = False,
    by_content: bool = True,
) -> List[float]:
    """Return each line's baseline Y under ink-box stacking, block-centered.

    Mirrors the renderer's running anchor exactly (ink top at ``current_y``,
    descending by ``height + spacing``), so the relief measures the gaps the
    ink-box mode will actually engrave. ``center_by_band`` applies the same
    baseline-to-capline band centering as :func:`_baseline_table` (the running
    anchor is untouched -- only the block's absolute position moves).

    Args:
        blocks: The line blocks in the local frame (baseline at ``y = 0``).
        spacings: Spacing below each line except the last, inches.
        pitch_basis: Each line's cap height, inches (the band top when
            ``by_content`` is False).
        center_by_band: Center the baseline-to-capline band, not the ink block.
        by_content: Band top from the measured ascender (``True``) or the cap
            height (``False``).

    Returns:
        One baseline Y per line, ``+y`` up, block-centered on ``y = 0``.
    """
    heights: List[float] = []
    tops: List[float] = []
    for block in blocks:
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - callers skip empty blocks
            heights.append(0.0)
            tops.append(0.0)
            continue
        heights.append(bounds[3] - bounds[1])
        tops.append(bounds[3])
    current_y = (sum(heights) + sum(spacings)) / 2.0
    baselines: List[float] = []
    for index, top in enumerate(tops):
        baselines.append(current_y - top)
        current_y -= heights[index]
        if index < len(spacings):
            current_y -= spacings[index]
    if center_by_band:
        # ``tops`` is each line's ink extent above its baseline (the blocks are
        # in the baseline frame), i.e. exactly the band's ascender input.
        baselines = [
            b - _band_center_delta(baselines, tops, pitch_basis, by_content=by_content)
            for b in baselines
        ]
    return baselines


def _local_line_extents(
    blocks: Sequence[TextBlock],
    pitch_basis: Sequence[float],
) -> List[Tuple[float, float, float]]:
    """Refresh the per-line baseline geometry from local-frame blocks.

    A relief scales a glyph about its baseline and lifts it, so both the
    ascender and the descender of the *line* can move. The blocks stay in the
    baseline frame, so the bounds give the extents directly -- the same reading
    the first render pass uses.

    Args:
        blocks: The line blocks in the local frame (baseline at ``y = 0``).
        pitch_basis: Each line's cap height (unchanged by the relief).

    Returns:
        One ``(pitch_basis, ascender, descender)`` triple per line.
    """
    geometry: List[Tuple[float, float, float]] = []
    for index, block in enumerate(blocks):
        basis = pitch_basis[index] if index < len(pitch_basis) else 0.0
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - callers skip empty blocks
            geometry.append((basis, 0.0, 0.0))
            continue
        geometry.append((basis, max(0.0, bounds[3]), max(0.0, -bounds[1])))
    return geometry


#: Bound on :func:`_shifted_boxes`'s memo. The relief rebuilds every line's
#: stacked-frame boxes on each fixpoint pass, and the baseline table only
#: moves when a pass actually grows a spacing -- so consecutive passes (and
#: the final measurement re-reading the last pass's blocks) re-shift byte-
#: identical local boxes onto byte-identical baselines. The label's working
#: set of (line boxes, baseline) pairs is small, so a modest LRU absorbs the
#: repeat pattern while bounding memory to a few lines' translated ink.
_SHIFTED_BOX_CACHE_SIZE: int = 64


def _shifted_boxes(boxes: Sequence[GlyphBox], baseline_y: float) -> List[GlyphBox]:
    """Shift local-frame glyph boxes into the stacked frame.

    Pairwise gaps must be measured where the glyphs will actually be engraved,
    i.e. after the line's baseline has been placed at ``baseline_y``. The
    relief itself stays in the local frame, where the scale pivot is ``y = 0``.

    Memoized by ``(boxes, baseline_y)``: the shifted boxes are a pure function
    of those (frozen, hashable) inputs, and the relief re-shifts the SAME
    unchanged lines every fixpoint pass (the baseline table only moves when a
    pass grows a spacing, and the final measurement re-shifts the last pass's
    blocks onto the same baselines). The memo stores the immutable tuple; a
    fresh list is returned per call, so callers own their result. See
    :func:`_cached_shifted_boxes`.

    Args:
        boxes: Glyph boxes measured in the local frame.
        baseline_y: The line's baseline Y in the stacked frame, inches.

    Returns:
        The same glyphs with their bounds and ink translated by ``baseline_y``.
    """
    if baseline_y == 0.0:
        return list(boxes)
    return list(_cached_shifted_boxes(tuple(boxes), baseline_y))


@lru_cache(maxsize=_SHIFTED_BOX_CACHE_SIZE)
def _cached_shifted_boxes(boxes: Tuple[GlyphBox, ...], baseline_y: float) -> Tuple[GlyphBox, ...]:
    """Build the memoized stacked-frame box tuple for one ``(boxes, baseline_y)``."""
    return tuple(
        replace(
            box,
            bounds=(
                box.bounds[0],
                box.bounds[1] + baseline_y,
                box.bounds[2],
                box.bounds[3] + baseline_y,
            ),
            ink=tuple(tuple((x, y + baseline_y) for x, y in polyline) for polyline in box.ink),
            sub_baseline_ink=tuple(
                tuple((x, y + baseline_y) for x, y in polyline) for polyline in box.sub_baseline_ink
            ),
        )
        for box in boxes
    )


def _apply_glyph_ramps(
    block: TextBlock,
    glyph_groups: Tuple[Tuple[int, ...], ...],
    text: str,
    ramps: Mapping[int, float],
    v_scale: float,
    raise_fraction: float,
    reciprocal_ramps: Optional[Mapping[int, float]] = None,
    reciprocal_scale: float = 1.0,
    preserve_arcs: bool = True,
) -> Tuple[TextBlock, List[Tuple[int, str, float, float, float]]]:
    """Scale and raise the triggered glyphs of one line (local frame).

    Each glyph is transformed in isolation -- Y-scaled about the line's
    baseline (``y = 0`` in the local frame), then translated up -- and spliced
    back into the line's block at its original stroke indices. Stroke order and
    count are preserved, so the line's per-glyph partition (and the plate-space
    chunk records built from it) stays valid.

    A glyph can carry **both** ramps: a middle line's glyph may descend into the
    gap below it (its own upper ramp) while also colliding with the descender
    above it (a reciprocal ramp). The upper ramp is applied first, then the
    reciprocal scale about the glyph's resulting lowest ink point, so the
    bottom stays put while the top descends.

    Args:
        block: The line's block, baseline at ``y = 0``.
        glyph_groups: One stroke-index tuple per rendered character.
        text: The line's text (for the character names).
        ramps: ``{glyph_index: ramp}`` for the glyphs to relieve.
        v_scale: Smallest permitted vertical scale.
        raise_fraction: Largest permitted raise fraction.
        reciprocal_ramps: ``{glyph_index: ramp}`` for the glyphs to scale
            top-down (they collide with a descender on the line above).
        reciprocal_scale: Smallest permitted top-down scale
            (``descending_character_reciprocal_scale``).
        preserve_arcs: Refit the Y-scaled ellipse arcs with circular arcs
            (``False`` polygonizes, the historical behavior).

    Returns:
        ``(new_block, applied)`` where ``applied`` lists
        ``(glyph_index, char, scale_y, raise_amount, reciprocal_scale_y)`` per
        relieved glyph (``reciprocal_scale_y`` is ``1.0`` for a pure upper ramp).
    """
    if not ramps and not reciprocal_ramps:
        return block, []
    recip_map: Mapping[int, float] = reciprocal_ramps or {}
    chars = _glyph_chars(text)
    replacements: dict[int, Stroke] = {}
    applied: List[Tuple[int, str, float, float, float]] = []
    for glyph_index, indices in enumerate(glyph_groups):
        ramp = ramps.get(glyph_index, 0.0)
        recip_ramp = recip_map.get(glyph_index, 0.0)
        if (ramp <= 0.0 and recip_ramp <= 0.0) or not indices:
            continue
        glyph_block = TextBlock(strokes=tuple(block.strokes[i] for i in indices))
        bounds = glyph_block.bounds()
        if bounds is None:  # pragma: no cover - empty groups are skipped above
            continue
        descender = max(0.0, -bounds[1])
        scale_y, raise_amount = apply_ramp(descender, v_scale, raise_fraction, ramp)
        transformed = glyph_block.scaled_y(scale_y, preserve_arcs=preserve_arcs).translate(
            0.0, raise_amount
        )
        recip_scale_y = reciprocal_scale_y(recip_ramp, reciprocal_scale)
        if recip_scale_y < 1.0:
            # Top-down about the (post-raise) lowest ink point: the bottom is
            # the anchor, so it never moves and the top descends toward it.
            new_bounds = transformed.bounds()
            if new_bounds is not None:
                anchor = new_bounds[1]
                transformed = (
                    transformed.translate(0.0, -anchor)
                    .scaled_y(recip_scale_y, preserve_arcs=preserve_arcs)
                    .translate(0.0, anchor)
                )
        for position, stroke_index in enumerate(indices):
            replacements[stroke_index] = transformed.strokes[position]
        applied.append((glyph_index, chars[glyph_index], scale_y, raise_amount, recip_scale_y))
    return block.replaced_strokes(replacements), applied


def _gap_required(
    label: ResolvedLabel,
    line_indices: Sequence[int],
    gap_index: int,
) -> float:
    """Return the required clearance of one inter-line gap, inches.

    Args:
        label: The label being rendered (supplies the clearance factor).
        line_indices: Each renderable line's index into ``label.content``.
        gap_index: The gap below renderable line ``gap_index``.

    Returns:
        The clearance from :func:`required_gap` for the gap's two cutters.
    """
    return required_gap(
        _line_cutter(label, line_indices[gap_index]),
        _line_cutter(label, line_indices[gap_index + 1]),
        label.descending_character_clearance,
    )


def _border_required(label: ResolvedLabel, line_index: int) -> float:
    """Return the clearance a descending glyph must keep from the bottom border.

    The same stroke-aware floor as the line-to-line trigger, with the border's
    cutter (the snapped boundary/hole tool) in place of the following line's:
    ``0.5 * (text_cutter + hole_cutter) * (1 + clearance)``.

    Args:
        label: The label being rendered (supplies both cutters and the
            clearance factor).
        line_index: The glyph's index into ``label.content``.

    Returns:
        The required clearance, inches.
    """
    return required_gap(
        _line_cutter(label, line_index),
        label.effective_hole_cutter_diameter,
        label.descending_character_clearance,
    )


def _border_box(label: ResolvedLabel) -> GlyphBox:
    """Return the label's bottom border as a virtual "following line".

    The border rectangle is drawn at the label edge (``vp.rect(0, 0, width,
    height)``, no inset), so its bottom edge is the label-local line
    ``y = 0``. The relief's stacked frame centres the text block on ``y = 0``
    at label ``height / 2``, which puts that edge at ``-height / 2`` -- the
    same constant in both stacking modes.

    The box carries the edge as one polyline spanning the label width, so the
    existing rolling-circle measurement
    (:func:`~plt_optimizer.generate.descender_adjust.measure_glyph_gaps`)
    treats it exactly like the ink of a line below: a descending glyph
    collides when its sub-baseline ink comes within the required clearance of
    the engraved border stroke. Crossing the (unrelated) ``v_margin`` is not a
    collision and is never measured here.

    A ``round`` label's bottom boundary is the ellipse's **lower arc**, not a
    flat edge, so the box carries that arc (sampled at the shared chord
    tolerance) in the stacked frame -- centre ``(width / 2, 0)``, the bottom
    vertex at ``-height / 2``, rising to the side vertices at ``y = 0``. A
    descender near the label's left/right edge therefore measures against the
    sharply rising boundary, exactly as it engraves.

    Args:
        label: The label being rendered (supplies the material dimensions).

    Returns:
        A :class:`GlyphBox` whose ink is the bottom border centreline.
    """
    if uses_ellipse_boundary(label):
        arc = _lower_ellipse_arc(label.width, label.height)
        return GlyphBox(
            glyph_index=_BORDER_GLYPH_INDEX,
            char="",
            bounds=(arc[0][0], min(y for _x, y in arc), arc[-1][0], max(y for _x, y in arc)),
            descender=0.0,
            ink=(arc,),
            sub_baseline_ink=(),
        )

    rounded_corner = rounded_rect_corner(label)
    if rounded_corner is not None:
        arc = _lower_rounded_rect_border(label.width, label.height, rounded_corner)
        return GlyphBox(
            glyph_index=_BORDER_GLYPH_INDEX,
            char="",
            bounds=(arc[0][0], min(y for _x, y in arc), arc[-1][0], max(y for _x, y in arc)),
            descender=0.0,
            ink=(arc,),
            sub_baseline_ink=(),
        )

    border_y = -label.height / 2.0
    polyline: Polyline = ((0.0, border_y), (label.width, border_y))
    return GlyphBox(
        glyph_index=_BORDER_GLYPH_INDEX,
        char="",
        bounds=(0.0, border_y, label.width, border_y),
        descender=0.0,
        ink=(polyline,),
        sub_baseline_ink=(),
    )


def _solve_gap_growth(
    upper_boxes: Sequence[GlyphBox],
    lower_boxes: Sequence[GlyphBox],
    upper_baseline_y: float,
    required: float,
    deficit: float,
) -> float:
    """Return the spacing growth that clears one inter-line gap's ink distance.

    Growing the spacing below a line pushes the line below (and everything
    under it) away, so the sweep-ink gap widens -- but **sub-linearly**: a
    pair offset sideways gains less than the vertical distance it is given
    (``sqrt(dx^2 + (dy+g)^2)``), so growing by the deficit under-shoots and
    the fixpoint stalls with a geometric tail of residuals. This bisects the
    growth on the measured gap instead.

    The lower line's ink is indexed once; each candidate growth is measured
    by translating the *query* ink up by that growth (identical geometry,
    grid frozen), which keeps the bisection cheap on lines of hundreds of
    glyphs.

    Args:
        upper_boxes: The upper line's glyph boxes (stacked frame).
        lower_boxes: The following line's glyph boxes (stacked frame).
        upper_baseline_y: The upper line's baseline Y, inches (the ramp pivot).
        required: Clearance from :func:`required_gap`, inches.
        deficit: The gap's clearance shortfall, inches (> 0).

    Returns:
        The growth in inches that clears every descending glyph of the gap
        (the smallest value found, within the emission tolerance). ``0.0``
        when the gap has no ink-measurable glyph to clear.
    """
    lower_ink: Ink = tuple(polyline for lower in lower_boxes for polyline in lower.ink)
    if not lower_ink or required <= 0.0:
        return 0.0
    grid = ink_grid_for(lower_ink, required)
    queries: List[Ink] = [
        box.sub_baseline_ink for box in upper_boxes if box.sub_baseline_ink and box.descends
    ]
    if not queries:
        return 0.0

    def clears(growth: float) -> bool:
        return all(
            grid.min_gap(ramp_ink(query, upper_baseline_y, 1.0, growth)) >= required
            for query in queries
        )

    # The growth a pair needs is bounded by the required clearance itself
    # (a purely lateral near-miss clears at ~required), so doubling from the
    # deficit reaches a clearing value within a few steps.
    high = max(deficit, _SPACING_GROWTH_TOLERANCE)
    for _ in range(_SPACING_GROWTH_MAX_DOUBLINGS):
        if clears(high):
            break
        high *= 2.0
    else:
        return high

    low = 0.0
    for _ in range(_SPACING_GROWTH_MAX_ITERATIONS):
        if high - low <= _SPACING_GROWTH_TOLERANCE:
            break
        middle = (low + high) / 2.0
        if clears(middle):
            high = middle
        else:
            low = middle
    return high


def _grow_spacings(
    spacings: Sequence[float],
    growths: Sequence[float],
    available_height: float,
    height_at: Callable[[Sequence[float]], float],
) -> List[float]:
    """Grow spacings by their needed amounts, capped by the inner content height.

    Growing the gap below line ``i`` moves that line's whole ink block (and
    every line under it) away from line ``i``, so the growth a glyph-level gap
    needs is exactly its residual deficit -- in both stacking modes. Growing
    widens the block, and the vertical margins outrank the mechanism: the
    growths are scaled down by one common factor (bisection, the block height
    being non-decreasing in the spacings) so the block still fits
    ``available_height``. Whatever shortfall survives is reported.

    Args:
        spacings: Spacing below each line except the last, inches.
        growths: Clearance shortfall per gap, inches.
        available_height: Inner content height, inches.
        height_at: The stacked block's ink height for a spacing list (mode-
            specific: baseline pitch geometry, or ink boxes plus spacings).

    Returns:
        A new list of spacings. Equal to the input when every growth is zero.
    """
    needed = [max(0.0, float(growth)) for growth in growths]
    base = [max(0.0, float(spacing)) for spacing in spacings]
    if all(growth <= 0.0 for growth in needed):
        return base

    def height_with(factor: float) -> float:
        return height_at([spacing + growth * factor for spacing, growth in zip(base, needed)])

    if height_with(1.0) <= available_height:
        return [spacing + growth for spacing, growth in zip(base, needed)]

    factor = _solve_spacing_growth_factor(height_with, available_height)
    return [spacing + growth * factor for spacing, growth in zip(base, needed)]


def _solve_spacing_growth_factor(
    height_with: Callable[[float], float],
    available_height: float,
) -> float:
    """Bisect the largest common growth factor whose block still fits.

    Args:
        height_with: The stacked block's ink height at a growth factor
            (non-decreasing in the factor).
        available_height: Inner content height, inches.

    Returns:
        The largest factor in ``[0, 1]`` with ``height_with(factor) <=
        available_height``, within ``1e-9``. ``0.0`` when even bare spacings
        overflow (the margins already leave no room to grow).
    """
    lower = 0.0
    upper = 1.0
    if height_with(lower) >= available_height:
        return 0.0
    for _ in range(_SPACING_GROWTH_MAX_ITERATIONS):
        middle = (lower + upper) / 2.0
        if upper - lower <= _SPACING_GROWTH_TOLERANCE:
            break
        if height_with(middle) <= available_height:
            lower = middle
        else:
            upper = middle
    return lower


def _apply_descender_relief(
    label: ResolvedLabel,
    blocks: Sequence[TextBlock],
    glyph_groups_by_line: Sequence[Tuple[Tuple[int, ...], ...]],
    line_indices: Sequence[int],
    pitch_basis: Sequence[float],
    spacings: Sequence[float],
    available_height: float,
    *,
    use_baseline: bool,
    center_by_band: bool = False,
    by_content: bool = True,
    texts: Optional[Sequence[str]] = None,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> _DescenderRelief:
    """Relieve descending glyphs that come close to the glyph below them.

    A monotone fixpoint, run in the renderers' local frame (each block carries
    its own baseline at ``y = 0``). Every pass:

    1. places the line baselines with the current spacings (the same tables the
       caller stacks by, so the relief measures what will be engraved);
    2. measures every (descending glyph, following-line glyph) pair over its
       overlapping X span and gives each triggering glyph the smallest ramp
       that clears its tightest pair, merged one-way into the glyph's ramp (a
       glyph only ever gets smaller and higher);
    3. gives every colliding partner on the following line the SAME ramp, spent
       as a top-down downscale about its own lowest ink point
       (``descending_character_reciprocal_scale``) -- the deficit is shared
       between the two lines in proportion to their allowances;
    4. rebuilds each line's block from the ORIGINAL render with the glyph's
       full ramp (idempotent -- a pass never compounds a glyph's transform);
    5. grows each gap by the deficit that survives the ramps, capped by the
       inner content height.

    Ramps only grow and are capped at ``1.0``; spacings only grow and are
    capped by the inner height, so the loop converges. The pass cap is a
    float-noise guard.

    A glyph can carry both ramps at once (a middle line's ``y`` descends into
    the gap below while its ascender is squeezed by the ``g`` above): the upper
    ramp is applied first, then the top-down scale about the glyph's resulting
    lowest point. Because that anchor is the glyph's lowest ink, a reciprocal
    fix never moves ink down past it, so the gap above the line widens
    monotonically and the bottom border is untouched.

    Args:
        label: The label being rendered (supplies the allowances and cutters).
        blocks: The rendered line blocks, baseline at ``y = 0``, in
            renderable-line order.
        glyph_groups_by_line: Per-line per-glyph stroke partitions.
        line_indices: Each block's index into ``label.content`` (the relief
            names lines by their content index, like the collision reports).
        pitch_basis: Each line's cap height (the baseline pitch basis), inches.
        spacings: Margin-clamped spacings, inches.
        available_height: Inner content height, inches.
        use_baseline: Which stacking mode the caller uses (selects the baseline
            table and the block-height model the growth is capped by).
        center_by_band: The caller centers the block by its baseline-to-capline
            band; the relief's stacked frame matches (the border sits at a fixed
            ``-height/2``, so the frame must agree for the border measurement).
        by_content: Band top from the measured ascender (``True``) or the cap
            height (``False``).
        texts: Optional per-line display text, parallel to ``blocks`` (the
            composed ``"marker text"`` of a list line, so the per-glyph
            partition names match the block's strokes). ``None`` reads each
            line's own ``plain_text`` (the historical behavior).
        toolpath_lines: Per line, whether it is an imported toolpath item (the
            pitch model charges its ink to the gap above; empty = text only).
        inline_above: Per line, an inline ``<toolpath>`` slot's ink above its
            baseline, ``inline_below`` its ink below (see
            :func:`~plt_optimizer.generate.resolution.inline_pitch_charges`);
            empty = no slot on the label. The relief measures the gaps with the
            same charges the caller stacks by, so a slot's ink is not measured
            as free air it may grow into.

    Returns:
        A :class:`_DescenderRelief` carrying the adjusted blocks, spacings and
        geometry, the applied reliefs, and the per-gap residual shortfalls.
    """
    original = list(blocks)
    display_texts: Sequence[str] = (
        texts
        if texts is not None
        else [label.content[line_index].plain_text for line_index in line_indices]
    )
    current_spacings = [max(0.0, float(s)) for s in spacings]
    geometry = _local_line_extents(original, pitch_basis)
    # Feature gate: disabled labels engrave descenders exactly as rendered.
    if not label.auto_descending_character_adjustment:
        return _DescenderRelief(
            blocks=original,
            heights=[
                (bounds[3] - bounds[1]) if (bounds := block.bounds()) is not None else 0.0
                for block in original
            ],
            spacings=current_spacings,
            geometry=geometry,
            fixes=[],
            residual=[],
        )
    # Per-glyph ramps already applied (one-way; a glyph never shrinks back).
    ramps: dict[int, dict[int, float]] = {index: {} for index in range(len(original))}
    # Per-glyph RECIPROCAL ramps (a following-line glyph scaled top-down in
    # share of the relief). One-way for the same convergence reason.
    recip_ramps: dict[int, dict[int, float]] = {index: {} for index in range(len(original))}
    # Tightest gap each glyph had before any relief, and after the last pass.
    gap_before: dict[tuple[int, int], float] = {}
    gap_after: dict[tuple[int, int], float] = {}
    # Reciprocal-role reporting, keyed (gap_index, LOWER glyph index): the
    # pair's clearance before any relief, and the descending glyph whose
    # collision pulled this partner in (for the final re-measurement).
    recip_gap_before: dict[tuple[int, int], float] = {}
    recip_pair_upper: dict[tuple[int, int], int] = {}
    # Every (line, glyph) that ever triggered against the bottom border, so a
    # glyph whose allowances cannot help at all (ramp 0) is still reported.
    border_triggered: dict[int, set[int]] = {index: set() for index in range(len(original))}
    deficits = [0.0] * max(0, len(original) - 1)

    def height_at(spacing_list: Sequence[float]) -> float:
        ascender_values = [ascender for _basis, ascender, _d in geometry]
        descender_values = [descender for _basis, _ascender, descender in geometry]
        if use_baseline:
            # Same block model as the margin clamp: a band-centered label caps
            # spacing growth against the cap band, not the descender-extended
            # ink (the relief's growth must not be limited by a model the
            # clamp no longer enforces).
            return baseline_block_height(
                list(pitch_basis),
                ascender_values,
                descender_values,
                list(spacing_list),
                charge_descenders=not center_by_band,
                toolpath_lines=toolpath_lines,
                inline_above=inline_above,
                inline_below=inline_below,
            )
        ink_height = sum(
            bounds[3] - bounds[1]
            for block in current_blocks
            if (bounds := block.bounds()) is not None
        )
        return ink_height + sum(spacing_list)

    current_blocks: List[TextBlock] = list(original)
    # Glyph boxes of the untouched render: the ramp's basis (its descender
    # depth) is always the pre-relief one, which is also what
    # ``_apply_glyph_ramps`` rebuilds from, so the reported scale/raise match
    # the geometry actually emitted.
    original_boxes: List[List[GlyphBox]] = [
        _glyph_boxes(block, groups, text)
        for block, groups, text in zip(original, glyph_groups_by_line, display_texts)
    ]

    def measure(
        boxes: Sequence[Sequence[GlyphBox]],
    ) -> tuple[List[List[GlyphGap]], List[float], List[List[GlyphGap]]]:
        """Measure every descending glyph of the given stacked-frame boxes.

        The rolling-circle test: each descending glyph's sub-baseline ink
        against the *complete* ink of the line below (grid-indexed per gap,
        cell = required clearance, keeping the ``gap < required`` decision
        exact). Glyphs without ink knowledge fall back to the box model.

        The bottom border is measured the same way, as a virtual "following
        line" (see :func:`_border_box`): the engraved descender stroke against
        the engraved border stroke. The label's ``v_margin`` is NOT a
        constraint -- ink crossing the margin is accepted, only the border
        stroke matters.

        Args:
            boxes: Each line's glyph boxes in the stacked frame.

        Returns:
            ``(gaps_by_gap, deficits, border_gaps)``: the per-glyph gaps of
            each inter-line gap, the worst clearance shortfall of each, and
            every line's per-glyph gaps against the bottom border.
        """
        gaps_by_gap: List[List[GlyphGap]] = []
        gap_deficits: List[float] = []
        for gap_index in range(len(original) - 1):
            required = required_gap(
                _line_cutter(label, line_indices[gap_index]),
                _line_cutter(label, line_indices[gap_index + 1]),
                label.descending_character_clearance,
            )
            gaps = measure_glyph_gaps(boxes[gap_index], boxes[gap_index + 1], required)
            gaps_by_gap.append(gaps)
            gap_deficits.append(worst_glyph_deficit(gaps))
        border_box = _border_box(label)
        border_gaps: List[List[GlyphGap]] = [
            measure_glyph_gaps(
                boxes[index], [border_box], _border_required(label, line_indices[index])
            )
            for index in range(len(original))
        ]
        return gaps_by_gap, gap_deficits, border_gaps

    def stacked_boxes_of(
        blocks: Sequence[TextBlock], baselines: Sequence[float]
    ) -> List[List[GlyphBox]]:
        """Build the stacked-frame glyph boxes of one set of line blocks."""
        return [
            _shifted_boxes(
                _glyph_boxes(block, groups, text),
                baselines[index],
            )
            for index, (block, groups, text) in enumerate(
                zip(blocks, glyph_groups_by_line, display_texts)
            )
        ]

    def propose_ramp(
        gap: GlyphGap,
        grid: Optional[InkGrid],
        upper_baseline: float,
        current_ramp: float,
        partners: Sequence[GlyphBox] = (),
    ) -> float:
        """Return the total ramp clearing one colliding glyph, in [0, 1].

        The lower ink is frozen during the bisection, so the caller indexes the
        **static** part of it once and every candidate ramp queries the same
        grid -- cell = required, which keeps the ``gap < required`` decision
        exact. The glyph's **reciprocal partners** (the following-line glyphs
        that share its collision and shrink top-down with the same ramp) cannot
        live in a frozen grid: they move. The caller excludes their ink from the
        grid and passes them here, and every candidate ramp measures them
        directly (:func:`~plt_optimizer.generate.geometry.ink_gap` against
        their scaled ink) -- a handful of glyphs, so the exact per-partner
        measurement stays cheap.

        The measured glyph ink is the CURRENT (already relieved) ink, so the
        bisected value is the ramp the glyph still needs ON TOP of
        ``current_ramp``. ``_apply_glyph_ramps`` rebuilds from the ORIGINAL
        render at the glyph's TOTAL ramp, so the increment is added back here
        -- storing the bare increment would under-apply the relief (the
        line-to-line path hides that behind spacing growth; the bottom border
        has no growth lever, so it would engrave short of the clearance).

        Args:
            gap: The measured (glyph, lower ink) proximity.
            grid: Grid indexing the lower ink at the gap's required clearance
                (``None`` when the pair is not ink-measurable).
            upper_baseline: The glyph's line baseline Y in the stacked frame.
            current_ramp: The ramp the glyph already carries, in ``[0, 1]``.

        Returns:
            The total ramp in ``[0, 1]``; ``current_ramp`` when no further
            allowance can help.
        """
        if gap.upper.sub_baseline_ink and (grid is not None or partners):
            descender = gap.upper.descender
            full_scale, full_raise = apply_ramp(
                descender,
                label.descending_character_v_scale,
                label.descending_character_raise,
                1.0,
            )
            recip_allowed = label.descending_character_reciprocal_scale < 1.0
            if full_scale >= 1.0 and full_raise <= 0.0 and not (recip_allowed and partners):
                # Every allowance is zero: the ramp can never help (the box
                # model's closed form tests this as its slope).
                return current_ramp

            def gap_at(
                t: float,
                _ink: Ink = gap.upper.sub_baseline_ink,
                _descender: float = descender,
                _grid: Optional[InkGrid] = grid,
                _baseline: float = upper_baseline,
                _partners: Sequence[GlyphBox] = partners,
            ) -> float:
                scale_y, raise_amount = apply_ramp(
                    _descender,
                    label.descending_character_v_scale,
                    label.descending_character_raise,
                    t,
                )
                upper_ink = ramp_ink(_ink, _baseline, scale_y, raise_amount)
                best = _grid.min_gap(upper_ink) if _grid is not None else math.inf
                recip = reciprocal_scale_y(t, label.descending_character_reciprocal_scale)
                for partner in _partners:
                    anchor = partner.bounds[1]
                    nearest = ink_gap(upper_ink, recip_ink(partner.ink, anchor, recip))
                    if nearest < best:
                        best = nearest
                return best

            increment = ramp_for_measured(gap_at, gap.required)
        else:
            # Box-model fallback (glyphs without ink knowledge): the vertical
            # gap is linear in the ramp, closed form. The tightest partner's
            # ink height feeds the reciprocal term of the slope.
            partner_height = max(
                (partner.bounds[3] - partner.bounds[1] for partner in partners),
                default=0.0,
            )
            increment = ramp_for(
                gap.gap,
                gap.required,
                gap.upper.descender,
                label.descending_character_v_scale,
                label.descending_character_raise,
                partner_height,
                label.descending_character_reciprocal_scale,
            )
        return min(1.0, current_ramp + increment)

    for _pass in range(_DESCENDER_MAX_PASSES):
        ascenders = [ascender for _basis, ascender, _d in geometry]
        descenders = [descender for _basis, _ascender, descender in geometry]
        if use_baseline:
            baselines = _baseline_table(
                pitch_basis,
                ascenders,
                descenders,
                current_spacings,
                center_by_band=center_by_band,
                by_content=by_content,
                toolpath_lines=toolpath_lines,
                inline_above=inline_above,
                inline_below=inline_below,
            )
        else:
            baselines = _inkbox_baseline_table(
                current_blocks,
                current_spacings,
                pitch_basis=pitch_basis,
                center_by_band=center_by_band,
                by_content=by_content,
            )

        # ---- Measure every descending glyph; propose the smallest clearing ramp ----
        boxes = stacked_boxes_of(current_blocks, baselines)
        gaps_by_gap, _pre_deficits, border_gaps = measure(boxes)
        proposed: dict[int, dict[int, float]] = {}
        proposed_recip: dict[int, dict[int, float]] = {}
        for gap_index, gaps in enumerate(gaps_by_gap):
            triggering = [gap for gap in gaps if gap.collides and math.isfinite(gap.gap)]
            if not triggering:
                continue
            required = triggering[0].required
            upper_baseline = baselines[gap_index]
            # The reciprocal half: the following-line glyphs that share a
            # triggering descender's collision shrink top-down with the SAME
            # ramp, so their ink cannot live in the frozen grid the bisection
            # queries. Their ink is excluded from the grid and measured
            # directly per candidate ramp (see propose_ramp).
            partners_by_gap_glyph: dict[int, tuple[int, ...]] = {}
            if label.descending_character_reciprocal_scale < 1.0:
                for gap in triggering:
                    hits = colliding_partners(gap.upper, boxes[gap_index + 1], required)
                    if hits:
                        partners_by_gap_glyph[gap.upper.glyph_index] = hits
            shaken = {index for hits in partners_by_gap_glyph.values() for index in hits}
            lower_by_index = {lower.glyph_index: lower for lower in boxes[gap_index + 1]}
            static_ink: Ink = tuple(
                polyline
                for lower in boxes[gap_index + 1]
                if lower.glyph_index not in shaken
                for polyline in lower.ink
            )
            grid = ink_grid_for(static_ink, required) if static_ink and required > 0.0 else None
            for gap in triggering:
                key = (gap_index, gap.upper.glyph_index)
                if key not in gap_before or gap.gap < gap_before[key]:
                    gap_before[key] = gap.gap
                partner_boxes = tuple(
                    lower_by_index[index]
                    for index in partners_by_gap_glyph.get(gap.upper.glyph_index, ())
                )
                ramp = propose_ramp(
                    gap,
                    grid,
                    upper_baseline,
                    ramps[gap_index].get(gap.upper.glyph_index, 0.0),
                    partner_boxes,
                )
                if ramp > 0.0:
                    proposed.setdefault(gap_index, {})[gap.upper.glyph_index] = ramp
                # The partners ride the SAME ramp (proportional sharing), so
                # the pair's deficit is distributed between the two lines in
                # proportion to their allowances instead of landing on one.
                for partner in partner_boxes:
                    p_key = (gap_index, partner.glyph_index)
                    if p_key not in recip_gap_before or gap.gap < recip_gap_before[p_key]:
                        recip_gap_before[p_key] = gap.gap
                        recip_pair_upper[p_key] = gap.upper.glyph_index
                    proposed_recip.setdefault(gap_index + 1, {})[partner.glyph_index] = ramp

        # ---- The bottom border: the same test against the border stroke ----
        # The border is a virtual "following line" (see _border_box), so the
        # trigger, the ramp and the one-way merge are identical. Spacing growth
        # deliberately does NOT see these deficits: growing the gap above the
        # last line moves that line DOWN in the centred frame, which deepens a
        # border collision, so the ramp is the only lever here.
        border = _border_box(label)
        for line_index, gaps in enumerate(border_gaps):
            triggering = [gap for gap in gaps if gap.collides and math.isfinite(gap.gap)]
            if not triggering:
                continue
            required = triggering[0].required
            border_grid = ink_grid_for(border.ink, required) if required > 0.0 else None
            for gap in triggering:
                key = (line_index, gap.upper.glyph_index)
                border_triggered[line_index].add(gap.upper.glyph_index)
                if key not in gap_before or gap.gap < gap_before[key]:
                    gap_before[key] = gap.gap
                ramp = propose_ramp(
                    gap,
                    border_grid,
                    baselines[line_index],
                    ramps[line_index].get(gap.upper.glyph_index, 0.0),
                )
                if ramp > 0.0:
                    proposed.setdefault(line_index, {})[gap.upper.glyph_index] = ramp

        grew = False
        for gap_index, per_glyph in proposed.items():
            before = ramps[gap_index]
            after = merge_ramps(before, per_glyph)
            if ramps_changed(before, after):
                grew = True
            ramps[gap_index] = after
        for line_index, per_glyph in proposed_recip.items():
            before = recip_ramps[line_index]
            after = merge_ramps(before, per_glyph)
            if ramps_changed(before, after):
                grew = True
            recip_ramps[line_index] = after

        # ---- Rebuild each line from the original render at its full ramp ----
        current_blocks = []
        for index, block in enumerate(original):
            per_glyph = ramps.get(index, {})
            per_glyph_recip = recip_ramps.get(index, {})
            if not per_glyph and not per_glyph_recip:
                current_blocks.append(block)
                continue
            rebuilt, _applied = _apply_glyph_ramps(
                block,
                glyph_groups_by_line[index],
                display_texts[index],
                per_glyph,
                label.descending_character_v_scale,
                label.descending_character_raise,
                per_glyph_recip,
                label.descending_character_reciprocal_scale,
                preserve_arcs=label.content[line_indices[index]].arc_preserve_compression,
            )
            current_blocks.append(rebuilt)
        geometry = _local_line_extents(current_blocks, pitch_basis)

        # ---- Grow each gap by the shortfall the RAMPS left behind ----
        # Measured after the rebuild: growing by the pre-ramp deficit would
        # widen gaps the relief already cleared.
        ascenders = [ascender for _basis, ascender, _d in geometry]
        descenders = [descender for _basis, _ascender, descender in geometry]
        if use_baseline:
            baselines_after = _baseline_table(
                pitch_basis,
                ascenders,
                descenders,
                current_spacings,
                center_by_band=center_by_band,
                by_content=by_content,
                toolpath_lines=toolpath_lines,
                inline_above=inline_above,
                inline_below=inline_below,
            )
        else:
            baselines_after = _inkbox_baseline_table(
                current_blocks,
                current_spacings,
                pitch_basis=pitch_basis,
                center_by_band=center_by_band,
                by_content=by_content,
            )
        boxes_after = stacked_boxes_of(current_blocks, baselines_after)
        # Line-to-line deficits only: the border's third return value is
        # deliberately dropped here (see the border proposal above).
        _post_gaps, deficits, _post_border_gaps = measure(boxes_after)
        if any(deficit > _DESCENDER_GAP_TOLERANCE for deficit in deficits):
            # Measured, not deficit-derived: the ink distance widens
            # sub-linearly with the spacing, so growing by the deficit
            # under-shoots and the fixpoint stalls (see _solve_gap_growth).
            growths = [
                _solve_gap_growth(
                    boxes_after[gap_index],
                    boxes_after[gap_index + 1],
                    baselines_after[gap_index],
                    _gap_required(label, line_indices, gap_index),
                    deficit,
                )
                if deficit > _DESCENDER_GAP_TOLERANCE
                else 0.0
                for gap_index, deficit in enumerate(deficits)
            ]
            grown = _grow_spacings(current_spacings, growths, available_height, height_at)
            if grown != current_spacings:
                current_spacings = grown
                grew = True

        if not grew:
            break

    # ---- Final measurement: the gaps the engraving actually has ----
    ascenders = [ascender for _basis, ascender, _d in geometry]
    descenders = [descender for _basis, _ascender, descender in geometry]
    if use_baseline:
        baselines = _baseline_table(
            pitch_basis,
            ascenders,
            descenders,
            current_spacings,
            center_by_band=center_by_band,
            by_content=by_content,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )
    else:
        baselines = _inkbox_baseline_table(
            current_blocks,
            current_spacings,
            pitch_basis=pitch_basis,
            center_by_band=center_by_band,
            by_content=by_content,
        )
    final_boxes: List[List[GlyphBox]] = [
        _glyph_boxes(block, groups, text)
        for block, groups, text in zip(current_blocks, glyph_groups_by_line, display_texts)
    ]
    stacked_boxes = [
        _shifted_boxes(boxes, baselines[index]) for index, boxes in enumerate(final_boxes)
    ]
    residual: List[float] = []
    for gap_index in range(len(original) - 1):
        required = required_gap(
            _line_cutter(label, line_indices[gap_index]),
            _line_cutter(label, line_indices[gap_index + 1]),
            label.descending_character_clearance,
        )
        # (a) The trigger metric on the final geometry: every descending
        # glyph's sub-baseline ink against the complete ink of the line below.
        # This is the gate: a relief that shrinks and raises a descender can
        # land the raised part on the line below (an ``i`` dot pushed into the
        # crook of a ``g``), and that collision must grow the spacing or abort,
        # never engrave silently. A fully relieved glyph has no sub-baseline
        # ink left, so it drops out of the descending filter -- safe by
        # construction, and reported by (b) below.
        final_gaps = measure_glyph_gaps(
            stacked_boxes[gap_index], stacked_boxes[gap_index + 1], required
        )
        worst = worst_glyph_deficit(final_gaps)
        # (b) Reporting only: the tightest final gap of every glyph the relief
        # moved, measured with its sub-baseline ink (a fully relieved glyph has
        # none and reports the reporting radius). The grid cell is at least the
        # required clearance, keeping the measurement exact below it; gaps
        # beyond the reporting radius report the radius.
        lower_ink_final: Ink = tuple(
            polyline for lower in stacked_boxes[gap_index + 1] for polyline in lower.ink
        )
        cell = max(required, _GAP_REPORT_RADIUS)
        final_grid = ink_grid_for(lower_ink_final, cell) if lower_ink_final and cell > 0.0 else None
        box_by_glyph = {box.glyph_index: box for box in stacked_boxes[gap_index]}
        for glyph_index in ramps.get(gap_index, {}):
            box = box_by_glyph.get(glyph_index)
            if box is None:
                continue
            if not box.sub_baseline_ink:
                gap_after[(gap_index, glyph_index)] = cell
                continue
            if final_grid is not None:
                nearest = final_grid.min_gap(box.sub_baseline_ink)
            elif lower_ink_final:
                nearest = ink_gap(box.sub_baseline_ink, lower_ink_final)
            else:
                nearest = math.inf
            # The grid reports ``inf`` beyond its cell (the reporting radius):
            # clamp to the radius so the report reads "at least this far",
            # never "infinitely far".
            gap_after[(gap_index, glyph_index)] = min(nearest, cell)
        residual.append(worst)

    # ---- Bottom border: the final gap against the border stroke ----
    # Measured for every glyph that ever triggered against the border --
    # including one the allowances could not move at all (ramp 0), which must
    # not collide silently. ``gap_after`` is merged in for the glyphs the
    # relief moved, so it reports the tightest of {line below, border} -- the
    # two things the engraved stroke must clear. A border shortfall never
    # enters ``residual``: spacing growth cannot help (it moves the last line
    # DOWN), so the ramp is the whole remedy and the result is reported as a
    # WARNING instead of aborting.
    border = _border_box(label)
    border_shortfalls: List[_BorderShortfall] = []
    for line_index in range(len(original)):
        required = _border_required(label, line_indices[line_index])
        cell = max(required, _GAP_REPORT_RADIUS)
        final_by_glyph = {box.glyph_index: box for box in stacked_boxes[line_index]}
        original_by_glyph = {box.glyph_index: box for box in original_boxes[line_index]}
        for glyph_index in sorted(border_triggered.get(line_index, ())):
            box = final_by_glyph.get(glyph_index)
            if box is None:
                continue
            if not box.sub_baseline_ink:
                nearest = cell
            else:
                grid = ink_grid_for(border.ink, cell) if cell > 0.0 else None
                nearest = (
                    min(grid.min_gap(box.sub_baseline_ink), cell) if grid is not None else cell
                )
            ramp = ramps.get(line_index, {}).get(glyph_index, 0.0)
            glyph_box = original_by_glyph.get(glyph_index)
            scale_y, raise_amount = apply_ramp(
                glyph_box.descender if glyph_box is not None else 0.0,
                label.descending_character_v_scale,
                label.descending_character_raise,
                ramp,
            )
            fix = DescenderFix(
                line_index=line_indices[line_index],
                glyph_index=glyph_index,
                char=glyph_box.char if glyph_box is not None else "",
                scale_y=scale_y,
                raise_amount=raise_amount,
                gap_before=gap_before.get((line_index, glyph_index), math.inf),
                gap_after=nearest,
            )
            if ramp > 0.0:
                previous = gap_after.get((line_index, glyph_index))
                gap_after[(line_index, glyph_index)] = (
                    nearest if previous is None else min(previous, nearest)
                )
            if nearest < required - _BORDER_SHORTFALL_TOLERANCE:
                border_shortfalls.append(_BorderShortfall(fix=fix, gap=nearest, required=required))

    fixes: List[DescenderFix] = []
    for gap_index in sorted(ramps):
        line_index = line_indices[gap_index]
        box_by_glyph = {box.glyph_index: box for box in original_boxes[gap_index]}
        for glyph_index, ramp in sorted(ramps[gap_index].items()):
            if ramp <= 0.0:
                continue
            glyph_box = box_by_glyph.get(glyph_index)
            descender = glyph_box.descender if glyph_box is not None else 0.0
            scale_y, raise_amount = apply_ramp(
                descender,
                label.descending_character_v_scale,
                label.descending_character_raise,
                ramp,
            )
            fixes.append(
                DescenderFix(
                    line_index=line_index,
                    glyph_index=glyph_index,
                    char=glyph_box.char if glyph_box is not None else "",
                    scale_y=scale_y,
                    raise_amount=raise_amount,
                    gap_before=gap_before.get((gap_index, glyph_index), math.inf),
                    gap_after=gap_after.get((gap_index, glyph_index), math.inf),
                )
            )

    # ---- Reciprocal records: the following-line glyphs that shared the load ----
    # ``gap_before`` is the pair's clearance that pulled the partner in;
    # ``gap_after`` re-measures the pair on the FINAL geometry (the descending
    # glyph's sub-baseline ink against this partner's scaled ink).
    for line_index in sorted(recip_ramps):
        box_by_glyph = {box.glyph_index: box for box in original_boxes[line_index]}
        stacked_by_glyph = {box.glyph_index: box for box in stacked_boxes[line_index]}
        for glyph_index, ramp in sorted(recip_ramps[line_index].items()):
            if ramp <= 0.0:
                continue
            glyph_box = box_by_glyph.get(glyph_index)
            p_key = (line_index - 1, glyph_index)
            gap_after_recip = math.inf
            upper_index = recip_pair_upper.get(p_key)
            upper_box = (
                next(
                    (
                        box
                        for box in stacked_boxes[line_index - 1]
                        if box.glyph_index == upper_index
                    ),
                    None,
                )
                if upper_index is not None
                else None
            )
            partner_box = stacked_by_glyph.get(glyph_index)
            if (
                upper_box is not None
                and partner_box is not None
                and upper_box.sub_baseline_ink
                and partner_box.ink
            ):
                cell = max(_gap_required(label, line_indices, line_index - 1), _GAP_REPORT_RADIUS)
                nearest = ink_gap(upper_box.sub_baseline_ink, partner_box.ink)
                gap_after_recip = min(nearest, cell)
            fixes.append(
                DescenderFix(
                    line_index=line_indices[line_index],
                    glyph_index=glyph_index,
                    char=glyph_box.char if glyph_box is not None else "",
                    scale_y=reciprocal_scale_y(ramp, label.descending_character_reciprocal_scale),
                    raise_amount=0.0,
                    gap_before=recip_gap_before.get(p_key, math.inf),
                    gap_after=gap_after_recip,
                    reciprocal=True,
                )
            )
    fixes.sort(key=lambda fix: (fix.line_index, fix.reciprocal, fix.glyph_index))

    heights = [
        (bounds[3] - bounds[1]) if (bounds := block.bounds()) is not None else 0.0
        for block in current_blocks
    ]
    return _DescenderRelief(
        blocks=current_blocks,
        heights=heights,
        spacings=current_spacings,
        geometry=geometry,
        fixes=fixes,
        residual=[max(0.0, value) for value in residual],
        border_shortfalls=border_shortfalls,
    )


def _log_descender_fixes(label: ResolvedLabel, fixes: Sequence[DescenderFix]) -> None:
    """Log every applied descending-character relief at INFO.

    Args:
        label: The label being rendered (for the id in each message).
        fixes: The reliefs applied by :func:`_apply_descender_relief`.
    """
    for fix in fixes:
        if fix.reciprocal:
            logger.info(
                "Label %s: line %s glyph %r shares the descender relief -- "
                "top-down scale %.3f (lowest point fixed, gap %.3fin -> %.3fin).",
                label.id,
                fix.line_index,
                fix.char,
                fix.scale_y,
                fix.gap_before,
                fix.gap_after,
            )
            continue
        logger.info(
            "Label %s: line %s glyph %r descender relieved -- vertical scale "
            "%.3f, raised %.3fin (gap %.3fin -> %.3fin).",
            label.id,
            fix.line_index,
            fix.char,
            fix.scale_y,
            fix.raise_amount,
            fix.gap_before,
            fix.gap_after,
        )


def _log_border_shortfalls(label: ResolvedLabel, shortfalls: Sequence[_BorderShortfall]) -> None:
    """Log every glyph the relief could not clear from the bottom border.

    A WARNING, never an abort: the border is below the last text line, so
    growing the inter-line spacing moves the descender CLOSER to it (the block
    is centred), which leaves the per-glyph ramp as the only lever. When the
    allowances run out the engraving is the best they allow, so the job
    proceeds and the shortfall is reported.

    Args:
        label: The label being rendered (for the id in each message).
        shortfalls: The shortfalls collected by
            :func:`_apply_descender_relief`.
    """
    for shortfall in shortfalls:
        fix = shortfall.fix
        logger.warning(
            "Label %s: line %s glyph %r stays %.3fin from the bottom border "
            "(needs %.3fin) after vertical scale %.3f, raised %.3fin -- "
            "increase height, v_margin, descending_character_v_scale/raise, "
            "or lower descending_character_clearance.",
            label.id,
            fix.line_index,
            fix.char,
            shortfall.gap,
            shortfall.required,
            fix.scale_y,
            fix.raise_amount,
        )


def _format_unresolvable_descenders(
    label: ResolvedLabel,
    relief: _DescenderRelief,
    line_indices: Sequence[int],
) -> str:
    """Build the abort message for descenders the relief could not clear.

    Args:
        label: The label whose relief failed.
        relief: The relief outcome carrying the per-gap residual shortfalls.
        line_indices: Each relief line's index into ``label.content``.

    Returns:
        A multi-line message naming every gap that stayed too tight, the two
        lines involved, the shortfall, and the allowances that were spent.
    """
    lines = [
        f"Label {label.id}: descending characters cannot clear the line below "
        f"within the allowed allowances."
    ]
    for gap_index, deficit in enumerate(relief.residual):
        if deficit <= _DESCENDER_GAP_TOLERANCE:
            continue
        upper = line_indices[gap_index] if gap_index < len(line_indices) else gap_index
        lower = line_indices[gap_index + 1] if gap_index + 1 < len(line_indices) else upper + 1
        upper_text = label.content[upper].plain_text if upper < len(label.content) else ""
        lower_text = label.content[lower] if lower < len(label.content) else None
        lines.append(
            f"  - lines {upper} ({upper_text!r}) / {lower} "
            f"({getattr(lower_text, 'text', '')!r}): still {deficit:.3f}in short "
            f"after vertical scale {label.descending_character_v_scale:.2f}, "
            f"raise {label.descending_character_raise:.2f}, reciprocal scale "
            f"{label.descending_character_reciprocal_scale:.2f}, clearance "
            f"{label.descending_character_clearance:.2f}x the stroke floor and "
            f"all admissible line spacing. Increase line_spacing, height, "
            f"descending_character_v_scale/raise/reciprocal_scale, or lower "
            f"descending_character_clearance."
        )
    return "\n".join(lines)


def _render_positioned_lines(
    label: ResolvedLabel,
    chunk_mode: TextChunkMode = TextChunkMode.LINE,
    *,
    check_glyph_coverage: bool = True,
    descender_fixes: Optional[List[DescenderFix]] = None,
    band_center_offset: Optional[List[float]] = None,
    line_block_cache: Optional[_LineBlockCache] = None,
) -> List[
    Tuple[
        int,
        TextBlock,
        _LineEntry,
        Optional[List[Tuple[str, List[int]]]],
        Tuple[Tuple[int, ...], ...],
    ]
]:
    """Render and position every text line of a label (shared core).

    NOTE: The absolute vertical anchor is irrelevant because the export
    pipeline re-centers the whole text block POST-EXPORT in
    ``_center_text_layer_vertically()``. Individual lines are still stacked
    here: rendering every line at y=0 caused multi-line labels to print all
    lines on top of each other (overlapping glyphs).

    Two-pass algorithm (mirrors ``vectorize._render_text``):
    1. Render each line at its ``toolpath_text_height`` and measure its
       rendered height; total height = sum of line heights plus
       ``line_spacing`` between consecutive rendered lines.
    2. Position each line top-to-bottom (plotter convention, +y up) so lines
       are stacked without overlap. The later Y-flip in
       ``_flip_y_coordinates_in_plt`` preserves the visual line order.

    Lines are horizontally aligned within the label's content area according
    to each line's ``text_h_alignment`` ("left" anchors the line's left-most
    point at the left margin, "right" anchors the right-most point at the
    right margin, "center" centers it). The box they align in is the label's
    margin area for every alignment; a line's indent column narrows that box
    only where the column is anchored to the box's left edge (see
    :func:`_line_indent_offset`). Each line renders in its cascaded
    ``font``: TrueType fonts through ftext (matplotlib), PLT-extracted fonts
    through the arc-native glyph walker (see :func:`_render_line_block`).

    When per-line compression is active (set by the text-hole collision
    resolution sweep), only the identified colliding lines are horizontally
    scaled by their per-line compression factor (non-colliding lines remain
    at full width) before alignment. Compression flattens arcs (bounded
    chord error) with a WARNING -- native arcs and compression are mutually
    exclusive.

    Args:
        label: The resolved label whose ``content`` should be rendered.
        chunk_mode: When ``WORD``, each line is additionally partitioned into
            whitespace-delimited word groups (stroke indices into the
            rendered block, exact by construction). ``LINE`` (the default)
            reports no word groups.
        check_glyph_coverage: When True (the default), a TrueType font missing
            a glyph fails the render (see :func:`_render_line_block`).
        descender_fixes: Optional list receiving every descending-character
            relief applied while positioning (the per-glyph vertical downscale
            + raise triggered by a near-miss against the line below). The
            geometry is always applied; the list only collects the records for
            reporting, so a caller that does not report passes ``None``.
        line_block_cache: Optional cache of the first-pass line renders,
            shared across the renders of one collision-resolution sequence
            (see :data:`_LineBlockCache`). The sweep changes only the
            label-level ``collision_compress_by_line``, so every step's raw
            line render is identical; the cache removes the repeated glyph
            walk. ``None`` (the default) renders every line fresh.

    Returns:
        One ``(line_index, positioned_block, entry, word_groups,
        glyph_groups)`` tuple per renderable line, in content order, where
        ``positioned_block`` is the positioned :class:`TextBlock`, ``entry``
        is its :class:`_LineEntry` record (line index, text, bounds, and the
        effective horizontal compression scale) in label-local coordinates
        (pre-export anchor, block centered around y=0; bounds are
        swept-analytic), ``word_groups`` is ``None`` in line mode or a list
        of ``(word_text, stroke_indices)`` pairs indexing
        ``positioned_block`` strokes in word order, and ``glyph_groups``
        lists one stroke-index tuple per rendered character (indices into
        ``positioned_block`` strokes; empty when unavailable). The export
        pipeline vertically centers the block at ``height / 2``; collision
        detection applies that shift itself.

    Raises:
        LabelRenderError: If a line's font cannot render its text (missing
            glyph, unknown font), naming the label and line.
    """
    if not label.content:
        return []

    h_margin = label.h_margin
    v_margin = label.v_margin
    inner_width = label.width
    # A rounded-rectangle label applies its margin to the **engraved rounded
    # boundary** by the same rule (see :func:`rounded_rect_content_inset`):
    # the corner rounding cuts away the material the rectangular inset
    # assumes, so the content block's corners are measured against the inset
    # boundary. Concentric like the ellipse inset, so centering is unaffected.
    rounded_corner = rounded_rect_corner(label)
    if rounded_corner is not None:
        content_width, content_height = rounded_rect_content_inset(
            label.width, label.height, h_margin, v_margin, rounded_corner
        )
        h_margin = max(h_margin, (label.width - content_width) / 2.0)
        v_margin = max(v_margin, (label.height - content_height) / 2.0)

    # First pass: render all lines and measure their heights. Keep each
    # line's own line_spacing alongside the rendered geometry so empty or
    # unrenderable lines don't misalign spacing between real lines. The
    # original ``content`` index is preserved so collision reports can name
    # the offending line even when earlier lines were unrenderable.
    rendered_lines: List[_RenderedLine] = []
    total_rendered_height = 0.0
    # Per-line baseline geometry, parallel to ``rendered_lines``: one
    # ``(pitch_basis, ascender, descender)`` triple per rendered line, in
    # inches. The renderers place the baseline at y = 0 with +y up, so the
    # pre-translate bounds give the ink extents around it directly (both
    # compression passes scale X only, leaving Y untouched). The pitch basis is
    # the line's cap height (``toolpath_text_height``) -- a per-font constant
    # independent of the line's own characters -- so a descender-free line
    # (ascender == basis, descender == 0) stacks bit-identically to ink-box
    # stacking. Consumed only when the label stacks by baseline pitch.
    baseline_geometry: List[Tuple[float, float, float]] = []

    for line_index, line in enumerate(label.content):
        # Render at the toolpath_text_height (cutter-compensated) in the
        # line's cascaded font. Both renderers return upright glyphs.
        # The raw render depends only on (line, chunk_mode, coverage), so a
        # shared collision-sequence cache serves every sweep step (see
        # ``_LineBlockCache``). The key carries the line itself (a frozen,
        # hashable dataclass), so a clone with new typography can never hit a
        # stale entry. The cached word-group lists are copied on a hit:
        # downstream code treats them as this render's own.
        cache_key = (line, chunk_mode, check_glyph_coverage)
        cached = None if line_block_cache is None else line_block_cache.get(cache_key)
        if cached is not None:
            block, cached_words, glyph_groups = cached
            word_groups = (
                None if cached_words is None else [(word, list(idx)) for word, idx in cached_words]
            )
        else:
            if line.toolpath is not None:
                # Imported artwork: the item IS its geometry, so there is no
                # font run -- no word/glyph partition (the plate optimizer's
                # intra-chunk glyph sweep and the ``<space>``/decoration passes
                # are text-only), and no glyph-coverage question.
                #
                # The block is arc-native, in inches, +y up, upright, with its
                # bounding-box minimum at the origin, so its BOTTOM edge sits on
                # this line's baseline: the item is exactly a descender-free line
                # whose cap height is the artwork's height (its resolved
                # ``toolpath_text_height`` is set to that height, so the baseline
                # ladder reserves precisely its room and ``line_spacing`` stays
                # the air gap to the line above). That is the shape the baseline
                # stack, the vertical centering and the margin fitting are built
                # around -- an item whose ink hung BELOW its baseline would be
                # centred out of the label, because the band the label centers on
                # runs baseline-to-capline.
                block = line.toolpath.block
                word_groups, glyph_groups = None, ()
            else:
                try:
                    block, word_groups, glyph_groups = _render_line_block(
                        line, chunk_mode, check_glyph_coverage=check_glyph_coverage
                    )
                except (PltFontRenderError, FtextRenderError) as exc:
                    raise LabelRenderError(
                        f"Label {label.id}: text line {line_index} ({line.plain_text!r}) "
                        f"cannot be rendered: {exc}"
                    ) from exc
            if line_block_cache is not None:
                stored_words = (
                    None
                    if word_groups is None
                    else [(word, list(idx)) for word, idx in word_groups]
                )
                line_block_cache[cache_key] = (block, stored_words, glyph_groups)

        # List marker composition: the marker is a SEPARATE render element
        # (the item's text stays pure, so the reflow pre-pass can never move a
        # bullet), placed left of the text at the line's hanging-indent
        # column. The composed block carries the marker's + the text's glyph
        # and word partitions, and the composed text ("marker text") names
        # them for the descender relief -- exactly the shape a cross-family
        # composed line already produces.
        composed_text = line.plain_text
        stroke_layers: Tuple[Tuple[float, str], ...] = ()
        stroke_widths: Tuple[float, ...] = ()
        if line.marker_text:
            marker_line = _marker_line_clone(line)
            try:
                marker_block, marker_words, marker_glyphs = _render_line_block(
                    marker_line, chunk_mode, check_glyph_coverage=check_glyph_coverage
                )
            except (PltFontRenderError, FtextRenderError) as exc:
                raise LabelRenderError(
                    f"Label {label.id}: text line {line_index} marker "
                    f"{line.marker_text!r} cannot be rendered: {exc}"
                ) from exc
            if not marker_block.is_empty():
                # The list-layout pre-pass sets ``indent_left`` (the widest
                # marker of the list + the cascaded gap) so continuation lines
                # share the column. A marker line rendered WITHOUT the
                # pre-pass (a direct render_label_to_plt call, a probe) still
                # needs its own text column: the marker's measured width plus
                # the line's own gap is the floor, so the marker and text
                # never overlap.
                marker_bounds = marker_block.bounds()
                marker_width = (marker_bounds[2] - marker_bounds[0]) if marker_bounds else 0.0
                min_indent = marker_width + line.list_marker_gap_fraction * (
                    line.toolpath_text_height
                )
                indent = max(line.indent_left, min_indent)
                text_glyphs = glyph_groups
                stroke_layers, stroke_widths = _composed_stroke_layers(
                    marker_line, marker_block, marker_glyphs, line, block, text_glyphs
                )
                block, glyph_groups, word_groups = _compose_marker_block(
                    marker_block,
                    marker_glyphs,
                    marker_words,
                    block,
                    text_glyphs,
                    word_groups,
                    marker_line.plain_text,
                    indent,
                )
                composed_text = f"{marker_line.plain_text} {line.plain_text}"

        if block.is_empty():
            continue

        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - is_empty covers this in practice
            continue
        _min_x, min_y, _max_x, max_y = bounds
        rendered_height = max_y - min_y

        # Collision-avoidance compression (Phase 3): per-line horizontal scale
        # for lines that are colliding with holes. Only the identified colliding
        # lines get compressed; non-colliding lines remain at full width.
        # An imported toolpath is never compressed: anisotropic squeezing
        # distorts authored artwork (and flattens its arcs), so its item is
        # sized at resolve time and stays as authored.
        compression_scale = (
            1.0
            if line.toolpath is not None
            else label.collision_compress_by_line.get(line_index, 1.0)
        )
        line_desc = f"of label {label.id} line {line_index} ({line.plain_text!r})"
        block = _apply_collision_compress(
            block, compression_scale, context=line_desc, preserve_arcs=line.arc_preserve_compression
        )
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - measured just above
            continue
        rendered_height = bounds[3] - bounds[1]

        rendered_lines.append(
            _RenderedLine(
                line_index=line_index,
                block=block,
                rendered_height=rendered_height,
                line_spacing=line.line_spacing,
                max_h_compress=line.max_h_compress,
                text_h_alignment=line.text_h_alignment,
                word_groups=word_groups,
                collision_scale=compression_scale,
                glyph_groups=glyph_groups,
                stroke_layers=stroke_layers
                if line.marker_text
                else _stroke_layer_map(line, block, glyph_groups),
                display_text=composed_text,
                indent_left=line.indent_left,
                align_group_id=line.align_group_id,
                stroke_widths=stroke_widths
                if line.marker_text
                else _stroke_width_map(line, block, glyph_groups),
                # An imported item's authored offset is applied at placement
                # (Pass C), never baked into `block`: the horizontal alignment
                # and the baseline ladder anchor on the ink, so a block that
                # already carried the shift would have it centered away.
                toolpath_offset=(
                    (line.toolpath.translate_x, line.toolpath.translate_y)
                    if line.toolpath is not None
                    else (0.0, 0.0)
                ),
            )
        )
        baseline_geometry.append(
            (
                # The pitch basis is the line's cap height, the per-font constant
                # the baseline ladder advances by. An imported item keeps the
                # cascaded text height as its pitch and reports its full height
                # as its DESCENDER (see ``measure_line_vertical_extents``), which
                # is the pair the baseline math already charges correctly: the
                # pitch advances to the next baseline and the descender charge
                # claims the item's room below it. Reporting the item's height as
                # the pitch basis too would charge that room twice.
                line.toolpath_text_height,
                max(0.0, bounds[3]),
                max(0.0, -bounds[1]),
            )
        )
        total_rendered_height += rendered_height

    if not rendered_lines:
        return []

    # Add line spacing between lines (not after the last line). Margin
    # precedence: if the measured block (line heights + requested spacing)
    # overflows the inner area, shrink the spacing so margins win.
    spacings = [rendered.line_spacing for rendered in rendered_lines[:-1]]
    # Collision-avoidance spacing: ONE label-level factor moves every gap in
    # one direction. Below 1.0 it packs (Phase 2c shrinks every gap toward the
    # cascaded min_line_spacing floor, a pure shrink -- a gap at or below the
    # floor is left alone, never grown); above 1.0 it spreads (Phase 1b grows
    # every gap so a gap takes the side holes' band, where min_line_spacing is
    # a lower bound and must never cap the growth). Applied BEFORE the margin
    # clamp so the two compose (margins keep precedence, exactly as they keep it
    # over the requested spacing), which is also what bounds a spread: the block
    # can grow only into the room between the vertical margins. Inert at the 1.0
    # default, so every label without a collision renders bit-identically.
    collision_scale = max(0.0, label.collision_spacing_scale)
    spacing_floor = max(0.0, label.min_line_spacing or 0.0)
    if collision_scale < 1.0:
        spacings = [min(s, max(spacing_floor, s * collision_scale)) for s in spacings]
    elif collision_scale > 1.0:
        spacings = [max(spacing_floor, s * collision_scale) for s in spacings]
    # Vertical margin applies as-is; no cutter compensation needed since the
    # margin is user-specified and text already accounts for per-line cutter diameter
    # via horizontal compensation.
    available_height = label.height - (2 * v_margin)
    use_baseline = label.use_baseline_spacing
    # Band centering (v_center_by_content=false + relief enabled): center the
    # baseline-to-capline band so the visible text sits in the label's optical
    # middle and descenders hang into the bottom margin, where the relief
    # handles them. With the relief disabled nothing would move a descender, so
    # the historical ink centering is kept (see ResolvedLabel.center_text_by_band).
    center_by_band = label.center_text_by_band
    by_content = label.v_center_by_content
    pitch_basis = [basis for basis, _a, _d in baseline_geometry]
    # Per line, whether it carries imported artwork: its ink is a block that
    # rises its full height above the baseline and hangs nothing below, so the
    # pitch model charges it to the gap ABOVE (see `toolpath_pitch_charges`).
    # The cap-height basis above stays the band/ink geometry; only the pitch
    # consumers take the flags.
    toolpath_lines = [line.toolpath is not None for line in label.content]
    # An inline <toolpath> slot is ink at its own baseline: its ink is
    # charged to the gaps it borders, the way a cap band and a descender
    # are (see `inline_pitch_charges`). A slot-free label keeps the empty
    # sequences = the historical model, so every existing label renders
    # bit-identically.
    inline_above, inline_below = (
        inline_pitch_charges(label.content)
        if any(line.has_inline_toolpath for line in label.content)
        else ([], [])
    )
    ascenders = [ascender for _basis, ascender, _d in baseline_geometry]
    descenders = [descender for _basis, _ascender, descender in baseline_geometry]
    if use_baseline:
        # Baseline pitch: the clamp fits the descender-extended ink block, so
        # a line's descenders claim their share of the inner height. Under band
        # centering the block is measured as its baseline-to-capline band
        # instead -- descenders hang into the bottom margin for the relief --
        # matching the resolution-time fit so neither clamp fights the other.
        adjusted_spacings = fit_baseline_spacing_to_margins(
            pitch_basis,
            ascenders,
            descenders,
            spacings,
            available_height,
            charge_descenders=not center_by_band,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )
    else:
        adjusted_spacings = fit_line_spacing_to_margins(
            [rendered.rendered_height for rendered in rendered_lines],
            spacings,
            available_height,
        )
    if adjusted_spacings != spacings and collision_scale <= 1.0:
        # While a spread is active this clamp IS the phase's own ceiling: every
        # probe at the top of the sweep saturates it, and the phase already
        # reported the spread it chose, so repeating it once per sweep step
        # would flood a headless watch run with warnings about a layout the
        # collision ladder chose on purpose (see AGENTS.md Silent Execution).
        logger.warning(
            "Label %s: line_spacing reduced at render time from %s to %s "
            "to preserve v_margin %.3fin.",
            label.id,
            [round(s, 4) for s in spacings],
            [round(s, 4) for s in adjusted_spacings],
            v_margin,
        )

    # ---- Phase 2a: horizontal pipeline (compression + alignment) ----
    # The descending-character relief below is Y-only and this phase is X-only,
    # so doing the X work first is exact -- and necessary: the relief compares
    # a glyph against the glyphs of the line below over their overlapping X
    # span, which only exists once every line is aligned.
    x_blocks: List[TextBlock] = []
    x_line_indices: List[int] = []
    x_word_groups: List[Optional[List[Tuple[str, List[int]]]]] = []
    x_glyph_groups: List[Tuple[Tuple[int, ...], ...]] = []
    x_stroke_layers: List[Tuple[Tuple[float, str], ...]] = []
    x_stroke_widths: List[Tuple[float, ...]] = []
    x_display_texts: List[str] = []
    effective_scales: List[float] = []

    # ---- Pass A: per-line compression (bounded by the line's text budget) ----
    # The list group alignment in pass C needs the compressed widths of every
    # group line, so compression and alignment are separate passes.
    # ``offset`` is the space the line's own block does NOT carry: a marker
    # line's composed block already includes the marker column (its left edge
    # IS the marker), so its offset is 0.0; a continuation line is pure text
    # that pass C places at the indent column, so its budget shrinks by that
    # column and its total extent is ``width + offset``.
    compressed_lines: List[Tuple[_RenderedLine, TextBlock, float, float]] = []
    # Per-line ``<space>`` render data, keyed by line index: the markers, the
    # alignment-box budget, and the natural ink width the gap expansion has to
    # grow from. Consumed by Pass A2 (list groups need Pass B's widths first).
    space_data: Dict[int, Dict[str, Any]] = {}
    for rendered in rendered_lines:
        block = rendered.block
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - measured in first pass
            continue
        line_index = rendered.line_index
        line = label.content[line_index]
        pre_margin_width = bounds[2] - bounds[0]
        # ``<space>`` bookkeeping for this line: the per-character minimum
        # widths, one normal space advance (the unit the widths are fractions
        # of), and EXTRA = the room the minima need BEYOND the one space the
        # natural render already advanced. The natural render charges ONE advance
        # per marked gap whatever the minimum says, so a minimum BELOW 1.0 asks
        # for nothing: it is a FLOOR the gaps may contract to when the line is
        # tight (``<space:0.5>``), never width the text gets back. EXTRA is
        # therefore POSITIVE-ONLY (``<space:2>`` reserves one advance, ``<space:
        # 0>`` reserves nothing).
        # The minima are a RESERVATION, spent in a strict ORDER: the gaps give
        # first (a ``<space:0>`` collapses to a plain space, a ``<space:0.5>``
        # to half of one -- Pass A2's tight regime), and the text follows only if
        # the line STILL overflows. The budget is therefore the plain box, NOT
        # ``box - EXTRA``: reserving the minima here would hand the text a box
        # ``EXTRA`` narrower than it needs and compress a line that its own gaps
        # could have paid for -- a ``<space:2>`` on a box-wide line squeezing the
        # glyphs when one of its own spaces had room to give. A minimum wider
        # than the box is the user's explicit command and overflows the margins.
        space_fractions = _dynamic_space_fractions(line)
        space_advance = (
            line.space_width_fraction * line.toolpath_text_height + line.character_spacing
        )
        space_extra = sum(
            max(width - 1.0, 0.0) * space_advance
            for width in space_fractions
            if width != UNSET_SPACE_FRACTION
        )
        # The mirror of ``space_extra``: what a sub-1.0 minimum TAKES BACK. The
        # natural render charges a full advance for every marked gap, so a
        # ``<space:0.3>`` line is already 0.7 advances narrower than that width
        # and needs to compress correspondingly less. Untaken, the line pays in
        # glyphs for slack its own gap is handing back -- and a ``<space:0>``
        # never reaches the point where the text is asked to give, which is the
        # second rung of the hierarchy (gap first, then compression).
        space_relief = _space_gap_relief(line.plain_text, space_fractions, space_advance)

        # Margin precedence for width: compress over-wide lines so they
        # respect the inner content area (bounded by max_h_compress).
        # For alignment: use the user-specified h_margin (visual margin).
        # For compression: include half the width the line's cutter engraves
        # (tool + kerf buffer) so all text has consistent visual margin from
        # the border.
        cutter_margin_h = h_margin + (line.effective_cutter_diameter / 2.0)
        compression_available_width = inner_width - (2 * cutter_margin_h)
        # The line's box inset, computed ONCE here and carried in
        # ``compressed_lines``: the compression budget, the alignment box below,
        # Pass A2's group cap and Pass C's placement all read this value.
        offset = _line_indent_offset(
            line,
            _effective_h_alignment(
                line.text_h_alignment, line_index, label.collision_center_by_line
            ),
        )
        compression_available_width -= offset
        # A collision-avoidance edge margin consumes anchored-edge width: the
        # alignment box leaves ``inner_width - 2*h_margin - offset - margin``
        # for the line's body, and Pass C clamps a fitting line to that box.
        # Reserve the margin here so the margin-fit compression shortens the
        # line to the room its slide left: the anchored edge stays flush and
        # the far edge lands on the far margin (the sharing/flush guarantee -
        # the box is a compression constraint, never an alignment-stopping
        # one). The Phase-3 slide caps itself by the far-side holes, so a
        # slide that overflows the box is compressed, not escalated. Center
        # lines (incl. the switched ones) ignore the edge margin, so it must
        # not shrink their budget.
        if line_index not in label.collision_center_by_line:
            compression_available_width -= label.collision_edge_margin_by_line.get(line_index, 0.0)
        # ...and the hierarchy needs a DENOMINATOR term, never a budget term.
        # The relief is handed to the fit below (``space_natural_width``), NOT
        # added to ``compression_available_width``: the box is the box. A tight
        # line therefore divides the box by the width it occupies once its gaps
        # sit at their minima, so a ``<space:0>`` needs a HIGHER scale than its
        # bare-``<space>`` twin -- the gap pays for the margin first and the
        # text only covers the rest, down to the ``max_h_compress`` limit the
        # budget above already encodes. Reserving the relief a second time (in
        # the budget, or in the alignment box) double-credits it and shoves the
        # ink past the far margin -- pinned by
        # :meth:`TestDynamicSpaceRender.test_the_gap_gives_first_and_the_text_compresses_second`.
        space_natural_width = max(0.0, pre_margin_width - space_relief)

        # Per-label shared compression (``h_compress_global``): the export
        # pre-pass measured this line's group scale. The effective scale is
        # ``collision x margin``, so the shared scale becomes a width target
        # for the margin-compression step below: ``margin = min(natural,
        # shared / collision)``. A line whose natural compression is already
        # tighter keeps it (never stretched back), and the pre-pass clamps the
        # shared scale to this line's own ``1 - max_h_compress`` floor, so the
        # budget is respected by construction.
        global_scale = label.global_compress_by_line.get(line_index, 1.0)
        shared_target = 0.0
        if global_scale < 1.0 and rendered.collision_scale > 0.0:
            shared_target = (global_scale / rendered.collision_scale) * pre_margin_width
            compression_available_width = min(
                compression_available_width, shared_target + space_relief
            )
        # The ALIGNMENT box this line's ink is placed in: the VISUAL margin box
        # (``inner_width - 2*h_margin``) minus the indent column this line
        # charges its box (``offset``, alignment-aware -- see
        # :func:`_line_indent_offset`) and any collision slide margin.
        # ``space_extra`` is NOT added here: this box is the room the whole
        # LINE's ink must land in. Pass A2 spends ``extra`` out of it (a minimum
        # wider than one space is gap room taken from the text's share).
        align_box = (
            inner_width
            - (2 * h_margin)
            - offset
            - (
                0.0
                if line_index in label.collision_center_by_line
                else label.collision_edge_margin_by_line.get(line_index, 0.0)
            )
        )
        if shared_target > 0.0:
            align_box = min(align_box, shared_target + space_extra)
        block = compress_line_to_width(
            block,
            compression_available_width,
            rendered.max_h_compress,
            label.id,
            line_text=line.plain_text,
            preserve_arcs=line.arc_preserve_compression,
            natural_width=space_natural_width,
        )
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - measured in first pass
            continue
        rendered_width = bounds[2] - bounds[0]

        # Effective per-line horizontal scale, recorded for reporting: the
        # collision-avoidance scale (applied in the first pass) times the
        # margin-overflow scale measured here. compress_x scales X only, so the
        # width ratio is exactly the applied margin scale (1.0 when the line
        # already fit or compression was disabled).
        #
        # This ratio is ALSO the number Pass A2 needs. The block it measures
        # started at ``pre_margin_width`` -- the natural render's width, which
        # charges a FULL advance for every marked gap -- and
        # :func:`compress_line_to_width` scales it uniformly, so
        # ``rendered_width / pre_margin_width`` IS the factor applied, even
        # though the fit that chose the factor divided the box by the RELIEVED
        # width ``space_natural_width``:
        #     rendered_width / pre_margin_width
        #         = (pre_margin_width * scale) / pre_margin_width
        #         = scale
        #         = budget / (pre_margin_width - space_relief)
        # and ``pre_margin_width - space_relief`` is exactly the width the gap
        # collapse leaves Pass A2's re-rendered block (its minima ARE the gaps),
        # so ``Pass A2's collapsed width * this scale == budget`` -- the ink
        # lands on the box for every minimum, and the bare tag (relief 0) is
        # bit-for-bit the unmarked line.
        margin_scale = rendered_width / pre_margin_width if pre_margin_width > 0.0 else 1.0
        compressed_lines.append((rendered, block, rendered_width, offset))
        effective_scales.append(rendered.collision_scale * margin_scale)
        if space_fractions:
            space_data[line_index] = {
                "fractions": space_fractions,
                "budget": compression_available_width,
                "natural": pre_margin_width,
                # Inches of minimum width the gaps reserve beyond their natural
                # space (see the capture above); Pass A2 spends the box's slack
                # on top of it.
                "extra": space_extra,
                # The margin-fit scale Pass A APPLIED (see the computation
                # above): Pass A2 re-renders the line at its gap minima and must
                # put that ink back on the compressed frame, so it reads this
                # value instead of re-deriving a fit from widths that belong to
                # the natural (un-collapsed) block.
                "margin_scale": margin_scale,
                # The box Pass A2 expands into (see the computation above).
                "align_box": align_box,
                # The space never steals width from the text: an overflowing
                # line keeps its minimum one-space gap and compresses by its
                # OWN budget, so the expansion (which runs after compression)
                # must not spend the room compression just recovered.
                "max_compress": rendered.max_h_compress,
            }

    if not compressed_lines:
        return []

    # ---- Pass B: list block alignment widths ----
    # A list block aligns as ONE unit: the group's alignment width is the
    # widest total extent among its lines (marker column + text), so the
    # marker column stays flush under center alignment and every continuation
    # line hangs at the item's text column.
    #
    # Collision avoidance can override a line's declared alignment (the
    # Phase-4 switch to center) and add margin on its anchored edge (the
    # Phase-3 slide); both are per-line label state resolved here so Pass C
    # stays a pure placement pass.
    def _effective_alignment(line_index: int, declared: str) -> str:
        return _effective_h_alignment(declared, line_index, label.collision_center_by_line)

    group_widths: Dict[int, float] = {}
    group_alignment: Dict[int, str] = {}
    group_edge_margin: Dict[int, float] = {}
    for rendered, _block, rendered_width, offset in compressed_lines:
        group = rendered.align_group_id
        if group < 0:
            continue
        total_width = rendered_width + offset
        group_edge_margin[group] = max(
            group_edge_margin.get(group, 0.0),
            label.collision_edge_margin_by_line.get(rendered.line_index, 0.0),
        )
        if group not in group_widths or total_width > group_widths[group]:
            group_widths[group] = total_width
            group_alignment[group] = _effective_alignment(
                rendered.line_index, rendered.text_h_alignment
            )

    # ---- Pass A2: ``<space>`` gap expansion (after the group boxes exist) ----
    # A dynamic space fills the line's OWN alignment box: a standalone line
    # takes its full budget, a list line takes its group's box (the widest
    # total extent of the block, so the marker column stays flush and every
    # body ends on the group's right edge). The group box is only known after
    # Pass B, which is why the expansion is a pass of its own -- and why Pass B
    # measures the NATURAL widths: a marker line never sets its group's box
    # (that would be circular), it fills the box the plain lines defined.
    #
    # The expansion re-renders the line's TEXT at the target ink width (a rigid
    # X translate of the glyphs after each marker, before the decorations),
    # re-composes a list marker, and re-applies the collision scale. The
    # budget is an upper bound, so a line that overflows its box keeps its
    # minimum one-space gap and compresses exactly as it did before: the space
    # never steals width from the text.
    if space_data:
        rebuilt: List[Tuple[_RenderedLine, TextBlock, float, float]] = []
        for rendered, block, rendered_width, offset in compressed_lines:
            line_index = rendered.line_index
            data = space_data.get(line_index)
            if data is None:
                rebuilt.append((rendered, block, rendered_width, offset))
                continue
            line = label.content[line_index]
            # One normal space advance at this line's size: the unit every
            # minimum width and every trailing gap is measured in.
            space_advance = (
                line.space_width_fraction * line.toolpath_text_height + line.character_spacing
            )
            fractions: Tuple[float, ...] = data["fractions"]
            budget = float(data["budget"])
            natural_text = float(data["natural"])
            extra = float(data["extra"])
            group = rendered.align_group_id
            box = float(data["align_box"])
            # The box Pass A2 fills is the VISUAL margin box, relief NOT added:
            # relief is a term of the margin FIT (it shrinks the width Pass A
            # measured the squeeze against), not extra room the gap may grow
            # into. The line's ink at scale 1 is therefore ``natural - relief``
            # -- the collapsed gaps are ink the line never paints -- and that is
            # the baseline every measurement below uses, so Pass A2 reproduces
            # Pass A's fit EXACTLY instead of shrinking the line a second time
            # by nat/(nat-relief).
            if group >= 0:
                budget = min(budget, group_widths[group] - offset)
                # A group shares one alignment box: the widest total extent in
                # the group, minus this line's indent column. A control glyph
                # can print WIDER than its ink (overhanging sidebearings), so
                # the box is capped by the margin box it is placed in.
                box = min(
                    box,
                    group_widths[group]
                    - offset
                    + (2 * (h_margin + line.effective_cutter_diameter / 2.0))
                    + extra,
                )
            # A line that ACTUALLY got squeezed (margin-fit compression or the
            # per-label shared scale shrank its ink) has already spent its box:
            # expanding to the nominal budget would hand back exactly the width
            # compression just took, so its target is the width it now occupies.
            # A line that fits (rendered == natural) keeps the full box, whatever
            # its max_h_compress permission says.
            if rendered_width < natural_text - 1e-12:
                budget = min(budget, rendered_width)
            # MARGIN-FIT SCALE. The expansion re-renders the line at its NATURAL
            # size (Pass A's margin-fit compression is not part of that render),
            # so a squeezed line's expanded ink has to be put back on the
            # compressed frame -- otherwise a ``<space:0>`` that gave up a whole
            # advance escapes the box the text was fitted into. MARGIN_FIT is 1.0
            # for a line that fits, so roomy lines are untouched bit-for-bit.
            #
            # This is what makes the HIERARCHY real: the gaps contract FIRST (the
            # ``<space:0>`` minimum, in the compressed frame, is 0.086in here
            # instead of the 0.141in a bare ``<space>`` keeps), and the text is
            # compressed to the box only for whatever the gaps could not give.
            # The margin fit Pass A APPLIED (1.0 for a line that fits its box,
            # so roomy lines are untouched bit-for-bit). It is read from Pass A
            # rather than re-derived from ``rendered_width / natural_text``:
            # ``rendered_width`` is Pass A's ink, produced by a fit that divided
            # the box by the RELIEVED width (``natural_text - relief``), while
            # this pass re-renders the block at its gap minima -- whose natural
            # width IS that relieved width. Dividing the two therefore shrinks
            # the line a SECOND time by nat/(nat-relief) and leaves the ink short
            # of the box; a sub-1.0 minimum then buys the text nothing.
            margin_fit = float(data["margin_scale"])
            # The FILL: the room the box offers beyond the NATURAL ink -- the
            # line as a plain space would render it, gaps at the FULL advance
            # (what the expansion re-renders and grows from). Measuring against
            # the natural (NOT against natural + minima) is what makes every slot
            # position pay: a leading gap's natural already carries one advance
            # more than its minimum, and a trailing gap's minimum IS its natural
            # contribution, so the older ``box - natural - extra`` form left a
            # trailing ``<space>`` exactly zero room -- silently inert. The gaps
            # take that baseline plus a share of THIS fill, so the ink lands on
            # the box's far edge for a bare / trailing / leading marker alike, a
            # ``<space:2>`` in a roomy box stays a FLOOR (the text paid for its
            # extra out of Pass A's budget), and ``a<space>b<space:3>c`` still
            # splits the room 1:3.
            #
            # ``fill > 0`` IS the roomy/tight switch, and it needs no relief term:
            # a roomy box grows the gaps from their natural advances (a sub-1.0
            # minimum is INERT -- a floor, never a pre-shrink), and a tight box
            # (``fill <= 0``) has nothing to grow, so the gaps collapse to their
            # minima and the recorded Pass A fit lands that collapsed ink on the
            # box. Adding the relief here would credit the same inches twice.
            fill = box - natural_text
            # The FILL: the room the box offers beyond the NATURAL ink -- the
            # line as a plain space would render it. Measuring against the
            # natural (NOT against natural + minima) is what makes every slot
            # position pay: a leading gap's natural already carries one advance
            # more than its minimum, and a trailing gap's minimum IS its natural
            # contribution, so the older ``box - natural - extra`` form left a
            # trailing ``<space>`` exactly zero room -- silently inert. The gaps
            # take that baseline plus a share of THIS fill, so the ink lands on
            # the box's far edge for a bare / trailing / leading marker alike, a
            # ``<space:2>`` in a roomy box stays a FLOOR (the text paid for its
            # extra out of Pass A's budget), and ``a<space>b<space:3>c`` still
            # splits the room 1:3.
            space_marker_line: Optional[ResolvedTextLine] = None
            space_marker_block: Optional[TextBlock] = None
            space_marker_words: Any = None
            space_marker_glyphs: Tuple[Tuple[int, ...], ...] = ()
            if line.marker_text:
                # A marker line fills its BODY's box: the marker column is not
                # the space's to widen. Render the marker alone (the same clone
                # the composition below reuses -- one render, one indent floor)
                # and subtract its column, exactly as the first render pass
                # floors a line that skipped the list pre-pass.
                space_marker_line = _marker_line_clone(line)
                space_marker_block, space_marker_words, space_marker_glyphs = _render_line_block(
                    space_marker_line, chunk_mode, check_glyph_coverage=check_glyph_coverage
                )
                column = space_marker_line.indent_left
                marker_bounds = (
                    None if space_marker_block.is_empty() else space_marker_block.bounds()
                )
                if marker_bounds is not None:
                    column = max(
                        column,
                        (marker_bounds[2] - marker_bounds[0])
                        + line.list_marker_gap_fraction * line.toolpath_text_height,
                    )
                box, natural_text = _marker_body_box(box, natural_text, column)
                fill = box - natural_text
            # The gaps' cursor deltas (what the markers demand BEYOND the space
            # the natural render already advanced) decide whether there is
            # anything to engrave. A minimum ALWAYS wins (see
            # :func:`_space_slot_gaps`), so the test is the delta and NOT the
            # room: a box with nothing left to share (``fill <= 0``) still owes
            # ``<space:20>`` its twenty spaces -- the line overflows and the text
            # pays. Only an all-zero delta engraves nothing: a bare ``<space>``
            # (or an all-zero set of minima) in a box with no fill keeps exactly
            # the advance it replaces, so the natural block stands.
            # The gap delta is a CURSOR delta, so it is measured in the same
            # frame as the ink it moves: ``collision_scale * margin_fit`` is the
            # factor the expanded line is finally scaled by (see the re-apply
            # below), and a ``<space:0>`` on a squeezed line therefore gives up
            # 0.086in, not the 0.141in a bare ``<space>`` keeps.
            deltas = _space_slot_weights(
                fractions,
                fill,
                space_advance,
                line.plain_text,
                rendered.collision_scale * margin_fit,
            )
            if not deltas or max(abs(delta) for delta in deltas) <= 1e-12:
                logger.info(
                    "Label %s line %s: <space> kept its minimum width "
                    "(%r has no slack in its %.3fin box).",
                    label.id,
                    line_index,
                    line.plain_text,
                    box,
                )
                rebuilt.append(
                    (
                        # The line engraves ONE normal advance per marked gap -- it
                        # is the natural block, whose marker run replaces the space
                        # the cursor already walked. Recording the advance here is
                        # what keeps a bare ``<space>`` distinguishable from a
                        # collapsed ``<space:0>`` in the report: leaving the
                        # dataclass default (0.0) made the two read identically.
                        replace(rendered, space_gap=space_advance),
                        block,
                        rendered_width,
                        offset,
                    )
                )
                continue
            try:
                expanded_text, _expanded_words, expanded_glyphs = _render_line_block(
                    line,
                    chunk_mode,
                    check_glyph_coverage=check_glyph_coverage,
                    space_fractions=fractions,
                    space_expand_inches=fill,
                )
            except (PltFontRenderError, FtextRenderError) as exc:  # pragma: no cover
                raise LabelRenderError(
                    f"Label {label.id}: text line {line_index} ({line.plain_text!r}) "
                    f"cannot be rendered with dynamic spacing: {exc}"
                ) from exc
            if space_marker_line is not None and space_marker_block is not None:
                marker_block = space_marker_block
                if marker_block.is_empty():
                    marker_block, marker_words, marker_glyphs = (
                        TextBlock(strokes=()),
                        None,
                        (),
                    )
                else:
                    marker_words = space_marker_words
                    marker_glyphs = space_marker_glyphs
                layers, widths = _composed_stroke_layers(
                    space_marker_line,
                    marker_block,
                    marker_glyphs,
                    line,
                    expanded_text,
                    expanded_glyphs,
                )
                indent = line.indent_left
                marker_bounds = marker_block.bounds()
                if marker_bounds is not None:
                    # Same floor the first pass applies: a marker line rendered
                    # without the list pre-pass keeps its own text column.
                    indent = max(
                        indent,
                        (marker_bounds[2] - marker_bounds[0])
                        + line.list_marker_gap_fraction * line.toolpath_text_height,
                    )
                expanded, expanded_glyphs, expanded_words = _compose_marker_block(
                    marker_block,
                    marker_glyphs,
                    marker_words,
                    expanded_text,
                    expanded_glyphs,
                    None,
                    space_marker_line.plain_text,
                    indent,
                )
            else:
                expanded, expanded_words, expanded_glyphs = (
                    expanded_text,
                    _expanded_words,
                    expanded_glyphs,
                )
                layers = _stroke_layer_map(line, expanded, expanded_glyphs)
                widths = _stroke_width_map(line, expanded, expanded_glyphs)
            expanded = _apply_collision_compress(
                expanded,
                rendered.collision_scale * margin_fit,
                context=f"of label {label.id} line {line_index} ({line.plain_text!r})",
                preserve_arcs=line.arc_preserve_compression,
            )
            expanded_bounds = expanded.bounds()
            if expanded_bounds is None:  # pragma: no cover - ink measured above
                rebuilt.append((rendered, block, rendered_width, offset))
                continue
            slack = (expanded_bounds[2] - expanded_bounds[0]) - rendered_width - extra
            # A ``<space>`` line is placed by its BOX, not by its ink. The box is
            # the expanded extent ``ink + every gap delta``: a LEADING gap is an
            # inset inside it (the ink rides in by ``leading``, so a leading
            # ``<space>`` is exactly right-alignment), a TRAILING gap is bare
            # whitespace BEHIND the ink (so the ink's left edge lands on the box's
            # left edge -- left-alignment, and in a two-line label the flush left
            # edge of a left-aligned group), and a mid gap is ink. Anchoring the
            # INK instead -- every line's historical placement -- leaves a trailing
            # gap invisible: the natural ink keeps its centre and the bare room
            # hangs off the right edge, which is where the ink already was.
            box_width = 0.0
            leading = 0.0
            if not line.marker_text:
                leading, growth = _space_box_geometry(
                    line.plain_text,
                    fractions,
                    rendered.glyph_groups,
                    deltas,
                )
                if growth > 1e-12:
                    box_width = rendered_width + growth
            # The gap this line ENGRAVES. ``deltas`` are the cursor steps the
            # markers take BEYOND the one normal advance the natural render paid
            # (see :func:`_space_slot_weights`), measured in the final
            # ``collision_scale * margin_fit`` frame, so ``advance + delta`` is the
            # gap width in inches as engraved: 0.000 for ``<space:0>`` (the gap is
            # collapsed -- it gave its whole advance back) and the advance the
            # bare tag keeps for ``<space>``. This is the number that shows the
            # gap-first hierarchy, which the collision-only ``scale`` cannot: the
            # tight ``<space:0>`` line pays with its gap first, so its text ends
            # up LESS compressed than its ``<space>`` twin's.
            engraved_gap = min(space_advance + delta for delta in deltas)
            rebuilt.append(
                (
                    replace(
                        rendered,
                        space_slack=max(0.0, slack),
                        space_box_width=box_width,
                        space_leading=leading,
                        space_gap=engraved_gap,
                        word_groups=expanded_words,
                        stroke_layers=layers,
                        stroke_widths=widths,
                    ),
                    expanded,
                    expanded_bounds[2] - expanded_bounds[0],
                    offset,
                )
            )
        compressed_lines = rebuilt

    # The report reads the consumed slack off the line entry; Pass A2 recorded
    # it on the rebuilt _RenderedLine (0.0 for every line it left alone).
    space_slack_by_line = {
        rendered.line_index: rendered.space_slack for rendered, *_ in compressed_lines
    }
    # The gap the line ENGRAVES, recorded the same way. Pass A2 measured it in
    # the final scaled frame; a line it left alone keeps the dataclass default
    # (0.0) and the report never asks for one, since only marked lines are keyed.
    space_gap_by_line = {
        rendered.line_index: rendered.space_gap for rendered, *_ in compressed_lines
    }

    # ---- Pass C: horizontal alignment + translate ----
    alignment_available_full = inner_width - (2 * h_margin)
    for rendered, block, rendered_width, offset in compressed_lines:
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - measured in pass A
            continue
        min_x = bounds[0]
        group = rendered.align_group_id
        if group >= 0:
            # The whole group shares one left edge; this line rides its own
            # indent column inside the group.
            group_left = compute_horizontal_offset(
                group_widths[group],
                alignment_available_full,
                h_margin,
                group_alignment[group],
                hole_aware_h_shift=label.hole_aware_horizontal_shift_inches,
                edge_margin=group_edge_margin.get(group, 0.0),
            )
            target_left_x = group_left + offset
        else:
            # This line's box is [h_margin + offset, h_margin + available]: its
            # LEFT edge carries the indent column Pass A charged it (0.0 for a
            # centred/right-aligned line outside a list, the list column for a
            # continuation line), its width is what is left. The alignment
            # positions the ink INSIDE that box, so the shift is measured from
            # the box's own left edge (``compute_horizontal_offset`` with a 0.0
            # margin) and the edge is added -- a left-aligned line lands AT its
            # column, and centre/right keep anchoring on the full margin area.
            target_left_x = (
                h_margin
                + offset
                + compute_horizontal_offset(
                    rendered.space_box_width or rendered_width,
                    alignment_available_full - offset,
                    0.0,
                    _effective_alignment(rendered.line_index, rendered.text_h_alignment),
                    hole_aware_h_shift=label.hole_aware_horizontal_shift_inches,
                    edge_margin=label.collision_edge_margin_by_line.get(rendered.line_index, 0.0),
                )
            )
        x_blocks.append(
            block.translate(
                target_left_x + rendered.space_leading - min_x + rendered.toolpath_offset[0],
                -rendered.toolpath_offset[1],
            )
        )
        x_line_indices.append(rendered.line_index)
        x_word_groups.append(rendered.word_groups)
        x_glyph_groups.append(rendered.glyph_groups)
        x_stroke_layers.append(rendered.stroke_layers)
        x_stroke_widths.append(rendered.stroke_widths)
        x_display_texts.append(rendered.display_text)

    if not x_blocks:
        return []

    # ---- Descending-character relief (Y-only, per triggering glyph) ----
    # Baseline stacking lets a descender hang into the gap below its line;
    # when a glyph on the line below comes close enough that the two engraved
    # strokes would bleed together, that one glyph is vertically downscaled and
    # raised (bounded by the cascading allowances), and the gap below the line
    # grows to cover whatever the allowances could not.
    relief = _apply_descender_relief(
        label,
        x_blocks,
        x_glyph_groups,
        x_line_indices,
        pitch_basis,
        adjusted_spacings,
        available_height,
        use_baseline=use_baseline,
        center_by_band=center_by_band,
        by_content=by_content,
        texts=x_display_texts,
        toolpath_lines=toolpath_lines,
        inline_above=inline_above,
        inline_below=inline_below,
    )
    if relief.fixes:
        _log_descender_fixes(label, relief.fixes)
        if descender_fixes is not None:
            descender_fixes.extend(relief.fixes)
    if relief.border_shortfalls:
        _log_border_shortfalls(label, relief.border_shortfalls)
    if any(residual > _DESCENDER_GAP_TOLERANCE for residual in relief.residual):
        raise LabelRenderError(_format_unresolvable_descenders(label, relief, x_line_indices))
    if relief.spacings != adjusted_spacings:
        logger.warning(
            "Label %s: line_spacing increased at render time from %s to %s "
            "to clear descending characters against the line below.",
            label.id,
            [round(s, 4) for s in adjusted_spacings],
            [round(s, 4) for s in relief.spacings],
        )

    adjusted_spacings = relief.spacings
    baseline_geometry = relief.geometry
    pitch_basis = [basis for basis, _a, _d in baseline_geometry]
    ascenders = [ascender for _basis, ascender, _d in baseline_geometry]
    descenders = [descender for _basis, _ascender, descender in baseline_geometry]
    if use_baseline:
        total_rendered_height = baseline_block_height(
            pitch_basis,
            ascenders,
            descenders,
            adjusted_spacings,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )
    else:
        total_rendered_height = sum(relief.heights) + sum(adjusted_spacings)

    # Anchor the block so its vertical center sits at y = total / 2. The
    # absolute anchor is irrelevant (post-export centering fixes it); only
    # the relative stacking matters.
    current_y = total_rendered_height / 2.0

    # Baseline mode precomputes each line's baseline Y in the same centered
    # frame: the block-local baselines descend by one pitch each, and the whole
    # set is shifted so the ink block (descenders included) centers on y = 0 --
    # or, under band centering, so the baseline-to-capline band centers there.
    # The per-line ``y_offset`` is then exactly that baseline Y, because the
    # rendered block's own baseline sits at local y = 0.
    baseline_y: List[float] = []
    if use_baseline:
        baseline_y = _baseline_table(
            pitch_basis,
            ascenders,
            descenders,
            adjusted_spacings,
            center_by_band=center_by_band,
            by_content=by_content,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )
        # The delta is measured in the INK-centered frame, so recompute the
        # unshifted table when the table above applied the band shift.
        ink_centered = (
            baseline_y
            if not center_by_band
            else _baseline_table(
                pitch_basis,
                ascenders,
                descenders,
                adjusted_spacings,
                toolpath_lines=toolpath_lines,
                inline_above=inline_above,
                inline_below=inline_below,
            )
        )
    else:
        ink_centered = _inkbox_baseline_table(relief.blocks, adjusted_spacings)

    # The render frame centers the ink block on y = 0, so the band's center in
    # it is exactly the extra offset the authoritative centering step
    # (_center_text_layer_vertically) must subtract to center the band instead.
    if center_by_band:
        delta = _band_center_delta(ink_centered, ascenders, pitch_basis, by_content=by_content)
        if band_center_offset is not None:
            band_center_offset.append(delta)
        if not use_baseline:
            # Ink-box mode keeps its running anchor; band centering only moves
            # the block's absolute position.
            current_y -= delta

    # ---- Phase 2b: vertical stacking + per-line reporting ----
    # X is final (phase 2a), the relief adjusted Y-only, so this phase moves
    # each line onto its stacked baseline and records what the report needs.
    positioned: List[
        Tuple[
            int,
            TextBlock,
            _LineEntry,
            Optional[List[Tuple[str, List[int]]]],
            Tuple[Tuple[int, ...], ...],
        ]
    ] = []
    for i, (block, line_index) in enumerate(zip(relief.blocks, x_line_indices)):
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - measured in phase 2a
            continue
        min_x, min_y, max_x, max_y = bounds

        # Vertical stacking. Ink-box mode anchors the top of this line's
        # glyphs at current_y. Baseline mode anchors the line's BASELINE at
        # its precomputed Y, so a descender hangs into the gap below instead
        # of inflating it (the rendered block's baseline sits at local y = 0).
        if use_baseline:
            y_offset = baseline_y[i]
        else:
            y_offset = current_y - max_y
        block = block.translate(0.0, y_offset)

        # Reported gap below this line. Both modes report the spacing term
        # (the value the layout report compares against the requested
        # ``line_spacing``). Under baseline spacing that term is
        # ``pitch - cap height``: the requested spacing survives unchanged
        # when the fit leaves it alone (so a descender pair, whose *visual*
        # gap shrinks, is not a report finding), and only a margin clamp
        # reduces it -- which is exactly the deviation the report surfaces.
        reported_spacing: Optional[float] = (
            adjusted_spacings[i] if i < len(adjusted_spacings) else None
        )

        # Translation is additive, so the positioned bounds are the measured
        # bounds shifted; no re-measurement is needed.
        positioned.append(
            (
                line_index,
                block,
                _LineEntry(
                    line_index=line_index,
                    line_text=x_display_texts[i],
                    bounds=(min_x, min_y + y_offset, max_x, max_y + y_offset),
                    compression_scale=effective_scales[i],
                    line_spacing=reported_spacing,
                    stroke_layers=x_stroke_layers[i],
                    stroke_widths=x_stroke_widths[i],
                    space_slack=space_slack_by_line.get(line_index, 0.0),
                    space_gap=space_gap_by_line.get(line_index, 0.0),
                ),
                x_word_groups[i],
                x_glyph_groups[i],
            )
        )

        # Move down past this line (plus adjusted spacing, except after
        # the last). Baseline mode ignores the running anchor -- its Y comes
        # from the precomputed ``baseline_y`` table.
        if not use_baseline:
            current_y -= relief.heights[i]
            if i < len(adjusted_spacings):
                current_y -= adjusted_spacings[i]

    return positioned


def _render_text_local_with_bounds(
    label: ResolvedLabel,
    *,
    check_glyph_coverage: bool = True,
    band_center_offset: Optional[List[float]] = None,
    line_block_cache: Optional[_LineBlockCache] = None,
) -> Tuple[vp.LineCollection, List[_LineEntry]]:
    """Render text at local coordinates and report per-line bounds.

    Thin wrapper over :func:`_render_positioned_lines` returning the
    combined polyline view (arcs flattened; all lines on one collection)
    plus the per-line bounds records used for collision detection.

    Args:
        label: The resolved label whose ``content`` should be rendered.
        check_glyph_coverage: When True (the default), a TrueType font
            missing a glyph fails the render.
        band_center_offset: Optional list receiving the band-center offset the
            renderer applied (inches); left empty when the label centers by
            ink. Collision detection must subtract the same offset the export
            centering applies, so sweeps that re-render collect it here.
        line_block_cache: Optional first-pass line-block cache shared across
            the renders of one collision-resolution sequence (see
            :data:`_LineBlockCache`).

    Returns:
        A tuple ``(combined_lc, line_entries)`` where ``combined_lc`` holds
        all rendered lines and ``line_entries`` is a list of :class:`_LineEntry`
        records in label-local coordinates (pre-export anchor, block centered
        around y=0). The export pipeline vertically centers the block at
        ``height / 2`` (lowered by the band-center offset when band centering
        is active); collision detection applies that shift itself.
    """
    text_lc = vp.LineCollection()
    line_entries: List[_LineEntry] = []
    for _line_index, positioned_block, entry, _wg, _gg in _render_positioned_lines(
        label,
        check_glyph_coverage=check_glyph_coverage,
        band_center_offset=band_center_offset,
        line_block_cache=line_block_cache,
    ):
        text_lc.extend(positioned_block.to_vpype_polylines())
        line_entries.append(entry)
    return text_lc, line_entries


def _split_block_by_layers(
    positioned_block: TextBlock,
    stroke_layers: Tuple[Tuple[float, str], ...],
    word_groups: Optional[List[Tuple[str, List[int]]]],
    glyph_groups: Tuple[Tuple[int, ...], ...],
    default_layer: Tuple[float, str],
    stroke_widths: Tuple[float, ...] = (),
) -> List[
    Tuple[
        TextBlock,
        Optional[List[Tuple[str, List[int]]]],
        Tuple[Tuple[int, ...], ...],
        Tuple[float, str],
        Tuple[float, ...],
    ]
]:
    """Split one positioned line block into one group per engraving layer.

    A line whose strokes engrave on more than one ``(cutter, color)`` layer --
    a ``<b>`` bold run
    (the bold rung), each ``<scale:N>`` run (its effective-height cutter) and
    each ``<tc:color>`` run (its stroke-color layer) --
    lands on one pen per layer, so the positioned block is partitioned by the
    per-stroke layer array: every distinct layer collects its strokes (in
    stroke order) into one group, and the per-glyph / per-word partitions are
    remapped into that group's index space (a glyph's strokes all share one
    layer, so every group maps wholly into one half; underline strokes own no
    glyph group and ride their group ungrouped).

    Args:
        positioned_block: The line's positioned block.
        stroke_layers: The per-stroke ``(cutter, color)`` layers (see
            :func:`_stroke_layer_map`); strokes sharing a value group together.
        word_groups: Per-word stroke indices (``None`` in line mode).
        glyph_groups: Per-glyph stroke indices.
        default_layer: The layer for any stroke the array does not cover
            (defensive; the map is built over the same block).
        stroke_widths: The per-stroke engraved widths (see
            :func:`_stroke_width_map`); remapped into each group's index
            space. ``()`` (the fast path) keeps every group's array empty.

    Returns:
        One ``(block, words, glyphs, layer, widths)`` tuple per distinct
        layer, in ascending layer order (the pen-map order), each non-empty.
    """
    positions_by_layer: dict[Tuple[float, str], List[int]] = {}
    for index in range(len(positioned_block.strokes)):
        layer = stroke_layers[index] if index < len(stroke_layers) else default_layer
        positions_by_layer.setdefault(layer, []).append(index)

    groups: List[
        Tuple[
            TextBlock,
            Optional[List[Tuple[str, List[int]]]],
            Tuple[Tuple[int, ...], ...],
            Tuple[float, str],
            Tuple[float, ...],
        ]
    ] = []
    for layer in sorted(positions_by_layer):
        positions = positions_by_layer[layer]
        local = {global_index: local_index for local_index, global_index in enumerate(positions)}
        block = TextBlock(strokes=tuple(positioned_block.strokes[i] for i in positions))
        words: Optional[List[Tuple[str, List[int]]]] = None
        if word_groups is not None:
            words = [
                (word_text, [local[i] for i in indices if i in local])
                for word_text, indices in word_groups
            ]
        glyphs = tuple(
            tuple(local[i] for i in group if i in local) for group in glyph_groups if group
        )
        widths = (
            tuple(stroke_widths[i] for i in positions if i < len(stroke_widths))
            if stroke_widths
            else ()
        )
        groups.append((block, words, glyphs, layer, widths))
    return groups


def _render_text_lines_by_pen(
    label: ResolvedLabel,
    pen_map: Optional[dict[tuple[float, str], int]] = None,
    chunk_mode: TextChunkMode = TextChunkMode.LINE,
    *,
    check_glyph_coverage: bool = True,
    descender_fixes: Optional[List[DescenderFix]] = None,
    band_center_offset: Optional[List[float]] = None,
    line_block_cache: Optional[_LineBlockCache] = None,
    tool_pens: Optional[Mapping[ToolPenKey, int]] = None,
) -> Tuple[dict[int, Tuple[TextBlock, ...]], List[_LineEntry], List[TextChunkRecord]]:
    """Render text lines grouped onto per-cutter pen layers.

    Each positioned line's arc-native :class:`TextBlock` is appended to the
    block tuple of its ``(cutter, text_color)`` layer's pen (see
    :func:`plt_optimizer.generate.resolution.build_cutter_pen_map`). Lines
    whose layer is absent from ``pen_map`` (or when no map is supplied)
    fall back to the historical text pen (``SP1``), preserving
    back-compatible single-pen output.

    Args:
        label: The resolved label whose ``content`` should be rendered.
        pen_map: Optional mapping of ``(cutter diameter, text color)`` to
            pen number.
        chunk_mode: Granularity of the returned chunk records (see
            :func:`_render_positioned_lines`).
        check_glyph_coverage: When True (the default), a TrueType font
            missing a glyph fails the render.
        band_center_offset: Optional list receiving the band-center offset the
            renderer applied (inches, render frame) when the label centers by
            baseline-to-capline band; left empty when it centers by ink. The
            authoritative centering step needs the value, so it is collected
            here the same way ``descender_fixes`` is.
        line_block_cache: Optional first-pass line-block cache shared across
            the renders of one collision-resolution sequence (see
            :data:`_LineBlockCache`).

    Returns:
        Tuple of ``(pens, line_entries, chunk_records)`` where ``pens`` maps
        pen number to the tuple of positioned blocks for that pen (only
        non-empty pens included), ``line_entries`` is the same per-line
        bounds record list returned by
        :func:`_render_text_local_with_bounds`, and ``chunk_records`` holds
        one :class:`TextChunkRecord` per chunk (per line in ``LINE`` mode;
        per word plus any ungrouped line in ``WORD`` mode) in label-local
        coordinates for plate-space optimization.

        A line whose strokes engrave on more than one ``(cutter, color)``
        layer (a ``<b>`` bold
        run, a ``<scale:N>`` run, a ``<tc:color>`` run) is split by layer (see
        :func:`_split_block_by_layers`): each layer's strokes land on that
        tool-and-color's pen, each group producing its own chunk records
        (``plate_optimizer`` filters records by ``pen``, so the groups route as
        separate layers for free). A group's chunk bounds fall back to the
        whole line's entry bounds.
    """
    pens: dict[int, List[TextBlock]] = {}
    line_entries: List[_LineEntry] = []
    chunk_records: List[TextChunkRecord] = []
    for line_index, positioned_block, entry, word_groups, glyph_groups in _render_positioned_lines(
        label,
        chunk_mode=chunk_mode,
        check_glyph_coverage=check_glyph_coverage,
        descender_fixes=descender_fixes,
        band_center_offset=band_center_offset,
        line_block_cache=line_block_cache,
    ):
        line_content = label.content[line_index] if 0 <= line_index < len(label.content) else None
        line_entries.append(entry)

        # The line's own (cutter, color) layer: the fallback for a line the
        # per-stroke map does not vary (and the split's default for any
        # stroke the array does not cover).
        single_layer: Tuple[float, str] = (
            (line_content.cutter_diameter, line_content.text_color)
            if line_content is not None
            else (0.0, "none")
        )

        stroke_layers = entry.stroke_layers
        stroke_widths = entry.stroke_widths
        if stroke_layers and len(set(stroke_layers)) > 1:
            halves = _split_block_by_layers(
                positioned_block,
                stroke_layers,
                word_groups,
                glyph_groups,
                single_layer,
                stroke_widths,
            )
        elif stroke_layers:
            # A uniform non-line layer (a <tc:color> span over the whole
            # line): the map is only empty when the line is uniform on its
            # OWN layer, so a single-element array routes the whole block.
            halves = [
                (positioned_block, word_groups, glyph_groups, stroke_layers[0], stroke_widths)
            ]
        else:
            halves = [(positioned_block, word_groups, glyph_groups, single_layer, stroke_widths)]

        for half_block, half_words, half_glyphs, half_layer, half_widths in halves:
            pen = LAYER_TEXT
            if pen_map is not None and line_content is not None:
                pen = pen_map.get(half_layer, LAYER_TEXT)
            # A line that declares its own tool options engraves on the pen
            # allocated for that delta (see build_tool_option_pens), so its
            # strokes reach a PLT file whose header carries them.
            if tool_pens is not None:
                pen = tool_pens.get((label.id, line_index, half_layer), pen)
            pens.setdefault(pen, []).append(half_block)

            if half_words is not None:
                for word_index, (word_text, indices) in enumerate(half_words):
                    if not indices:
                        continue  # blank segment: no strokes to route
                    word_block = TextBlock(strokes=tuple(half_block.strokes[i] for i in indices))
                    word_bounds = word_block.bounds()
                    word_widths = (
                        tuple(half_widths[i] for i in indices)
                        if half_widths and len(half_widths) == len(half_block.strokes)
                        else ()
                    )
                    chunk_records.append(
                        TextChunkRecord(
                            line_index=line_index,
                            word_index=word_index,
                            word_text=word_text,
                            pen=pen,
                            blocks=(word_block,),
                            bounds=word_bounds if word_bounds is not None else entry[2],
                            glyph_groups=_word_local_glyph_groups(half_glyphs, indices),
                            stroke_widths=word_widths,
                        )
                    )
            else:
                chunk_records.append(
                    TextChunkRecord(
                        line_index=line_index,
                        word_index=None,
                        word_text="",
                        pen=pen,
                        blocks=(half_block,),
                        bounds=entry[2],
                        glyph_groups=half_glyphs,
                        stroke_widths=half_widths
                        if len(half_widths) == len(half_block.strokes)
                        else (),
                    )
                )
    return (
        {
            pen: tuple(blocks)
            for pen, blocks in pens.items()
            if any(not b.is_empty() for b in blocks)
        },
        line_entries,
        chunk_records,
    )


def _ellipse_boundary_polygon(
    center_x: float,
    center_y: float,
    width: float,
    height: float,
) -> np.ndarray:
    """Sample a closed ellipse contour in the label-local frame.

    The parametric ellipse ``(cx + a cos t, cy + b sin t)`` is sampled at a
    uniform parameter step bounded by the chord tolerance
    :data:`~plt_optimizer.generate.text_geometry.ARC_FLATTEN_CHORD_TOL_INCHES`
    at the point of maximum curvature (radius ``max(a, b)^2 / min(a, b)``,
    the vertex on the minor axis), so the engraved contour's deviation from
    the true ellipse stays within the same tolerance the arc flattening uses
    everywhere else. The contour is closed (the last vertex repeats the
    first), matching the boundary rectangle's closed loop.

    Args:
        center_x: Ellipse centre X, inches.
        center_y: Ellipse centre Y, inches.
        width: Full ellipse width (2a), inches.
        height: Full ellipse height (2b), inches.

    Returns:
        A closed complex-vertex array of the ellipse contour.
    """
    semi_a = width / 2.0
    semi_b = height / 2.0
    # Radius of curvature at the minor-axis vertex (the ellipse's max).
    radius_of_curvature = max(semi_a, semi_b) ** 2 / min(semi_a, semi_b)
    # Sagitta s = R (1 - cos(dtheta/2)) ~= R dtheta^2 / 8 <= tol.
    step = math.sqrt(8.0 * ARC_FLATTEN_CHORD_TOL_INCHES / radius_of_curvature)
    steps = max(4, math.ceil(2.0 * math.pi / step))
    # An EVEN count puts samples exactly on the four axis vertices, so the
    # contour reaches the enclosing box's extrema exactly -- the rendered
    # bounds then equal the nominal label box, which the packer and the
    # plate-assembly transforms rely on.
    steps += steps % 2
    theta = np.linspace(0.0, 2.0 * math.pi, steps + 1)
    return center_x + semi_a * np.cos(theta) + 1j * (center_y + semi_b * np.sin(theta))


def _superellipse_max_curvature(rx: float, ry: float, exponent: float) -> float:
    """Maximum curvature of a superellipse quadrant, measured numerically.

    The quadrant ``x = rx cos^p t, y = ry sin^p t`` (``p = 2 / exponent``,
    ``t`` in ``[0, pi/2]``) has curvature that vanishes at both axis vertices
    for ``exponent > 2`` and peaks near the middle. The peak is measured on a
    dense sample (a closed form is messy for a general exponent and this runs
    once per label render), so the caller can size the chord-tolerance sample
    step from the true ``1 / kappa_max`` radius.

    Args:
        rx: Patch semi-axis along X, inches (> 0).
        ry: Patch semi-axis along Y, inches (> 0).
        exponent: Superellipse exponent ``n`` (>= 2).

    Returns:
        The maximum curvature (``1 / radius``), in inches ``-1``. ``0.0`` for
        a straight (a fully-degenerate patch).
    """
    power = 2.0 / exponent
    ts = np.linspace(1e-6, math.pi / 2.0 - 1e-6, 256)
    cos_t, sin_t = np.cos(ts), np.sin(ts)
    # x = rx cos^p t; derivatives via the chain rule.
    cp, sp = cos_t ** (power - 1.0), sin_t ** (power - 1.0)
    x1 = -rx * power * cp * sin_t
    y1 = ry * power * sp * cos_t
    x2 = rx * power * ((power - 1.0) * cp * (-sin_t) * sin_t - cos_t**power * cos_t)
    y2 = ry * power * ((power - 1.0) * sp * cos_t * cos_t - sin_t**power * sin_t)
    num = np.abs(x1 * y2 - y1 * x2)
    den = (x1 * x1 + y1 * y1) ** 1.5
    with np.errstate(divide="ignore", invalid="ignore"):
        kappa = np.where(den > 0.0, num / den, 0.0)
    return float(np.max(kappa)) if kappa.size else 0.0


def _superellipse_quad(
    center_x: float,
    center_y: float,
    rx: float,
    ry: float,
    exponent: float,
    sign_x: float,
    sign_y: float,
) -> np.ndarray:
    """Sample one superellipse corner patch in the label-local frame.

    The patch is the quadrant of ``|X / rx| ^ n + |Y / ry| ^ n = 1`` centred
    at ``(center_x, center_y)`` opening toward ``(sign_x, sign_y)``. It is
    sampled from its X-axis vertex (``t = 0``) to its Y-axis vertex
    (``t = pi / 2``) at a uniform parameter step bounded by the shared chord
    tolerance at the patch's maximum curvature, so the engraved corner follows
    the true curve to the same fidelity as every flattened arc. The endpoints
    are exact (``cos ^ p`` and ``sin ^ p`` hit 1 and 0), so the patch meets the
    straight edges at the label box's extrema -- the rendered bounds equal the
    nominal box.

    Args:
        center_x: Patch centre X, inches.
        center_y: Patch centre Y, inches.
        rx: Patch semi-axis along X, inches (> 0).
        ry: Patch semi-axis along Y, inches (> 0).
        exponent: Superellipse exponent ``n`` (>= 2).
        sign_x: +1 to open rightward, -1 leftward.
        sign_y: +1 to open upward, -1 downward.

    Returns:
        The patch's complex vertices, X-vertex first, Y-vertex last.
    """
    power = 2.0 / exponent
    kappa_max = _superellipse_max_curvature(rx, ry, exponent)
    if kappa_max > 0.0:
        # Sagitta s = R dtheta^2 / 8 <= tol with R = 1 / kappa_max.
        step = math.sqrt(8.0 * ARC_FLATTEN_CHORD_TOL_INCHES * kappa_max)
        steps = max(2, math.ceil((math.pi / 2.0) / step))
    else:  # pragma: no cover - a patch always has some curvature
        steps = 2
    t = np.linspace(0.0, math.pi / 2.0, steps + 1)
    xs = center_x + sign_x * rx * np.cos(t) ** power
    ys = center_y + sign_y * ry * np.sin(t) ** power
    return xs + 1j * ys


def _rounded_rect_boundary_polygon(
    width: float,
    height: float,
    corner: RoundedRectCorner,
) -> np.ndarray:
    """Sample a closed rounded-rectangle contour in the label-local frame.

    The contour is the box ``[0, width] x [0, height]`` with each corner
    replaced by a superellipse quadrant (see
    :func:`plt_optimizer.generate.resolution.rounded_rect_corner_params`):
    four straight edges joined by four patches whose curvature vanishes at
    every junction, so the whole boundary has **continuously varying
    curvature** (G2) -- the artifact-free rounding a circular fillet cannot
    produce. The contour is closed (the last vertex repeats the first),
    matching the boundary rectangle's closed loop, and its extrema hit the box
    exactly, so the rendered bounds equal the nominal label box.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).
        corner: The corner parameters.

    Returns:
        A closed complex-vertex array of the rounded-rectangle contour,
        traversed counter-clockwise from the bottom edge's left junction.
    """
    rx, ry, exponent = corner.rx, corner.ry, corner.exponent
    # Patch centres, one per corner. Each patch is sampled X-vertex first,
    # Y-vertex last, opened toward its corner by the sign pair, so:
    #   BL: (0, ry) -> (rx, 0)              BR: (width, ry) -> (width - rx, 0)
    #   TL: (0, height - ry) -> (rx, height)
    #   TR: (width, height - ry) -> (width - rx, height)
    # Traversed counter-clockwise from (rx, 0): BL reversed, TL, TR reversed,
    # BR. Each pair of consecutive patches shares exactly one endpoint on the
    # box's edge, so the polyline through them runs the corner's straight
    # edges exactly (the junctions are single points).
    bl = _superellipse_quad(rx, ry, rx, ry, exponent, -1.0, -1.0)
    br = _superellipse_quad(width - rx, ry, rx, ry, exponent, 1.0, -1.0)
    tr = _superellipse_quad(width - rx, height - ry, rx, ry, exponent, 1.0, 1.0)
    tl = _superellipse_quad(rx, height - ry, rx, ry, exponent, -1.0, 1.0)
    pts = np.concatenate([bl[::-1], tl, tr[::-1], br])
    # Close the loop, matching the boundary rectangle's closed contour.
    return np.concatenate([pts, pts[:1]])


def _lower_ellipse_arc(width: float, height: float) -> Polyline:
    """Sample the lower half of a round label's boundary in the relief frame.

    The descending-character relief measures a glyph against the label's
    bottom border as a virtual "following line" (see :func:`_border_box`).
    The relief's stacked frame centres the block on ``y = 0`` at label
    ``height / 2``, so the boundary's bottom vertex sits at ``-height / 2``
    and its left/right vertices (the ellipse's horizontal-axis extremes) sit
    at ``y = 0``.

    The lower arc is sampled from the left vertex to the right vertex
    (parametric angles 180 -> 360 degrees) at the shared chord tolerance, so
    the rolling-circle measurement sees the true curved boundary.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).

    Returns:
        The lower arc's vertices, left to right, in the stacked frame.
    """
    semi_a = width / 2.0
    semi_b = height / 2.0
    radius_of_curvature = max(semi_a, semi_b) ** 2 / min(semi_a, semi_b)
    step = math.sqrt(8.0 * ARC_FLATTEN_CHORD_TOL_INCHES / radius_of_curvature)
    steps = max(2, math.ceil(math.pi / step))
    # An EVEN count samples the bottom vertex (3pi/2) exactly.
    steps += steps % 2
    theta = np.linspace(math.pi, 2.0 * math.pi, steps + 1)
    xs = semi_a + semi_a * np.cos(theta)
    ys = semi_b * np.sin(theta)
    return tuple((float(x), float(y)) for x, y in zip(xs, ys))


def _lower_rounded_rect_border(
    width: float,
    height: float,
    corner: RoundedRectCorner,
) -> Polyline:
    """Sample the lower boundary of a rounded-rectangle label in the relief frame.

    The :func:`_lower_ellipse_arc` counterpart for a rounded rectangle: the
    bottom border is the bottom edge plus the two lower corner patches, so a
    descender near the label's left/right edge measures against the rising
    curve instead of a flat edge that engraves no material there. The label's
    bottom edge sits at label-local ``y = 0`` (the border is drawn at the
    label edge), which the relief's stacked frame puts at ``-height / 2``.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).
        corner: The corner parameters.

    Returns:
        The lower boundary's vertices, left to right, in the stacked frame.
    """
    rx, ry, exponent = corner.rx, corner.ry, corner.exponent
    # Left to right: the BL patch from (0, ry) to (rx, 0), the implied bottom
    # edge to (width - rx, 0), then the BR patch up to (width, ry).
    bl = _superellipse_quad(rx, ry, rx, ry, exponent, -1.0, -1.0)
    br = _superellipse_quad(width - rx, ry, rx, ry, exponent, 1.0, -1.0)
    pts = np.concatenate([bl, br[::-1]])
    return tuple((float(z.real), float(z.imag) - height / 2.0) for z in pts)


def _render_boundary_local(label: ResolvedLabel) -> vp.LineCollection:
    """Render the label boundary at local coordinates.

    ``type: rect`` (the default) emits the historical ``width`` x ``height``
    rectangle at the label edge, bit-identical. ``type: round`` (and the
    fully-rounded rounded-rectangle limit) emits the inscribed **ellipse**
    (semi-axes ``width / 2`` and ``height / 2``, centred at
    ``(width / 2, height / 2)``) as a closed polygon sampled at the shared arc
    chord tolerance, so the engraved boundary follows the round label's shape
    to the same fidelity as every flattened arc. A partially-rounded
    rectangular label emits the G2 superellipse-corner contour (see
    :func:`_rounded_rect_boundary_polygon`).

    Args:
        label: The resolved label whose boundary should be drawn.

    Returns:
        A LineCollection holding the boundary contour (empty for a
        degenerate label).
    """
    lc = vp.LineCollection()
    if uses_ellipse_boundary(label):
        if label.width <= 0.0 or label.height <= 0.0:
            return lc
        lc.append(
            _ellipse_boundary_polygon(
                label.width / 2.0, label.height / 2.0, label.width, label.height
            )
        )
        return lc

    rounded_corner = rounded_rect_corner(label)
    if rounded_corner is not None:
        lc.append(_rounded_rect_boundary_polygon(label.width, label.height, rounded_corner))
        return lc

    rect_array = vp.rect(0, 0, label.width, label.height)
    # vp.rect() returns a numpy array of complex coordinates, need to convert to LineCollection
    if isinstance(rect_array, np.ndarray) and rect_array.size > 0:  # pyright: ignore[reportUnnecessaryIsInstance]
        lc.append(rect_array)
    return lc


def _append_fitted_chain(segments: List[TextSegment], chain: Sequence[FittedSegment]) -> None:
    """Append one fitted chain to a running segment list (tip-to-tail)."""
    for piece in chain:
        if piece.center is None:
            segments.append(LineSeg(piece.start, piece.end))
        else:
            segments.append(ArcSeg(piece.start, piece.center, piece.sweep_deg))


def _ellipse_boundary_strokes(width: float, height: float) -> Optional[Tuple[Stroke, ...]]:
    """Build the ellipse border as four closed arc-native quadrant strokes.

    The contour is the four quadrant spans (``t0`` = 0/90/180/270, sweep 90)
    of the parametric ellipse ``P(t) = c + (a cos t, b sin t)``, each refit
    with the tangent-continuous circular chain of
    :func:`plt_optimizer.generate.arc_fit.fit_ellipse_arc` at the shared
    :data:`~plt_optimizer.generate.arc_fit.ARC_FIT_DEV_TOL_INCHES` (the
    border cap is :data:`~plt_optimizer.generate.arc_fit.BORDER_ARC_FIT_MAX_ARCS`).
    Each quadrant is its own PU-led stroke, so every axis vertex is an
    explicit integer plotter coordinate (a PU), not only a derived arc end:
    the closed contour reaches the enclosing box's extrema exactly and
    :func:`extract_bounds_from_plt` measures the nominal box -- the packer
    and the plate transforms depend on that.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).

    Returns:
        The four quadrant strokes, or ``None`` when a fit declines (an
        extreme aspect ratio) -- the caller falls back to the polygon.
    """
    semi_a = width / 2.0
    semi_b = height / 2.0
    center = complex(semi_a, semi_b)
    strokes: List[Stroke] = []
    for t0_deg in (0.0, 90.0, 180.0, 270.0):
        arc = EllipseArc(
            c=center,
            u=semi_a + 0.0j,
            v=0.0 + semi_b * 1.0j,
            t0_deg=t0_deg,
            sweep_deg=90.0,
        )
        chain = fit_ellipse_arc(
            arc, tol_inches=ARC_FIT_DEV_TOL_INCHES, max_arcs=BORDER_ARC_FIT_MAX_ARCS
        )
        if chain is None:
            return None
        segments: List[TextSegment] = []
        _append_fitted_chain(segments, chain)
        strokes.append(Stroke(pen_up=segments[0].start, segments=tuple(segments)))
    return tuple(strokes)


def _rounded_rect_boundary_stroke(
    width: float,
    height: float,
    corner: RoundedRectCorner,
) -> Optional[Stroke]:
    """Build the rounded-rectangle border as one closed arc-native stroke.

    The same CCW contour as :func:`_rounded_rect_boundary_polygon` (from the
    bottom edge's left junction): four straight edges joined by four
    superellipse corner patches, each patch refit with the trim-to-line
    circular chain of
    :func:`plt_optimizer.generate.arc_fit.fit_superellipse_arc` (the flat
    vertex caps merge into the straight edges as one ``PD`` run). Patch
    endpoints are the exact axis vertices, so the contour reaches the box's
    extrema and closes tip-to-tail.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).
        corner: The corner parameters.

    Returns:
        The closed stroke, or ``None`` when a patch's fit declines -- the
        caller falls back to the polygon.
    """
    rx, ry, exponent = corner.rx, corner.ry, corner.exponent
    w, h = width, height
    # (straight edge start -> end) paired with (patch centre, sx, sy, t0, sweep)
    # in CCW traversal order from (rx, 0).
    legs = (
        ((complex(rx, 0.0), complex(w - rx, 0.0)), (complex(w - rx, ry), 1.0, -1.0, 90.0, -90.0)),
        ((complex(w, ry), complex(w, h - ry)), (complex(w - rx, h - ry), 1.0, 1.0, 0.0, 90.0)),
        ((complex(w - rx, h), complex(rx, h)), (complex(rx, h - ry), -1.0, 1.0, 90.0, -90.0)),
        ((complex(0.0, h - ry), complex(0.0, ry)), (complex(rx, ry), -1.0, -1.0, 0.0, 90.0)),
    )
    segments: List[TextSegment] = []
    for (edge_start, edge_end), (patch_c, sx, sy, t0_deg, sweep_deg) in legs:
        if abs(edge_end - edge_start) > 0.0:
            segments.append(LineSeg(edge_start, edge_end))
        patch = SuperellipseArc(
            c=patch_c,
            rx=rx,
            ry=ry,
            exponent=exponent,
            sx=sx,
            sy=sy,
            t0_deg=t0_deg,
            sweep_deg=sweep_deg,
        )
        chain = fit_superellipse_arc(
            patch, tol_inches=ARC_FIT_DEV_TOL_INCHES, max_arcs=BORDER_ARC_FIT_MAX_ARCS
        )
        if chain is None:
            return None
        _append_fitted_chain(segments, chain)
    return Stroke(pen_up=segments[0].start, segments=tuple(segments))


def _render_boundary_hpgl(label: ResolvedLabel) -> str:
    """Render label boundary as native HPGL (arc-native curves, polyline rect).

    The rectangle emits the historical single continuous polyline
    (``PU{x1},{y1};PD{x2},{y2};...;PD{x1},{y1}``): four corners, bit-identical.

    The ellipse (``type: round`` / the fully-rounded limit) and the
    rounded-rectangle contour emit as native ``AA`` arc chains -- the same
    refit the non-uniform glyph transforms use
    (:mod:`plt_optimizer.generate.arc_fit`) -- so the engraved border keeps
    circular-arc commands instead of ~300-500 chord vertices (a 4x2in ellipse:
    40 ``AA`` arcs at the shared 0.0002in deviation tolerance, a circle: 4
    exact quarter arcs). Each contour is one closed pen-up-led stroke
    (``PU``/``PD``/``AA`` via :meth:`TextBlock`-style emission), which the
    parser creates as a SINGLE StrokePath preserving the closed loop, exactly
    like the polyline path avoids vpype's fragmentation.

    When a fit declines (an extreme aspect ratio the arc chain cap cannot
    resolve), the border falls back to the polygonized contour and the
    fallback is logged -- never silent.

    Args:
        label: The resolved label whose boundary should be emitted.

    Returns:
        HPGL command string (without the ``SP`` wrapper), or an empty string
        when the label has a degenerate size. Coordinates are in plotter units
        (``HPGL_UNITS_PER_INCH`` units = 1 inch).
    """
    if label.width <= 0.0 or label.height <= 0.0:
        return ""

    # Arc-native curves: the ellipse quadrants and the rounded-rect corner
    # patches refit with tangent-continuous circular arcs.
    if uses_ellipse_boundary(label):
        strokes = _ellipse_boundary_strokes(label.width, label.height)
        if strokes is not None:
            return ";".join(stroke.to_hpgl() for stroke in strokes)
        logger.warning(
            "Ellipse border %gx%gin declined the arc refit (max %d arcs/quadrant at "
            "%gin deviation); engraving the polygonized contour.",
            label.width,
            label.height,
            BORDER_ARC_FIT_MAX_ARCS,
            ARC_FIT_DEV_TOL_INCHES,
        )
        # For ellipses: generate the polygon directly, bypassing vpype LineCollection
        polygon_points = _ellipse_boundary_polygon(
            label.width / 2.0, label.height / 2.0, label.width, label.height
        )
    elif (rounded_corner := rounded_rect_corner(label)) is not None:
        stroke = _rounded_rect_boundary_stroke(label.width, label.height, rounded_corner)
        if stroke is not None:
            return stroke.to_hpgl()
        logger.warning(
            "Rounded-rect border %gx%gin (fraction %g) declined the arc refit "
            "(max %d arcs/patch at %gin deviation); engraving the polygonized contour.",
            label.width,
            label.height,
            label.rounded_rectangle_fraction,
            BORDER_ARC_FIT_MAX_ARCS,
            ARC_FIT_DEV_TOL_INCHES,
        )
        # Rounded rectangle: the G2 superellipse-corner contour, same
        # continuous-polyline emission as the ellipse.
        polygon_points = _rounded_rect_boundary_polygon(label.width, label.height, rounded_corner)
    else:
        # For rectangles: generate the four corners
        polygon_points = np.array(
            [
                0 + 0j,  # bottom-left
                label.width + 0j,  # bottom-right
                label.width + label.height * 1j,  # top-right
                0 + label.height * 1j,  # top-left
                0 + 0j,  # back to bottom-left (close the rectangle)
            ],
            dtype=np.complex128,
        )

    if len(polygon_points) == 0:
        return ""

    # Convert from inches to plotter units
    commands: List[str] = []
    points = []
    for point in polygon_points:
        x_plotter = inches_to_units(point.real)
        y_plotter = inches_to_units(point.imag)
        points.append((x_plotter, y_plotter))

    # Emit as single continuous polyline: PU to first point, then PD for rest
    x, y = points[0]
    commands.append(f"PU{x},{y}")

    # Emit all remaining points as consecutive PD coordinates in one command
    if len(points) > 1:
        pd_coords = ",".join(f"{px},{py}" for px, py in points[1:])
        commands.append(f"PD{pd_coords}")

    result = ";".join(commands)
    return result
