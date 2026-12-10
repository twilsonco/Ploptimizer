"""Layout engine for packing ResolvedLabel objects onto physical plates.

This module takes the flat list of ``ResolvedLabel`` objects produced by
the resolution engine and maps them to physical ``(x, y)`` coordinates on
specific plates using the ``rectpack`` library.

The engine supports two modes:
- **Constrained mode**: User-specified plates (scrap material).
- **Unbounded mode**: Auto-allocates default 24x16 sheets until all
  labels fit.

Each ``ResolvedLabel`` with ``count > 1`` is unrolled into individual
rectangles so the bin packer can place every physical instance.

Example:
    >>> from plt_optimizer.generate.resolution import resolve_job_spec
    >>> from plt_optimizer.generate.packing.layout import generate_layout
    >>> job = parse_yaml("tests_deps/sample_spec.yaml")
    >>> labels = resolve_job_spec(job)
    >>> plates = generate_layout(labels, job.plates)
    >>> print(plates[0].labels[0].x, plates[0].labels[0].y)
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import math
import re
from dataclasses import dataclass, field, replace
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    cast,
)

import rectpack

from plt_optimizer.generate.collision.detection import assert_no_collisions
from plt_optimizer.generate.label_renderer import (
    RenderedLabel,
    render_label_to_plt,
)
from plt_optimizer.generate.packing.ellipse_packer import ScrapDirection as ScrapDirectionValue
from plt_optimizer.generate.resolution import ResolvedLabel
from plt_optimizer.generate.schema import (
    DEFAULT_LAYOUT_MODE,
    DEFAULT_PACKING_BANDS,
    DEFAULT_PACKING_PRIORITY,
    DEFAULT_ROTATION_ARMS,
    DEFAULT_TAIL_ARMS,
    PACKING_BAND_FIELDS_BY_TERM,
    LabelShape,
    LayoutMode,
    PackingTerm,
    PlateSpec,
    is_simple_layout,
    material_key,
)
from plt_optimizer.generate.tool_options import (
    ToolOptionBlock,
    ToolOptionKey,
    ToolPenKey,
    merge_tool_option_blocks,
    normalize_tool_options,
    tool_options_key,
)

logger = logging.getLogger(__name__)

# --------------------------------------------------------------- ranking policy


@dataclass(frozen=True)
class PackingPolicy:
    """The ranking policy one packing pass uses: term order plus per-term slack.

    Built from the job/plate ``packing_priority`` and ``<term>_band`` fields (the
    schema cascades them onto every plate, so one pass has exactly one policy --
    see :func:`_group_packing_policy`). Frozen and hashable: a pool of plates
    compares policies by equality to prove one pass has one policy, so the slack
    is carried as a sorted tuple of pairs (a mapping is unhashable).

    Attributes:
        priority: The measures to rank plans by, most important first. A term
            left out of the list never decides anything.
        bands: Per-term slack as ``(term, band)`` pairs. Plans whose difference on
            a term fits inside one band tie and the decision falls through to the
            next term; ``0.0`` compares exactly (at float resolution, not zero).
        rotation_arms: How many sizes of the rotation-arm ladder the ensemble tries
            (see :func:`_rotation_arm_subsets`): ``0`` disables selective rotation,
            ``4`` tries arms of 1, 2, 3 and 5 labels. The ensemble's rotation
            candidates otherwise come in two shapes -- every label upright, or every
            label free to turn -- so a job where standing the two widest labels up
            lets all the rest stay upright has no candidate to express it. An arm
            pre-rotates the largest labels and re-runs the sweep, and every arm
            competes against the same incumbent, so arms can only ever ADD a plan.
            Each arm costs one extra ensemble sweep, so this trades packing time for
            packing quality.
        packing_tail_arms: How far the *tail-plate* rotation search goes (see
            :func:`_tail_rotation_arm_subsets`): ``0`` off, ``1`` adds every single
            label among the tail's 19 largest, ``2`` (the default) also adds every
            pair of its 12 largest. The rotation arm stands up a PREFIX of the
            area-sorted order, so it cannot express "stand up the two widest labels
            and leave the bigger ones flat" -- the shape a tail plate with one wide
            label in it needs. Measured on the 62-spec corpus: 28 specs accept such
            a plan, 80 rotated labels disappear on 26 of them, at about 1.5x the
            packing time of the tail group.
    """

    priority: Tuple[PackingTerm, ...] = DEFAULT_PACKING_PRIORITY
    bands: Tuple[Tuple[PackingTerm, float], ...] = tuple(
        sorted((term, float(band)) for term, band in DEFAULT_PACKING_BANDS.items())
    )
    rotation_arms: int = DEFAULT_ROTATION_ARMS
    packing_tail_arms: int = DEFAULT_TAIL_ARMS

    def band_of(self, term: PackingTerm) -> float:
        """The slack this policy allows on ``term`` (0.0 when it declares none)."""
        for named, band in self.bands:
            if named is term:
                return band
        return 0.0

    @property
    def saturates(self) -> bool:
        """Whether plans are ranked by the per-plate fill vector (whole sheets).

        True when ``plate_fill`` is in the priority list: saturating plate 1 is
        then a ranking goal, and the matching flush grid competes as a plan.
        """
        return PackingTerm.PLATE_FILL in self.priority


# Resolution floors of the band quantizer: the granularity a band of 0.0 compares
# at. Square-inch terms match the historical ``round(x, 4)``, ratio terms the
# historical ``round(x, 6)``, rotations are whole labels.
_AREA_RESOLUTION: float = 1e-4
_RATIO_RESOLUTION: float = 1e-6

#: The plan the current ranking scope bands its terms against -- the first plan
#: measured for the group (see :func:`_plan_rank_key`).
_PLAN_REFERENCE: Optional[_PlanMetrics] = None


def reset_plan_reference() -> None:
    """Start a new ranking scope: the next plan measured becomes the anchor.

    Call at the top of each group's candidate sweep so every plan of a group is
    banded against the same plan and plans of different groups never anchor each
    other (packing is single-threaded and one group's sweep never interleaves
    with another's).
    """
    global _PLAN_REFERENCE  # noqa: PLW0603 - scope anchor, reset per group.
    _PLAN_REFERENCE = None


def _band_reference(metrics: _PlanMetrics) -> _PlanMetrics:
    """The plan ``metrics`` bands against, adopting it when the scope is empty."""
    global _PLAN_REFERENCE  # noqa: PLW0603 - the scope's first plan becomes the anchor.
    if _PLAN_REFERENCE is None:
        _PLAN_REFERENCE = metrics
    return _PLAN_REFERENCE


def _truncate(ratio: float) -> float:
    """Round toward zero: a difference BELOW one band ties, a whole band separates.

    Worth stating, because the natural gloss on "slack a preference must fit
    inside to tie" is the opposite (a difference of exactly one band ties), and on
    an integer term the two readings invert the term's meaning: with the inclusive
    reading ``rotations_band: 1.0`` absorbs a single rotation, so a plan that ties
    on every measure above it wins by ROTATING -- the reverse of "keep labels
    upright when the packing is equally good". The suite pins this reading from
    both sides of a near-tie (``tests/test_layout.py::TestFillOrderRotation
    ::test_lone_label_turns_only_for_a_fill_gain_over_one_band`` wants one rotation
    to lose a tie; ``tests/test_layout_ink_containment.py`` wants one to win one),
    so the boundary is a settled shop decision, not an implementation detail.
    Widening a band still only absorbs differences -- quantization is monotone.
    """
    return math.floor(ratio) if ratio >= 0.0 else math.ceil(ratio)


#: One policy built from the schema defaults, used as the argument default so
#: callers can omit it (the dataclass is frozen, so sharing it is safe).
DEFAULT_PACKING_POLICY = PackingPolicy()


def _term_reading(
    term: PackingTerm, metrics: _PlanMetrics, plate_area: float
) -> Optional[Tuple[float, float, float, bool]]:
    """Read one ranking term off a plan, ready for band quantization.

    A ratio term's band is already a fraction of that axis, so its scale is 1: a
    band of 0.1 absorbs a tenth of the fill axis whatever the plate size (the
    plate's own extents ride on the metrics for reports, not for scaling).

    Args:
        term: The vocabulary term to read.
        metrics: The plan's measured metrics.
        plate_area: One plate's area -- the scale of the area terms.

    Returns:
        ``(value, band_scale, resolution, want_long)``, where ``value`` is
        oriented so smaller is better (a span term the shop wants LONGER arrives
        negated), ``band_scale`` is what one band of this term is worth in the
        value's own units (one plate's area for an area term, one unit for a ratio
        term, one label for the rotation count), ``resolution`` is the floor an
        exact comparison uses, and ``want_long`` records which way the shop reads
        the term, for reports. ``None`` when the plan cannot measure the term at
        all.
    """
    if term is PackingTerm.MATERIAL:
        return metrics.sheet_area, plate_area, _AREA_RESOLUTION, False
    if term is PackingTerm.HEAD_FILL:
        # The greedy counterpart of PLATE_FILL: plate 1, not the least-filled
        # plate. Reading ``fill_ratios[0]`` is what makes "fill the head sheet to
        # the brim, then spill" rankable at all -- the min below scores spreading
        # labels onto the emptiest plate best, which is the opposite objective.
        if not metrics.fill_ratios:
            return None
        return -metrics.fill_ratios[0], 1.0, _RATIO_RESOLUTION, True
    if term is PackingTerm.HEAD_COVERAGE:
        if not metrics.area_fills:
            return None
        return -metrics.area_fills[0], 1.0, _RATIO_RESOLUTION, True
    if term is PackingTerm.PLATE_FILL:
        if not metrics.fill_ratios:
            return None
        return -min(metrics.fill_ratios), 1.0, _RATIO_RESOLUTION, True
    if term is PackingTerm.COVERAGE:
        if not metrics.area_fills:
            return None
        return -min(metrics.area_fills), 1.0, _RATIO_RESOLUTION, True
    if term is PackingTerm.FILL_AXIS:
        return -metrics.fill_axis, 1.0, _RATIO_RESOLUTION, True
    if term is PackingTerm.CROSS_AXIS:
        return metrics.cross_axis, 1.0, _RATIO_RESOLUTION, False
    if term is PackingTerm.INK_BBOX:
        return metrics.bbox_area, plate_area, _AREA_RESOLUTION, False
    return float(metrics.rotations), 1.0, 1.0, False


def _plan_rank_key(
    metrics: _PlanMetrics,
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    reference: Optional[_PlanMetrics] = None,
) -> Tuple[Any, ...]:
    """Build the ranking key of a complete layout plan under ``policy``.

    The priority list decides in order and each term is quantized to its own
    band: two plans whose difference on a term fits inside one band tie, and the
    next term decides. That is what makes a preference cheap. Under an exact
    comparison a plan that squeezes a few extra tenths out of the fill axis
    outranks one that is inches shorter across the plate -- six 3x1 labels on a
    24x16 sheet, a rotated plan filling the width to 24.00" beat a flush two-row
    plan at 23.20" and paid 4" of plate height plus six rotations for the 3.3 %.
    With the default bands both plans are "full", so the cross-axis extent, the
    ink box and the rotation count decide -- and a plan a real label row short is
    still separated, because a row is wider than a band.

    A band is measured from ``reference``, the group's reference plan: a
    difference of less than one band lands in band ``0.0`` for both plans.
    Quantizing each plan on its own against an absolute grid would not do that --
    on a real job's plate 2 a 0.136 coverage difference landed in bands 2 and 3,
    so nothing below the term ever got to speak. Measuring from one anchor keeps
    the mapping monotone, so a band can only absorb a shipped difference, never
    invert one. With no reference the terms fall back to the absolute grid.

    Behind the banded prefix sits an exact tail (the plate fill vector, the plate
    coverage vector, the two axis ratios, the ink box), so a plan that ties on
    every declared term is still ordered deterministically and identically-ranked
    layouts keep producing byte-identical output.

    Args:
        metrics: The plan's measured metrics.
        policy: Term order and per-term slack to rank by.
        reference: Plan the bands are measured from -- the group's first plan, from
            :func:`_band_reference`. ``None`` compares on an absolute grid.

    Returns:
        The lexicographically comparable ranking tuple (smaller is better).
    """
    plates = len(metrics.fill_ratios)
    plate_area = metrics.sheet_area / plates if plates else 0.0
    prefix: List[int] = []
    for term in policy.priority:
        reading = _term_reading(term, metrics, plate_area)
        if reading is None:
            continue
        value, band_scale, resolution, want_long = reading
        step = band_scale * policy.band_of(term)
        if step <= 0.0:
            # No band: compare exactly, at the term's resolution floor.
            prefix.append(int(value / resolution) if value >= 0 else -int(-value / resolution))
            continue
        anchor = 0.0
        if reference is not None:
            ref_reading = _term_reading(term, reference, plate_area)
            if ref_reading is not None:
                anchor = ref_reading[0]
        # ``value`` is already oriented so smaller is better (a span term the
        # shop wants longer arrives negated), so the banded step count away from
        # the anchor is monotone in badness for every term.
        prefix.append(int(_truncate((value - anchor) / step)))
    tail = (
        tuple(-round(fill, 6) for fill in metrics.fill_ratios),
        tuple(-round(area, 6) for area in metrics.area_fills),
        -round(metrics.fill_axis, 6),
        round(metrics.cross_axis, 6),
        round(metrics.bbox_area, 4),
    )
    return (tuple(prefix), tail)


# ---------------------------------------------------------------------------
# Default plate dimensions for unbounded mode
# ---------------------------------------------------------------------------
DEFAULT_PLATE_WIDTH: float = 24.0
DEFAULT_PLATE_HEIGHT: float = 16.0

# Air kept between neighbouring labels on a plate (``JobSpec.label_spacing``,
# inches). 0.0 is the historical behaviour: labels pack edge to edge.
DEFAULT_LABEL_SPACING: float = 0.0

# Inter-label kerf used by the round (ellipse) packing pipeline when the
# labels carry no boundary/hole cutter information (see
# :func:`_round_clearance`). Matches the ellipse packer's default.
DEFAULT_ROUND_CLEARANCE_IN: float = 0.0625


# ---------------------------------------------------------------------------
# Output dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PackedLabel:
    """A label placed at a specific physical location on a plate.

    Attributes:
        label_id: Unique identifier for this physical instance
            (e.g., ``"pump_warn_01_0"``).
        x: X-coordinate of the label's bottom-left corner in inches.
        y: Y-coordinate of the label's bottom-left corner in inches.
        width: Final width in inches (after any rotation).
        height: Final height in inches (after any rotation).
        rotated: True if the label was rotated 90 degrees (clockwise at
            plate assembly) by the packer.
        source_label: Reference to the original ResolvedLabel for
            vector generation.
    """

    label_id: str
    x: float
    y: float
    width: float
    height: float
    rotated: bool
    source_label: ResolvedLabel


@dataclass
class PackedPlate:
    """A physical plate containing zero or more packed labels.

    ``width``/``height`` describe the *usable* area (what the packer
    received); ``left_clearance``/``top_clearance`` are the unused material
    strips along the plate's left and top edges that shift the packed
    placement within the material. In the emitted plate frame (origin at
    the material's top-left, +y downward -- the HPGL device convention),
    the usable area spans ``[left_clearance, left_clearance + width]``
    horizontally and ``[top_clearance, top_clearance + height]``
    vertically, so the material's right edge always sits at
    ``left_clearance + width`` and its bottom edge at
    ``top_clearance + height``.

    Attributes:
        plate_id: Unique identifier for this plate.
        width: Usable plate width in inches.
        height: Usable plate height in inches.
        left_clearance: Unused material width along the left edge in
            inches (see :attr:`PlateSpec.left_clearance`). Defaults to 0.0.
        top_clearance: Unused material height along the top edge in
            inches (see :attr:`PlateSpec.top_clearance`). Defaults to 0.0.
        material: Stock material name this plate is cut from (see
            :attr:`PlateSpec.material`). Labels are partitioned by
            material at packing time, so a plate carries at most one
            material (``None`` = unset/material-agnostic). Defaults to
            ``None``.
        tool_options: Tool options (HPGL header commands) engraved on this
            plate, normalized to per-cutter-class form (see
            :attr:`PlateSpec.tool_options` and
            :attr:`ResolvedLabel.tool_options`). Labels are partitioned by
            their declared block the same way they are by material, so a
            plate carries exactly one set of header commands (``None`` /
            ``{}`` = the job baseline, no per-plate deviation). Defaults to
            ``None``.
        labels: List of labels placed on this plate.
    """

    plate_id: str
    width: float
    height: float
    left_clearance: float = 0.0
    top_clearance: float = 0.0
    material: Optional[str] = None
    tool_options: Optional[ToolOptionBlock] = None
    labels: list[PackedLabel] = field(default_factory=list)


class LayoutFitError(Exception):
    """Raised when constrained plates cannot fit all requested labels."""


# ---------------------------------------------------------------------------
# Packer configuration
# ---------------------------------------------------------------------------
# Candidate (algorithm, sort) packing configurations tried by the layout engine.
# Each heuristic has different strengths; no single one dominates on all inputs
# (e.g. ``MaxRectsBssf`` leaves narrow labels stranded in some orderings while
# Guillotine variants pack them tightly). We run several and select the result
# with the smallest total plate footprint so packing quality never regresses.
#
# The list is deliberately wide. Every candidate is ranked by the same key
# (:func:`_plan_rank_key`), so adding a candidate can only ever produce a layout
# that ranks equal or better -- the cost is time, never quality. The layouts a
# narrow list cannot reach are exactly the ones that need no label rotation: on
# the shop specs the widened pool takes 107-133 rotated labels down to 0-2 at
# equal plate count and equal-or-smaller material (docs/plans/packing-quality.md).
# Measured cost is ~2 s per 200-label plate group, against minutes of rendering.
PACK_CONFIGS: Tuple[Tuple[type[Any], Callable[..., Any]], ...] = (
    (rectpack.MaxRectsBssf, rectpack.SORT_AREA),
    (rectpack.MaxRectsBssf, rectpack.SORT_NONE),
    (rectpack.MaxRectsBssf, rectpack.SORT_DIFF),
    (rectpack.MaxRectsBaf, rectpack.SORT_AREA),
    (rectpack.MaxRectsBlsf, rectpack.SORT_AREA),
    (rectpack.GuillotineBlsfLas, rectpack.SORT_NONE),
    (rectpack.GuillotineBlsfLas, rectpack.SORT_AREA),
    (rectpack.GuillotineBafLas, rectpack.SORT_NONE),
    (rectpack.GuillotineBafLas, rectpack.SORT_AREA),
    (rectpack.SkylineBl, rectpack.SORT_NONE),
    (rectpack.SkylineBl, rectpack.SORT_AREA),
)

# Candidate configurations for ``layout: columns`` (column-major fill).
#
# Column-major packing runs in a transposed frame (rectangles and bins
# swapped, placements mapped back). The algorithms in :data:`PACK_CONFIGS`
# fill the *plate's long axis* first regardless of the frame (verified
# empirically: transposing a Guillotine/MaxRects run leaves the real-space
# fill order unchanged), so the transposed frame is instead paired with
# ``SkylineBl``, whose bottom-row fitness always fills the packer's X axis
# first -- the real plate height -- before extending rightward. (Other
# skyline fitnesses were rejected: e.g. ``SkylineMwf`` stacks upward to
# minimize waste, which un-transposes back to row-major fill.)
#
# The widening applies here too, stayed inside ``SkylineBl`` for the reason just
# given (a transposed Guillotine/MaxRects run re-produces the row-major fill, so
# it costs time and adds no layout): the sort orders are what change the packing,
# and a column job gains its upright layouts from them.
PACK_CONFIGS_COLUMNS: Tuple[Tuple[type[Any], Callable[..., Any]], ...] = (
    (rectpack.SkylineBl, rectpack.SORT_NONE),
    (rectpack.SkylineBl, rectpack.SORT_AREA),
    (rectpack.SkylineBl, rectpack.SORT_DIFF),
    (rectpack.SkylineBl, rectpack.SORT_SSIDE),
)

#: Arm sizes tried by selective rotation, ascending (see
#: :func:`_rotation_arm_subsets`). The count of entries used is the policy's
#: `rotation_arms`, so ``rotation_arms: 4`` tries 1, 2, 3 and 5.
ROTATION_ARM_LADDER: Tuple[int, ...] = (1, 2, 3, 5, 8, 13, 21, 34)

#: Groups larger than this skip the arms: an arm re-runs the whole ensemble, and
#: on a group this big the ensemble is already finding room for hundreds of
#: labels, so the extra sweeps buy little.
_ROTATION_ARM_MAX_RECTS: int = 400

#: How many of a tail's largest labels each single-label arm runs on.
TAIL_SINGLES_TOP_K: int = 19

#: Pairs are drawn from a tail's K largest labels (quadratic in K, so this caps
#: the ensemble at K * (K - 1) / 2 pairs). Measured: K = 12 reaches every win the
#: uncapped search found, and it mirrors the ranking production already uses to
#: choose which labels an arm stands up.
TAIL_PAIRS_TOP_K: int = 12


def _rank_by_area(rectangles_with_rid: Sequence[_RectEntry]) -> List[_RectEntry]:
    """Order a group's rectangles largest-first, deterministically.

    Ties break on label id so the order never depends on dictionary order.

    Args:
        rectangles_with_rid: The group's rectangles, in real space.

    Returns:
        The same entries, sorted by descending area.
    """
    return sorted(
        rectangles_with_rid,
        key=lambda entry: (-entry[0] * entry[1], str(entry[2][0])),
    )


def _tail_rotation_arm_subsets(
    rectangles_with_rid: Sequence[_RectEntry],
    count: int,
) -> List[FrozenSet[str]]:
    """Which labels to stand up on a tail plate: the shipped arm's prefix, then pairs.

    The rotation arm pre-rotates a PREFIX of the area-sorted order, so it cannot
    express "stand up the two widest labels and leave the rest flat" when a
    bigger label belongs flat on the plate -- the layout the shop asks for on a
    tail plate with one wide label in it. This search supplies those plans, and it
    is deliberately bounded:

    * ``count`` >= 1 adds every SINGLE label among the :data:`TAIL_SINGLES_TOP_K`
      largest.
    * ``count`` >= 2 adds every PAIR of the :data:`TAIL_PAIRS_TOP_K` largest
      (quadratic in K, not in the tail, which is what makes a whole-plate search
      affordable).

    Subsets of the whole group are skipped -- turning everything is the shipped
    all-rotated candidate. Like every other arm these compete against the same
    incumbent under the same policy, so they can only ADD a plan.

    Args:
        rectangles_with_rid: The group's rectangles, in real space.
        count: ``0`` disables the search (returns nothing); ``1`` adds singles;
            ``2`` adds singles and pairs.

    Returns:
        One id set per candidate, empty set first. Empty when ``count`` is 0.
    """
    if count <= 0:
        return []
    ranked = _rank_by_area(rectangles_with_rid)
    ids = [str(entry[2][0]) for entry in ranked]
    subsets: List[FrozenSet[str]] = [frozenset()]
    seen: Set[FrozenSet[str]] = {frozenset()}

    def add(subset: FrozenSet[str]) -> None:
        if len(subset) >= len(ids) or subset in seen:
            return
        seen.add(subset)
        subsets.append(subset)

    for rid in ids[:TAIL_SINGLES_TOP_K]:
        add(frozenset({rid}))
    if count >= 2:
        for first, second in itertools.combinations(ids[:TAIL_PAIRS_TOP_K], 2):
            add(frozenset({first, second}))
    return subsets


def _rotation_arm_subsets(
    rectangles_with_rid: Sequence[_RectEntry],
    count: int,
) -> list[frozenset[str]]:
    """Which labels to pre-rotate, largest first, one set per arm.

    Labels are ranked by area (ties by label id, so the choice never depends on
    dictionary order) and each arm takes a prefix of that order. A prefix that
    covers the whole group is skipped -- turning *everything* is the shipped
    all-rotated candidate the ensemble already runs.

    Args:
        rectangles_with_rid: The group's rectangles, in real space.
        count: How many arm sizes to take off :data:`ROTATION_ARM_LADDER`.

    Returns:
        One id set per arm, empty set first (the unmodified group). Empty when
        ``count`` is 0.
    """
    if count <= 0:
        return []
    if len(rectangles_with_rid) > _ROTATION_ARM_MAX_RECTS:
        return []
    ranked = _rank_by_area(rectangles_with_rid)
    subsets: list[frozenset[str]] = [frozenset()]
    seen: set[frozenset[str]] = {frozenset()}
    for size in ROTATION_ARM_LADDER[:count]:
        if size <= 0 or size >= len(ranked):
            continue
        subset = frozenset(str(entry[2][0]) for entry in ranked[:size])
        if subset in seen:
            continue
        seen.add(subset)
        subsets.append(subset)
    return subsets


def _pre_rotate(
    entries: Sequence[tuple[float, float, Any]],
    arm: frozenset[str],
) -> list[tuple[float, float, Any]]:
    """Swap the dimensions of ``arm``'s labels, leaving their ``rid`` alone.

    The ``rid`` payload keeps the label's real width, which is what rotation
    detection compares against, so the packer sees these labels as packing a
    rotated label in its base orientation: :func:`_count_rotated`,
    :func:`_plan_metrics_from_packer` and :func:`_extract_packed_plates` all
    report them as rotated with no special case here.

    Args:
        entries: Packer-space ``(width, height, rid)`` tuples.
        arm: Label ids to swap. The empty set returns the entries unchanged.

    Returns:
        The swapped rectangles (a new list; the input is never mutated).
    """
    if not arm:
        return list(entries)
    return [
        (height, width, rid) if str(rid[0]) in arm else (width, height, rid)
        for width, height, rid in entries
    ]


def _render_labels_cache(
    resolved_labels: list[ResolvedLabel],
    pen_map: Optional[dict[tuple[float, str], int]] = None,
    tool_pens: Optional[Mapping[ToolPenKey, int]] = None,
) -> dict[str, RenderedLabel]:
    """Render all unique labels and cache by ID.

    For labels with count > 1, renders only once and caches the result
    to avoid redundant rendering.

    Args:
        resolved_labels: Flat list of fully resolved labels.
        pen_map: Optional mapping of ``(text cutter diameter, text color)``
            to HPGL pen number (see
            :func:`plt_optimizer.generate.resolution.build_cutter_pen_map`).
            Passed through to :func:`render_label_to_plt`; ``None`` keeps
            all text on the historical single text pen.
        tool_pens: Optional per-line tool-option pen overrides (see
            :func:`plt_optimizer.generate.resolution.build_tool_option_pens`),
            passed through to :func:`render_label_to_plt` so a content line
            that declares its own ``tool_options`` renders on its own pen.

    Returns:
        Dictionary mapping label ID to RenderedLabel.
    """
    rendered_cache: dict[str, RenderedLabel] = {}
    for label in resolved_labels:
        if label.id not in rendered_cache:
            rendered_cache[label.id] = render_label_to_plt(
                label, pen_map=pen_map, tool_pens=tool_pens
            )
    return rendered_cache


def unroll_labels_with_rendered_bounds(
    resolved_labels: list[ResolvedLabel],
    rendered_labels: dict[str, RenderedLabel],
) -> list[tuple[float, float, str, ResolvedLabel, RenderedLabel]]:
    """Flatten label counts using rendered dimensions for packing.

    Each ``ResolvedLabel`` with ``count > 1`` produces that many rectangle
    entry. Uses actual rendered label dimensions instead of nominal
    dimensions to account for text/border sizing differences.

    Args:
        resolved_labels: Flat list of fully resolved labels.
        rendered_labels: Cache of rendered labels by ID.

    Returns:
        A list of ``(pack_width, pack_height, rect_id, source_label,
        rendered_label)`` tuples ready to be added to the packer.
    """
    rectangles: list[tuple[float, float, str, ResolvedLabel, RenderedLabel]] = []
    for label in resolved_labels:
        rendered = rendered_labels[label.id]
        # Prefer the *rendered* source label: collision avoidance may have
        # returned an adjusted clone (reduced hole_margin and/or per-line
        # collision_compress_by_line). Propagating it through the packer keeps
        # plate vectorization and Phase 3 assembly consistent with the
        # emitted PLT geometry.
        effective_label = rendered.source_label
        for i in range(label.count):
            # Use rendered dimensions for packing (actual width/height)
            # instead of nominal label dimensions
            pack_width = rendered.width
            pack_height = rendered.height

            # Unique ID to track instances of the same logical label
            rect_id = f"{label.id}_{i}"
            rectangles.append((pack_width, pack_height, rect_id, effective_label, rendered))

    return rectangles


def placement_content_shift(
    rendered: RenderedLabel,
    *,
    rotated: bool,
    slot_width: float,
    slot_height: float,
    ink_bounds: Optional[tuple[float, float, float, float]] = None,
) -> tuple[float, float]:
    """Return the shift (inches) that lands a label's engraving on its slot.

    The renderer does not normalise a label's content box: the content bbox is
    wherever the glyph outlines, border ring and holes happen to sit around the
    label origin, so a label whose content is wider or taller than the nominal
    box (a multi-line block that cannot fit the label's height, a relief raster
    that fills the whole box) has a *negative* bbox minimum. Plate assembly
    translates a label by its slot origin, so that negative minimum is engraved
    below/left of the slot the packer reserved -- the engraving leaves the slot
    on the low axis and meets a neighbour's.

    A rotated placement needs the opposite treatment: rotation rewrites the
    content with
    :func:`~plt_optimizer.generate.vectorize.rotate_plt_content_90cw`, which
    normalises the rotated ink to its own minimum, so the unshifted engraving
    lands flush with the slot's low corner.

    Either way the fix is the same shape -- bring the ink's own minimum to the
    slot's low corner, then centre what the slot has room for. That is where
    :func:`plt_optimizer.generate.usage_stats.placement_ink_rect` puts the
    label's box (the plate-proof key), so key and engraving coincide, and it is
    safe by construction: the centring term only moves ink that the slot has
    room for, and clamps to flush when the ink is larger than the slot.

    Args:
        rendered: The label's render (its content bbox is the fallback frame).
        rotated: Whether the packer placed the label sideways.
        slot_width: The reserved slot's width in plate axes (post-rotation).
        slot_height: The reserved slot's height in plate axes (post-rotation).
        ink_bounds: ``(x_min, y_min, x_max, y_max)`` of the content the plate
            receives, in inches, in the same axes the shift is applied in (so
            the rotated caller passes the POST-rotation bounds). Centring uses
            these extents; the render's own bbox is used when they are absent.

    Returns:
        ``(dx, dy)`` in inches, to be added to the placement's origin by every
        consumer that maps label-local geometry onto the plate.
    """
    if ink_bounds is None:
        ink_min_x = float(rendered.x_min)
        ink_min_y = float(rendered.y_min)
        ink_width = float(rendered.x_max) - ink_min_x
        ink_height = float(rendered.y_max) - ink_min_y
        if rotated:
            # The rotation has not happened to the render's bbox: it normalises
            # the ink to its own minimum and swaps the axes, so the plate's
            # x-extent is the content's height and its y-extent the width.
            ink_min_x, ink_min_y = 0.0, 0.0
            ink_width, ink_height = ink_height, ink_width
    else:
        ink_min_x, ink_min_y = float(ink_bounds[0]), float(ink_bounds[1])
        ink_width = float(ink_bounds[2]) - ink_min_x
        ink_height = float(ink_bounds[3]) - ink_min_y
    return (
        -ink_min_x + max(float(slot_width) - ink_width, 0.0) / 2.0,
        -ink_min_y + max(float(slot_height) - ink_height, 0.0) / 2.0,
    )


def unroll_labels(
    resolved_labels: list[ResolvedLabel],
) -> list[tuple[float, float, str, ResolvedLabel]]:
    """Flatten label counts into individual rectangle definitions.

    Each ``ResolvedLabel`` with ``count > 1`` produces that many rectangle
    entry. Margin is NOT included in packing dimensions to ensure labels
    pack coincident (touching) with no gaps. Margin is applied only during
    rendering to position content inward from edges.

    Args:
        resolved_labels: Flat list of fully resolved labels.

    Returns:
        A list of ``(pack_width, pack_height, rect_id, source_label)``
        tuples ready to be added to the packer.
    """
    rectangles: list[tuple[float, float, str, ResolvedLabel]] = []
    for label in resolved_labels:
        for i in range(label.count):
            # Pack at nominal dimensions (labels pack coincident;
            # inter-label spacing comes from each label's own margin)
            # Margin is applied during rendering only
            pack_width = label.width
            pack_height = label.height

            # Unique ID to track instances of the same logical label
            rect_id = f"{label.id}_{i}"
            rectangles.append((pack_width, pack_height, rect_id, label))

    return rectangles


# ---------------------------------------------------------------------------
# Layout engine
# ---------------------------------------------------------------------------
def _extract_packed_plates(
    packer: _Packer,
    *,
    transpose: bool = False,
    clearances: Optional[Mapping[str, tuple[float, float]]] = None,
    material: Optional[str] = None,
    materials: Optional[Mapping[str, Optional[str]]] = None,
    tool_options: Optional[ToolOptionBlock] = None,
    tool_options_map: Optional[Mapping[str, Optional[ToolOptionBlock]]] = None,
    label_spacing: float = 0.0,
) -> list[PackedPlate]:
    """Translate ``rectpack`` results into typed ``PackedPlate`` objects.

    The packer ran in the inflated frame of :func:`_pack_best` (every rectangle
    offered ``label_spacing`` wider/taller, every bin grown by half of it), so
    this pass maps back to real plate space: a placement shifts right/down by
    half the spacing (the air it shares with the plate edge) and its box loses
    the full spacing, and a plate's size gives back the half spacing its bin was
    grown by. At the default 0.0 the mapping is the identity -- bit-identical
    output.

    Args:
        packer: A ``rectpack.Packer`` that has already executed ``pack()``.
        transpose: When True, the packer ran in the transposed column-major
            frame (see :func:`_transpose_entries`) and every placement is
            mapped back into real plate space via
            ``(x, y, w, h) -> (y, x, h, w)``.
        clearances: Optional mapping of bin id to ``(left_clearance,
            top_clearance)`` in inches (see
            :attr:`PlateSpec.left_clearance`). Packer coordinates are
            offsets from the usable area's top-left corner, which sits at
            ``(left_clearance, top_clearance)`` inside the material, so
            every placement is shifted by that pair (in real plate space,
            after any transpose mapping). Bins missing from the mapping
            get zero clearance.
        material: Stock material name stamped onto every produced plate
            (see :attr:`PackedPlate.material`). The packing passes run
            per material group, so all plates produced by one pass share
            the group's material. ``None`` (the default) leaves plates
            material-agnostic.
        materials: Optional mapping of bin id to the plate's own declared
            material spelling. Constrained-mode passes use it so each
            plate keeps its own spelling (a `wk(uv)` plate carrying
            `WK(UV)` labels reports `wk(uv)`); bins missing from the
            mapping fall back to ``material``.
        tool_options: Tool-option block stamped onto every produced plate
            (see :attr:`PackedPlate.tool_options`). The packing passes run
            per tool-option group, so all plates of one pass share the
            group's block. ``None`` (the default) leaves plates on the job
            baseline.
        tool_options_map: Optional mapping of bin id to the plate's own
            effective block (the plate's declaration merged under the
            group's label block). Constrained-mode passes use it so a plate
            that declares its own options keeps them; bins missing from the
            mapping fall back to ``tool_options``.
        label_spacing: Air in effect for this pack, inches (see
            :attr:`PlateSpec.label_spacing`). ``0.0`` (the default) leaves the
            packer's coordinates untouched.

    When ``transpose`` is set, each plate's instance ids are re-assigned
    onto the packed slots in text-oriented reading order before returning
    (see :func:`_reorder_ids_for_reader_order`): the slot geometry is
    untouched, only interchangeable ``(label_id, source_label)`` pairs are
    permuted, so every plate keeps its exact id set.

    Returns:
        A list of ``PackedPlate`` objects with all labels positioned.
        Empty bins (from auto-allocation) are discarded.
    """
    clearance_map: Mapping[str, tuple[float, float]] = clearances or {}
    material_map: Mapping[str, Optional[str]] = materials or {}
    # Half the air belongs to the gap a label shares with its neighbour (and
    # with the plate edge); the full spacing is the pad the pack rects carry.
    pad = max(label_spacing, 0.0)
    half_pad = pad / 2.0
    tool_options_by_bin: Mapping[str, Optional[ToolOptionBlock]] = tool_options_map or {}
    final_plates: list[PackedPlate] = []
    # Global pre-pack content-order index per instance id (4th rid element),
    # consumed by the reader-order reassignment in the transposed frame.
    seq_by_id: dict[str, int] = {}

    for bin_obj in packer:
        if len(bin_obj) == 0:
            # Ignore empty auto-allocated bins
            continue

        left_clearance, top_clearance = clearance_map.get(bin_obj.bid, (0.0, 0.0))
        bin_material = material_map.get(bin_obj.bid, material)
        bin_tool_options = tool_options_by_bin.get(bin_obj.bid, tool_options)
        if transpose:
            # The packer's bin was offered as (height, width); report the
            # real plate dimensions.
            plate = PackedPlate(
                plate_id=bin_obj.bid,
                width=bin_obj.height - half_pad,
                height=bin_obj.width - half_pad,
                left_clearance=left_clearance,
                top_clearance=top_clearance,
                material=bin_material,
                tool_options=bin_tool_options,
            )
        else:
            plate = PackedPlate(
                plate_id=bin_obj.bid,
                width=bin_obj.width - half_pad,
                height=bin_obj.height - half_pad,
                left_clearance=left_clearance,
                top_clearance=top_clearance,
                material=bin_material,
                tool_options=bin_tool_options,
            )

        for rect in bin_obj:
            # Unpack the custom ID tuple we passed in. The third element is
            # the *packing* width the rectangle was added with (rendered
            # dimensions in the bounds path, nominal otherwise) — the only
            # reliable baseline for rotation detection, since the nominal
            # ResolvedLabel width may differ from what was actually packed.
            rect_id, source_label, pack_width, seq = rect.rid
            seq_by_id[rect_id] = seq

            # Detect rotation: rect.width/height reflect post-rotation dims
            # in the *packer* frame. In the transposed frame a packer-space
            # rotation is exactly a real-space rotation (a 90-degree swap
            # composed with the transpose is again a 90-degree swap), so
            # comparing against the packer-space width stays correct.
            # The pack width rides in the rid payload as a REAL dimension, so
            # the inflated rect width is deflated back before the comparison.
            was_rotated = not math.isclose(rect.width - pad, pack_width, rel_tol=1e-9)

            # Packer coordinates are offsets from the usable area's
            # top-left corner; the emitted plate frame is y-down (the
            # HPGL device convention, see rotate_plt_content_90cw), so
            # the usable area's top-left sits at (left_clearance,
            # top_clearance) inside the material and every placement
            # simply gains those offsets. Zero-clearance output therefore
            # stays bit-identical to the historical behavior.
            if transpose:
                # Map the placement back out of the transposed frame,
                # then apply the clearance shift in real plate space.
                packed_label = PackedLabel(
                    label_id=rect_id,
                    x=rect.y + half_pad + left_clearance,
                    y=rect.x + half_pad + top_clearance,
                    width=rect.height - pad,
                    height=rect.width - pad,
                    rotated=was_rotated,
                    source_label=source_label,
                )
            else:
                packed_label = PackedLabel(
                    label_id=rect_id,
                    x=rect.x + half_pad + left_clearance,
                    y=rect.y + half_pad + top_clearance,
                    width=rect.width - pad,
                    height=rect.height - pad,
                    rotated=was_rotated,
                    source_label=source_label,
                )
            plate.labels.append(packed_label)

        if transpose:
            # ``columns`` mode is text-oriented: re-pair the plate's ids
            # onto its slots so the id sequence follows reading order as
            # the reader sees the engraved labels (rotated labels included).
            plate.labels = _reorder_ids_for_reader_order(plate.labels, seq_by_id)

        final_plates.append(plate)

    return final_plates


# The ``rid`` payload carried with every rectangle: the instance id, the
# source label, the *packing* width the rectangle was offered to the
# packer with (the baseline rotation detection compares against), and the
# global pre-pack content-order index (used to re-pair ids onto slots in
# text-oriented reading order after transposed-frame packing).
_RidPayload = tuple[str, ResolvedLabel, float, int]

# A rectangle entry as passed to the packer: (width, height, rid-payload).
# The ``rid`` payload is an opaque tuple that rectpack preserves verbatim and
# which :func:`_extract_packed_plates` later unpacks.
_RectEntry = tuple[float, float, _RidPayload]

if TYPE_CHECKING:
    # ``rectpack`` ships no type stubs (and its own docstrings are the only
    # typing it carries), so pyright infers ``newPacker``'s return as the union
    # of the seven concrete packer classes -- a union ``rectpack.packer.Packer``
    # is NOT a member of (the online variants don't subclass it), which is why
    # every use of a packer below was an ``attribute unknown`` / ``not
    # assignable`` error. The surface this module actually touches is small and
    # identical across all seven, so it is declared once, structurally, here and
    # applied at the single construction site (:func:`_pack_best`). Verified
    # against the installed library: ``Packer.__iter__`` chains closed+open bins
    # (``pack_algo.PackingAlgorithm``, which carries ``bid``/``__len__`` and
    # yields ``geometry.Rectangle``, the 5-``__slots__`` placement record).
    class _PlacedRect(Protocol):
        """One placement rectpack reports inside a bin."""

        x: float
        y: float
        width: float
        height: float
        rid: _RidPayload

    class _PackedBin(Protocol):
        """One plate's packing surface, after ``pack()``."""

        bid: str
        width: float
        height: float

        def __len__(self) -> int: ...
        def __iter__(self) -> Iterator[_PlacedRect]: ...

    class _Packer(Protocol):
        """The packing surface :mod:`plt_optimizer.generate.packing.layout` uses."""

        def add_rect(self, width: float, height: float, **kwargs: Any) -> None: ...
        def add_bin(self, width: float, height: float, **kwargs: Any) -> None: ...
        def pack(self) -> None: ...
        def __iter__(self) -> Iterator[_PackedBin]: ...


def _transpose_entries(entries: list[_RectEntry], transpose: bool) -> list[_RectEntry]:
    """Swap rectangle dimensions into the transposed packing frame.

    The ``rid`` payload is rebuilt carrying the *packer-space* width (the
    swapped height), so rotation detection in :func:`_extract_packed_plates`
    keeps comparing against the dimensions actually offered to the packer.

    Args:
        entries: Real-space ``(pack_width, pack_height, rid)`` tuples.
        transpose: When False, entries are returned unchanged.

    Returns:
        Packer-space ``(pack_width, pack_height, rid)`` tuples.
    """
    if not transpose:
        return entries
    return [
        (height, width, (rect_id, source_label, height, seq))
        for width, height, (rect_id, source_label, _pack_width, seq) in entries
    ]


def _reader_order_key(packed: PackedLabel) -> tuple[float, float]:
    """Sort key placing a packed label in text-oriented reading order.

    The emitted plate frame is the device frame (origin at the material's
    top-left, +x rightward, +y downward). Unrotated labels read along +x,
    so a reader's column is a fixed-X band filled top-to-bottom: key
    ``(x, y)``. Rotated labels are turned 90 degrees clockwise at assembly
    (see ``vectorize.rotate_plt_content_90cw``): their text reads along +y
    with "up" pointing at +x, so the reader turns the sheet 90 degrees
    counter-clockwise and sees reader-right as plate +y and reader-up as
    plate +x. A reader's column is then a fixed-Y band filled right-to-left
    in plate X (true top-to-bottom reading order): key ``(y, -x)``.

    Args:
        packed: The packed label to key.

    Returns:
        ``(column, row)`` reader-frame sort coordinates (ascending).
    """
    if packed.rotated:
        return (packed.y, -packed.x)
    return (packed.x, packed.y)


def _reorder_ids_for_reader_order(
    labels: Sequence[PackedLabel],
    seq_by_id: Mapping[str, int],
) -> list[PackedLabel]:
    """Re-assign instance ids onto slots in text-oriented reading order.

    ``layout: columns`` means column-major *as the reader sees the engraved
    labels*. Because the transposed packing frame often rotates most
    labels, naive plate-frame column fill becomes reader row-major, so
    after extraction the ids are permuted back onto the (unchanged) slots.
    Only labels with identical packing dimensions are interchangeable, so:

    - Slots are grouped by the *natural* (unrotated) packing dimensions
      they demand: ``(w, h)`` for an unrotated slot, ``(h, w)`` for a
      rotated one. Every label of a group fits every slot of the group in
      exactly the orientation the slot encodes, so rotated and unrotated
      slots of the same label size interleave in one global reader-order
      sequence.
    - Within each group, slots are sorted by :func:`_reader_order_key`
      and the group's labels (sorted by their pre-pack content sequence,
      the 4th ``rid`` element) are re-paired onto them via
      :func:`dataclasses.replace`.

    The returned list is sorted by reader key across the whole plate, so
    downstream assembly order (and the plate optimizer's TSP baseline)
    follows reading order too. A plate whose winning packing is entirely
    unrotated keeps the historical ``(x, y)`` id-to-slot mapping, making
    this a bit-identical no-op for it.

    Args:
        labels: The plate's packed labels (instance ids unique).
        seq_by_id: Global pre-pack content-order index per ``label_id``.

    Returns:
        New ``PackedLabel`` objects (same slots, permuted ids) in plate-wide
        reader order.
    """
    if not labels:
        return []

    groups: dict[tuple[float, float], list[PackedLabel]] = {}
    for packed in labels:
        # Group by the *natural* (unrotated) dims the slot demands: a
        # rotated slot of plate dims (w, h) holds a natural (h, w) label,
        # an unrotated slot a natural (w, h) one. Only labels inside a
        # group fit its slots in the encoded orientation.
        if packed.rotated:
            group_key = (round(packed.height, 6), round(packed.width, 6))
        else:
            group_key = (round(packed.width, 6), round(packed.height, 6))
        groups.setdefault(group_key, []).append(packed)

    reassigned: list[PackedLabel] = []
    moved = 0
    for group in groups.values():
        slots = sorted(group, key=_reader_order_key)
        contents = sorted(group, key=lambda packed: seq_by_id[packed.label_id])
        for slot, content in zip(slots, contents):
            if slot.label_id != content.label_id:
                moved += 1
            reassigned.append(
                replace(
                    slot,
                    label_id=content.label_id,
                    source_label=content.source_label,
                )
            )

    reassigned.sort(key=_reader_order_key)
    if moved:
        logger.debug(
            "Re-assigned %d label id(s) onto slots in text-oriented reading order.",
            moved,
        )
    return reassigned


def _count_rotated(packer: _Packer, label_spacing: float = DEFAULT_LABEL_SPACING) -> int:
    """Count rectangles the packer placed in a rotated orientation.

    Compares each placed rectangle's width against the *packing* width
    carried in its ``rid`` payload (the same baseline used by
    :func:`_extract_packed_plates`). The rid width is a real dimension, so a
    pack run with a ``label_spacing`` first deflates the inflated rect.

    Args:
        packer: A ``rectpack.Packer`` that has already executed ``pack()``.
        label_spacing: Air in effect for this pack, inches.

    Returns:
        Number of rectangles placed rotated 90 degrees.
    """
    pad = max(label_spacing, 0.0)
    rotated = 0
    for bin_obj in packer:
        for rect in bin_obj:
            pack_width = rect.rid[2]
            if not math.isclose(rect.width - pad, pack_width, rel_tol=1e-9):
                rotated += 1
    return rotated


def _assert_spacing_fits(
    rectangles_with_rid: Sequence[tuple[float, float, Any]],
    bin_specs: Sequence[tuple[float, float, str]],
    label_spacing: float,
) -> None:
    """Fail fast when a plate's air leaves no room for the smallest label.

    In the inflated frame a label is ``width + S`` wide and a plate offers
    ``plate + S/2``, so a label packs while it is at most ``plate - S/2`` wide:
    a plate has to carry the air it asked for. A label that clears no plate is
    reported here, because the generic "labels do not fit" error from the packer
    points at label size, not at the spacing that consumed the room.

    Args:
        rectangles_with_rid: The labels offered to the packer (real sizes).
        bin_specs: The ``(width, height, bid)`` plates of this run.
        label_spacing: Air in effect, inches (only called when > 0).

    Raises:
        LayoutFitError: If the smallest label does not fit any plate once the
            plate has to carry half the air.
    """
    if not rectangles_with_rid or not bin_specs:
        return
    min_width = min(rect[0] for rect in rectangles_with_rid)
    min_height = min(rect[1] for rect in rectangles_with_rid)
    half = label_spacing / 2.0
    if all(
        min_width + label_spacing > width + half or min_height + label_spacing > height + half
        for width, height, _bid in bin_specs
    ):
        raise LayoutFitError(
            f"label_spacing {label_spacing:g}in leaves no room for the smallest "
            f"label ({min_width:g} x {min_height:g}in): a plate needs at least "
            f"{min_width + half:g} x {min_height + half:g}in."
        )


def _pack_best(
    rectangles_with_rid: list[_RectEntry],
    bin_specs: list[tuple[float, float, str]],
    allow_rotation: bool = True,
    layout: LayoutMode = LayoutMode.ROWS,
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> _Packer:
    """Run several packing heuristics and return the packer with the best fit.

    Each candidate algorithm is run over the same set of rectangles and bins.
    The result that packs every rectangle onto the smallest total plate
    footprint (sum over non-empty plates of ``width * height``) is selected,
    which guarantees tighter layouts without ever regressing on packing quality
    for any given input. Candidates that cannot fit every rectangle are ranked
    by ``(packed_count desc, footprint asc)`` and only used when no candidate
    fits everything.

    When ``allow_rotation`` is set, every candidate is evaluated twice — once
    with rotation disabled and once with it enabled — and candidates are ranked
    by ``(footprint, fill-axis span, cross-axis span, rotated_count)``. The
    footprint stays first, so a label only rotates when rotation costs no extra
    material; among footprints that tie, the candidate that fills the axis
    ``layout`` fills first wins (``columns`` the plate height, ``rows`` the plate
    width), which is why a wider-than-tall label stands upright in a column job
    and lies along the plate in a row job. The rotation count decides only when
    both spans tie as well, keeping output stable for jobs whose layouts are
    indistinguishable on geometry.

    ``layout`` selects the fill-order frame (the simple grid modes never
    reach this function -- :func:`_pack_group` routes them to
    :mod:`plt_optimizer.generate.packing.simple_grid` before any packer is
    created):

    - :attr:`LayoutMode.ROWS` (historical behavior): pack in the real frame
      with :data:`PACK_CONFIGS`; the Guillotine/MaxRects heuristics fill the
      plate width first, then extend downward.
    - :attr:`LayoutMode.COLUMNS`: pack in the **transposed frame** (bins and
      rectangles swapped) with :data:`PACK_CONFIGS_COLUMNS`; the skyline
      bottom-row fitness fills the packer's X axis — the real plate height —
      before extending rightward. The returned packer's coordinates are
      packer-space; callers must extract them with
      ``_extract_packed_plates(packer, transpose=True)``.

    Args:
        rectangles_with_rid: List of ``(pack_width, pack_height, rid)`` tuples.
            The ``rid`` payload (e.g. a label reference) is preserved verbatim
            by rectpack and recovered in :func:`_extract_packed_plates`.
        bin_specs: List of ``(width, height, bid)`` plate definitions.
        allow_rotation: When True (the default), rotated packing candidates
            are considered. Rotated labels have their whole content rotated
            clockwise during plate assembly (see
            ``vectorize.assemble_plt_from_rendered_labels``).
        layout: Preferential fill order (see above). Defaults to the
            historical row-major frame.

    Returns:
        The best-performing configured ``rectpack.Packer`` that successfully
        packs all rectangles. If no candidate fits every rectangle, returns
        the best partial packer (its result is surfaced to callers for error
        reporting).
    """
    transpose = layout == LayoutMode.COLUMNS
    configs = PACK_CONFIGS_COLUMNS if transpose else PACK_CONFIGS

    # Rotation variants to evaluate per packing configuration. With rotation
    # disabled the behavior is exactly the historical single-variant sweep.
    orientations: tuple[bool, ...] = (False, True) if allow_rotation else (False,)

    packer_rects = _transpose_entries(rectangles_with_rid, transpose)
    packer_bins = [(h, w, bid) for w, h, bid in bin_specs] if transpose else bin_specs

    # Build the inflated frame (see the ``label_spacing`` docstring). Padding a
    # rect on both axes applies to both orientations, so rotation stays
    # orientation-agnostic. Each bin grows by HALF the spacing: a label pays the
    # full air between neighbours (the pad its rect carries) and only half of it
    # at the plate's outer edge, which is the geometry
    # :func:`_extract_packed_plates` maps back. The ``rid`` payload keeps the
    # real dimensions, which is what rotation detection and the deflated
    # placements compare against.
    pad = max(label_spacing, 0.0)
    if pad > 0.0:
        packer_rects = [(w + pad, h + pad, rid) for w, h, rid in packer_rects]
        packer_bins = [(w + pad / 2.0, h + pad / 2.0, bid) for w, h, bid in packer_bins]
        _assert_spacing_fits(rectangles_with_rid, bin_specs, pad)

    best_packer: Optional[_Packer] = None
    best_packed: int = -1
    best_key: Optional[Tuple[Any, ...]] = None
    reset_plan_reference()

    # Selective rotation (see `_rotation_arm_subsets`): one sweep per arm, the
    # first arm being the unmodified group. The ensemble's two rotation shapes are
    # "the packer may turn anything" and "nothing turns", so a plan that turns two
    # specific labels has no candidate; an arm supplies one. Every arm competes
    # under the same incumbent, so a group's result can only improve.
    arms = (
        _rotation_arm_subsets(rectangles_with_rid, policy.rotation_arms)
        if allow_rotation
        else [frozenset()]
    )
    # The first arm is always the unmodified group: with selective rotation off
    # (or a group too big for arms) this list is exactly that one arm, so the
    # sweep below always runs at least once.
    if not arms:
        arms = [frozenset()]
    if len(arms) > 1:
        logger.debug(
            "Adding %d selective-rotation arm(s) to the ensemble (%d labels).",
            len(arms) - 1,
            len(rectangles_with_rid),
        )

    for arm in arms:
        arm_rects = _pre_rotate(packer_rects, arm)
        for pack_algo, sort_algo in configs:
            for rotation in orientations:
                packer = cast(
                    # Quoted: ``_Packer`` is a Protocol inside ``if TYPE_CHECKING:``,
                    # so the bare name does not exist at runtime and an unquoted cast
                    # raises NameError on every packing call.
                    "_Packer",
                    rectpack.newPacker(
                        mode=rectpack.PackingMode.Offline,
                        bin_algo=rectpack.PackingBin.BFF,
                        pack_algo=pack_algo,
                        sort_algo=sort_algo,
                        rotation=rotation,
                    ),
                )

                for w, h, rid in arm_rects:
                    packer.add_rect(w, h, rid=rid)

                for width, height, bid in packer_bins:
                    packer.add_bin(width, height, bid=bid)

                packer.pack()

                total_packed = sum(len(b) for b in packer)

                # Rank: full fits first; among equals the policy's ranking decides
                # which plan wins. Partials rank by packed count only (ties keep the
                # incumbent); they only matter for error reporting.
                full_fit = total_packed == len(rectangles_with_rid)
                best_full = best_packer is not None and best_packed == len(rectangles_with_rid)
                candidate_metrics = _plan_metrics_from_packer(packer, transpose, pad)
                candidate_key: Tuple[Any, ...] = _plan_rank_key(
                    candidate_metrics, policy, _band_reference(candidate_metrics)
                )
                if best_packer is None:
                    take = True
                elif full_fit != best_full:
                    take = full_fit
                elif full_fit:
                    assert best_key is not None  # set with every full-fit incumbent
                    take = candidate_key < best_key
                else:
                    take = total_packed > best_packed

                if take:
                    best_packed = total_packed
                    best_key = candidate_key if full_fit else None
                    best_packer = packer

    assert best_packer is not None  # Config lists are never empty
    return best_packer


def _rectpack_plates(
    rectangles_with_rid: list[_RectEntry],
    bin_specs: list[tuple[float, float, str]],
    *,
    allow_rotation: bool,
    layout: LayoutMode,
    clearances: Optional[Mapping[str, tuple[float, float]]],
    material: Optional[str],
    materials: Optional[Mapping[str, Optional[str]]],
    tool_options: Optional[ToolOptionBlock] = None,
    tool_options_map: Optional[Mapping[str, Optional[ToolOptionBlock]]] = None,
    policy: PackingPolicy,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> list[PackedPlate]:
    """Pack rectangles with the ``rectpack`` ensemble and extract plates.

    Shared by :func:`_pack_group`'s whole-job plan and the tail of a
    grid-prefix plan (see there), so both map packer space back into real plate
    space identically.

    Args:
        rectangles_with_rid: ``(pack_width, pack_height, rid)`` tuples to pack.
        bin_specs: ``(width, height, bid)`` plates to pack onto.
        allow_rotation: Whether rotated candidates are considered.
        layout: Fill-order mode of the group.
        clearances: Optional bin-id to ``(left, top)`` clearance mapping.
        material: Stock material stamped onto every produced plate.
        materials: Optional bin-id to declared-material-spelling mapping.
        tool_options: Tool-option block stamped onto every produced plate.
        tool_options_map: Optional bin-id to plate block mapping (falls back to
            ``tool_options``).

    Returns:
        The non-empty ``PackedPlate`` objects, in plate order.

    Raises:
        LayoutFitError: If the rectangles do not fit the given plates.
    """
    packer = _pack_best(
        rectangles_with_rid,
        bin_specs,
        allow_rotation=allow_rotation,
        layout=layout,
        label_spacing=label_spacing,
        policy=policy,
    )
    return _extract_packed_plates(
        packer,
        transpose=layout == LayoutMode.COLUMNS,
        clearances=clearances,
        material=material,
        materials=materials,
        tool_options=tool_options,
        tool_options_map=tool_options_map,
        label_spacing=label_spacing,
    )


def _pack_group(
    rectangles_with_rid: list[_RectEntry],
    bin_specs: list[tuple[float, float, str]],
    allow_rotation: bool,
    layout: LayoutMode,
    clearances: Optional[Mapping[str, tuple[float, float]]] = None,
    material: Optional[str] = None,
    materials: Optional[Mapping[str, Optional[str]]] = None,
    tool_options: Optional[ToolOptionBlock] = None,
    tool_options_map: Optional[Mapping[str, Optional[ToolOptionBlock]]] = None,
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> list[PackedPlate]:
    """Pack rectangles onto one group of same-mode plates and extract plates.

    Runs :func:`_pack_best` with the group's fill-order mode and maps the
    packer result back into real plate space (transposing back for column
    major groups). Simple modes (``columns-simple`` / ``rows-simple``)
    bypass ``rectpack`` entirely and grid-fill through
    :func:`plt_optimizer.generate.packing.simple_grid.pack_simple_grid`
    (no rotation -- ``allow_rotation`` is ignored on that path, which the
    schema validator guarantees is never explicitly true for a simple
    layout).

    Args:
        rectangles_with_rid: Remaining ``(pack_width, pack_height, rid)``
            tuples to pack.
        bin_specs: ``(width, height, bid)`` plates sharing one fill mode.
        allow_rotation: Whether rotated candidates are considered (ignored
            by the simple grid-fill modes).
        layout: The group's fill-order mode.
        clearances: Optional bin-id to ``(left_clearance, top_clearance)``
            mapping applied to placements (see
            :func:`_extract_packed_plates`).
        material: Stock material stamped onto every produced plate (see
            :attr:`PackedPlate.material`). ``None`` (the default) keeps
            plates material-agnostic.
        materials: Optional bin-id to declared-material-spelling mapping
            (falls back to ``material``); lets constrained-mode passes
            keep each plate's own spelling.
        tool_options: Tool-option block stamped onto every produced plate (see
            :attr:`PackedPlate.tool_options`). ``None`` (the default) keeps
            plates on the job baseline.
        tool_options_map: Optional bin-id to plate block mapping (falls back to
            ``tool_options``); lets constrained-mode passes keep each plate's
            own merged block.

    Returns:
        The non-empty ``PackedPlate`` objects produced by this packing pass.
    """
    if is_simple_layout(layout):
        # Lazy import keeps rectpack-free startup (Win7 watch path) and
        # avoids the simple_grid -> layout type-import cycle.
        from plt_optimizer.generate.packing.simple_grid import pack_simple_grid

        return pack_simple_grid(
            rectangles_with_rid,
            bin_specs,
            layout,
            clearances=clearances,
            material=material,
            materials=materials,
            tool_options=tool_options,
            tool_options_map=tool_options_map,
            label_spacing=label_spacing,
        )

    packer = _pack_best(
        rectangles_with_rid,
        bin_specs,
        allow_rotation=allow_rotation,
        layout=layout,
        label_spacing=label_spacing,
        policy=policy,
    )
    rect_plates = _extract_packed_plates(
        packer,
        transpose=layout == LayoutMode.COLUMNS,
        clearances=clearances,
        material=material,
        materials=materials,
        tool_options=tool_options,
        tool_options_map=tool_options_map,
        label_spacing=label_spacing,
    )

    grid_plates: list[PackedPlate] = []
    if policy.saturates:
        # Plate-major ranking: the matching flush grid competes as a whole-plan
        # candidate. Content order that tiles a plate exactly -- a leading run of
        # same-size labels -- is optimal by construction, and ``rectpack``'s
        # fragmentation can miss it (docs/plans/packing-quality.md Measurement 5:
        # 121 of 128 3x1 labels on a 24x16 sheet, where the flush grid fits all
        # 128 at 100 %). Ties go to ``rectpack``, so a job whose content order
        # does not tile a plate keeps its historical layout.
        from plt_optimizer.generate.packing.simple_grid import pack_simple_grid

        seed_layout = (
            LayoutMode.COLUMNS_SIMPLE if layout is LayoutMode.COLUMNS else LayoutMode.ROWS_SIMPLE
        )
        grid_plates = pack_simple_grid(
            rectangles_with_rid,
            bin_specs,
            seed_layout,
            clearances=clearances,
            material=material,
            materials=materials,
            tool_options=tool_options,
            tool_options_map=tool_options_map,
            label_spacing=label_spacing,
        )

        # The grid is strict about content order: the first label that no longer
        # fits closes the plate and everything behind it cascades, so on a mixed
        # job it stops early (128 3x1 labels fill a 24x16 sheet exactly, then a
        # 12x12 label cannot join the row band). Completing that prefix with a
        # ``rectpack`` tail is what makes the perfect sheet usable: the grid
        # takes the plates its content order fills, and the remainder is
        # optimized per plate. A tail that cannot fit the remaining plates
        # leaves the candidate incomplete, and the ranking below keeps
        # ``rectpack``.
        placed = sum(len(plate.labels) for plate in grid_plates)
        tail_bins = bin_specs[len(grid_plates) :]
        if placed < len(rectangles_with_rid) and tail_bins:
            tail_plates = _rectpack_plates(
                rectangles_with_rid[placed:],
                tail_bins,
                allow_rotation=allow_rotation,
                layout=layout,
                clearances=clearances,
                material=material,
                materials=materials,
                tool_options=tool_options,
                tool_options_map=tool_options_map,
                label_spacing=label_spacing,
                policy=policy,
            )
            grid_plates = [*grid_plates, *tail_plates]

    if sum(len(plate.labels) for plate in grid_plates) < len(rectangles_with_rid):
        return rect_plates
    fill_is_height = layout is LayoutMode.COLUMNS
    # Both plans are measured in the inflated frame (their placements/plates are
    # the real geometry), so the ranking sees the air they consume.
    rect_metrics = _plan_metrics_from_plates(rect_plates, fill_is_height=fill_is_height)
    grid_key = _plan_rank_key(
        _plan_metrics_from_plates(grid_plates, fill_is_height=fill_is_height),
        policy,
        rect_metrics,
    )
    rect_key = _plan_rank_key(rect_metrics, policy, rect_metrics)
    return grid_plates if grid_key < rect_key else rect_plates


def _resolve_plate_groups(
    provided_plates: Optional[list[PlateSpec]],
    job_layout: LayoutMode,
    n_rectangles: int,
    default_plate_size: Optional[tuple[float, float]] = None,
    bin_id_prefix: str = "",
) -> list[tuple[list[tuple[float, float, str]], LayoutMode]]:
    """Group plates into sequential same-mode packing passes.

    Consecutive plates resolving to the same fill mode share one packing
    pass, so single-mode jobs — including every unbounded job — pack in
    exactly one pass, identically to the historical behavior. When plates
    mix modes, each maximal run of same-mode plates becomes its own group
    and the groups pack sequentially in declaration order: a group receives
    only the label instances left over from the previous groups.

    Args:
        provided_plates: User-specified plates (constrained mode), or
            ``None`` / empty for unbounded auto-allocation of default 24x16
            plates.
        job_layout: The job-level fill-order mode, used as the fallback for
            plates that do not set ``layout`` and for unbounded mode.
        n_rectangles: Number of label instances; caps the number of default
            plates offered in unbounded mode (theoretical maximum: one per
            instance).
        default_plate_size: ``(width, height)`` override for the
            auto-allocated unbounded bins (from ``job-config.json``
            ``plate_width`` / ``plate_height``). ``None`` uses
            :data:`DEFAULT_PLATE_WIDTH` x :data:`DEFAULT_PLATE_HEIGHT`.
        bin_id_prefix: Prefix for auto-allocated bin ids (unbounded mode).
            Material partitioning runs one unbounded pass per material
            group, and each pass prefixes its bins (see
            :func:`_material_bin_prefix`) so the material is identifiable
            from the bin id and ids stay unique across groups. The empty
            default reproduces the historical ``default_plate_{i}`` naming.

    Returns:
        Declaration-ordered ``(bin_specs, layout)`` groups.
    """
    if not provided_plates:
        default_width, default_height = default_plate_size or (
            DEFAULT_PLATE_WIDTH,
            DEFAULT_PLATE_HEIGHT,
        )
        default_bins = [
            (
                default_width,
                default_height,
                f"{bin_id_prefix}default_plate_{i + 1}",
            )
            for i in range(n_rectangles)
        ]
        return [(default_bins, job_layout)]

    groups: list[tuple[list[tuple[float, float, str]], LayoutMode]] = []
    for plate in provided_plates:
        # PlateSpec.id is a required str, so every provided plate is usable.
        plate_layout = plate.layout or job_layout
        if not groups or groups[-1][1] != plate_layout:
            groups.append(([], plate_layout))
        groups[-1][0].append((plate.width, plate.height, plate.id))
    return groups


def _plate_clearances(
    provided_plates: Optional[list[PlateSpec]],
) -> dict[str, tuple[float, float]]:
    """Collect per-plate edge clearances keyed by bin id.

    Args:
        provided_plates: User-specified plates, or ``None`` / empty for
            unbounded mode (auto-allocated bins take their clearance from
            :func:`_default_clearance_map` instead).

    Returns:
        Mapping of plate id to ``(left_clearance, top_clearance)`` in
        inches. Plates with both clearances zero are omitted, keeping the
        mapping (and downstream shifting) a no-op for the common case.
    """
    clearances: dict[str, tuple[float, float]] = {}
    for plate in provided_plates or []:
        if plate.left_clearance or plate.top_clearance:
            clearances[plate.id] = (plate.left_clearance, plate.top_clearance)
    return clearances


def _default_clearance_map(
    groups: list[tuple[list[tuple[float, float, str]], LayoutMode]],
    default_plate_clearance: Optional[tuple[float, float]],
) -> dict[str, tuple[float, float]]:
    """Map every auto-allocated bin to the configured default clearance.

    Unbounded mode has no ``PlateSpec`` objects to carry edge clearances, so
    the ``job-config.json`` ``left_clearance`` / ``top_clearance`` values are
    applied uniformly to all auto-allocated bins (mirroring how a plate list
    of identical clearance sheets would behave).

    Args:
        groups: Declaration-ordered ``(bin_specs, layout)`` groups from
            :func:`_resolve_plate_groups`.
        default_plate_clearance: ``(left, top)`` clearance in inches, or
            ``None`` / all-zero for no shift.

    Returns:
        Mapping of auto-allocated bin id to its clearance pair. Empty when
        no clearance is configured (keeping downstream shifting a no-op).
    """
    if not default_plate_clearance:
        return {}
    left, top = default_plate_clearance
    if not left and not top:
        return {}
    return {
        bin_id: (left, top)
        for bin_specs, _layout in groups
        for (_width, _height, bin_id) in bin_specs
    }


def _split_pinned_entries(
    entries: list[_RectEntry],
) -> dict[str, list[_RectEntry]]:
    """Group rectangle entries by their label's pinned plate id.

    A label pins itself to a plate via ``ResolvedLabel.plate_id`` (set by
    plate-level ``replacement_text_file`` expansion or declared directly
    on a ``LabelSpec``). Pinned labels must pack exclusively onto the
    declaring plate, which then accepts no other labels.

    Args:
        entries: Real-space ``(pack_width, pack_height, rid)`` tuples.

    Returns:
        Mapping of plate id to the entries pinned to it (empty when
        nothing is pinned).
    """
    pinned: dict[str, list[_RectEntry]] = {}
    for entry in entries:
        plate_id = entry[2][1].plate_id
        if plate_id is not None:
            pinned.setdefault(plate_id, []).append(entry)
    return pinned


#: Identity of one packing group: ``(material key, tool-option signature)``.
#: One packing pass runs per key, so a plate carries exactly one material and
#: engraves with exactly one set of tool-option header commands.
_GroupKey = Tuple[Optional[str], ToolOptionKey]


def _entry_group_key(entry: _RectEntry) -> _GroupKey:
    """Return the packing-group key of one rectangle entry.

    Args:
        entry: A ``(pack_width, pack_height, rid)`` tuple, whose ``rid[1]`` is
            the source :class:`ResolvedLabel`.

    Returns:
        The ``(material key, tool-option signature)`` pair of the label.
    """
    label = entry[2][1]
    return (material_key(label.material), tool_options_key(label.tool_options))


def _plate_tool_block(plate: PlateSpec) -> Optional[ToolOptionBlock]:
    """Return a declared plate's normalized tool-option block.

    Values are normalized without the job-config registry (the layout does not
    load it), which matches the unclamped label blocks they are matched
    against; the header resolver clamps at emission.

    Args:
        plate: A declared plate specification.

    Returns:
        The plate's per-cutter-class block, or ``None`` when it declares none.
    """
    return normalize_tool_options(plate.tool_options, source="plates[].tool_options") or None


def _plate_group_key(plate: PlateSpec) -> _GroupKey:
    """Return the packing-group key a declared plate claims.

    Args:
        plate: A declared plate specification.

    Returns:
        The ``(material key, tool-option signature)`` pair the plate declares;
        ``(None, ())`` for a plate that declares neither (claimable by any
        group).
    """
    return (material_key(plate.material), tool_options_key(_plate_tool_block(plate)))


def _describe_tool_block(block: Optional[ToolOptionBlock]) -> str:
    """Render a tool-option block for a layout error message.

    The layout has no job-config registry, so options are named by their key
    (the header resolver is what maps a key to a device command).

    Args:
        block: A normalized block; ``None`` / empty read as the job baseline.

    Returns:
        A stable description, e.g. ``cutting_velocity borders_holes=0.5``.
    """
    key = tool_options_key(block)
    if not key:
        return "the job baseline (no tool_options)"
    parts: list[str] = []
    for option_key, cutter_class, value in key:
        rendered = f"{value:g}" if isinstance(value, float) else str(value)
        parts.append(f"{option_key} {cutter_class}={rendered}")
    return "; ".join(parts)


def _split_material_entries(
    entries: list[_RectEntry],
) -> dict[_GroupKey, list[_RectEntry]]:
    """Group rectangle entries by material **and** declared tool options.

    Labels declare a stock material via ``ResolvedLabel.material`` (the
    ``material`` cascade, label -> job) and per-cutter-class tool options via
    ``ResolvedLabel.tool_options``. Labels sharing both pack together, and a
    plate never mixes materials or header commands, so the packing passes run
    one pass per group. Keys are ``(material_key, tool_options_key)`` (see
    :func:`~plt_optimizer.generate.schema.material_key` and
    :func:`~plt_optimizer.generate.tool_options.tool_options_key`; ``None``
    material and an empty signature mean unset); insertion order preserves
    content order, which also fixes the claim order for generic plates.

    A job whose labels declare no tool options produces exactly one signature
    per material -- the empty one -- so its groups, and every packing result,
    are bit-identical to a material-only job.

    Args:
        entries: Real-space ``(pack_width, pack_height, rid)`` tuples.

    Returns:
        Mapping of group key to that group's entries, in first-declaration
        order (empty input yields an empty mapping).
    """
    groups: dict[_GroupKey, list[_RectEntry]] = {}
    for entry in entries:
        groups.setdefault(_entry_group_key(entry), []).append(entry)
    return groups


def _group_display_material(entries: Sequence[_RectEntry]) -> Optional[str]:
    """Return the first-declared spelling of a material group.

    Grouping is case-insensitive, so the group's *display* name (stamped
    onto packed plates and quoted in errors) is the first non-null
    spelling seen in content order.

    Args:
        entries: The group's ``(pack_width, pack_height, rid)`` tuples.

    Returns:
        The first declared material spelling, or ``None`` when the group
        is material-less.
    """
    for entry in entries:
        if entry[2][1].material is not None:
            return entry[2][1].material
    return None


def _group_display_tool_options(
    entries: Sequence[_RectEntry],
) -> Optional[ToolOptionBlock]:
    """Return the first-declared tool-option block of a packing group.

    A group's labels share one signature by construction, so the first
    non-empty block in content order is the block the group's plates engrave
    with (``None`` when the group declares nothing and rides the job baseline).

    Args:
        entries: The group's ``(pack_width, pack_height, rid)`` tuples.

    Returns:
        The first declared block, or ``None`` for a baseline group.
    """
    for entry in entries:
        if entry[2][1].tool_options:
            return entry[2][1].tool_options
    return None


def _tool_bin_token(block: Optional[ToolOptionBlock]) -> str:
    """Build a compact deterministic token for a group's tool-option block.

    Auto-allocated bin ids must stay unique across tool-split groups and
    identical between runs, so the token is a short digest of the canonical
    signature -- never :func:`hash`, which is salted per process. The digest is
    an identity fingerprint for naming, not a security primitive.

    Args:
        block: The group's block; ``None`` / empty yield ``""``.

    Returns:
        A token like ``"opt3f9a1c"``, or ``""`` for the job baseline.
    """
    key = tool_options_key(block)
    if not key:
        return ""
    digest = hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:6]
    return f"opt{digest}"


def _material_bin_prefix(
    material: Optional[str],
    tool_options: Optional[ToolOptionBlock] = None,
) -> str:
    """Build the unbounded auto-bin id prefix for one packing group.

    Each group runs its own unbounded pass over a fresh pool of auto-allocated
    bins; prefixing the ids with the sanitized material and a tool-option token
    keeps them unique across groups and identifiable in reports. Groups with
    neither a material nor declared options keep the historical
    ``default_plate_{i}`` naming (empty prefix).

    Args:
        material: The group's display material, or ``None`` (unset).
        tool_options: The group's declared block, or ``None`` (baseline).

    Returns:
        Prefix ending in an underscore (e.g. ``"wkuv_opt3f9a1c_"``), or ``""``.
    """
    parts: list[str] = []
    if material is not None:
        parts.append(re.sub(r"[^0-9a-zA-Z]", "", material) or "x")
    token = _tool_bin_token(tool_options)
    if token:
        parts.append(token)
    if not parts:
        return ""
    return "_".join(parts) + "_"


def policy_from_spec(
    spec: Any,
    fallback: PackingPolicy = DEFAULT_PACKING_POLICY,
) -> PackingPolicy:
    """Read a ranking policy off any model that carries the ranking fields.

    ``packing_priority`` and the ``<term>_band`` fields live on ``JobSpec``,
    ``PlateSpec`` and ``PackedPlate`` alike (the schema cascade fills them from the
    job down to every plate), so a job-level default, a per-plate override and a
    produced plate all read through here identically.

    Args:
        spec: Object with ``packing_priority`` and ``<term>_band`` attributes; a
            field left unset (``None``) falls back per term.
        fallback: Policy supplying every field ``spec`` leaves unset.

    Returns:
        The policy those fields describe.
    """
    priority = tuple(getattr(spec, "packing_priority", None) or fallback.priority)
    bands: List[Tuple[PackingTerm, float]] = []
    for term, field_name in PACKING_BAND_FIELDS_BY_TERM.items():
        declared = getattr(spec, field_name, None)
        bands.append((term, fallback.band_of(term) if declared is None else float(declared)))
    arms = getattr(spec, "rotation_arms", None)
    tail_arms = getattr(spec, "packing_tail_arms", None)
    return PackingPolicy(
        priority=priority,
        bands=tuple(bands),
        rotation_arms=fallback.rotation_arms if arms is None else int(arms),
        packing_tail_arms=fallback.packing_tail_arms if tail_arms is None else int(tail_arms),
    )


def _group_packing_policy(plates: Sequence[PlateSpec], fallback: PackingPolicy) -> PackingPolicy:
    """Return the ranking policy a pool of plates agrees on.

    The schema cascade fills every plate's ``packing_priority`` and bands from the
    job, so a pool normally has one answer; plates that disagree fall back to
    ``fallback`` because one packing pass ranks by exactly one policy.

    Args:
        plates: The plates of one packing pool.
        fallback: Policy to use when the pool has no unanimous answer.

    Returns:
        The pool's ranking policy.
    """
    policies = {_plate_packing_policy(plate, fallback) for plate in plates}
    if len(policies) == 1:
        (only,) = policies
        return only
    return fallback


def _plate_packing_policy(plate: PlateSpec, fallback: PackingPolicy) -> PackingPolicy:
    """Build the ranking policy declared on one plate, falling back per field.

    Args:
        plate: The plate whose ``packing_priority`` and ``<term>_band`` fields are
            read (the schema cascade fills them from the job, so a plate that
            declares nothing carries the job's policy).
        fallback: Policy supplying every field the plate leaves unset.

    Returns:
        The policy this plate's packing pass ranks with.
    """
    return policy_from_spec(plate, fallback)


def _claim_plates_by_material(
    plates: Sequence[PlateSpec],
    material_groups: Mapping[_GroupKey, list[_RectEntry]],
) -> dict[_GroupKey, list[PlateSpec]]:
    """Partition a pool of unpinned plates into per-group pools.

    A plate declaring ``material`` and/or ``tool_options`` joins exactly the
    group whose key matches on every tier it declares; a plate whose
    declaration matches no label group stays unused (WARNING). A plate that
    declares neither -- like a material-less plate in a material-less job -- is
    distributed across the groups that have entries, each plate joining the
    group with the fewest plates claimed so far (declaration order breaks
    ties): a plate carries exactly one material and engraves with exactly one
    set of header commands, so a claimed plate accepts no other group, and
    spreading the pool keeps every group from starving. A single group
    therefore claims the entire pool, exactly like the historical no-material
    behavior.

    Args:
        plates: Unpinned plates in declaration order.
        material_groups: Content-ordered group-key to entries mapping from
            :func:`_split_material_entries`.

    Returns:
        Mapping of group key to the plates claimed by that group (declaration
        order preserved within each pool).
    """
    claimed: dict[_GroupKey, list[PlateSpec]] = {key: [] for key in material_groups}
    # Plates that fit more than one group are placed after the exact matches so
    # the "fewest plates claimed" rule sees the declared plates first.
    deferred: list[tuple[PlateSpec, list[_GroupKey]]] = []
    for plate in plates:
        declared_material, declared_tool = _plate_group_key(plate)
        if declared_material is None and not declared_tool:
            deferred.append((plate, list(material_groups)))
            continue
        candidates = [
            key
            for key in material_groups
            if (declared_material is None or key[0] == declared_material)
            and (not declared_tool or key[1] == declared_tool)
        ]
        if not candidates:
            logger.warning(
                "Plate '%s' declares material '%s'%s that no label uses; the plate stays unused.",
                plate.id,
                plate.material,
                f" and tool options ({_describe_tool_block(_plate_tool_block(plate))})"
                if declared_tool
                else "",
            )
            continue
        if len(candidates) == 1:
            claimed[candidates[0]].append(plate)
        else:
            deferred.append((plate, candidates))
    for plate, candidates in deferred:
        options = [key for key in candidates if material_groups[key]]
        if not options:
            continue
        target = min(options, key=lambda key: len(claimed[key]))
        claimed[target].append(plate)
    return claimed


def _pack_pinned_entries(
    pinned: Mapping[str, list[_RectEntry]],
    provided_plates: Optional[list[PlateSpec]],
    allow_rotation: bool,
    layout: LayoutMode,
    clearances: Mapping[str, tuple[float, float]],
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> list[PackedPlate]:
    """Pack plate-pinned entries, one exclusive single-plate pass each.

    Each pinned plate receives exactly its pinned entries and nothing
    else; the pass uses the plate's own fill-order override and edge
    clearances. Packed plates are returned in plate declaration order.

    Args:
        pinned: Mapping of plate id to its pinned entries (from
            :func:`_split_pinned_entries`).
        provided_plates: Constrained-mode plates (pinned ids must be
            declared there).
        allow_rotation: Whether rotated candidates are considered.
        layout: Job-level fill-order fallback for plates without an
            explicit ``layout``.
        clearances: Bin-id to ``(left, top)`` clearance mapping.

    Returns:
        The packed pinned plates (declaration order).

    Raises:
        LayoutFitError: If a pinned plate id is not declared, or a pinned
            label does not fit on its plate.
    """
    if not pinned:
        return []
    if not provided_plates:
        raise LayoutFitError(
            "Labels are pinned to specific plates but the job declares no "
            "plates; pinned labels require an explicit plate list."
        )

    plate_by_id = {plate.id: plate for plate in provided_plates}
    unknown = sorted(set(pinned) - set(plate_by_id))
    if unknown:
        raise LayoutFitError(
            "Labels are pinned to undeclared plate(s): "
            f"{', '.join(unknown)}. Declare these plates or remove the pinning."
        )

    packed_plates: list[PackedPlate] = []
    for plate in provided_plates:
        entries = pinned.get(plate.id)
        if not entries:
            continue
        plate_material_key, plate_tool_key = _plate_group_key(plate)
        if plate_material_key is not None:
            conflicts = sorted(
                {
                    label_material
                    for entry in entries
                    if (label_material := entry[2][1].material) is not None
                    and material_key(label_material) != plate_material_key
                }
            )
            if conflicts:
                raise LayoutFitError(
                    f"Labels pinned to plate '{plate.id}' (material "
                    f"'{plate.material}') carry conflicting material(s): "
                    f"{', '.join(conflicts)}. A plate carries exactly one "
                    "material: match the label materials to the plate or "
                    "remove the pinning."
                )
        if plate_tool_key:
            # A plate engraves with exactly one set of header commands, so a
            # pinned label may not deviate from the block its plate declares.
            conflicts = sorted(
                {
                    _describe_tool_block(entry[2][1].tool_options)
                    for entry in entries
                    if entry[2][1].tool_options
                    and tool_options_key(entry[2][1].tool_options) != plate_tool_key
                }
            )
            if conflicts:
                raise LayoutFitError(
                    f"Labels pinned to plate '{plate.id}' (tool options "
                    f"{_describe_tool_block(_plate_tool_block(plate))}) carry "
                    f"conflicting tool options: {', '.join(conflicts)}. A plate "
                    "engraves with exactly one set of header commands: match the "
                    "label tool_options to the plate or remove the pinning."
                )
        # The plate's block: its own declaration, filled in per class by the
        # pinned labels' declaration (labels win, then the plate).
        pinned_tool_options = (
            merge_tool_option_blocks(
                _group_display_tool_options(entries),
                _plate_tool_block(plate),
            )
            or None
        )
        plates = _pack_group(
            entries,
            [(plate.width, plate.height, plate.id)],
            allow_rotation,
            plate.layout or layout,
            clearances,
            material=plate.material,
            tool_options=pinned_tool_options,
            policy=_plate_packing_policy(plate, policy),
            # A pinned pass is exactly one plate, so its own declaration wins.
            label_spacing=_group_label_spacing([plate], label_spacing),
        )
        placed_ids = {packed.label_id for packed_plate in plates for packed in packed_plate.labels}
        leftover = [entry for entry in entries if entry[2][0] not in placed_ids]
        if leftover:
            raise LayoutFitError(
                f"Could only fit {len(entries) - len(leftover)} of "
                f"{len(entries)} label(s) pinned to plate '{plate.id}'. "
                "Pinned labels never overflow onto other plates: specify a "
                "larger plate or remove the pinning."
            )
        packed_plates.extend(plates)
    return packed_plates


def _pack_entries_with_pinners(
    rect_with_rid: list[_RectEntry],
    provided_plates: Optional[list[PlateSpec]],
    allow_rotation: bool,
    layout: LayoutMode,
    default_plate_size: Optional[tuple[float, float]],
    default_plate_clearance: Optional[tuple[float, float]],
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> tuple[list[PackedPlate], list[_RectEntry]]:
    """Pack entries, dispatching round labels to the adjacent ellipse pipeline.

    Rectangular labels (``shape_type == "rect"``) pack through the existing
    ``rectpack`` machinery -- :func:`_pack_rect_entries_with_pinners` runs
    them exactly as before (bit-identical for every job without round
    labels). ``round`` labels then pack through the ellipse pipeline
    (:func:`_pack_round_entries_with_pinners`) onto the same plates,
    seeded with the rectangular placements as occupancy so an ellipse never
    overlaps a rectangle. A job with no round labels returns the
    rectangular result untouched.

    Args:
        rect_with_rid: All ``(pack_width, pack_height, rid)`` tuples.
        provided_plates: User-specified plates, or ``None`` / empty for
            unbounded mode.
        allow_rotation: Whether rotated candidates are considered.
        layout: Job-level fill-order mode (maps to the ellipse packer's
            scrap direction: ``columns`` -> PREFER_WIDTH, ``rows`` ->
            PREFER_HEIGHT).
        default_plate_size: Auto-allocated bin size override (unbounded).
        default_plate_clearance: Auto-allocated bin clearance (unbounded).

    Returns:
        ``(packed_plates, leftover)`` with the same contract as
        :func:`_pack_rect_entries_with_pinners`; round placements merge into
        the plates sharing their id, and round-only plates (pinned
        round-only plates, unbounded ``round_default_plate_{i}`` bins) are
        appended after the rectangular plates.

    Raises:
        LayoutFitError: Propagated from both pipelines (pinning/material
            failures on either cohort).
    """
    rect_entries, round_entries = _split_shape_entries(rect_with_rid)

    rect_plates, rect_leftover = _pack_rect_entries_with_pinners(
        rect_entries,
        provided_plates,
        allow_rotation,
        layout,
        default_plate_size,
        default_plate_clearance,
        label_spacing=label_spacing,
        policy=policy,
    )
    if not round_entries:
        # Rectangular-only job: the historical one-pipeline behavior,
        # bit-identical (no ellipse module import, no extra work).
        return rect_plates, rect_leftover

    occupancy = _rect_occupancy_by_plate(rect_plates)
    round_plates, round_leftover = _pack_round_entries_with_pinners(
        round_entries,
        provided_plates,
        layout,
        default_plate_size,
        default_plate_clearance,
        _plate_clearances(provided_plates),
        occupancy,
        label_spacing=label_spacing,
    )

    # Merge round placements into the plates sharing their id; round-only
    # plates append after the rectangular ones (stable order).
    plate_by_id = {plate.plate_id: plate for plate in rect_plates}
    merged: list[PackedPlate] = list(rect_plates)
    for plate in round_plates:
        target = plate_by_id.get(plate.plate_id)
        if target is not None:
            target.labels.extend(plate.labels)
        else:
            plate_by_id[plate.plate_id] = plate
            merged.append(plate)
    return merged, rect_leftover + round_leftover


def _rect_occupancy_by_plate(
    plates: Sequence[PackedPlate],
) -> dict[str, list[tuple[float, float, float, float]]]:
    """Convert packed rectangular placements into ellipse-packer occupancy.

    Each packed label's device-frame rectangle maps into the ellipse
    packer's frame -- the plate's **usable area**, y measured from its top
    edge (the emitted device convention) -- by subtracting the plate's
    clearances, so the round pipeline seeds its collision union with the
    space the rectangles already occupy.

    Args:
        plates: The rectangular pipeline's packed plates.

    Returns:
        Mapping of plate id to ``(x_min, y_min, x_max, y_max)`` usable-area
        rectangles (empty for plates with no labels).
    """
    occupancy: dict[str, list[tuple[float, float, float, float]]] = {}
    for plate in plates:
        rects: list[tuple[float, float, float, float]] = []
        for label in plate.labels:
            # Device frame: x from material left, y from material top
            # (y-down). Usable-area frame: subtract the clearances.
            x_min = label.x - plate.left_clearance
            y_min = label.y - plate.top_clearance
            rects.append((x_min, y_min, x_min + label.width, y_min + label.height))
        if rects:
            occupancy[plate.plate_id] = rects
    return occupancy


def _pack_rect_entries_with_pinners(
    rect_with_rid: list[_RectEntry],
    provided_plates: Optional[list[PlateSpec]],
    allow_rotation: bool,
    layout: LayoutMode,
    default_plate_size: Optional[tuple[float, float]],
    default_plate_clearance: Optional[tuple[float, float]],
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> tuple[list[PackedPlate], list[_RectEntry]]:
    """Pack entries honoring plate pinning, then material-partitioned packing.

    Pinned entries (see :func:`_split_pinned_entries`) pack first,
    exclusively onto their declaring plates; those plates are then
    removed from the pool so unpinned labels never share them. The
    unpinned remainder is partitioned by ``ResolvedLabel.material`` (see
    :func:`_split_material_entries`) and each material group packs in its
    own pass: in constrained mode the plates are partitioned per material
    (see :func:`_claim_plates_by_material`) so a plate carries exactly one
    material; in unbounded mode each group auto-allocates its own bin pool
    (material-prefixed ``default_plate_{i}`` ids). A job without materials
    has exactly one ``None`` group, whose pass is bit-identical to the
    historical one-pass behavior.

    Args:
        rect_with_rid: All ``(pack_width, pack_height, rid)`` tuples.
        provided_plates: User-specified plates, or ``None`` / empty for
            unbounded mode.
        allow_rotation: Whether rotated candidates are considered.
        layout: Job-level fill-order mode.
        default_plate_size: Auto-allocated bin size override (unbounded).
        default_plate_clearance: Auto-allocated bin clearance (unbounded).

    Returns:
        ``(packed_plates, leftover)`` where packed plates are pinned
        plates first (declaration order) followed by the material-group
        packing results (group order, then plate order within a group),
        and leftover holds only unpinned entries no plate could place.
        Pinned-fit failures raise directly.

    Raises:
        LayoutFitError: If pinning is impossible (undeclared/absent
            plates), pinned labels do not fit their plates, a material
            group has no plate to pack onto, or a material group overflows
            its claimed plates.
    """
    pinned = _split_pinned_entries(rect_with_rid)
    is_constrained = provided_plates is not None and len(provided_plates) > 0

    all_clearances = _plate_clearances(provided_plates)

    pinned_plates = _pack_pinned_entries(
        pinned,
        provided_plates,
        allow_rotation,
        layout,
        all_clearances,
        label_spacing=label_spacing,
        policy=policy,
    )

    unpinned_entries = (
        rect_with_rid
        if not pinned
        else [entry for entry in rect_with_rid if entry[2][1].plate_id is None]
    )
    unpinned_plates: list[PackedPlate] = []
    leftover: list[_RectEntry] = []
    if not unpinned_entries:
        return pinned_plates + unpinned_plates, leftover

    if is_constrained:
        assert provided_plates is not None
        unpinned_provided: Optional[list[PlateSpec]] = [
            plate for plate in provided_plates if plate.id not in pinned
        ]
        assert unpinned_provided is not None
        if not unpinned_provided:
            raise LayoutFitError(
                "Every declared plate is pinned to replacement-generated "
                f"label(s) but {len(unpinned_entries)} unpinned label(s) "
                "remain: declare an additional (unpinned) plate."
            )
        material_groups = _split_material_entries(unpinned_entries)
        pools = _claim_plates_by_material(unpinned_provided, material_groups)
        for key, entries in material_groups.items():
            pool = pools[key]
            if not pool:
                display = _group_display_material(entries)
                group_options = _group_display_tool_options(entries)
                if group_options:
                    raise LayoutFitError(
                        f"{len(entries)} label(s) with material '{display}' and "
                        f"tool options ({_describe_tool_block(group_options)}) "
                        "have no plate to pack onto: every declared plate "
                        "belongs to another material or tool-option group "
                        "(neither ever shares a plate). Declare an additional "
                        "plate for this group."
                    )
                raise LayoutFitError(
                    f"{len(entries)} label(s) with material '{display}' have "
                    "no plate to pack onto: every declared plate belongs to "
                    "another material (materials never share a plate). "
                    "Declare an additional plate for this material."
                )
            groups = _resolve_plate_groups(pool, layout, len(entries))
            # Each plate keeps its own declared material spelling; plates
            # that omitted it (claimed material-less) report the group's
            # first-declared spelling.
            group_display = _group_display_material(entries)
            group_tool_options = _group_display_tool_options(entries)
            pool_materials: dict[str, Optional[str]] = {
                plate.id: (plate.material if plate.material is not None else group_display)
                for plate in pool
            }
            # A plate's block: what its labels declare, filled per class by the
            # plate's own declaration (labels win, then the plate).
            pool_tool_options: dict[str, Optional[ToolOptionBlock]] = {
                plate.id: (
                    merge_tool_option_blocks(group_tool_options, _plate_tool_block(plate)) or None
                )
                for plate in pool
            }
            plates, group_leftover = _pack_groups(
                entries,
                groups,
                allow_rotation=allow_rotation,
                clearances=all_clearances,
                material=group_display,
                materials=pool_materials,
                tool_options=group_tool_options,
                tool_options_map=pool_tool_options,
                policy=_group_packing_policy(pool, policy),
                label_spacing=_group_label_spacing(pool, label_spacing),
            )
            if group_leftover:
                display = _group_display_material(entries)
                if display is None:
                    # Material-less group: propagate the leftover so the
                    # callers raise the historical generic fit error
                    # (bit-identical behavior for jobs without materials).
                    leftover.extend(group_leftover)
                else:
                    raise LayoutFitError(
                        f"Could only fit {len(entries) - len(group_leftover)} of "
                        f"{len(entries)} label(s) with material '{display}' on "
                        f"its plate(s) ({', '.join(plate.id for plate in pool)}). "
                        "Materials never share a plate: specify larger or "
                        "additional plates for this material."
                    )
            unpinned_plates.extend(plates)
    else:
        material_groups = _split_material_entries(unpinned_entries)
        for _key, entries in material_groups.items():
            display = _group_display_material(entries)
            group_tool_options = _group_display_tool_options(entries)
            groups = _resolve_plate_groups(
                None,
                layout,
                len(entries),
                default_plate_size=default_plate_size,
                bin_id_prefix=_material_bin_prefix(display, group_tool_options),
            )
            clearances = _default_clearance_map(groups, default_plate_clearance)
            plates, group_leftover = _pack_groups(
                entries,
                groups,
                allow_rotation=allow_rotation,
                clearances=clearances,
                material=display,
                tool_options=group_tool_options,
                label_spacing=label_spacing,
                policy=policy,
            )
            unpinned_plates.extend(plates)
            leftover.extend(group_leftover)

    return pinned_plates + unpinned_plates, leftover


def _plate_footprint(packer: _Packer, label_spacing: float = DEFAULT_LABEL_SPACING) -> float:
    """Compute the total used material area across a packed result.

    For each non-empty plate, computes the bounding box of its placed labels
    (``max_x * max_y`` in inches) rather than the full nominal plate size.
    Empty auto-allocated plates contribute zero. This metric rewards layouts
    that pack labels tightly into a small region and use fewer plates,
    regardless of whether multiple heuristics happen to share identical bin
    dimensions.

    Args:
        packer: A ``rectpack.Packer`` that has already executed ``pack()``.
        label_spacing: Air in effect, inches. The envelope is measured in the
            inflated frame, so half of it (the air at the plate's outer edge) is
            taken back off each axis: the metric stays the REAL ink box, which is
            what keeps a spacing from changing which plan wins.

    Returns:
        The sum over non-empty bins of the used bounding-box area.
    """
    half = max(label_spacing, 0.0) / 2.0
    footprint = 0.0
    for bin_obj in packer:
        if len(bin_obj) == 0:
            continue
        max_x = 0.0
        max_y = 0.0
        for rect in bin_obj:
            max_x = max(max_x, rect.x + rect.width)
            max_y = max(max_y, rect.y + rect.height)
        footprint += max(max_x - half, 0.0) * max(max_y - half, 0.0)
    return footprint


def _fill_axis_extents(packer: _Packer, transpose: bool) -> tuple[float, float]:
    """Measure how far the plates are filled along the plate's own axes.

    One plate's span is ``max(position + size)`` along an axis, the same
    bounding-box pass :func:`_plate_footprint` uses (clearance excluded), divided
    by that plate's own extent on the same axis. The ratio is what matters: it
    reads as "how much of the column (``columns``) or row (``rows``) did this
    layout fill", and it stays comparable across plate sizes. It also makes an
    auto-allocated plate (unbounded mode, sized to its content) neutral at 1.0
    for every orientation, so the fill-order preference never reorients a pack
    that has no plate to fill.

    The result reports the *least*-filled plate per axis, because the fill-order
    goal is to max out the plate that is filled least before adding another one;
    a sum would let several short plates outrank one full plate.

    Args:
        packer: A ``rectpack.Packer`` that has already executed ``pack()``.
        transpose: Whether the pack ran in the transposed frame (the ``columns``
            mode). There the packer's X axis is the plate's *height* and its Y
            axis the plate's width, so the spans are swapped back to plate space.

    Returns:
        ``(height_fill, width_fill)``: over the non-empty plates, the smallest
        used-height/plate-height and used-width/plate-width ratio. ``(0.0, 0.0)``
        when no plate carries a label.
    """
    height_fill: Optional[float] = None
    width_fill: Optional[float] = None
    for bin_obj in packer:
        if len(bin_obj) == 0:
            continue
        pack_right = 0.0
        pack_bottom = 0.0
        for rect in bin_obj:
            pack_right = max(pack_right, rect.x + rect.width)
            pack_bottom = max(pack_bottom, rect.y + rect.height)
        # In the transposed frame the packer's X axis is the plate's height.
        if transpose:
            used_height, used_width, tall_bin, wide_bin = (
                pack_right,
                pack_bottom,
                bin_obj.width,
                bin_obj.height,
            )
        else:
            used_height, used_width, tall_bin, wide_bin = (
                pack_bottom,
                pack_right,
                bin_obj.height,
                bin_obj.width,
            )
        bin_height = used_height / tall_bin if tall_bin else 0.0
        bin_width = used_width / wide_bin if wide_bin else 0.0
        height_fill = bin_height if height_fill is None else min(height_fill, bin_height)
        width_fill = bin_width if width_fill is None else min(width_fill, bin_width)
    if height_fill is None or width_fill is None:
        return (0.0, 0.0)
    return (height_fill, width_fill)


@dataclass(frozen=True)
class _PlanMetrics:
    """The ranking metrics of one complete layout plan (every plate it uses).

    Attributes:
        sheet_area: Total sheet area of the non-empty plates, square inches --
            the material the shop buys, and the first term of the plan ranking.
        fill_ratios: Per-plate fill ratio **along the axis the layout fills
            first** (``columns`` the plate height, ``rows`` the plate width), in
            plate order (plate 1 first). This
            is what a plate-major ranking walks: plate 1 saturating beats plate
            2 packing tighter. It is fill *along the axis*, not used area --
            used area is axis-blind and would let a plate filled the wrong way
            outrank one that honours the layout's fill order.
        fill_axis: The least-filled plate's ratio along that same axis (see
            :func:`_fill_axis_extents`), the historical whole-layout fill-order
            term, kept behind the plate vector to break plate-vector ties.
        cross_axis: The least-filled plate's ratio along the other plate axis.
        area_fills: Per-plate label area over the plate's usable area, in
            declaration order. The axis ratios above say how far a plate is
            filled *along the fill axis*; this says how much of the sheet is
            covered by labels at all, which is the "is this sheet full?" the
            shop reads off the layout report.
        bbox_area: Total ink bounding-box area across the plates, square inches
            -- the scrap term, ranked below fill so a saturated plate 1 may cost
            a looser tail sheet.
        rotations: Rotated label count in the plan.
        plate_width: One plate's usable extent along the fill axis, inches -- the
            scale a ``fill_axis`` / ``plate_fill`` band is measured in (a 0.1 band
            is ten inches on a 100-inch plate, one inch on a 10-inch plate).
        plate_height: One plate's usable extent along the cross axis, inches --
            the same scale for a ``cross_axis`` band.
    """

    sheet_area: float
    fill_ratios: Tuple[float, ...]
    fill_axis: float
    cross_axis: float
    area_fills: Tuple[float, ...]
    bbox_area: float
    rotations: int
    plate_width: float = 0.0
    plate_height: float = 0.0


def _plan_metrics_from_packer(
    packer: _Packer, transpose: bool, label_spacing: float = DEFAULT_LABEL_SPACING
) -> _PlanMetrics:
    """Measure a ``rectpack`` result as a layout plan.

    Plates are walked in bin order (the order they were declared), so the fill
    vector is plate-major and reproducible. Empty auto-allocated plates are
    skipped exactly like :func:`_plate_footprint` does. Fill is measured along
    the **packer's** X axis, which is the fill axis of both layouts: ``rows``
    packs in the real frame (X = plate width) and ``columns`` packs transposed
    (X = plate height), so the same pass matches what
    :func:`_fill_axis_extents` reports for the plan.

    Args:
        packer: A ``rectpack.Packer`` that has already executed ``pack()``.
        transpose: Whether the pack ran in the transposed (``columns``) frame.
            Only documents the frame the ratios are taken in -- the fill axis is
            the packer X axis either way.
        label_spacing: Air in effect, inches. The pack ran in the inflated frame
            of :func:`_pack_best`, so every extent is deflated back to real plate
            space (half the air off each plate edge, the full air off every
            slot): a plan measured here reports the same geometry
            :func:`_plan_metrics_from_plates` reports for the plates it produced,
            which is what keeps a spacing from changing which plan wins.

    Returns:
        The plan's ranking metrics.
    """
    del transpose  # Documented above: the fill axis is the packer's X axis.
    pad = max(label_spacing, 0.0)
    half = pad / 2.0
    sheet_area = 0.0
    bbox_area = 0.0
    widths: list[float] = []
    heights: list[float] = []
    fills: list[float] = []
    crosses: list[float] = []
    areas: list[float] = []
    for bin_obj in packer:
        if len(bin_obj) == 0:
            continue
        right = 0.0
        bottom = 0.0
        for rect in bin_obj:
            right = max(right, rect.x + rect.width)
            bottom = max(bottom, rect.y + rect.height)
        # Deflate the frame: half the air is the plate's own outer edge, the full
        # air is the pad every slot carries (see :func:`_extract_packed_plates`).
        plate_width = max(bin_obj.width - half, 0.0)
        plate_height = max(bin_obj.height - half, 0.0)
        right = max(right - half, 0.0)
        bottom = max(bottom - half, 0.0)
        fill = right / plate_width if plate_width > 0.0 else 0.0
        sheet_area += plate_width * plate_height
        bbox_area += right * bottom
        fills.append(fill)
        widths.append(plate_width)
        heights.append(plate_height)
        crosses.append(bottom / plate_height if plate_height > 0.0 else 0.0)
        usable = plate_width * plate_height
        areas.append(
            sum((rect.width - pad) * (rect.height - pad) for rect in bin_obj) / usable
            if usable > 0
            else 0.0
        )
    return _PlanMetrics(
        sheet_area=sheet_area,
        fill_ratios=tuple(fills),
        fill_axis=min(fills) if fills else 0.0,
        cross_axis=min(crosses) if crosses else 0.0,
        area_fills=tuple(areas),
        bbox_area=bbox_area,
        rotations=_count_rotated(packer, label_spacing),
        plate_width=max(widths) if widths else 0.0,
        plate_height=max(heights) if heights else 0.0,
    )


def _plan_metrics_from_plates(
    plates: Sequence[PackedPlate],
    *,
    fill_is_height: bool = False,
    sheet_area: Optional[float] = None,
    area_fills: Optional[Sequence[float]] = None,
) -> _PlanMetrics:
    """Measure a produced plate list as a layout plan.

    Mirrors :func:`_plan_metrics_from_packer` for plans that never went through
    ``rectpack`` (the flush-grid candidates), so both kinds of plan compare on
    identical terms: plate order is the produced order, fill is the placement
    extent along the layout's fill axis, and the bbox is the placement envelope
    including clearances (which every plan of this group carries identically).

    Args:
        plates: The non-empty ``PackedPlate`` objects of one plan, in plate
            order, in **real** plate space (the grid plan is never transposed).
        fill_is_height: ``True`` for a ``columns`` group, whose fill axis is the
            plate height; ``False`` (``rows``) measures along the plate width.
        sheet_area: Override for the nominal sheet area. Used when measuring a
            SUBSET of a job's plates (the tail-plate rotation search) so the
            ``material`` term stays comparable with a plan that fills every
            plate. Defaults to the sum of the given plates' areas.
        area_fills: Coverage of plates NOT included in ``plates``, appended
            after the measured ones, for the same comparability reason: coverage
            is plate-major, so a plan measured on one plate must still expose the
            whole job's vector. ``None`` entries are skipped.

    Returns:
        The plan's ranking metrics.
    """
    sheet = 0.0
    bbox_area = 0.0
    widths: list[float] = []
    heights: list[float] = []
    fills: list[float] = []
    crosses: list[float] = []
    areas: list[float] = []
    rotations = 0
    # The placements and plate sizes are already REAL geometry: a spacing reaches
    # a grid plan through the pitch of its placements, exactly as it reaches a
    # rectpack plan through the deflated extraction, so both rank identically.
    for plate in plates:
        if not plate.labels:
            continue
        plate_width = plate.width
        plate_height = plate.height
        right = max(label.x + label.width for label in plate.labels)
        bottom = max(label.y + label.height for label in plate.labels)
        fill = bottom / plate_height if fill_is_height else right / plate_width
        cross = right / plate_width if fill_is_height else bottom / plate_height
        sheet += plate_width * plate_height
        bbox_area += right * bottom
        fills.append(fill)
        widths.append(plate_width)
        heights.append(plate_height)
        crosses.append(cross)
        usable = plate_width * plate_height
        areas.append(
            sum(label.width * label.height for label in plate.labels) / usable
            if usable > 0
            else 0.0
        )
        rotations += sum(1 for label in plate.labels if label.rotated)
    return _PlanMetrics(
        sheet_area=sheet if sheet_area is None else sheet_area,
        fill_ratios=tuple(fills),
        fill_axis=min(fills) if fills else 0.0,
        cross_axis=min(crosses) if crosses else 0.0,
        area_fills=tuple(areas) + tuple(area for area in (area_fills or ()) if area is not None),
        bbox_area=bbox_area,
        rotations=rotations,
        plate_width=max(widths) if widths else 0.0,
        plate_height=max(heights) if heights else 0.0,
    )


def _group_label_spacing(plates: Sequence[PlateSpec], fallback: float) -> float:
    """Return the label spacing one packing pool must use, inches.

    A spacing is a MINIMUM, so a pool that declares several uses the widest one:
    that satisfies every plate in the pool, while the narrowest would silently
    ignore the plate that asked for more air (this is why the rule differs from
    :func:`_group_packing_policy`, where a policy has no "widest wins" reading). The
    schema cascade fills every plate's ``label_spacing`` from the job, so a pool
    normally has one answer already; a pool with no declaration at all uses
    ``fallback``, the value the caller passed for the run.

    Args:
        plates: The plates of one packing pool.
        fallback: Spacing to use when no plate of the pool declares one.

    Returns:
        The spacing to pack with, inches (never negative).
    """
    declared = [plate.label_spacing for plate in plates if plate.label_spacing is not None]
    if not declared:
        return max(fallback, 0.0)
    return max(declared)


def _split_shape_entries(
    entries: list[_RectEntry],
) -> tuple[list[_RectEntry], list[_RectEntry]]:
    """Split rectangle entries into rectangular and round (ellipse) groups.

    A label is round when its resolved ``shape_type`` is ``round`` (see
    :attr:`plt_optimizer.generate.resolution.ResolvedLabel.shape_type`).
    Rectangular entries keep packing through ``rectpack``; round entries
    route to the adjacent ellipse-packing pipeline. A job with no round
    labels yields an empty round group, so the rectangular path runs
    exactly as before.

    Args:
        entries: Real-space ``(pack_width, pack_height, rid)`` tuples.

    Returns:
        ``(rect_entries, round_entries)`` in the original relative order.
    """
    rect: list[_RectEntry] = []
    round_: list[_RectEntry] = []
    for entry in entries:
        if entry[2][1].shape_type == LabelShape.ROUND.value:
            round_.append(entry)
        else:
            rect.append(entry)
    return rect, round_


def _pack_round_entries_on_plate(
    round_entries: list[_RectEntry],
    plate_width: float,
    plate_height: float,
    left_clearance: float,
    top_clearance: float,
    plate_id: str,
    material: Optional[str],
    clearance: float,
    mode: ScrapDirectionValue,
    occupancy: Sequence[tuple[float, float, float, float]],
    tool_options: Optional[ToolOptionBlock] = None,
) -> tuple[PackedPlate, list[_RectEntry]]:
    """Pack round entries onto one plate through the ellipse packer.

    Round labels pack as ellipses with semi-axes ``pack_width / 2`` and
    ``pack_height / 2`` (the rendered bounding-box dimensions), buffered by
    the inter-label ``clearance``. The ellipse packer returns plate-frame
    y-down centers (the emitted device convention, the frame rectpack fills
    in), so each placement maps to the ``PackedLabel`` rectangle plate
    assembly consumes by adding the plate clearances -- no Y flip. The
    label's slot is the ellipse's enclosing rectangle.

    Args:
        round_entries: The round ``(pack_width, pack_height, rid)`` tuples.
        plate_width: Usable plate width, inches.
        plate_height: Usable plate height, inches.
        left_clearance: Plate left-edge clearance, inches.
        top_clearance: Plate top-edge clearance, inches.
        plate_id: The plate id to stamp on the result.
        material: Material stamped on the plate (``None`` = material-agnostic).
        clearance: Inter-label kerf, inches.
        mode: Scrap direction (from the plate's fill-order mode).
        occupancy: ``(x_min, y_min, x_max, y_max)`` rectangles (usable-area
            frame, y-up) already occupied by rectangular labels.
        tool_options: Tool-option block stamped on the plate (``None`` = the job
            baseline; see :attr:`PackedPlate.tool_options`).

    Returns:
        ``(plate, leftover)`` where ``plate`` carries the placements (empty
        when nothing fit) and ``leftover`` holds the entries that did not fit.
    """
    from plt_optimizer.generate.packing.ellipse_packer import (
        EllipseSpec,
        ScrapDirection,
        pack_ellipses,
    )

    specs = [EllipseSpec(entry[2][0], entry[0] / 2.0, entry[1] / 2.0) for entry in round_entries]
    result = pack_ellipses(
        plate_width,
        plate_height,
        specs,
        mode=ScrapDirection(mode),
        clearance=clearance,
        occupancy=occupancy,
    )
    entry_by_id = {entry[2][0]: entry for entry in round_entries}
    plate = PackedPlate(
        plate_id=plate_id,
        width=plate_width,
        height=plate_height,
        left_clearance=left_clearance,
        top_clearance=top_clearance,
        material=material,
        tool_options=tool_options,
    )
    for placed in result.placed:
        entry = entry_by_id[placed.item_id]
        _pack_w, _pack_h, (rect_id, source_label, _pack_width, _seq) = entry
        # The packer works in the usable-area frame with y measured from its
        # top edge -- the emitted device convention, the same frame rectpack
        # fills -- so the placement maps to the device frame by adding the
        # clearances. The label's bounding box is the ellipse's enclosing
        # rectangle.
        bbox_w = placed.semi_x * 2.0
        bbox_h = placed.semi_y * 2.0
        device_x = placed.center_x - placed.semi_x + left_clearance
        device_y = placed.center_y - placed.semi_y + top_clearance
        plate.labels.append(
            PackedLabel(
                label_id=rect_id,
                x=device_x,
                y=device_y,
                width=bbox_w,
                height=bbox_h,
                rotated=placed.rotation_deg == 90,
                source_label=source_label,
            )
        )
    placed_ids = {label.label_id for label in plate.labels}
    leftover = [entry for entry in round_entries if entry[2][0] not in placed_ids]
    return plate, leftover


def _round_clearance(
    entries: Sequence[_RectEntry], label_spacing: float = DEFAULT_LABEL_SPACING
) -> float:
    """Return the inter-label kerf for one round packing pass, inches.

    Ellipse borders are cut by the boundary/hole tool, so two adjacent
    round labels keep at least the widest engraved border stroke of the
    group edge-to-edge (the border ink never touches; the cutter width
    includes the `cutter_buffer_routing` kerf buffer). Falls back to the
    ellipse packer's 1/16in default when the labels carry no cutter
    information.

    A declared ``label_spacing`` is a FLOOR: round labels never pack tighter
    than the kerf their cutters need, and the spec value can only widen the gap.

    Args:
        entries: The round entries of one pass.
        label_spacing: Air declared for the run, inches (a floor).

    Returns:
        The kerf/spacing clearance, inches.
    """
    cutters = [entry[2][1].effective_hole_cutter_diameter for entry in entries]
    kerf = max(cutters, default=DEFAULT_ROUND_CLEARANCE_IN)
    # The declared air can only widen the kerf the cutters need (never narrow it).
    return max(kerf, max(label_spacing, 0.0))


def _scrap_direction(layout: LayoutMode) -> ScrapDirectionValue:
    """Map the fill-order mode onto the ellipse packer's scrap direction.

    ``columns`` (column-major, the default) grows up the plate first and
    minimizes used width -- PREFER_WIDTH, leaving a clean vertical scrap
    strip. ``rows`` minimizes used height -- PREFER_HEIGHT, leaving a clean
    horizontal strip. The simple grid modes map to their bin-packed
    counterparts (round labels always keep the ellipse optimization
    regardless of the fill-order mode).

    Args:
        layout: The plate/job fill-order mode.

    Returns:
        The matching :class:`~plt_optimizer.generate.packing.ellipse_packer.ScrapDirection`
        value.
    """
    if layout in (LayoutMode.ROWS, LayoutMode.ROWS_SIMPLE):
        return ScrapDirectionValue.PREFER_HEIGHT
    return ScrapDirectionValue.PREFER_WIDTH


def _pack_round_entries_with_pinners(
    round_entries: list[_RectEntry],
    provided_plates: Optional[list[PlateSpec]],
    layout: LayoutMode,
    default_plate_size: Optional[tuple[float, float]],
    default_plate_clearance: Optional[tuple[float, float]],
    clearances: Mapping[str, tuple[float, float]],
    occupancy: Mapping[str, Sequence[tuple[float, float, float, float]]],
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> tuple[list[PackedPlate], list[_RectEntry]]:
    """Pack all round entries through the adjacent ellipse pipeline.

    Mirrors :func:`_pack_rect_entries_with_pinners` for the round cohort
    only: pinned round labels pack first onto their declaring plate, then
    the unpinned remainder packs per packing group (material **and** declared
    tool options -- neither ever shares a plate). Each plate runs the ellipse
    packer once; leftover entries cascade to the next plate in declaration
    order. Rectangular placements (from the occupancy mapping) seed every
    plate's collision union, so an ellipse never overlaps a rectangle.

    Args:
        round_entries: The round ``(pack_width, pack_height, rid)`` tuples.
        provided_plates: Constrained-mode plates, or ``None`` for unbounded.
        layout: Job-level fill order (maps to the scrap direction).
        default_plate_size: Unbounded auto-bin size override.
        default_plate_clearance: Unbounded auto-bin clearance.
        clearances: Bin-id to ``(left, top)`` clearance mapping.
        occupancy: Plate-id to occupied rectangles (usable-area frame) from
            the rectangular pipeline.

    Returns:
        ``(packed_plates, leftover)`` in the same contract as
        :func:`_pack_rect_entries_with_pinners`.

    Raises:
        LayoutFitError: If a pinned round label does not fit its plate, a
            material group has no plate, or a constrained material group
            overflows its pool.
    """
    if not round_entries:
        return [], []

    is_constrained = provided_plates is not None and len(provided_plates) > 0
    plate_by_id = {plate.id: plate for plate in provided_plates or []}
    clearance = _round_clearance(
        round_entries, _group_label_spacing(list(provided_plates or []), label_spacing)
    )
    mode = _scrap_direction(layout)

    def _clearance_of(plate_id: str, plate: Optional[PlateSpec]) -> tuple[float, float]:
        if plate is not None:
            return clearances.get(plate_id, (plate.left_clearance, plate.top_clearance))
        return clearances.get(plate_id, default_plate_clearance or (0.0, 0.0))

    packed_plates: list[PackedPlate] = []
    leftover: list[_RectEntry] = []

    # Pinned round labels: one exclusive pass per declaring plate.
    pinned_ids = {e[2][1].plate_id for e in round_entries if e[2][1].plate_id is not None}
    for plate_id in sorted(pinned_ids):
        plate = plate_by_id.get(plate_id)
        if plate is None:
            raise LayoutFitError(f"Round labels are pinned to undeclared plate '{plate_id}'.")
        pinned = [e for e in round_entries if e[2][1].plate_id == plate_id]
        left, top = _clearance_of(plate_id, plate)
        packed, pinned_leftover = _pack_round_entries_on_plate(
            pinned,
            plate.width,
            plate.height,
            left,
            top,
            plate_id,
            plate.material,
            clearance,
            mode,
            occupancy.get(plate_id, ()),
            tool_options=(
                merge_tool_option_blocks(
                    _group_display_tool_options(pinned),
                    _plate_tool_block(plate),
                )
                or None
            ),
        )
        if pinned_leftover:
            raise LayoutFitError(
                f"Could only fit {len(pinned) - len(pinned_leftover)} of "
                f"{len(pinned)} round label(s) pinned to plate '{plate_id}'. "
                "Pinned labels never overflow onto other plates."
            )
        if packed.labels:
            packed_plates.append(packed)

    unpinned = [e for e in round_entries if e[2][1].plate_id is None]
    if not unpinned:
        return packed_plates, leftover

    material_groups = _split_material_entries(unpinned)

    if is_constrained:
        assert provided_plates is not None
        unpinned_plates = [p for p in provided_plates if p.id not in pinned_ids]
        if not unpinned_plates:
            raise LayoutFitError(
                f"{len(unpinned)} unpinned round label(s) remain but every "
                "declared plate is pinned to other labels."
            )
        pools = _claim_plates_by_material(unpinned_plates, material_groups)
        for key, entries in material_groups.items():
            pool = pools[key]
            display = _group_display_material(entries)
            group_options = _group_display_tool_options(entries)
            if not pool:
                if group_options:
                    raise LayoutFitError(
                        f"{len(entries)} round label(s) with material "
                        f"'{display}' and tool options "
                        f"({_describe_tool_block(group_options)}) have no plate "
                        "to pack onto. Materials and tool options never share "
                        "a plate."
                    )
                raise LayoutFitError(
                    f"{len(entries)} round label(s) with material "
                    f"'{display}' have no plate to pack onto."
                )
            remaining = list(entries)
            for plate in pool:
                if not remaining:
                    break
                left, top = _clearance_of(plate.id, plate)
                packed, remaining = _pack_round_entries_on_plate(
                    remaining,
                    plate.width,
                    plate.height,
                    left,
                    top,
                    plate.id,
                    plate.material if plate.material is not None else display,
                    clearance,
                    mode,
                    occupancy.get(plate.id, ()),
                    tool_options=(
                        merge_tool_option_blocks(group_options, _plate_tool_block(plate)) or None
                    ),
                )
                if packed.labels:
                    packed_plates.append(packed)
            if remaining and display is not None:
                raise LayoutFitError(
                    f"Could only fit {len(entries) - len(remaining)} of "
                    f"{len(entries)} round label(s) with material '{display}' "
                    "on its plate(s). Materials never share a plate."
                )
            leftover.extend(remaining)
    else:
        for _key, entries in material_groups.items():
            display = _group_display_material(entries)
            group_options = _group_display_tool_options(entries)
            width, height = default_plate_size or (
                DEFAULT_PLATE_WIDTH,
                DEFAULT_PLATE_HEIGHT,
            )
            left, top = default_plate_clearance or (0.0, 0.0)
            prefix = _material_bin_prefix(display, group_options)
            remaining = list(entries)
            sheet = 0
            while remaining:
                plate_id = f"{prefix}round_default_plate_{sheet}"
                packed, remaining = _pack_round_entries_on_plate(
                    remaining,
                    width,
                    height,
                    left,
                    top,
                    plate_id,
                    display,
                    clearance,
                    mode,
                    (),
                    tool_options=group_options,
                )
                if not packed.labels:
                    # Nothing fit an empty plate: the label exceeds the plate.
                    leftover.extend(remaining)
                    break
                packed_plates.append(packed)
                sheet += 1
            leftover.extend(remaining)

    return packed_plates, leftover


def _pack_groups(
    rectangles_with_rid: list[_RectEntry],
    groups: list[tuple[list[tuple[float, float, str]], LayoutMode]],
    allow_rotation: bool,
    clearances: Optional[Mapping[str, tuple[float, float]]] = None,
    material: Optional[str] = None,
    materials: Optional[Mapping[str, Optional[str]]] = None,
    tool_options: Optional[ToolOptionBlock] = None,
    tool_options_map: Optional[Mapping[str, Optional[ToolOptionBlock]]] = None,
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: float = DEFAULT_LABEL_SPACING,
) -> tuple[list[PackedPlate], list[_RectEntry]]:
    """Pack rectangles through sequential same-mode plate groups.

    Groups are processed in declaration order; each group only ever sees the
    label instances left over from the previous groups, so a plate's fill
    order governs exactly the labels that reach it. A single group (every
    unbounded job and every single-mode job) therefore behaves exactly like
    the historical one-pass packing.

    Args:
        rectangles_with_rid: All ``(pack_width, pack_height, rid)`` tuples.
        groups: Declaration-ordered ``(bin_specs, layout)`` groups from
            :func:`_resolve_plate_groups`.
        allow_rotation: Whether rotated candidates are considered.
        clearances: Optional bin-id to ``(left_clearance, top_clearance)``
            mapping (see :func:`_plate_clearances`).
        material: Stock material stamped onto every produced plate (see
            :attr:`PackedPlate.material`). ``None`` (the default) keeps
            plates material-agnostic.
        materials: Optional bin-id to declared-material-spelling mapping
            forwarded to :func:`_pack_group`.
        tool_options: Tool-option block stamped onto every produced plate,
            forwarded to :func:`_pack_group`.
        tool_options_map: Optional bin-id to plate block mapping forwarded to
            :func:`_pack_group`.

    Returns:
        A tuple of ``(packed_plates, leftover_rectangles)`` where
        ``leftover_rectangles`` are the entries no group could place (empty
        on success).
    """
    remaining = list(rectangles_with_rid)
    all_plates: list[PackedPlate] = []

    for bin_specs, group_layout in groups:
        if not remaining or not bin_specs:
            continue
        plates = _pack_group(
            remaining,
            bin_specs,
            allow_rotation,
            group_layout,
            clearances,
            material,
            materials,
            tool_options,
            tool_options_map,
            label_spacing=label_spacing,
            policy=policy,
        )
        if not plates:
            continue
        placed_ids = {packed.label_id for plate in plates for packed in plate.labels}
        remaining = [entry for entry in remaining if entry[2][0] not in placed_ids]
        all_plates.extend(plates)

    return all_plates, remaining


def generate_layout(
    resolved_labels: list[ResolvedLabel],
    provided_plates: Optional[list[PlateSpec]] = None,
    allow_rotation: bool = True,
    layout: LayoutMode = DEFAULT_LAYOUT_MODE,
    default_plate_size: Optional[tuple[float, float]] = None,
    default_plate_clearance: Optional[tuple[float, float]] = None,
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    label_spacing: Optional[float] = None,
) -> list[PackedPlate]:
    """Pack resolved labels onto physical plates.

    Handles both constrained mode (user-specified plates) and unbounded
    mode (auto-allocating 24x16 default sheets).

    Args:
        resolved_labels: Flat list of fully resolved labels from the
            resolution engine.
        provided_plates: Optional list of user-specified plates. If None
            or empty, the engine auto-allocates default 24x16 sheets.
        allow_rotation: When True (the default), the packer may rotate
            label instances 90 degrees when it improves the fit. Rotated
            labels are flagged ``PackedLabel.rotated`` so plate assembly
            can rotate their content clockwise accordingly.
        layout: Preferential fill order. ``columns`` (the default) fills
            each plate's height before extending rightward; ``rows`` fills
            width before extending downward (the historical behavior).
            ``columns-simple`` / ``rows-simple`` bypass ``rectpack`` with a
            flush content-order grid fill (never rotated; see
            :mod:`plt_optimizer.generate.packing.simple_grid`).
            A plate may override the job value via ``PlateSpec.layout``;
            mixed modes pack in sequential declaration-ordered passes.
        default_plate_size: ``(width, height)`` override (inches) for the
            auto-allocated unbounded bins (from ``job-config.json``); the
            module defaults apply when ``None``.
        default_plate_clearance: ``(left, top)`` edge clearance (inches)
            applied to every auto-allocated unbounded bin (from
            ``job-config.json``); ignored when plates are provided.

    Returns:
        A list of ``PackedPlate`` objects containing all successfully
        packed labels. Labels pinned via ``ResolvedLabel.plate_id`` pack
        exclusively onto their declaring plate (pinned plates first, in
        declaration order).

    Raises:
        LayoutFitError: If constrained plates cannot fit all labels, or
            if a single label exceeds the default 24x16 plate size (in
            either orientation) in unbounded mode, or plate pinning
            cannot be honored (undeclared plate, pinned labels that do
            not fit their plate, or unpinned labels with no unpinned
            plate left).

    Example:
        >>> plates = generate_layout(resolved_labels)
        >>> len(plates) >= 1
        True
    """
    rectangles = unroll_labels(resolved_labels)

    # Build rectangle entries with their (rid) payloads. The packing width
    # travels with the payload so _extract_packed_plates can detect rotation
    # against the dimensions actually offered to the packer, and the
    # enumerate index carries the pre-pack content order used by the
    # text-oriented id reassignment in columns mode.
    rect_with_rid: list[_RectEntry] = [
        (w, h, (r_id, label_ref, w, seq)) for seq, (w, h, r_id, label_ref) in enumerate(rectangles)
    ]

    is_constrained = provided_plates is not None and len(provided_plates) > 0

    packed_plates, leftover = _pack_entries_with_pinners(
        rect_with_rid,
        provided_plates,
        allow_rotation=allow_rotation,
        layout=layout,
        default_plate_size=default_plate_size,
        default_plate_clearance=default_plate_clearance,
        label_spacing=(label_spacing if label_spacing is not None else DEFAULT_LABEL_SPACING),
        policy=policy,
    )

    # Verify all labels were packed.
    if leftover:
        if is_constrained:
            raise LayoutFitError(
                f"Could only fit {len(rectangles) - len(leftover)} of "
                f"{len(rectangles)} labels on the provided plates. Please "
                "specify larger or additional plates."
            )
        else:
            # This should only trigger if a single label is larger than the
            # default plate in both orientations (rotation-aware packing).
            max_width, max_height = default_plate_size or (
                DEFAULT_PLATE_WIDTH,
                DEFAULT_PLATE_HEIGHT,
            )
            raise LayoutFitError(
                "A label's dimensions exceed the maximum plate size of "
                f"{max_width}x{max_height} in either "
                "orientation."
            )

    return packed_plates


def generate_layout_with_bounds(
    resolved_labels: list[ResolvedLabel],
    provided_plates: Optional[list[PlateSpec]] = None,
    pen_map: Optional[dict[tuple[float, str], int]] = None,
    allow_rotation: bool = True,
    layout: LayoutMode = DEFAULT_LAYOUT_MODE,
    default_plate_size: Optional[tuple[float, float]] = None,
    default_plate_clearance: Optional[tuple[float, float]] = None,
    policy: PackingPolicy = DEFAULT_PACKING_POLICY,
    tool_pens: Optional[Mapping[ToolPenKey, int]] = None,
    label_spacing: Optional[float] = None,
) -> tuple[list[PackedPlate], dict[str, RenderedLabel]]:
    """Pack resolved labels onto plates using rendered dimensions.

    This is an enhanced version of generate_layout() that renders each
    label independently to determine its actual dimensions, then uses
    those rendered dimensions for bin-packing instead of nominal dimensions.

    This approach allows the packer to account for text rendering variations
    and ensures accurate label placement based on actual rendered content.

    Args:
        resolved_labels: Flat list of fully resolved labels from the
            resolution engine.
        provided_plates: Optional list of user-specified plates. If None
            or empty, the engine auto-allocates default 24x16 sheets.
        pen_map: Optional mapping of ``(text cutter diameter, text color)``
            to HPGL pen number (see
            :func:`plt_optimizer.generate.resolution.build_cutter_pen_map`)
            used when rendering labels for per-cutter PLT splitting.
            ``None`` keeps the historical single text pen.
        allow_rotation: When True (the default), the packer may rotate
            label instances 90 degrees when it improves the fit. Rotated
            labels are flagged ``PackedLabel.rotated`` so plate assembly
            can rotate their content clockwise accordingly.
        layout: Preferential fill order. ``columns`` (the default) fills
            each plate's height before extending rightward; ``rows`` fills
            width before extending downward (the historical behavior).
            ``columns-simple`` / ``rows-simple`` bypass ``rectpack`` with a
            flush content-order grid fill (never rotated; see
            :mod:`plt_optimizer.generate.packing.simple_grid`), the only
            modes that honour a label's ``order`` placement rank. A
            plate may override the job value via ``PlateSpec.layout``;
            mixed modes pack in sequential declaration-ordered passes.
        default_plate_size: ``(width, height)`` override (inches) for the
            auto-allocated unbounded bins (from ``job-config.json``); the
            module defaults apply when ``None``.
        default_plate_clearance: ``(left, top)`` edge clearance (inches)
            applied to every auto-allocated unbounded bin (from
            ``job-config.json``); ignored when plates are provided.

    Returns:
        A tuple of:
        - List of ``PackedPlate`` objects containing all successfully
          packed labels.
        - Dictionary mapping label IDs to their RenderedLabel objects
          (cached for use in Phase 3 assembly).

    Raises:
        LayoutFitError: If constrained plates cannot fit all labels, or
            if a single rendered label exceeds the default 24x16 plate size
            in unbounded mode.
        LabelRenderError: If any rendered label still overlaps a drill
            hole after collision avoidance (all labels are rendered and
            their ERROR diagnostics logged before aborting). Labels whose
            collisions avoidance repaired proceed with a WARNING.
    """
    # Phase 2a: Render all unique labels and cache by ID
    rendered_labels = _render_labels_cache(resolved_labels, pen_map=pen_map, tool_pens=tool_pens)

    # Job-level gate: unavoidable text-hole collisions are unacceptable.
    # Repaired collisions only log WARNING at render time and proceed.
    # Every label has now been rendered (all per-label ERROR diagnostics
    # printed), so abort before wasting time on packing.
    assert_no_collisions(rendered_labels.values())

    # Phase 2b: Unroll labels using rendered dimensions.
    rectangles = unroll_labels_with_rendered_bounds(resolved_labels, rendered_labels)
    # The packing width (rendered, not nominal) travels in the rid payload so
    # rotation detection compares against the dimensions actually packed, and
    # the enumerate index carries the pre-pack content order used by the
    # text-oriented id reassignment in columns mode.
    rect_with_rid: list[_RectEntry] = [
        (w, h, (r_id, label_ref, w, seq))
        for seq, (w, h, r_id, label_ref, _) in enumerate(rectangles)
    ]

    is_constrained = provided_plates is not None and len(provided_plates) > 0

    packed_plates, leftover = _pack_entries_with_pinners(
        rect_with_rid,
        provided_plates,
        allow_rotation=allow_rotation,
        layout=layout,
        default_plate_size=default_plate_size,
        default_plate_clearance=default_plate_clearance,
        label_spacing=(label_spacing if label_spacing is not None else DEFAULT_LABEL_SPACING),
        policy=policy,
    )

    # Verify all labels were packed.
    if leftover:
        if is_constrained:
            raise LayoutFitError(
                f"Could only fit {len(rectangles) - len(leftover)} of "
                f"{len(rectangles)} labels on the provided plates. Please "
                "specify larger or additional plates."
            )
        else:
            # This should only trigger if a single rendered label is larger
            # than the default plate in both orientations (rotation-aware).
            max_width, max_height = default_plate_size or (
                DEFAULT_PLATE_WIDTH,
                DEFAULT_PLATE_HEIGHT,
            )

            # Build a detailed error message showing which dimensions failed for each label
            oversized_details = []
            for w, h, (r_id, _, _, _) in leftover:
                if w > max_width and h > max_height:
                    detail = (
                        f"Label '{r_id}': {w:.1f}\"W × {h:.1f}\"H exceeds both width and height "
                        f'(max {max_width:.1f}"W × {max_height:.1f}"H)'
                    )
                elif w > max_width:
                    detail = (
                        f"Label '{r_id}': {w:.1f}\"W × {h:.1f}\"H exceeds max width "
                        f'({max_width:.1f}"W × {max_height:.1f}"H)'
                    )
                else:  # h > max_height
                    detail = (
                        f"Label '{r_id}': {w:.1f}\"W × {h:.1f}\"H exceeds max height "
                        f'({max_width:.1f}"W × {max_height:.1f}"H)'
                    )
                oversized_details.append(detail)

            error_msg = (
                "Rendered label(s) exceed the maximum plate size in both orientations:\n"
                + "\n".join(oversized_details)
            )
            raise LayoutFitError(error_msg)

    # Return both the plates and the rendered labels cache for Phase 3
    return packed_plates, rendered_labels
