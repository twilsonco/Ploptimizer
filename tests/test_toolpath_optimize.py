"""Contract tests for the imported-``toolpath`` pre-pass (``docs/TODO.md:194``).

Covers :mod:`plt_optimizer.generate.toolpath_optimize`, the stroke-level
"full" optimization that runs on a ``- toolpath:`` item before layout sees it.
The axes that carry production meaning:

* **Nothing is destroyed** -- the pass permutes and re-orients strokes; the
  multiset of emitted points, every stroke's bounds, and the block's bounding
  box are invariant. A contour is never broken, fractured, or re-quantized.
* **Travel only goes down** -- the optimized rapid travel never exceeds the
  saved order's, so enabling the pass cannot slow a job.
* **Reversal is exact** -- a reversed stroke's chain is the point-for-point
  reverse of the original, and an arc's reversal lands on the original start.
* **Stitching is conservative** -- a pen-up is removed only where the writer
  would not have emitted it anyway, so it cannot bridge a gap.
* **The knob** -- ``optimize_toolpath: false`` reproduces the historical output
  byte-for-byte, and the field is rejected on a text line.
* **Determinism** -- the same file always resolves to the same stroke order.

Run: pytest tests/test_toolpath_optimize.py -v
"""

from __future__ import annotations

import cmath
import logging
import math
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

from plt_optimizer.generate.schema import ContentEntry, LabelSpec
from plt_optimizer.generate.text_geometry import ArcSeg, LineSeg, Stroke, TextBlock
from plt_optimizer.generate.toolpath import (
    clear_toolpath_cache,
    load_toolpath_geometry,
)
from plt_optimizer.generate.toolpath_optimize import (
    DEGENERATE_RATIO_DEFER,
    TOOLPATH_MERGE_TOLERANCE_IN,
    ToolpathOptimizationStats,
    format_toolpath_optimization_lines,
    optimize_toolpath_block,
    summarize_toolpath_optimizations,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGO_FIXTURE = REPO_ROOT / "tests_deps" / "toolpath_logo.plt"
DINO_FIXTURE = REPO_ROOT / "tests_deps" / "dino_word_sample.plt"

#: Bounds comparison tolerance: a reversed arc's swept box is recomputed from
#: angles, so it agrees with the forward one to floating-point trig noise only.
BOUNDS_TOL_INCHES: float = 1e-9

#: Point comparison tolerance for the geometry-invariance pins: far above the
#: ~1e-15 trig noise of a recomputed arc endpoint, far below any real feature.
POINT_TOL_INCHES: float = 1e-6


@pytest.fixture(autouse=True)
def _clear_toolpath_cache() -> Iterator[None]:
    """Isolate the parse cache per test (it is keyed on absolute paths)."""
    clear_toolpath_cache()
    yield
    clear_toolpath_cache()


def block_of(path: Path, **kwargs: object) -> TextBlock:
    """Load one fixture in its SAVED order and return its block.

    The pre-pass is off by default here so a test gets the file's own stroke
    order (what the shop has always engraved) and can then drive the pass
    itself. Pass ``optimize=True`` to get what the production loader emits.
    """
    kwargs.setdefault("optimize", False)
    geometry = load_toolpath_geometry(
        str(path),
        base_dir=path.parent,
        label_id="L1",
        index=0,
        **kwargs,  # type: ignore[arg-type]
    )
    return geometry.block


def chain_points(block: TextBlock) -> List[complex]:
    """Every engraved point of a block, each counted once per stroke.

    A stroke's internal points are shared by two segments, so counting segment
    endpoints would double them. This is the fingerprint a junction stitch
    changes: stitching two contours removes exactly the one shared point.
    """
    points: List[complex] = []
    for stroke in block.strokes:
        if not stroke.segments:
            continue
        points.extend(seg.start for seg in stroke.segments)
        points.append(stroke.segments[-1].end)
    return points


def curve_points(block: TextBlock, per_segment: int = 5) -> List[complex]:
    """Sample every engraved curve, including an arc's real swept path.

    Endpoints alone are not enough to prove nothing moved: an arc's swept
    region is not its chord, and reversal recomputes an arc's endpoints by
    trigonometry. Sampling the curve is what makes the invariance test see a
    chord-flattened arc.
    """
    points: List[complex] = []
    for stroke in block.strokes:
        for segment in stroke.segments:
            if isinstance(segment, ArcSeg):
                start_angle = math.degrees(cmath.phase(segment.start - segment.center))
                for step in range(per_segment):
                    angle = math.radians(start_angle + segment.sweep_deg * step / (per_segment - 1))
                    points.append(
                        segment.center + segment.radius * complex(math.cos(angle), math.sin(angle))
                    )
            else:
                for step in range(per_segment):
                    ratio = step / (per_segment - 1)
                    points.append(segment.start + (segment.end - segment.start) * ratio)
    return points


def unmatched_points(
    reference: Sequence[complex], sample: Sequence[complex], tol: float
) -> List[complex]:
    """Return ``sample`` points with no ``reference`` twin within ``tol``.

    Greedy nearest match on a ``tol``-sized grid, so the comparison is
    tolerance-based (AGENTS.md: never ``==`` on float coordinates) and linear
    in the point count.
    """
    buckets: Dict[Tuple[int, int], List[complex]] = {}
    for point in reference:
        buckets.setdefault(_cell(point, tol), []).append(point)
    unmatched: List[complex] = []
    for point in sample:
        cell = _cell(point, tol)
        best: Optional[complex] = None
        best_distance = tol
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for candidate in buckets.get((cell[0] + dx, cell[1] + dy), ()):
                    distance = abs(point - candidate)
                    if distance <= best_distance:
                        best_distance = distance
                        best = candidate
        if best is None:
            unmatched.append(point)
        else:
            buckets[_cell(best, tol)].remove(best)
    return unmatched


def _cell(point: complex, size: float) -> Tuple[int, int]:
    """Grid cell of a point, for the tolerance matching above."""
    return (math.floor(point.real / size), math.floor(point.imag / size))


def strokes_of(block: TextBlock) -> List[List[Tuple[float, float]]]:
    """Reduce a block to per-stroke endpoint pairs (identity, not geometry).

    Each stroke's endpoints are sorted, so the entry is insensitive to the cut
    direction, and the outer list is sorted by the caller so it is insensitive
    to stroke order. Floats, not complex, so the result is sortable.
    """
    return sorted(
        sorted(
            [
                (round(seg.start.real, 9), round(seg.start.imag, 9)),
                (round(seg.end.real, 9), round(seg.end.imag, 9)),
            ]
        )
        for stroke in block.strokes
        for seg in stroke.segments
    )


def chain_starts(stroke: Stroke) -> List[Tuple[float, float]]:
    """A stroke's cut path as a list of segment starts (direction-sensitive)."""
    return [(round(seg.start.real, 9), round(seg.start.imag, 9)) for seg in stroke.segments]


def as_points(points: Sequence[complex]) -> List[Tuple[float, float]]:
    """Round a point chain for comparison."""
    return [(round(point.real, 9), round(point.imag, 9)) for point in points]


def poly_block(*chains: Sequence[complex]) -> TextBlock:
    """Build a block of line strokes from open point chains."""
    return TextBlock(
        strokes=tuple(
            Stroke(
                pen_up=chain[0],
                segments=tuple(
                    LineSeg(start=point, end=chain[index + 1])
                    for index, point in enumerate(chain[:-1])
                ),
            )
            for chain in chains
        )
    )


class TestGeometryIsPreserved:
    """The pass reorders and re-orients; it never touches a point."""

    @pytest.mark.parametrize(
        ("fixture", "merges"),
        [(LOGO_FIXTURE, 0), (DINO_FIXTURE, 1)],
    )
    def test_no_point_is_ever_moved(self, fixture: Path, merges: int) -> None:
        """Every engraved point survives; a stitch removes only its duplicate.

        A junction stitch drops one copy of the shared tip/tail point, so the
        multiset can shrink by exactly the number of merges -- never more, and
        never by moving or resampling anything.
        """
        block = block_of(fixture)
        optimized, stats = optimize_toolpath_block(block, file=str(fixture), report=False)

        assert stats.junction_merges == merges
        raw = chain_points(block)
        after = chain_points(optimized)
        assert len(raw) - len(after) == merges
        # Every surviving engraved point is one the file already had, to
        # floating-point trig noise (a reversed arc recomputes its endpoints):
        # no move, no resample, no chord-flattened curve.
        assert unmatched_points(raw, after, POINT_TOL_INCHES) == []
        # And in the other direction, the only raw points that vanished are the
        # duplicates a junction stitch collapsed.
        assert len(unmatched_points(after, raw, POINT_TOL_INCHES)) == merges
        # Curves are sampled, not just endpoints, so a bulge cannot be lost.
        assert (
            unmatched_points(curve_points(block), curve_points(optimized), POINT_TOL_INCHES) == []
        )

    @pytest.mark.parametrize(
        ("fixture", "merges"),
        [(LOGO_FIXTURE, 0), (DINO_FIXTURE, 1)],
    )
    def test_the_strokes_are_permuted_and_merged(self, fixture: Path, merges: int) -> None:
        """Strokes are whole: the count falls only by the junctions stitched."""
        block = block_of(fixture)
        optimized, stats = optimize_toolpath_block(block, file=str(fixture), report=False)

        assert stats.strokes_before == len(block.strokes)
        assert stats.strokes_after == stats.strokes_before - merges
        assert len(optimized.strokes) == stats.strokes_after
        if merges == 0:
            # Nothing stitched, so the strokes are an exact permutation.
            assert strokes_of(optimized) == strokes_of(block)

    @pytest.mark.parametrize("fixture", [LOGO_FIXTURE, DINO_FIXTURE])
    def test_the_bounding_box_is_invariant(self, fixture: Path) -> None:
        """The packer's box cannot move, so layout/collision/relief are safe."""
        block = block_of(fixture)
        optimized, _ = optimize_toolpath_block(block, file=str(fixture), report=False)

        before, after = block.bounds(), optimized.bounds()
        assert before is not None and after is not None
        assert after == pytest.approx(before, abs=BOUNDS_TOL_INCHES)

    def test_no_stroke_is_ever_split(self) -> None:
        """A contour with many segments stays one stroke."""
        chain = [complex(index, math.sin(index)) for index in range(40)]
        block = poly_block(chain)
        optimized, stats = optimize_toolpath_block(block, report=False)

        assert stats.strokes_after == 1
        assert [len(stroke.segments) for stroke in optimized.strokes] == [39]


class TestTravel:
    """Routing improves the rapid travel and never makes it worse."""

    def test_travel_improves_on_a_real_import(self) -> None:
        """A multi-contour word import has a large rapid-travel saving."""
        block = block_of(DINO_FIXTURE)
        optimized, stats = optimize_toolpath_block(block, report=False)

        assert stats.enabled
        # Measured on tests_deps/dino_word_sample.plt: the saved order crosses
        # the 24in-wide word thousands of times.
        assert stats.travel_before == pytest.approx(855.022, abs=1e-3)
        assert stats.travel_after == pytest.approx(58.884, abs=1e-3)
        assert stats.percent_saved == pytest.approx(93.1, abs=0.1)
        assert stats.direction_flips == 71
        assert stats.junction_merges == 1
        assert stats.strokes_before == 149
        assert len(optimized.strokes) == 148

    def test_travel_never_regresses(self) -> None:
        """An already-toured block declines rather than getting slower."""
        block = block_of(DINO_FIXTURE)
        once, first = optimize_toolpath_block(block, report=False)
        twice, second = optimize_toolpath_block(once, report=False)

        assert second.travel_after <= second.travel_before + 1e-9
        # 2-opt + the direction sweep are at a local optimum, and the one
        # stitchable junction is already stitched: a second pass gains nothing.
        assert second.distance_saved == pytest.approx(0.0, abs=1e-9)
        assert first.travel_after == pytest.approx(second.travel_after, abs=1e-9)
        assert second.junction_merges == 0
        assert len(twice.strokes) == len(once.strokes)

    def test_a_single_stroke_declines(self) -> None:
        """One stroke has nothing to route."""
        block = poly_block([0j, 1 + 1j])
        optimized, stats = optimize_toolpath_block(block, report=False)

        assert optimized is block
        assert stats.skipped == ("too_few_strokes",)
        assert stats.strokes_before == stats.strokes_after == 1

    def test_an_empty_block_declines(self) -> None:
        """An empty block is returned untouched."""
        block = TextBlock.empty()
        optimized, stats = optimize_toolpath_block(block, report=False)

        assert optimized is block
        assert stats.skipped == ("too_few_strokes",)

    def test_routing_failure_keeps_the_saved_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A strategy that raises degrades to the file's order; the job survives."""

        def explode(*args: object, **kwargs: object) -> object:
            raise RuntimeError("strategy exploded")

        monkeypatch.setattr(
            "plt_optimizer.generate.toolpath_optimize._resolve_strategy",
            lambda strategy: type("Boom", (), {"optimize": explode, "name": "boom"})(),
        )
        block = block_of(DINO_FIXTURE)
        optimized, stats = optimize_toolpath_block(block, report=False)

        assert optimized is block
        assert stats.skipped == ("routing_failed",)
        assert stats.travel_before == pytest.approx(stats.travel_after)

    def test_a_strategy_is_selectable_by_name(self) -> None:
        """A registry name routes; an unknown name falls back, never raises."""
        block = block_of(DINO_FIXTURE)
        _, by_name = optimize_toolpath_block(block, strategy="nn2opt", report=False)
        _, unknown = optimize_toolpath_block(block, strategy="not-a-strategy", report=False)

        # The registry key selects; the report carries the strategy's own name.
        assert by_name.strategy == "NearestNeighbor + 2-Opt"
        assert unknown.strategy == by_name.strategy
        assert unknown.travel_after == pytest.approx(by_name.travel_after, abs=1e-9)


class TestReversal:
    """Reversal changes the cut direction and nothing else."""

    def test_a_line_chain_reverses_point_for_point(self) -> None:
        """A stroke cut backwards is the exact reverse of its saved chain."""
        # ``near`` starts at the home position; ``far`` starts far away and
        # ENDS next to ``near``'s tip, so the cheapest tour must enter it at
        # its end, i.e. cut it backwards.
        near = [0j, 10 + 0j]
        far = [20 + 0j, 10 + 0j]
        block = TextBlock(strokes=(poly_block(near).strokes[0], poly_block(far).strokes[0]))
        optimized, stats = optimize_toolpath_block(block, report=False)

        paths = [chain_starts(stroke) for stroke in optimized.strokes]
        assert stats.direction_flips == 1
        assert as_points(near[:-1]) in paths, "the first stroke is cut forwards"
        # The reversed stroke's starts are the original chain's ends, in reverse
        # order: the same points, walked the other way.
        assert as_points(list(reversed(far))[:-1]) in paths

    def test_no_reversal_when_the_saved_directions_are_already_cheapest(self) -> None:
        """A chain whose saved direction is the cheap one is never flipped."""
        block = poly_block([0j, 1 + 0j], [1 + 1j, 2 + 1j], [2 + 2j, 3 + 2j])
        _, stats = optimize_toolpath_block(block, report=False)

        assert stats.direction_flips == 0

    def test_an_arc_reversal_lands_on_the_original_start(self) -> None:
        """A negated sweep about the same center returns to the arc's start."""
        arc = ArcSeg(start=1 + 0j, center=0j, sweep_deg=180.0)
        block = TextBlock(strokes=(Stroke(pen_up=arc.start, segments=(arc,)),))
        optimized, _ = optimize_toolpath_block(block, report=False)

        # One stroke: nothing to route, so the geometry is untouched.
        assert optimized.strokes[0] is block.strokes[0]

        forward = arc
        backward = ArcSeg(start=arc.end, center=arc.center, sweep_deg=-arc.sweep_deg)
        assert backward.start == pytest.approx(forward.end)
        assert backward.end == pytest.approx(forward.start)
        assert backward.radius == pytest.approx(forward.radius)
        # The swept box is the same region, to trig noise.
        assert backward.bounds() == pytest.approx(forward.bounds(), abs=BOUNDS_TOL_INCHES)

    def test_the_fixture_arc_survives_the_pass(self) -> None:
        """A 180-degree semicircle is never chord-flattened by routing."""
        block = block_of(LOGO_FIXTURE)
        optimized, _ = optimize_toolpath_block(block, report=False)

        forward = [
            segment
            for stroke in block.strokes
            for segment in stroke.segments
            if isinstance(segment, ArcSeg)
        ]
        after = [
            segment
            for stroke in optimized.strokes
            for segment in stroke.segments
            if isinstance(segment, ArcSeg)
        ]
        assert len(forward) == len(after) == 1
        assert abs(after[0].sweep_deg) == pytest.approx(abs(forward[0].sweep_deg), abs=1e-9)
        assert after[0].radius == pytest.approx(forward[0].radius, abs=BOUNDS_TOL_INCHES)
        # Same circle, same swept region, possibly the other way round.
        assert abs(after[0].center) == pytest.approx(abs(forward[0].center), abs=BOUNDS_TOL_INCHES)
        assert after[0].bounds() == pytest.approx(forward[0].bounds(), abs=BOUNDS_TOL_INCHES)


class TestJunctionStitch:
    """A pen-up is removed only where it was a zero-distance move."""

    def test_a_tip_to_tail_run_collapses_to_one_cut(self) -> None:
        """Contours sharing junctions engrave as one continuous stroke."""
        block = poly_block([0j, 1 + 0j], [1 + 0j, 1 + 1j], [1 + 1j, 0 + 1j])
        optimized, stats = optimize_toolpath_block(block, merge_tolerance_in=1e-3, report=False)

        # Three strokes end to end is two pen-ups, and both are the writer's
        # own zero-length move, so both go: 3 strokes -> 1.
        assert stats.junction_merges == 2
        assert stats.strokes_after == 1
        assert len(optimized.strokes[0].segments) == 3

    def test_a_distant_junction_is_never_stitched(self) -> None:
        """A real gap keeps its pen-up: the stitch cannot bridge material."""
        block = poly_block([0j, 1 + 0j], [1.5 + 0j, 2.5 + 0j])
        optimized, stats = optimize_toolpath_block(block, report=False)

        assert stats.junction_merges == 0
        assert stats.strokes_after == 2

    def test_the_tolerance_is_the_writers_own(self) -> None:
        """The stitch width is the writer's PU-suppression tolerance in inches."""
        # 1e-3 plotter units at 1016 units/inch: a junction this tight emits
        # byte-identically with and without the stitch.
        assert TOOLPATH_MERGE_TOLERANCE_IN == pytest.approx(1e-3 / 1016.0, rel=1e-12)
        gap = TOOLPATH_MERGE_TOLERANCE_IN * 100.0
        block = poly_block([0j, 1 + 0j], [1 + gap + 0j, 2 + 0j])
        _, stats = optimize_toolpath_block(block, report=False)

        assert stats.junction_merges == 0

    def test_a_segment_less_stroke_is_never_absorbed(self) -> None:
        """A stroke with no segments passes through the stitcher intact."""
        marker = Stroke(pen_up=5 + 5j, segments=())
        block = TextBlock(
            strokes=(
                poly_block([0j, 1 + 0j]).strokes[0],
                marker,
                poly_block([1 + 0j, 1 + 1j]).strokes[0],
            )
        )
        optimized, stats = optimize_toolpath_block(block, merge_tolerance_in=1e-3, report=False)

        # The marker carries no geometry to stitch, so it is never merged into
        # a neighbour; the pass never invents a stroke.
        assert sum(1 for stroke in optimized.strokes if not stroke.segments) == 1
        assert stats.strokes_after <= stats.strokes_before


class TestDegenerateArt:
    """Stamp art (every stroke closes on itself) has no direction signal."""

    def test_a_majority_of_closed_strokes_defers_flips_and_stitching(self) -> None:
        """Order-only routing, recorded as a deferral."""
        stamps = [
            # Closed triangles: entrance == exit, so a stroke has no direction.
            poly_block(
                [
                    complex(x, 0),
                    complex(x, 1),
                    complex(x + 0.5, 1),
                    complex(x, 0),
                ]
            )
            for x in range(6)
        ]
        block = TextBlock(strokes=tuple(stroke for chain in stamps for stroke in chain.strokes))
        closed = sum(
            1
            for stroke in block.strokes
            if abs(stroke.segments[0].start - stroke.segments[-1].end) <= 1e-9
        )
        assert closed > DEGENERATE_RATIO_DEFER * len(block.strokes)

        optimized, stats = optimize_toolpath_block(block, report=False)

        assert "degenerate_majority" in stats.skipped
        assert stats.direction_flips == 0
        assert stats.junction_merges == 0
        assert stats.travel_after <= stats.travel_before + 1e-9
        assert stats.strokes_after == stats.strokes_before
        assert len(optimized.strokes) == len(block.strokes)

    def test_closed_contours_keep_their_order_signal_when_sparse(self) -> None:
        """One closed stroke among open ones does not defer the whole pass."""
        closed = poly_block([0j, 1 + 0j, 1 + 1j, 0j])
        open_ones = [poly_block([complex(x, 3), complex(x, 4)]) for x in range(4)]
        block = TextBlock(
            strokes=closed.strokes
            + tuple(stroke for chain in open_ones for stroke in chain.strokes)
        )
        _, stats = optimize_toolpath_block(block, report=False)

        assert "degenerate_majority" not in stats.skipped


class TestKnob:
    """``optimize_toolpath`` is honored, and it is a toolpath-only field."""

    def test_disabled_reproduces_the_saved_order(self) -> None:
        """``false`` returns the block object, untouched, and says why."""
        block = block_of(DINO_FIXTURE)
        optimized, stats = optimize_toolpath_block(block, enabled=False, report=False)

        assert optimized is block
        assert stats.enabled is False
        assert stats.skipped == ("disabled",)
        assert stats.travel_before == stats.travel_after == 0.0

    def test_the_loader_passes_the_knob_through(self) -> None:
        """``optimize_toolpath: false`` reaches the loader and keeps file order."""
        on = load_toolpath_geometry(str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent)
        off = load_toolpath_geometry(
            str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent, optimize=False
        )

        assert on.optimization is not None and on.optimization.enabled
        assert on.optimization.travel_after < on.optimization.travel_before
        assert off.optimization is not None
        assert off.optimization.skipped == ("disabled",)
        assert off.optimization.travel_before == off.optimization.travel_after == 0.0
        # A disabled item is the historical block: the pass never ran, so the
        # file's own stroke order survives, and it differs from the routed one.
        assert strokes_of(off.block) == strokes_of(on.block)
        assert [stroke.pen_up for stroke in off.block.strokes] != [
            stroke.pen_up for stroke in on.block.strokes
        ]

    def test_the_knob_is_declared_on_the_schema_entry(self) -> None:
        """A toolpath entry accepts the flag; the default is unset (true)."""
        entry = ContentEntry.model_validate({"toolpath": "art.plt", "optimize_toolpath": False})
        assert entry.optimize_toolpath is False
        assert ContentEntry.model_validate({"toolpath": "art.plt"}).optimize_toolpath is None

    def test_the_knob_is_rejected_on_a_text_line(self) -> None:
        """The gate rejects it by construction -- never a silently ignored field."""
        with pytest.raises(ValueError, match="optimize_toolpath"):
            ContentEntry.model_validate({"text": "HELLO", "optimize_toolpath": False})
        with pytest.raises(ValueError, match="optimize_toolpath"):
            LabelSpec(
                id="l1",
                width=3.0,
                height=1.0,
                content=[ContentEntry(text="HELLO", optimize_toolpath=False)],
            )


class TestDeterminismAndCaching:
    """Identical input always engraves identical output."""

    def test_two_loads_produce_the_same_stroke_order(self) -> None:
        """The tour is deterministic (no seeded-random strategy)."""
        first = block_of(DINO_FIXTURE)
        clear_toolpath_cache()
        second = block_of(DINO_FIXTURE)

        assert [stroke.pen_up for stroke in first.strokes] == [
            stroke.pen_up for stroke in second.strokes
        ]

    def test_one_file_is_optimized_once_per_transform(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cache stores post-optimization geometry (re-resolves are free)."""
        calls: List[str] = []
        real = optimize_toolpath_block

        def counting(block: TextBlock, **kwargs: Any) -> Tuple[TextBlock, Any]:
            calls.append(str(kwargs.get("file", "")))
            return real(block, **kwargs)

        monkeypatch.setattr("plt_optimizer.generate.toolpath.optimize_toolpath_block", counting)
        load_toolpath_geometry(str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent)
        load_toolpath_geometry(str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent)

        assert len(calls) == 1

    def test_a_different_transform_routes_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The pre-pass knobs and the transform are in the cache key."""
        calls: List[str] = []
        real = optimize_toolpath_block

        def counting(block: TextBlock, **kwargs: Any) -> Tuple[TextBlock, Any]:
            calls.append(str(kwargs.get("file", "")))
            return real(block, **kwargs)

        monkeypatch.setattr("plt_optimizer.generate.toolpath.optimize_toolpath_block", counting)
        load_toolpath_geometry(str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent, optimize=True)
        load_toolpath_geometry(str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent, optimize=False)
        load_toolpath_geometry(
            str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent, scale=2.0, optimize=True
        )

        # Every distinct (transform, pre-pass) combination is its own cache
        # entry, so each is visited once; a repeat of the same one is free.
        assert len(calls) == 3
        load_toolpath_geometry(str(DINO_FIXTURE), base_dir=DINO_FIXTURE.parent, optimize=True)
        assert len(calls) == 3


@contextmanager
def log_lines(logger_name: str = "plt_optimizer.generate.toolpath_optimize") -> Iterator[List[str]]:
    """Collect records of one logger.

    The package logger sets ``propagate = False`` (dual-logging topology), so
    ``caplog``'s root handler never sees it; a handler on the module logger is
    the only way to observe what the pre-pass reports.
    """
    records: List[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    logger = logging.getLogger(logger_name)
    handler = _Collect()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


class TestReporting:
    """Every optimization is measured and logged (AGENTS.md)."""

    def test_the_stats_dict_is_json_ready(self) -> None:
        """The report block carries inches, percentages and deferrals."""
        stats = ToolpathOptimizationStats(
            file="art/logo.plt",
            strokes_before=149,
            strokes_after=148,
            travel_before=855.0218,
            travel_after=58.8839,
            direction_flips=71,
            junction_merges=1,
            skipped=("degenerate_majority",),
        )
        payload = stats.as_dict()

        assert payload["file"] == "art/logo.plt"
        assert payload["distance_saved_inches"] == pytest.approx(796.1379, abs=1e-4)
        assert payload["percent_saved"] == pytest.approx(93.113, abs=1e-3)
        assert payload["skipped"] == ["degenerate_majority"]
        assert stats.percent_saved == pytest.approx(93.113, abs=1e-3)

    def test_a_zero_travel_record_reports_zero_percent(self) -> None:
        """A declined pass cannot divide by zero."""
        assert ToolpathOptimizationStats().percent_saved == 0.0

    def test_the_summary_block_aggregates_items(self) -> None:
        """Totals and per-item rows reach ``summary.txt`` / ``report.json``."""
        block = summarize_toolpath_optimizations(
            [
                ToolpathOptimizationStats(
                    file="a.plt",
                    strokes_before=3,
                    strokes_after=2,
                    travel_before=4.0,
                    travel_after=1.0,
                    junction_merges=1,
                ),
                ToolpathOptimizationStats(
                    file="b.plt",
                    strokes_before=2,
                    strokes_after=2,
                    enabled=False,
                    skipped=("disabled",),
                ),
            ]
        )

        assert block["items"] == 2
        assert block["strokes_before"] == 5
        assert block["strokes_after"] == 4
        assert block["travel_before_inches"] == pytest.approx(4.0)
        assert block["distance_saved_inches"] == pytest.approx(3.0)
        assert block["items_detail"][1]["skipped"] == ["disabled"]

        lines = format_toolpath_optimization_lines(block)
        assert lines[0] == "Toolpath pre-pass:"
        assert "2 item(s)" in lines[1]
        assert "rapid travel 4.000in -> 1.000in (75.0%)" in lines[1]
        assert any("a.plt" in line for line in lines)
        assert any("[skipped: disabled]" in line for line in lines)

    def test_a_quiet_pass_logs_nothing(self) -> None:
        """The standard path stays clean (headless watch service)."""
        block = block_of(DINO_FIXTURE)
        optimized, _ = optimize_toolpath_block(block, report=False)

        with log_lines() as lines:
            # Already toured: the pass declines, and a decline is not news.
            optimize_toolpath_block(optimized, file="dino.plt", report=True)

        assert not [line for line in lines if "toolpath pre-pass" in line]

    def test_a_pass_that_gained_logs_one_line(self) -> None:
        """The gain is measured and logged at INFO, one line per item."""
        block = block_of(DINO_FIXTURE)

        with log_lines() as lines:
            _, stats = optimize_toolpath_block(block, file="sub/dino.plt", report=True)

        matched = [line for line in lines if "toolpath pre-pass" in line]
        assert len(matched) == 1
        assert "sub/dino.plt" in matched[0]
        assert "148 strokes" in matched[0]
        assert "71 reversed" in matched[0]
        assert "1 merged" in matched[0]
        assert f"({stats.percent_saved:.1f}%)" in matched[0]
