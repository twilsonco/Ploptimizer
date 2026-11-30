"""Full pre-pass optimization of an imported toolpath (``docs/TODO.md:194``).

A ``type: toolpath`` content line is authored *outside* this pipeline, so its
stroke order is whatever the drawing tool saved -- typically file order, with a
raw rapid jump between every contour. :mod:`plt_optimizer.generate.toolpath`
deliberately performs no routing ("It does NOT optimize: imported art is already
good, and the plate-level post-pass is the one that engraves"), so that order
reaches the plate untouched. This module closes the gap: it routes **every
stroke of the imported art as its own node** (the chunker's 1:1 structural
bypass -- no chunking) *before* layout sees the item, then re-orients and
stitches the result.

What it is allowed to do, and what it must never do
---------------------------------------------------

* **Reorder** strokes (a permutation of :attr:`TextBlock.strokes`).
* **Reverse** a stroke's cut direction when that shortens the rapid into it
  (:mod:`plt_optimizer.core.direction_sweep`, the same stage the production
  pipeline runs by default -- ``optimize_and_reassemble``'s
  ``direction_sweep=True``).
* **Stitch** tip-to-tail strokes whose junction is coincident, removing the
  redundant pen up/down (the rule of
  :func:`plt_optimizer.core.path_merger.merge_coincident_paths`).

It never fractures, re-samples, simplifies, or de-duplicates contours.
``core.stroke_simplifier.simplify_overlapping_strokes`` is the core pipeline's
fracture/redraw stage and is deliberately NOT used here: on authored artwork it
rewrites collinear runs into sub-segments, the opposite of this feature's
premise that imported art is already good. The plate-level post-pass keeps
running it.

Units: identity keeps the float frame, routing borrows the device frame
-----------------------------------------------------------------------

Every reusable core optimizer -- and every travel number in the routing report
-- works in **device units with y pointing up**, while
:mod:`plt_optimizer.generate.toolpath` works in **inches with y up after the
import mirror**. Arcs cannot be flattened into the routing frame: a 180 deg
semicircle is over the core's 90 deg chord ceiling
(``core.models._MAX_ARC_CHORD_ANGLE_DEG``), and quantizing geometry to the
device grid here would double-quantize the emission path.

So only *distances* are scaled. A stroke's identity is its index in
``block.strokes``; the routing graph is built from ``(entrance, exit)`` pairs
scaled into a uniform device frame, and the tour comes back as a permutation of
indices plus a reversal flag, applied to the untouched float geometry. The
emitted points are therefore identical before and after the pre-pass -- only the
order and the cut direction change. That keeps :meth:`Stroke.bounds` (and so the
plate packer's box, collision placement, and relief regions) invariant, and
keeps this module importable from ``toolpath.py``: ``core.optimizer`` /
``core.chunker`` / ``core.direction_sweep`` carry no matplotlib, pydantic-plate,
packing, or shapely dependency, so none of them is on the Windows 7
watch-directory import path.

Determinism
-----------

The default strategy is
:class:`~plt_optimizer.core.optimizer.NearestNeighbor2OptStrategy`: in-process,
deterministic, ``O(n^2)``. The generate plate router's
``ParallelEnsembleStrategy`` is deliberately not the default here -- its
simulated-annealing and genetic members are unseeded, so the same YAML would
resolve to a different stroke order from run to run, which the repo's
identical-input-must-engrave-identical-output rule forbids.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from plt_optimizer.core.chunker import MacroBlock
from plt_optimizer.core.direction_sweep import sweep_tour_directions
from plt_optimizer.core.models import Coordinate, StrokePath, StrokeSegment
from plt_optimizer.core.optimizer import OptimizationStrategy
from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.generate.text_geometry import (
    ArcSeg,
    LineSeg,
    Stroke,
    TextBlock,
    TextSegment,
)
from plt_optimizer.utils.geometry import COORD_TOLERANCE

logger = logging.getLogger(__name__)

#: Uniform scale from inches into the routing frame. Any positive constant is
#: mathematically equivalent here -- the frame is only used for distance
#: comparisons, and the sum is divided back out -- so the device scale every
#: file this shop engraves is written at (``core.units``, 1016 units/inch) is
#: used rather than a job-config value, to keep the pre-pass independent of a
#: config the emission path owns.
ROUTING_UNITS_PER_INCH: float = HPGL_UNITS_PER_INCH

#: Junction gap a pen-up stitch may collapse, in inches: the writer's own
#: PU-suppression tolerance (:data:`~plt_optimizer.utils.geometry.COORD_TOLERANCE`,
#: in plotter units) expressed in inches. At this width a stitch can only ever
#: remove a rapid the writer would not have emitted anyway, so the pass is a
#: no-op on the points the machine sees -- it cannot bridge a gap. (A round
#: 1e-4 in was rejected: 2.5 emission units, i.e. dragging a live cutter across
#: 0.0025 in of material.)
TOOLPATH_MERGE_TOLERANCE_IN: float = COORD_TOLERANCE / HPGL_UNITS_PER_INCH

#: Two endpoints this close are the same point, so the stroke between them is a
#: zero-length rapid carrying no routing or direction information.
DEGENERATE_EPSILON_IN: float = 1e-9

#: When more than this fraction of an item's strokes start where they end
#: (stamp art, dot fields), the direction sweep has no orientation signal and
#: stitching is the only gain available -- order-only routing is the safe
#: answer there, because a reversal of such a stroke changes its plunge point
#: for no travel benefit.
DEGENERATE_RATIO_DEFER: float = 0.5

#: Strategy name used when the caller passes no strategy. ``nn2opt`` is the
#: registry key in :mod:`plt_optimizer.cli.benchmark`; the literal is repeated
#: rather than imported at module scope because the generate pipeline has no
#: strategy factory at resolve time and ``cli/generate.py`` imports generate --
#: a module-scope generate -> cli import would close that loop.
DEFAULT_STRATEGY_NAME: str = "nn2opt"


#: Per-item rows a ``summary.txt`` section prints before pointing at
#: ``report.json``, which carries every item.
SUMMARY_ITEM_LIMIT: int = 10


@dataclass(frozen=True)
class ToolpathOptimizationStats:
    """What the pre-pass did to one imported toolpath, in inches.

    Consumed by the run log (one line per item) and by
    ``generation_report/report.json`` (via :meth:`as_dict`), so a pre-pass
    regression is measurable rather than just visible.

    Attributes:
        file: Path of the PLT the geometry came from (report key and label).
        enabled: The knob as applied -- ``False`` means the strokes are
            untouched and :attr:`skipped` says why.
        strokes_before: Strokes in the fitted, transformed block.
        strokes_after: Strokes after reordering and junction stitching.
        travel_before: Rapid (pen-up) travel of the saved stroke order, inches.
        travel_after: Rapid travel of the optimized order, inches.
        direction_flips: Strokes whose cut direction was reversed.
        junction_merges: Pen up/down junctions stitched away.
        strategy: Name of the routing strategy that ran.
        skipped: Reasons for every deferral (``"disabled"``,
            ``"too_few_strokes"``, ``"routing_failed"``, ``"no_improvement"``,
            ``"degenerate_majority"``).
    """

    file: str = ""
    enabled: bool = True
    strokes_before: int = 0
    strokes_after: int = 0
    travel_before: float = 0.0
    travel_after: float = 0.0
    direction_flips: int = 0
    junction_merges: int = 0
    strategy: str = DEFAULT_STRATEGY_NAME
    skipped: Tuple[str, ...] = ()

    @property
    def distance_saved(self) -> float:
        """Rapid travel removed by the pre-pass, inches."""
        return self.travel_before - self.travel_after

    @property
    def percent_saved(self) -> float:
        """Rapid travel removed, as a percentage of :attr:`travel_before`."""
        if self.travel_before <= 0.0:
            return 0.0
        return 100.0 * self.distance_saved / self.travel_before

    def as_dict(self) -> Dict[str, Any]:
        """Return the JSON-serializable form for ``report.json``."""
        return {
            "file": self.file,
            "enabled": self.enabled,
            "strokes_before": self.strokes_before,
            "strokes_after": self.strokes_after,
            "travel_before_inches": round(self.travel_before, 6),
            "travel_after_inches": round(self.travel_after, 6),
            "distance_saved_inches": round(self.distance_saved, 6),
            "percent_saved": round(self.percent_saved, 3),
            "direction_flips": self.direction_flips,
            "junction_merges": self.junction_merges,
            "strategy": self.strategy,
            "skipped": list(self.skipped),
        }


@dataclass(frozen=True)
class _Node:
    """One routing node: one stroke, as its (entrance, exit) pair in inches."""

    index: int
    entrance: complex
    exit: complex

    @property
    def degenerate(self) -> bool:
        """True when the stroke starts where it ends (no usable direction)."""
        return abs(self.entrance - self.exit) <= DEGENERATE_EPSILON_IN

    def ends(self, is_reversed: bool) -> Tuple[complex, complex]:
        """Return ``(entrance, exit)`` as the pen traverses them."""
        if is_reversed:
            return (self.exit, self.entrance)
        return (self.entrance, self.exit)


def _to_device(point: complex, units: float) -> Tuple[float, float]:
    """Scale an inch point into the routing frame (device units, y up)."""
    return (point.real * units, -point.imag * units)


def _stroke_endpoints(stroke: Stroke) -> Tuple[complex, complex]:
    """Return a stroke's ``(entrance, exit)`` in inches.

    ``Segment.end`` is an arc's true endpoint (``ArcSeg`` derives it from
    center + signed sweep), so no chord flattening is involved and a semicircle
    keeps its real geometry.
    """
    if not stroke.segments:
        return (stroke.pen_up, stroke.pen_up)
    return (stroke.segments[0].start, stroke.segments[-1].end)


def _reverse_segment(segment: TextSegment) -> TextSegment:
    """Return one segment traversed backwards.

    Mirrors the device-level ``Segment(path, reversed=True)`` rule the core
    writer applies (emit ``PU ax,ay; PD bx,by`` for the reversed pair) and core
    ``models._compute_sweep_angle(end, start, center)``: a reversal keeps the
    arc's center and negates its signed sweep, which puts the new ``end``
    exactly on the old ``start`` and leaves :meth:`ArcSeg.bounds` -- and
    therefore every emitted point -- unchanged.
    """
    if isinstance(segment, ArcSeg):
        return ArcSeg(start=segment.end, center=segment.center, sweep_deg=-segment.sweep_deg)
    return LineSeg(start=segment.end, end=segment.start)


def _reverse_chain(segments: Sequence[TextSegment]) -> Tuple[TextSegment, ...]:
    """Return a stroke's segment chain reversed and each segment re-oriented."""
    return tuple(_reverse_segment(segment) for segment in reversed(segments))


def _reverse_stroke(stroke: Stroke) -> Stroke:
    """Return ``stroke`` cut in the opposite direction.

    The pen-up target stays put -- that is where the rapid moves to -- and the
    plunge point becomes the new first segment's start.
    """
    if not stroke.segments:
        return stroke
    return replace(stroke, segments=_reverse_chain(stroke.segments))


def _build_nodes(block: TextBlock) -> List[_Node]:
    """Give every stroke an index-numbered node (1:1, structural-bypass shape).

    This is the documented shortcut for ``MacroBlock`` nodes of
    ``block_id=k, paths=(stroke k,)`` -- exactly what
    ``Chunker.chunk(is_structural=True)`` produces. The real :class:`Chunker`
    is deliberately not used: its ``ChunkerConfig`` knobs
    (``threshold_multiplier``, ``min_block_size``, ``same_row_preference``) all
    say "these strokes are close, batch them", which is the opposite of routing
    every stroke of a piece of art that was authored as a set of contours.
    """
    nodes: List[_Node] = []
    for index, stroke in enumerate(block.strokes):
        entrance, exit_point = _stroke_endpoints(stroke)
        nodes.append(_Node(index=index, entrance=entrance, exit=exit_point))
    return nodes


def _build_macro_blocks(nodes: Sequence[_Node], units: float) -> List[MacroBlock]:
    """Project nodes into the core routing frame as one-segment macro blocks."""
    blocks: List[MacroBlock] = []
    for node in nodes:
        entrance = Coordinate(*_to_device(node.entrance, units))
        exit_point = Coordinate(*_to_device(node.exit, units))
        blocks.append(
            MacroBlock(
                block_id=node.index,
                paths=(
                    StrokePath(
                        pen_up_position=entrance,
                        segments=(
                            StrokeSegment(
                                start=entrance,
                                end=exit_point,
                                is_cutting=True,
                            ),
                        ),
                    ),
                ),
                entrance=entrance,
                exit=exit_point,
            )
        )
    return blocks


def _travel_distance(
    nodes: Sequence[_Node],
    order: Sequence[Tuple[int, bool]],
    units: float,
) -> float:
    """Total rapid travel of ``order`` in inches, from the plotter's home.

    Home is the device origin, matching the routing report (a tour's
    ``initial_position`` is its start there). The frame's scale is uniform, so
    it cancels: the sum is divided back out.
    """
    total = 0.0
    position = (0.0, 0.0)
    for index, is_reversed in order:
        entrance, exit_point = nodes[index].ends(is_reversed)
        target = _to_device(entrance, units)
        total += math.hypot(target[0] - position[0], target[1] - position[1])
        position = _to_device(exit_point, units)
    return total / units


def _strategy_registry() -> Dict[str, Callable[[], OptimizationStrategy]]:
    """Return the shared strategy registry, defensively.

    It lives in :mod:`plt_optimizer.cli.benchmark`, which imports
    ``core.optimizer`` and never ``generate``, so this direction of the import
    is acyclic. It is imported lazily to keep it out of this module's import
    graph, and the fallback keeps a missing key from ever failing a job.
    """
    try:
        from plt_optimizer.cli.benchmark import STRATEGY_REGISTRY

        registry: Dict[str, Callable[[], OptimizationStrategy]] = dict(STRATEGY_REGISTRY)
        return registry
    except Exception:  # pragma: no cover - defensive, the registry is static
        return {}


def _resolve_strategy(
    strategy: Optional[Union[OptimizationStrategy, str]],
) -> OptimizationStrategy:
    """Return the strategy to route with.

    Accepts an instance (a caller that built one), a registry name, or ``None``
    / the :data:`DEFAULT_STRATEGY_NAME` default (the deterministic ``nn2opt``).
    An unknown name falls back to the default with a warning: a typo in a
    configuration value must not fail a production job.
    """
    if isinstance(strategy, OptimizationStrategy):
        return strategy
    name = strategy or DEFAULT_STRATEGY_NAME
    registry = _strategy_registry()
    factory = registry.get(name)
    if factory is None:
        logger.warning(
            "toolpath pre-pass: unknown strategy %r (known: %s); using %s",
            name,
            ",".join(sorted(registry)) or "none",
            DEFAULT_STRATEGY_NAME,
        )
        factory = registry.get(DEFAULT_STRATEGY_NAME)
    if factory is None:  # pragma: no cover - the registry owns this key
        from plt_optimizer.core.optimizer import NearestNeighbor2OptStrategy

        return NearestNeighbor2OptStrategy()
    return factory()


def _route(
    nodes: Sequence[_Node],
    units: float,
    strategy: OptimizationStrategy,
) -> Optional[List[Tuple[int, bool]]]:
    """Route and orient every node; return the tour as ``(index, reversed)``.

    ``None`` means routing failed or dropped a stroke: the caller keeps the
    saved order.
    """
    macro_blocks = _build_macro_blocks(nodes, units)
    try:
        result = strategy.optimize(macro_blocks, initial_position=(0.0, 0.0))
        # The direction sweep is the production pipeline's default stage. Its
        # intra-block sweep is a text-row concern with nothing to sweep here:
        # every block of this graph is one stroke.
        sweep = sweep_tour_directions(macro_blocks, result)
        tour = sweep.result.traverse_order
    except Exception as error:  # pragma: no cover - routing is pure math
        logger.warning(
            "toolpath pre-pass: routing failed (%s); keeping the saved stroke order",
            error,
        )
        return None
    if len(tour) != len(nodes):
        logger.warning(
            "toolpath pre-pass: routing returned %d of %d strokes; keeping the saved order",
            len(tour),
            len(nodes),
        )
        return None
    return [(state.block_id, bool(state.reversed)) for state in tour]


def _junction_is_coincident(tail: Stroke, head: Stroke, tolerance_in: float) -> bool:
    """Return True when the rapid between two strokes is a zero-distance move.

    The two-sided test of
    :func:`plt_optimizer.core.path_merger.is_coincident_junction`, in inches:
    the earlier stroke's end must coincide with the later stroke's rapid target
    (its pen-up point) *and* with its first segment's start (the plunge point).
    When both hold, the pen-up between them is a no-op and the two strokes are
    one continuous cut.
    """
    if not tail.segments or not head.segments:
        return False
    tail_end = tail.segments[-1].end
    if abs(tail_end - head.segments[0].start) > tolerance_in:
        return False
    if abs(tail_end - head.pen_up) > tolerance_in:
        return False
    return True


def _merge_junctions(
    strokes: Sequence[Stroke],
    tolerance_in: float,
) -> Tuple[Tuple[Stroke, ...], int]:
    """Stitch tip-to-tail strokes, returning the new strokes and the merge count.

    The rule of
    :func:`plt_optimizer.core.path_merger.merge_coincident_paths` applied to
    float inch geometry: a run of N tip-to-tail strokes collapses to one stroke
    carrying the run's first pen-up point, and a stroke with no segments passes
    through verbatim and acts as a merge barrier (it has no endpoint to test
    against). Merged segments are concatenated verbatim -- the junction gap is
    inside :data:`TOOLPATH_MERGE_TOLERANCE_IN`, so no point moves.

    The core function is not called directly: it is typed to
    :class:`~plt_optimizer.core.models.StrokePath` in the device frame, and
    reaching it would mean flattening arcs through
    :meth:`TextBlock.to_vpype_polylines`, which destroys exactly the geometry
    this module promises to preserve.
    """
    merged: List[Stroke] = []
    merges = 0
    for stroke in strokes:
        if not stroke.segments:
            merged.append(stroke)
            continue
        head = merged[-1] if merged else None
        if (
            head is not None
            and head.segments
            and _junction_is_coincident(head, stroke, tolerance_in)
        ):
            merged[-1] = replace(head, segments=head.segments + stroke.segments)
            merges += 1
            continue
        merged.append(stroke)
    return tuple(merged), merges


def _report(stats: ToolpathOptimizationStats) -> None:
    """Log the pre-pass outcome in the shape the routing report reads.

    INFO, not DEBUG: AGENTS.md requires every optimization to be measured and
    logged, and this is generate's only log of it. The CSV metrics logger
    belongs to the optimize/watch path and has no counterpart here.
    """
    name = stats.file or "toolpath"
    if stats.distance_saved <= 1e-9 and not stats.direction_flips and not stats.junction_merges:
        logger.debug(
            "toolpath pre-pass %s: %d strokes, rapid travel %.3fin (nothing to gain)",
            name,
            stats.strokes_after,
            stats.travel_after,
        )
        return
    logger.info(
        "toolpath pre-pass %s: %d strokes, rapid travel %.3fin -> %.3fin (%.1f%%), "
        "%d reversed, %d merged",
        name,
        stats.strokes_after,
        stats.travel_before,
        stats.travel_after,
        stats.percent_saved,
        stats.direction_flips,
        stats.junction_merges,
    )


def optimize_toolpath_block(
    block: TextBlock,
    *,
    file: str = "",
    enabled: bool = True,
    strategy: Optional[Union[OptimizationStrategy, str]] = DEFAULT_STRATEGY_NAME,
    merge_tolerance_in: float = TOOLPATH_MERGE_TOLERANCE_IN,
    report: bool = True,
) -> Tuple[TextBlock, ToolpathOptimizationStats]:
    """Fully optimize one imported toolpath block before layout sees it.

    Routing granularity is the stroke: every stroke becomes one node, so
    contours stay whole and no chunking decision is made on the importer's
    behalf. The block's bounding box is invariant -- reversal is direction-only
    and permutation moves whole strokes -- which is what lets the plate packer,
    collision placement, and relief regions ignore this pass.

    Args:
        block: The fitted, transformed block from
            :func:`plt_optimizer.generate.toolpath.load_toolpath_geometry`.
        file: Source PLT path, for the log line and the report key.
        enabled: ``False`` returns the block untouched
            (``optimize_toolpath: false`` in a job spec).
        strategy: Routing strategy -- a strategy instance, a name from
            :data:`plt_optimizer.cli.benchmark.STRATEGY_REGISTRY`, or ``None``
            for the deterministic ``nn2opt``. The generate pipeline has no
            strategy factory at resolve time, so a name is the knob here.
        merge_tolerance_in: Largest junction gap the stitch may collapse.
        report: Log one line per item that gained something.

    Returns:
        ``(block, stats)`` -- the same object when the pass declined.

    Routing failures are logged and decline the pass; the caller keeps the saved
    order. This function never raises.
    """
    strokes = block.strokes
    base = ToolpathOptimizationStats(
        file=file,
        enabled=enabled,
        strokes_before=len(strokes),
        strokes_after=len(strokes),
        strategy=str(getattr(_resolve_strategy(strategy), "name", DEFAULT_STRATEGY_NAME)),
    )
    if not enabled:
        return block, replace(base, skipped=("disabled",))
    if len(strokes) < 2:
        return block, replace(base, skipped=("too_few_strokes",))

    units = ROUTING_UNITS_PER_INCH
    nodes = _build_nodes(block)
    identity: List[Tuple[int, bool]] = [(index, False) for index in range(len(nodes))]
    travel_before = _travel_distance(nodes, identity, units)

    tour = _route(nodes, units, _resolve_strategy(strategy))
    if tour is None:
        return block, replace(
            base,
            travel_before=travel_before,
            travel_after=travel_before,
            skipped=("routing_failed",),
        )

    skipped: List[str] = []
    degenerate = sum(1 for node in nodes if node.degenerate)
    defer_directions = degenerate > DEGENERATE_RATIO_DEFER * len(nodes)
    if defer_directions:
        skipped.append("degenerate_majority")
        tour = [(index, False) for index, _ in tour]

    travel_after = _travel_distance(nodes, tour, units)
    # Routing is a heuristic. A tour that measures worse than the saved order
    # (a degenerate-heavy import, a strategy that starts far away) must never
    # make the job slower than doing nothing.
    if travel_after > travel_before + 1e-9:
        return block, replace(
            base,
            travel_before=travel_before,
            travel_after=travel_before,
            skipped=("no_improvement",),
        )

    flips = sum(1 for _, is_reversed in tour if is_reversed)
    ordered: List[Stroke] = [
        _reverse_stroke(strokes[index]) if is_reversed else strokes[index]
        for index, is_reversed in tour
    ]
    merges = 0
    stitched: Tuple[Stroke, ...] = tuple(ordered)
    if not defer_directions:
        stitched, merges = _merge_junctions(ordered, merge_tolerance_in)

    stats = replace(
        base,
        strokes_after=len(stitched),
        travel_before=travel_before,
        travel_after=travel_after,
        direction_flips=flips,
        junction_merges=merges,
        skipped=tuple(skipped),
    )
    if report:
        _report(stats)
    return TextBlock(strokes=stitched), stats


def summarize_toolpath_optimizations(
    stats: Sequence[ToolpathOptimizationStats],
) -> Dict[str, Any]:
    """Aggregate per-item stats into the ``report.json`` ``toolpath_optimization`` block.

    An item that declined reports its own zeros, so ``travel_before_inches`` and
    ``travel_after_inches`` stay comparable across a job that mixed optimized
    and knob-off items.

    Args:
        stats: One record per imported item, in the order the items resolved.

    Returns:
        The aggregate block: totals plus one :meth:`ToolpathOptimizationStats.as_dict`
        entry per item under ``items_detail``.
    """
    return {
        "items": len(stats),
        "strokes_before": sum(stat.strokes_before for stat in stats),
        "strokes_after": sum(stat.strokes_after for stat in stats),
        "travel_before_inches": round(sum(stat.travel_before for stat in stats), 6),
        "travel_after_inches": round(sum(stat.travel_after for stat in stats), 6),
        "distance_saved_inches": round(sum(stat.distance_saved for stat in stats), 6),
        "direction_flips": sum(stat.direction_flips for stat in stats),
        "junction_merges": sum(stat.junction_merges for stat in stats),
        "items_detail": [stat.as_dict() for stat in stats],
    }


def format_toolpath_optimization_lines(block: Mapping[str, Any]) -> List[str]:
    """Render the ``toolpath_optimization`` block as ``summary.txt`` lines.

    Every line is indented a multiple of two spaces so the section stays valid
    inside the ``=`` fenced blocks the summary emits. Per-item rows are capped
    at :data:`SUMMARY_ITEM_LIMIT` with a pointer to ``report.json``, which
    carries the complete record.

    Args:
        block: The block from :func:`summarize_toolpath_optimizations`.

    Returns:
        The section's lines, without a leading blank line.
    """
    items = [item for item in block.get("items_detail", []) if isinstance(item, dict)]
    total_line = (
        f"  {block.get('items', 0)} item(s), "
        f"{block.get('strokes_before', 0)} -> {block.get('strokes_after', 0)} strokes, "
        f"rapid travel {float(block.get('travel_before_inches', 0.0)):.3f}in -> "
        f"{float(block.get('travel_after_inches', 0.0)):.3f}in ({_percent(block):.1f}%), "
        f"{block.get('direction_flips', 0)} reversed, {block.get('junction_merges', 0)} merged"
    )
    lines = ["Toolpath pre-pass:", total_line]
    for item in items[:SUMMARY_ITEM_LIMIT]:
        lines.append(
            f"  {item.get('file', '')}: {item.get('strokes_after', 0)} strokes, "
            f"rapid travel {float(item.get('travel_before_inches', 0.0)):.3f}in -> "
            f"{float(item.get('travel_after_inches', 0.0)):.3f}in "
            f"({float(item.get('percent_saved', 0.0)):.1f}%){_skipped_suffix(item)}"
        )
    if len(items) > SUMMARY_ITEM_LIMIT:
        lines.append(f"  ... and {len(items) - SUMMARY_ITEM_LIMIT} more (see report.json)")
    return lines


def _percent(block: Mapping[str, Any]) -> float:
    """Return the block's travel saving as a percentage."""
    before = float(block.get("travel_before_inches", 0.0))
    if before <= 0.0:
        return 0.0
    return 100.0 * float(block.get("distance_saved_inches", 0.0)) / before


def _skipped_suffix(item: Mapping[str, Any]) -> str:
    """Render an item's deferral reasons for a summary row."""
    skipped = [str(reason) for reason in item.get("skipped", [])]
    return f" [skipped: {', '.join(skipped)}]" if skipped else ""
