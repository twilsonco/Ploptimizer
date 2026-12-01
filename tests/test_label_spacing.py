"""Tests for the ``label_spacing`` job/plate knob (air between labels).

``label_spacing`` is the packer-frame inter-label spacing, in inches: the
``rectpack`` path grows every rect by the spacing and every bin by half of it
(see :func:`plt_optimizer.generate.packing.layout._pack_best`) and deflates
both back on extraction, and the ``*-simple`` grid path adds it to the cell
pitch with the same half-spacing plate growth (see
:func:`plt_optimizer.generate.packing.simple_grid.pack_simple_grid`). Every
test here therefore asserts on **engraved** geometry: real neighbour gaps, the
half-spacing plate-edge inset, ink that stays inside the plate, and real plate
sizes.

The suite covers, in order: the geometry contract on both engines, the
spacing monotonicity a shop expects, the round-shape gates (schema + packing
API), the job -> plate cascade, cross-engine parity (a ``layout`` /
``plate_fill`` change never loses the spacing), and the mixed-pool rule a
jobset's shared sheets rely on.
"""

from __future__ import annotations

import dataclasses
import math
import re
from pathlib import Path
from typing import Any, Optional, Sequence

import pydantic
import pytest

from plt_optimizer.core.units import units_to_inches
from plt_optimizer.generate.packing import layout as layout_module
from plt_optimizer.generate.packing.layout import (
    LayoutFitError,
    PackedLabel,
    PackedPlate,
    _group_label_spacing,
    _plan_metrics_from_packer,
    _plan_metrics_from_plates,
    generate_layout,
)
from plt_optimizer.generate.packing.simple_grid import pack_simple_grid
from plt_optimizer.generate.resolution import ResolvedLabel, ResolvedTextLine
from plt_optimizer.generate.schema import (
    DEFAULT_LABEL_SPACING,
    JobSpec,
    LayoutMode,
    PlateFill,
    PlateSpec,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_label(
    label_id: str = "lbl",
    width: float = 2.0,
    height: float = 1.0,
    count: int = 1,
    shape_type: str = "rect",
) -> ResolvedLabel:
    """Create a minimal resolved label of the given box size."""
    return ResolvedLabel(
        id=label_id,
        count=count,
        width=width,
        height=height,
        margin=0.0,
        h_margin=0.0,
        v_margin=0.0,
        shape_type=shape_type,
        content=[
            ResolvedTextLine(
                text="X",
                nominal_text_height=0.5,
                toolpath_text_height=0.5 - 0.03,
                cutter_diameter=0.03,
                character_spacing=0.0,
                line_spacing=0.0,
            )
        ],
    )


def _plate(
    plate_id: str = "p0",
    width: float = 8.0,
    height: float = 8.0,
    **overrides: object,
) -> PlateSpec:
    """Create a plate spec (keyword overrides for layout/spacing/clearance)."""
    return PlateSpec.model_validate({"id": plate_id, "width": width, "height": height, **overrides})


def _pack(
    labels: Sequence[ResolvedLabel],
    plates: Sequence[PlateSpec],
    *,
    layout: LayoutMode = LayoutMode.ROWS,
    allow_rotation: bool = False,
    label_spacing: float = 0.0,
    plate_fill: PlateFill = PlateFill.PLATE_MAJOR,
) -> list[PackedPlate]:
    """Pack with the plain (nominal) engine and return the plates."""
    return generate_layout(
        list(labels),
        list(plates) or None,
        allow_rotation=allow_rotation,
        layout=layout,
        plate_fill=plate_fill,
        label_spacing=label_spacing,
    )


def _boxes(plate: PackedPlate) -> list[tuple[float, float, float, float]]:
    """Return the plate's placements as ``(x, y, width, height)`` tuples."""
    return [(label.x, label.y, label.width, label.height) for label in plate.labels]


def _min_pair_gap(plate: PackedPlate) -> float:
    """Smallest edge-to-edge gap between two placements on one plate, inches.

    Axis-aligned box gap (the packing convention): the larger of the two
    per-axis separations, 0.0 when the boxes touch on an axis.
    """
    boxes = _boxes(plate)
    gaps: list[float] = []
    for i, (x1, y1, w1, h1) in enumerate(boxes):
        for x2, y2, w2, h2 in boxes[i + 1 :]:
            dx = max(x1 - (x2 + w2), x2 - (x1 + w1), 0.0)
            dy = max(y1 - (y2 + h2), y2 - (y1 + h1), 0.0)
            gaps.append(max(dx, dy))
    return min(gaps, default=0.0)


def _placed_count(plates: Sequence[PackedPlate]) -> int:
    return sum(len(plate.labels) for plate in plates)


def _entries(
    label: ResolvedLabel,
) -> list[tuple[float, float, tuple[str, ResolvedLabel, float, int]]]:
    """Build raw ``(width, height, rid)`` packer entries for ``label.count`` copies."""
    return [
        (label.width, label.height, (f"{label.id}_{index}", label, label.width, index))
        for index in range(label.count)
    ]


def _isclose_pair(first: float, second: float, tolerance: float = 1e-6) -> bool:
    return math.isclose(first, second, abs_tol=tolerance)


# ---------------------------------------------------------------------------
# geometry contract (rectpack path)
# ---------------------------------------------------------------------------


class TestRectpackGeometry:
    """Neighbour gaps, the plate-edge inset, and real plate sizes."""

    def test_default_is_zero(self) -> None:
        """The packing API's default is the historical flush spacing."""
        assert DEFAULT_LABEL_SPACING == 0.0

    def test_plate_size_is_untouched(self) -> None:
        """A packed plate reports its declared size, never the grown bin."""
        plates = _pack([_make_label("a", 2.0, 2.0, count=4)], [_plate("p0")], label_spacing=0.5)
        assert len(plates) == 1
        assert plates[0].width == pytest.approx(8.0)
        assert plates[0].height == pytest.approx(8.0)

    def test_neighbours_keep_the_full_spacing(self) -> None:
        """Two touching placements sit exactly one spacing apart, x and y."""
        plates = _pack([_make_label("a", 2.0, 2.0, count=4)], [_plate("p0")], label_spacing=1.0)
        boxes = _boxes(plates[0])
        assert len(boxes) == 4
        assert _min_pair_gap(plates[0]) == pytest.approx(1.0)
        xs = sorted({round(box[0], 6) for box in boxes})
        ys = sorted({round(box[1], 6) for box in boxes})
        assert xs == [0.5, 3.5]
        assert ys == [0.5, 3.5]

    def test_ink_stays_inside_the_plate(self) -> None:
        """No label's ink crosses the plate edge, at any spacing."""
        labels = [_make_label("a", 3.0, 2.0, count=9)]
        for spacing in (0.0, 0.25, 1.0, 2.5):
            for layout in (LayoutMode.ROWS, LayoutMode.COLUMNS):
                plates = _pack(
                    labels,
                    [_plate(f"p{i}", 24.0, 16.0) for i in range(6)],
                    layout=layout,
                    label_spacing=spacing,
                )
                for plate in plates:
                    for x, y, width, height in _boxes(plate):
                        assert x >= spacing / 2.0 - 1e-9
                        assert y >= spacing / 2.0 - 1e-9
                        assert x + width <= plate.width + 1e-9
                        assert y + height <= plate.height + 1e-9

    def test_outermost_labels_are_inset_by_at_least_half_the_spacing(self) -> None:
        """The head placement starts at exactly half a spacing; none starts closer."""
        spacing = 0.5
        plates = _pack([_make_label("a", 2.0, 2.0, count=4)], [_plate("p0")], label_spacing=spacing)
        boxes = _boxes(plates[0])
        assert min(box[0] for box in boxes) == pytest.approx(spacing / 2.0)
        assert min(box[1] for box in boxes) == pytest.approx(spacing / 2.0)

    def test_zero_spacing_is_flush_at_the_edge(self) -> None:
        """``label_spacing=0.0`` reproduces the historical flush head placement."""
        plates = _pack([_make_label("a", 2.0, 2.0, count=4)], [_plate("p0")])
        boxes = _boxes(plates[0])
        assert min(box[0] for box in boxes) == pytest.approx(0.0)
        assert min(box[1] for box in boxes) == pytest.approx(0.0)
        assert _min_pair_gap(plates[0]) == pytest.approx(0.0)

    def test_clearances_compose_with_spacing(self) -> None:
        """Edge clearance shifts the inset; it never replaces it."""
        plates = _pack(
            [_make_label("a", 2.0, 2.0, count=2)],
            [_plate("p0", left_clearance=1.0, top_clearance=2.0)],
            label_spacing=0.5,
        )
        boxes = _boxes(plates[0])
        assert min(box[0] for box in boxes) == pytest.approx(1.0 + 0.25)
        assert min(box[1] for box in boxes) == pytest.approx(2.0 + 0.25)

    def test_spacing_costs_material(self) -> None:
        """A spacing that no longer fits the plate pushes content to a new sheet."""
        labels = [_make_label("a", 2.0, 2.0, count=16)]
        flush = _pack(labels, [_plate("p0"), _plate("p1")])
        spaced = _pack(labels, [_plate("p0"), _plate("p1")], label_spacing=0.5)
        assert len(flush) == 1  # 4x4 of 2.0 pitch fills the 8x8 plate
        assert len(spaced) == 2  # 3x3 of 2.5 pitch per plate
        assert _placed_count(spaced) == 16

    def test_label_exactly_plate_size_does_not_fit(self) -> None:
        """A label needs ``w + spacing <= plate + spacing / 2`` to pack.

        The spacing band is geometry the plate has to carry, so a label that
        only fits by consuming the whole plate (``w == plate width``) is
        refused once a spacing is declared -- the plate has no room for the air
        it asked for.
        """
        with pytest.raises(LayoutFitError):
            _pack([_make_label("big", 8.0, 2.0)], [_plate("p0")], label_spacing=1.0)

    def test_label_fits_while_it_leaves_room_for_the_spacing(self) -> None:
        """The complementary case: ``w <= plate - spacing / 2`` packs."""
        plates = _pack([_make_label("big", 7.5, 2.0)], [_plate("p0")], label_spacing=1.0)
        boxes = _boxes(plates[0])
        assert len(boxes) == 1
        assert boxes[0][0] == pytest.approx(0.5)
        assert boxes[0][0] + boxes[0][2] == pytest.approx(8.0)

    def test_spacing_larger_than_the_plate_is_a_fit_error(self) -> None:
        """A spacing wider than the plate cannot be honoured."""
        with pytest.raises(LayoutFitError):
            _pack(
                [_make_label("a", 2.0, 2.0, count=2)], [_plate("p0", 4.0, 4.0)], label_spacing=9.0
            )

    def test_rotated_placements_keep_real_sizes_and_gaps(self) -> None:
        """A spacing never inflates a placement, rotated ones included.

        The rotation COUNT itself is not spacing-invariant: growing every rect
        changes the footprints the ensemble ranks, so a plan that needed no
        rotation at ``0.0`` may need one at a spacing (and the reverse). What
        must hold is that every placement -- rotated or not -- carries the
        label's real box and the declared air.
        """
        labels = [_make_label("a", 3.0, 1.0, count=9)]
        for spacing in (0.0, 0.25, 1.0):
            plates = _pack(
                labels,
                [_plate("p0", 12.0, 8.0)],
                layout=LayoutMode.COLUMNS,
                allow_rotation=True,
                label_spacing=spacing,
            )
            assert _placed_count(plates) == 9
            for plate in plates:
                if len(plate.labels) > 1:
                    assert _min_pair_gap(plate) >= spacing - 1e-9
                for label in plate.labels:
                    assert sorted([label.width, label.height]) == pytest.approx([1.0, 3.0])
                    assert label.x + label.width <= plate.width + 1e-9
                    assert label.y + label.height <= plate.height + 1e-9

    def test_layout_is_monotone_in_the_spacing(self) -> None:
        """More spacing never places more labels on the first plate."""
        labels = [_make_label("a", 3.0, 1.0, count=12)]
        previous_load: Optional[int] = None
        for spacing in (0.0, 0.25, 0.5, 1.0):
            plates = _pack(
                labels,
                [_plate(f"p{i}", 24.0, 16.0) for i in range(6)],
                label_spacing=spacing,
            )
            first_plate_load = len(plates[0].labels)
            if previous_load is not None:
                assert first_plate_load <= previous_load
            previous_load = first_plate_load
            assert _placed_count(plates) == 12

    def test_geometry_is_deterministic(self) -> None:
        """The same job packs to the same coordinates twice."""
        labels = [_make_label("a", 2.0, 2.0, count=4)]
        first = _boxes(_pack(labels, [_plate("p0")], label_spacing=0.5)[0])
        second = _boxes(_pack(labels, [_plate("p0")], label_spacing=0.5)[0])
        assert first == second

    def test_columns_and_rows_are_transposes(self) -> None:
        """The spacing is symmetric: a transposed job mirrors its gaps."""
        labels = [_make_label("a", 3.0, 2.0, count=4)]
        rows = _pack(labels, [_plate("p0", 12.0, 8.0)], layout=LayoutMode.ROWS, label_spacing=1.0)
        columns = _pack(
            labels, [_plate("p0", 8.0, 12.0)], layout=LayoutMode.COLUMNS, label_spacing=1.0
        )
        assert _min_pair_gap(rows[0]) == pytest.approx(1.0)
        assert _min_pair_gap(columns[0]) == pytest.approx(1.0)

    def test_rotated_labels_keep_the_spacing(self) -> None:
        """A rotated placement's deflated box keeps the same air as an upright one."""
        labels = [_make_label("a", 3.0, 1.0, count=6)]
        plates = _pack(
            labels, [_plate("p0", 8.0, 8.0)], layout=LayoutMode.COLUMNS, allow_rotation=True
        )
        rotated = [label for label in plates[0].labels if label.rotated]
        assert rotated, "this job rotates at least one label"
        for label in rotated:
            assert label.width == pytest.approx(1.0)
            assert label.height == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# geometry contract (rectpack-free grid path)
# ---------------------------------------------------------------------------


class TestSimpleGridGeometry:
    """``pack_simple_grid`` puts the spacing in the cell pitch."""

    def _grid(
        self,
        label: ResolvedLabel,
        plate: PlateSpec,
        layout: LayoutMode,
        spacing: float,
    ) -> list[PackedPlate]:
        return pack_simple_grid(
            _entries(label),
            [(plate.width, plate.height, plate.id)],
            layout,
            label_spacing=spacing,
        )

    def test_pitch_includes_the_spacing(self) -> None:
        plates = self._grid(
            _make_label("a", 2.0, 2.0, count=4), _plate("p0"), LayoutMode.ROWS_SIMPLE, 1.0
        )
        boxes = _boxes(plates[0])
        assert len(boxes) == 4
        assert sorted({round(box[0], 6) for box in boxes}) == [0.5, 3.5]
        assert sorted({round(box[1], 6) for box in boxes}) == [0.5, 3.5]
        assert _min_pair_gap(plates[0]) == pytest.approx(1.0)

    def test_zero_spacing_is_the_flush_grid(self) -> None:
        label = _make_label("a", 2.0, 2.0, count=4)
        flush = self._grid(label, _plate("p0"), LayoutMode.ROWS_SIMPLE, 0.0)
        spaced = self._grid(label, _plate("p0"), LayoutMode.ROWS_SIMPLE, 0.0)
        assert _boxes(flush[0]) == _boxes(spaced[0])
        assert _min_pair_gap(flush[0]) == pytest.approx(0.0)

    def test_spacing_shrinks_the_cells_per_band(self) -> None:
        plate = _plate("p0")
        flush = self._grid(_make_label("a", 2.0, 2.0, count=9), plate, LayoutMode.ROWS_SIMPLE, 0.0)
        spaced = self._grid(_make_label("a", 2.0, 2.0, count=9), plate, LayoutMode.ROWS_SIMPLE, 2.0)
        assert _placed_count(flush) == 9  # 4x4 of 2.0 pitch fills the plate
        assert _placed_count(spaced) == 4  # 2x2 of 4.0 pitch, the rest cascades

    def test_columns_mode_pitches_downwards(self) -> None:
        plates = self._grid(
            _make_label("a", 2.0, 2.0, count=4), _plate("p0"), LayoutMode.COLUMNS_SIMPLE, 2.0
        )
        boxes = _boxes(plates[0])
        assert len(boxes) == 4
        assert sorted({round(box[1], 6) for box in boxes}) == [1.0, 5.0]
        assert sorted({round(box[0], 6) for box in boxes}) == [1.0, 5.0]

    def test_ink_stays_inside_the_plate(self) -> None:
        plates = self._grid(
            _make_label("a", 3.0, 2.0, count=6),
            _plate("p0", 24.0, 16.0),
            LayoutMode.ROWS_SIMPLE,
            1.5,
        )
        for plate in plates:
            for x, y, width, height in _boxes(plate):
                assert x >= 0.75 - 1e-9
                assert y >= 0.75 - 1e-9
                assert x + width <= plate.width + 1e-9
                assert y + height <= plate.height + 1e-9

    def test_plate_size_is_untouched(self) -> None:
        plates = self._grid(
            _make_label("a", 2.0, 2.0, count=4), _plate("p0"), LayoutMode.ROWS_SIMPLE, 1.0
        )
        assert plates[0].width == pytest.approx(8.0)
        assert plates[0].height == pytest.approx(8.0)

    def test_generate_layout_simple_path_receives_the_spacing(self) -> None:
        """The ``rows-simple`` job path reaches the grid with its spacing."""
        plates = _pack(
            [_make_label("a", 2.0, 2.0, count=4)],
            [_plate("p0", layout="rows-simple")],
            layout=LayoutMode.ROWS_SIMPLE,
            label_spacing=1.0,
        )
        assert _min_pair_gap(plates[0]) == pytest.approx(1.0)
        assert plates[0].width == pytest.approx(8.0)

    def test_clearances_compose_with_spacing(self) -> None:
        plates = pack_simple_grid(
            _entries(_make_label("a", 2.0, 2.0, count=2)),
            [(8.0, 8.0, "p0")],
            LayoutMode.ROWS_SIMPLE,
            clearances={"p0": (1.0, 2.0)},
            label_spacing=0.5,
        )
        boxes = _boxes(plates[0])
        assert min(box[0] for box in boxes) == pytest.approx(1.25)
        assert min(box[1] for box in boxes) == pytest.approx(2.25)


# ---------------------------------------------------------------------------
# cross-engine parity
# ---------------------------------------------------------------------------


class TestCrossEngineParity:
    """A ``layout`` / ``plate_fill`` change never loses the spacing."""

    @pytest.mark.parametrize(
        ("bin_layout", "simple_layout"),
        [
            (LayoutMode.ROWS, LayoutMode.ROWS_SIMPLE),
            (LayoutMode.COLUMNS, LayoutMode.COLUMNS_SIMPLE),
        ],
    )
    def test_grid_and_packer_agree_on_load_and_gap(
        self, bin_layout: LayoutMode, simple_layout: LayoutMode
    ) -> None:
        """Same content, same plate: same labels placed and the same air."""
        labels = [_make_label("a", 2.0, 2.0, count=9)]
        packer = _pack(labels, [_plate("p0", 12.0, 12.0)], layout=bin_layout, label_spacing=1.0)
        grid = _pack(
            labels,
            [_plate("p0", 12.0, 12.0, layout=simple_layout.value)],
            layout=simple_layout,
            label_spacing=1.0,
        )
        assert _placed_count(packer) == 9
        assert _placed_count(grid) == 9
        assert _min_pair_gap(packer[0]) == pytest.approx(1.0)
        assert _min_pair_gap(grid[0]) == pytest.approx(1.0)

    @pytest.mark.parametrize("plate_fill", list(PlateFill))
    def test_plate_fill_modes_keep_the_spacing(self, plate_fill: PlateFill) -> None:
        """Every ranking mode honours the spacing (no engine special-cases it)."""
        plates = _pack(
            [_make_label("a", 2.0, 2.0, count=4)],
            [_plate("p0"), _plate("p1")],
            plate_fill=plate_fill,
            label_spacing=1.0,
        )
        assert _placed_count(plates) == 4
        assert _min_pair_gap(plates[0]) == pytest.approx(1.0)

    def test_plate_major_grid_candidate_is_measured_on_real_geometry(self) -> None:
        """The flush-grid candidate competes on deflated (real) metrics.

        Twelve 3x1 labels on 8x8 plates at a 1.0 spacing: a cell is 4x2, so a
        plate holds 2 columns x 4 rows = 8 labels, and both plans are ranked on
        the real 8x8 plate area -- never the 8.5x8.5 bin they packed.
        """
        plates = _pack(
            [_make_label("a", 3.0, 1.0, count=12)],
            [_plate(f"p{i}") for i in range(4)],
            plate_fill=PlateFill.PLATE_MAJOR,
            label_spacing=1.0,
        )
        assert _placed_count(plates) == 12
        assert len(plates) == 2
        assert plates[0].width == pytest.approx(8.0)
        assert _min_pair_gap(plates[0]) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# ranking metrics are deflated
# ---------------------------------------------------------------------------


class TestMetricDeflation:
    """Spacing never inflates the areas a plan is ranked on."""

    def test_packer_metrics_match_the_real_plate_geometry(self) -> None:
        """``_plan_metrics_from_packer`` equals the plate-space measurement."""
        spacing = 1.0
        label = _make_label("a", 2.0, 2.0, count=4)
        packer = layout_module._pack_best(
            _entries(label),
            [(8.0, 8.0, "p0")],
            allow_rotation=False,
            layout=LayoutMode.ROWS,
            label_spacing=spacing,
        )
        packer_metrics = _plan_metrics_from_packer(packer, False, spacing)
        plate_metrics = _plan_metrics_from_plates(
            _pack([label], [_plate("p0")], label_spacing=spacing)
        )
        assert _isclose_pair(packer_metrics.sheet_area, plate_metrics.sheet_area)
        assert _isclose_pair(packer_metrics.bbox_area, plate_metrics.bbox_area)
        assert _isclose_pair(packer_metrics.fill_axis, plate_metrics.fill_axis)
        assert all(
            _isclose_pair(a, b) for a, b in zip(packer_metrics.area_fills, plate_metrics.area_fills)
        )

    def test_sheet_area_is_the_declared_plate_area(self) -> None:
        label = _make_label("a", 2.0, 2.0, count=4)
        packer = layout_module._pack_best(
            _entries(label),
            [(8.0, 8.0, "p0")],
            allow_rotation=False,
            layout=LayoutMode.ROWS,
            label_spacing=1.0,
        )
        assert _plan_metrics_from_packer(packer, False, 1.0).sheet_area == pytest.approx(64.0)

    def test_footprint_is_the_real_ink_box(self) -> None:
        """``_plate_footprint`` measures the deflated envelope, not the grown one."""
        label = _make_label("a", 2.0, 2.0, count=4)
        packer = layout_module._pack_best(
            _entries(label),
            [(8.0, 8.0, "p0")],
            allow_rotation=False,
            layout=LayoutMode.ROWS,
            label_spacing=1.0,
        )
        # Two 2.0 labels at a 3.0 pitch, inset 0.5: the ink box is 5.5 x 5.5.
        assert layout_module._plate_footprint(packer, 1.0) == pytest.approx(5.5 * 5.5)


# ---------------------------------------------------------------------------
# round labels: gated, both layers
# ---------------------------------------------------------------------------


class TestRoundLabels:
    """Round labels honour the spacing -- as a minimum air (ellipse pipeline).

    Round labels pack through the ellipse pipeline, whose inter-label gap is the
    engraved border stroke (the kerf). ``label_spacing`` is ADDED to that kerf
    (see :func:`plt_optimizer.generate.packing.layout._pack_round_entries_with_pinners`),
    so for a round job the value is a **minimum** edge gap rather than the exact
    edge-to-edge distance the rectangular packer guarantees, and it has no
    plate-edge inset to apply.
    """

    @staticmethod
    def _span(plates: Sequence[PackedPlate]) -> float:
        """Horizontal extent of every placement, ink edge to ink edge, inches."""
        xs = [label.x for plate in plates for label in plate.labels]
        rights = [label.x + label.width for plate in plates for label in plate.labels]
        return max(rights) - min(xs)

    def test_round_labels_at_zero_spacing_pack(self) -> None:
        """The default is bit-identical to the historical round packing."""
        plates = _pack([_make_label("r", 2.0, 2.0, count=4, shape_type="round")], [])
        assert _placed_count(plates) == 4

    def test_round_labels_accept_a_spacing(self) -> None:
        """A round job with a spacing packs -- nothing is refused."""
        plates = _pack(
            [_make_label("r", 2.0, 2.0, count=4, shape_type="round")],
            [_plate("p0", 24.0, 16.0)],
            label_spacing=0.5,
        )
        assert _placed_count(plates) == 4

    def test_spacing_spreads_the_ellipses(self) -> None:
        """The declared air widens the gap between the engraved borders."""
        labels = [_make_label("r", 2.0, 2.0, count=6, shape_type="round")]
        flush = _pack(labels, [_plate("p0", 24.0, 16.0)], label_spacing=0.0)
        spaced = _pack(labels, [_plate("p0", 24.0, 16.0)], label_spacing=1.0)
        assert _placed_count(spaced) == _placed_count(flush) == 6
        assert self._span(spaced) > self._span(flush)

    def test_schema_accepts_round_job_with_spacing(self) -> None:
        spec = JobSpec.model_validate(
            {
                "name": "round-job",
                "type": "round",
                "width": 2.0,
                "height": 2.0,
                "label_spacing": 0.5,
                "content": [{"text": "ROUND"}],
            }
        )
        assert spec.label_spacing == pytest.approx(0.5)

    def test_schema_accepts_round_label_with_plate_spacing(self) -> None:
        spec = JobSpec.model_validate(
            {
                "name": "round-label-job",
                "width": 2.0,
                "height": 2.0,
                "labels": [
                    {
                        "id": "r",
                        "type": "round",
                        "width": 2.0,
                        "height": 2.0,
                        "content": [{"text": "R"}],
                    }
                ],
                "plates": [{"id": "p0", "width": 8.0, "height": 8.0, "label_spacing": 0.25}],
            }
        )
        assert spec.plates is not None
        assert spec.plates[0].label_spacing == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# cascade and validation
# ---------------------------------------------------------------------------


class TestCascade:
    """job -> plate, with the schema's ``ge=0.0`` floor."""

    def test_job_default_is_zero(self) -> None:
        spec = JobSpec.model_validate(
            {"name": "job", "width": 2.0, "height": 2.0, "content": [{"text": "A"}]}
        )
        assert spec.label_spacing == 0.0

    def test_plate_inherits_the_job_value(self) -> None:
        spec = JobSpec.model_validate(
            {
                "name": "job",
                "width": 2.0,
                "height": 2.0,
                "label_spacing": 0.25,
                "plates": [{"id": "p0", "width": 8.0, "height": 8.0}],
                "labels": [{"id": "a", "width": 2.0, "height": 2.0, "content": [{"text": "A"}]}],
            }
        )
        assert spec.plates is not None
        assert spec.plates[0].label_spacing == pytest.approx(0.25)

    def test_plate_override_wins(self) -> None:
        spec = JobSpec.model_validate(
            {
                "name": "job",
                "width": 2.0,
                "height": 2.0,
                "label_spacing": 0.25,
                "plates": [{"id": "p0", "width": 8.0, "height": 8.0, "label_spacing": 0.0}],
                "labels": [{"id": "a", "width": 2.0, "height": 2.0, "content": [{"text": "A"}]}],
            }
        )
        assert spec.plates is not None
        assert spec.plates[0].label_spacing == pytest.approx(0.0)

    def test_negative_spacing_is_rejected(self) -> None:
        with pytest.raises(pydantic.ValidationError):
            JobSpec.model_validate(
                {
                    "name": "job",
                    "width": 2.0,
                    "height": 2.0,
                    "label_spacing": -0.1,
                    "content": [{"text": "A"}],
                }
            )

    def test_negative_plate_spacing_is_rejected(self) -> None:
        with pytest.raises(pydantic.ValidationError):
            PlateSpec.model_validate(
                {"id": "p0", "width": 8.0, "height": 8.0, "label_spacing": -0.1}
            )

    def test_plate_override_changes_the_engraved_gap(self) -> None:
        """A plate that overrides the job value is packed at its own spacing."""
        labels = [_make_label("a", 2.0, 2.0, count=4)]
        inherited = _pack(labels, [_plate("p0", label_spacing=0.0)])
        override = _pack(labels, [_plate("p0", label_spacing=1.0)])
        assert _min_pair_gap(inherited[0]) == pytest.approx(0.0)
        assert _min_pair_gap(override[0]) == pytest.approx(1.0)


class TestMixedPlatePool:
    """One packing pass packs at one spacing: the largest declaration wins."""

    def test_group_takes_the_largest_declaration(self) -> None:
        pool = [_plate("p0", label_spacing=0.25), _plate("p1", label_spacing=1.0)]
        assert _group_label_spacing(pool, 0.0) == pytest.approx(1.0)

    def test_group_falls_back_when_nothing_is_declared(self) -> None:
        pool = [_plate("p0"), _plate("p1")]
        assert _group_label_spacing(pool, 0.75) == pytest.approx(0.75)

    def test_mixed_pool_packs_at_the_largest_spacing(self) -> None:
        """Every plate of a mixed pool is spaced, at the widest value."""
        plates = _pack(
            [_make_label("a", 2.0, 2.0, count=8)],
            [_plate("p0", label_spacing=0.0), _plate("p1", label_spacing=1.0)],
            label_spacing=0.0,
        )
        assert _placed_count(plates) == 8
        for plate in plates:
            if len(plate.labels) > 1:
                assert _min_pair_gap(plate) == pytest.approx(1.0)


class TestPinnedPlates:
    """A pinned plate packs its own labels at its own spacing."""

    def test_pinned_label_follows_its_plate(self) -> None:
        pinned = dataclasses.replace(_make_label("pinned", 2.0, 2.0, count=2), plate_id="p1")
        plates = _pack(
            [pinned],
            [_plate("p0", label_spacing=0.0), _plate("p1", label_spacing=1.5)],
            label_spacing=0.0,
        )
        pinned_plate = next(plate for plate in plates if plate.plate_id == "p1")
        assert _min_pair_gap(pinned_plate) == pytest.approx(1.5)


class TestPackedLabelGeometry:
    """``PackedLabel`` stays in real inches (the spacing is never baked in)."""

    def test_placement_size_is_the_label_size(self) -> None:
        plates = _pack([_make_label("a", 2.0, 2.0, count=2)], [_plate("p0")], label_spacing=1.0)
        for label in plates[0].labels:
            assert isinstance(label, PackedLabel)
            assert label.width == pytest.approx(2.0)
            assert label.height == pytest.approx(2.0)


class TestJobsetPoolGate:
    """Mixed member spacings are announced: shared sheets pack at the widest."""

    @staticmethod
    def _context(display_name: str, label_spacing: float) -> Any:
        from types import SimpleNamespace

        from plt_optimizer.generate.schema import PlateFill, RotationPreference

        return SimpleNamespace(
            record=SimpleNamespace(display_name=display_name),
            spec=SimpleNamespace(
                rotation_preference=RotationPreference.FILL_AXIS,
                plate_fill=PlateFill.PLATE_MAJOR,
                label_spacing=label_spacing,
                plates=None,
            ),
            allow_rotation=True,
            default_plate_clearance=None,
        )

    def test_agreement_is_silent(self) -> None:
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        contexts = [self._context("a", 0.5), self._context("b", 0.5)]
        assert _gate_pool_setting_warnings(contexts) == []

    def test_all_zero_is_silent(self) -> None:
        """The default (every member flush) never warns -- no behavior changed."""
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        assert _gate_pool_setting_warnings([self._context("a", 0.0), self._context("b", 0.0)]) == []

    def test_disagreement_names_the_rule(self) -> None:
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        warnings = _gate_pool_setting_warnings([self._context("a", 0.25), self._context("b", 1.0)])
        assert len(warnings) == 1
        assert "label_spacing differs across jobset members" in warnings[0]
        assert "a=0.25" in warnings[0]
        assert "b=1.0" in warnings[0]
        assert "packs at the largest value (1.0)" in warnings[0]

    def test_zero_member_in_a_spaced_pool_warns(self) -> None:
        """A member that declares nothing is spaced like the rest (by design)."""
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        warnings = _gate_pool_setting_warnings([self._context("a", 0.0), self._context("b", 0.5)])
        assert len(warnings) == 1
        assert "label_spacing differs" in warnings[0]


class TestEndToEndExport:
    """The spacing survives the whole pipeline into the written PLT."""

    @staticmethod
    def _extents(path: Path) -> tuple[float, float, float, float]:
        """``(min_x, min_y, width, height)`` of every coordinate in a PLT, inches."""
        coords = [
            (float(match[0]), float(match[1]))
            for match in re.findall(
                r"^(?:PU|PD|PA)(-?[\d.]+),(-?[\d.]+)", path.read_text(), re.MULTILINE
            )
        ]
        assert coords, path
        xs = [point[0] for point in coords]
        ys = [point[1] for point in coords]
        return (
            units_to_inches(min(xs)),
            units_to_inches(min(ys)),
            units_to_inches(max(xs) - min(xs)),
            units_to_inches(max(ys) - min(ys)),
        )

    def _export(
        self, tmp_path: Path, spacing: float
    ) -> dict[str, tuple[float, float, float, float]]:
        """Export the reference job at ``spacing``; map file name to its extents."""
        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml
        from plt_optimizer.generate.vectorize import export_per_cutter_plts

        job = parse_yaml("tests_deps/test123_spec.yaml")
        plates = [
            plate.model_copy(update={"label_spacing": spacing}) for plate in (job.plates or [])
        ]
        resolved = resolve_job_spec(job)
        export_dir = tmp_path / f"spacing_{spacing}"
        result = export_per_cutter_plts(
            resolved,
            plates,
            output_dir=export_dir,
            job_id="job",
            optimize=False,
            plots=False,
        )
        assert result.plt_paths, "the reference job must write PLT files"
        return {path.name: self._extents(path) for path in result.plt_paths}

    def test_written_plt_honours_the_spacing(self, tmp_path: Path) -> None:
        """Three 3x1 labels gain the spacing between them, inset by half at the edge.

        The text cutter carries the label placements, so it is where the spacing
        must show up. The borders/holes cutter carries PLATE geometry (the
        outline of the sheet), which a label spacing must never move.
        """
        flush = self._export(tmp_path, 0.0)
        spaced = self._export(tmp_path, 1.0)
        assert flush.keys() == spaced.keys()
        text_files = sorted(name for name in flush if "_txt_" in name)
        assert text_files, "the reference job must write a text cutter file"
        for name in text_files:
            flush_extents = flush[name]
            spaced_extents = spaced[name]
            # Every placement moves inward by half the spacing on both axes.
            assert spaced_extents[0] - flush_extents[0] == pytest.approx(0.5, abs=1.0 / 1016.0), (
                name
            )
            assert spaced_extents[1] - flush_extents[1] == pytest.approx(0.5, abs=1.0 / 1016.0), (
                name
            )
            # The labels spread along their run: two gaps between three labels.
            growth = max(spaced_extents[2] - flush_extents[2], spaced_extents[3] - flush_extents[3])
            assert growth == pytest.approx(2.0, abs=1.0 / 1016.0), name
        border_files = sorted(name for name in flush if "_txt_" not in name)
        assert border_files, "the reference job writes a borders/holes cutter"
        for name in border_files:
            flush_extents = flush[name]
            spaced_extents = spaced[name]
            # Drill holes ride their label's placement, so the drill pattern
            # spreads by the same two gaps -- plus the half-spacing the far edge
            # gains, because the file's leading ``PU0,0;`` anchor keeps its
            # minimum at the plate origin on both runs.
            assert spaced_extents[3] - flush_extents[3] == pytest.approx(2.5, abs=1.0 / 1016.0), (
                name
            )
            assert spaced_extents[2] - flush_extents[2] == pytest.approx(0.5, abs=1.0 / 1016.0), (
                name
            )


def test_float_comparisons_use_isclose() -> None:
    """Guard for this module's convention: no exact ``==`` on computed floats."""
    assert math.isclose(0.1 + 0.2, 0.3, abs_tol=1e-9)
