"""Tests for the layout engine that packs ResolvedLabel objects onto plates."""

from __future__ import annotations

import dataclasses
import logging
import math
import re
from pathlib import Path
from typing import Optional

import pytest

from plt_optimizer.generate.packing.layout import (
    DEFAULT_PLATE_HEIGHT,
    DEFAULT_PLATE_WIDTH,
    DEFAULT_ROUND_CLEARANCE_IN,
    LayoutFitError,
    PackedLabel,
    PackedPlate,
    _default_clearance_map,
    _extract_packed_plates,
    _plate_clearances,
    _plate_footprint,
    _render_labels_cache,
    generate_layout,
    generate_layout_with_bounds,
    unroll_labels,
)
from plt_optimizer.generate.resolution import ResolvedLabel, ResolvedTextLine
from plt_optimizer.generate.schema import JobSpec, LayoutMode, PlateSpec


def _make_label(
    label_id: str = "lbl",
    width: float = 2.0,
    height: float = 1.0,
    count: int = 1,
    margin: float = 0.0,
    order: Optional[int] = None,
) -> ResolvedLabel:
    """Helper to create a ResolvedLabel with minimal boilerplate."""
    return ResolvedLabel(
        id=label_id,
        count=count,
        width=width,
        height=height,
        margin=margin,
        h_margin=margin,
        v_margin=margin,
        order=order,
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


class TestUnrollLabels:
    """Tests for the label unrolling helper."""

    def test_single_label_single_count(self) -> None:
        """A label with count=1 should produce one rectangle."""
        labels = [_make_label(label_id="a", width=2.0, height=1.0)]
        rects = unroll_labels(labels)
        assert len(rects) == 1
        assert rects[0][0] == 2.0  # pack_width
        assert rects[0][1] == 1.0  # pack_height
        assert rects[0][2] == "a_0"  # rect_id
        assert rects[0][3] is labels[0]  # source_label reference

    def test_label_with_count(self) -> None:
        """A label with count=3 should produce three rectangles."""
        labels = [_make_label(label_id="b", count=3)]
        rects = unroll_labels(labels)
        assert len(rects) == 3
        assert [r[2] for r in rects] == ["b_0", "b_1", "b_2"]

    def test_margin_added_to_packing_dimensions(self) -> None:
        """Margin is NOT included in packing dimensions.

        Margin is applied during rendering only, not in packing.
        This ensures adjacent labels pack coincident with no gaps.
        """
        labels = [_make_label(width=2.0, height=1.0, margin=0.25)]
        rects = unroll_labels(labels)
        # pack_width = 2.0 (no margin added)
        # pack_height = 1.0 (no margin added)
        assert math.isclose(rects[0][0], 2.0)
        assert math.isclose(rects[0][1], 1.0)

    def test_multiple_labels(self) -> None:
        """Multiple labels should each produce their own rectangles."""
        labels = [
            _make_label(label_id="a", count=2),
            _make_label(label_id="b", count=1),
        ]
        rects = unroll_labels(labels)
        assert len(rects) == 3
        assert [r[2] for r in rects] == ["a_0", "a_1", "b_0"]

    def test_empty_label_list(self) -> None:
        """An empty label list should produce no rectangles."""
        rects = unroll_labels([])
        assert rects == []


class TestGenerateLayoutUnbounded:
    """Tests for unbounded mode (auto-allocation)."""

    def test_single_label_packed(self) -> None:
        """A single label should be packed onto one default plate."""
        labels = [_make_label(width=2.0, height=1.0)]
        plates = generate_layout(labels)
        assert len(plates) == 1
        assert len(plates[0].labels) == 1
        assert plates[0].labels[0].label_id == "lbl_0"
        assert math.isclose(plates[0].width, DEFAULT_PLATE_WIDTH)
        assert math.isclose(plates[0].height, DEFAULT_PLATE_HEIGHT)

    def test_multiple_labels_one_plate(self) -> None:
        """Labels that fit should be packed onto a single plate."""
        labels = [
            _make_label(label_id="a", width=2.0, height=1.0),
            _make_label(label_id="b", width=2.0, height=1.0),
            _make_label(label_id="c", width=2.0, height=1.0),
        ]
        plates = generate_layout(labels)
        assert len(plates) == 1
        assert len(plates[0].labels) == 3

    def test_label_exceeding_default_plate_raises(self) -> None:
        """A label larger than 24x16 should raise LayoutFitError."""
        labels = [_make_label(width=25.0, height=17.0)]
        with pytest.raises(LayoutFitError) as exc_info:
            generate_layout(labels)
        assert "exceed the maximum plate size" in str(exc_info.value)

    def test_default_plate_ids(self) -> None:
        """Auto-allocated plates should have predictable default IDs."""
        labels = [_make_label(width=2.0, height=1.0)]
        plates = generate_layout(labels)
        assert plates[0].plate_id == "default_plate_1"

    def test_empty_labels_returns_empty(self) -> None:
        """An empty label list should return no plates."""
        plates = generate_layout([])
        assert plates == []


class TestGenerateLayoutConstrained:
    """Tests for constrained mode (user-specified plates)."""

    def test_uses_provided_plate_id(self) -> None:
        """Constrained mode should use the user's plate ID."""
        labels = [_make_label(width=2.0, height=1.0)]
        plates = [PlateSpec(id="my_plate", width=24.0, height=12.0)]
        result = generate_layout(labels, plates)
        assert len(result) == 1
        assert result[0].plate_id == "my_plate"
        assert math.isclose(result[0].width, 24.0)
        assert math.isclose(result[0].height, 12.0)

    def test_fits_on_provided_plate(self) -> None:
        """Labels that fit on the user's plate should be packed there."""
        labels = [
            _make_label(label_id="a", width=2.0, height=1.0),
            _make_label(label_id="b", width=2.0, height=1.0),
        ]
        plates = [PlateSpec(id="p1", width=24.0, height=12.0)]
        result = generate_layout(labels, plates)
        assert len(result) == 1
        assert len(result[0].labels) == 2

    def test_overflow_to_second_plate(self) -> None:
        """Labels that don't fit on the first plate should overflow."""
        # 24x12 plate can hold 12x 2x1 labels (margin 0)
        labels = [_make_label(label_id=f"l{i}", width=2.0, height=1.0) for i in range(20)]
        plates = [
            PlateSpec(id="p1", width=24.0, height=12.0),
            PlateSpec(id="p2", width=24.0, height=12.0),
        ]
        result = generate_layout(labels, plates)
        total_packed = sum(len(p.labels) for p in result)
        assert total_packed == 20

    def test_fit_error_when_too_small(self) -> None:
        """LayoutFitError should be raised when labels don't fit."""
        labels = [_make_label(width=10.0, height=10.0)]
        plates = [PlateSpec(id="tiny", width=5.0, height=5.0)]
        with pytest.raises(LayoutFitError) as exc_info:
            generate_layout(labels, plates)
        assert "Could only fit" in str(exc_info.value)

    def test_explicit_empty_plates_treated_as_unbounded(self) -> None:
        """An empty plates list should fall back to unbounded mode."""
        labels = [_make_label(width=2.0, height=1.0)]
        result = generate_layout(labels, [])
        assert len(result) == 1
        assert result[0].plate_id.startswith("default_plate_")


class TestPackedLabelCoordinates:
    """Tests for the coordinate extraction logic."""

    def test_coordinates_are_non_negative(self) -> None:
        """All packed labels should have non-negative x, y coordinates."""
        labels = [_make_label(label_id=f"l{i}", width=2.0, height=1.0) for i in range(5)]
        plates = generate_layout(labels)
        for plate in plates:
            for packed in plate.labels:
                assert packed.x >= 0
                assert packed.y >= 0

    def test_label_within_plate_bounds(self) -> None:
        """All packed labels should fit within their plate's bounds."""
        labels = [_make_label(label_id=f"l{i}", width=2.0, height=1.0) for i in range(5)]
        plates = generate_layout(labels)
        for plate in plates:
            for packed in plate.labels:
                assert packed.x + packed.width <= plate.width + 0.001
                assert packed.y + packed.height <= plate.height + 0.001

    def test_no_overlapping_labels(self) -> None:
        """No two labels on the same plate should overlap."""
        labels = [_make_label(label_id=f"l{i}", width=2.0, height=1.0) for i in range(5)]
        plates = generate_layout(labels)
        for plate in plates:
            for i, a in enumerate(plate.labels):
                for b in plate.labels[i + 1 :]:
                    # Check non-overlap (with small tolerance)
                    overlap_x = a.x < b.x + b.width and b.x < a.x + a.width
                    overlap_y = a.y < b.y + b.height and b.y < a.y + a.height
                    assert not (overlap_x and overlap_y), (
                        f"Labels {a.label_id} and {b.label_id} overlap"
                    )


class TestRotationDetection:
    """Tests for rotation detection in packed labels."""

    def test_non_rotated_label(self) -> None:
        """A label that fits without rotation should have rotated=False.

        Packed as a ``rows`` job: in a ``columns`` job the fill order may prefer
        the sideways orientation at an equal footprint (see
        :class:`TestFillOrderRotation`).
        """
        # Single label that fits comfortably
        labels = [_make_label(width=2.0, height=1.0)]
        plates = generate_layout(labels, layout=LayoutMode.ROWS)
        packed = plates[0].labels[0]
        # Width should match the original (no rotation)
        assert math.isclose(packed.width, 2.0)
        assert math.isclose(packed.height, 1.0)
        assert packed.rotated is False

    def test_source_label_reference_preserved(self) -> None:
        """PackedLabel should reference the original ResolvedLabel."""
        labels = [_make_label(label_id="original", width=2.0, height=1.0)]
        plates = generate_layout(labels)
        packed = plates[0].labels[0]
        assert packed.source_label is labels[0]
        assert packed.source_label.id == "original"


class TestRotationEnabled:
    """Tests for 90-degree rotation packing (allow_rotation)."""

    def test_rotated_when_only_orientation_fits(self) -> None:
        """A label taller than the plate must be packed rotated."""
        labels = [_make_label(label_id="tall", width=1.0, height=3.5)]
        plates = [PlateSpec(id="wide", width=12.0, height=3.0)]
        result = generate_layout(labels, plates)
        assert len(result) == 1
        packed = result[0].labels[0]
        assert packed.rotated is True
        # Rotated slot swaps the packing dimensions.
        assert math.isclose(packed.width, 3.5)
        assert math.isclose(packed.height, 1.0)

    def test_allow_rotation_false_never_rotates(self) -> None:
        """With allow_rotation=False the same label cannot fit at all."""
        labels = [_make_label(label_id="tall", width=1.0, height=3.5)]
        plates = [PlateSpec(id="wide", width=12.0, height=3.0)]
        with pytest.raises(LayoutFitError):
            generate_layout(labels, plates, allow_rotation=False)

    def test_tie_prefers_unrotated(self) -> None:
        """Equal footprints must resolve to the layout's fill axis.

        MaxRects fitness functions can strictly prefer a rotated placement
        (e.g. short-side tie-breaks); the selection key in _pack_best must
        never let that float noise decide the tie. In a ``rows`` job the
        all-horizontal layout also fills the plate width, so the unrotated
        candidate wins; the mirror case (the same tie in a ``columns`` job)
        is pinned by :class:`TestFillOrderRotation`.
        """
        labels = [_make_label(width=2.0, height=1.0)]
        plates = generate_layout(labels, layout=LayoutMode.ROWS)
        packed = plates[0].labels[0]
        assert packed.rotated is False
        assert math.isclose(packed.width, 2.0)
        assert math.isclose(packed.height, 1.0)

    def test_tie_prefers_unrotated_with_float_noise(self) -> None:
        """Footprint ties must compare equal, not flip on the last float bit.

        Three 1.05x2.8 labels on a 12x3 plate: unrotated footprint
        (3*1.05) * 2.8 and rotated footprint (3*2.8) * 1.0.5 are
        mathematically equal (8.82 sq in) but differ in the last float bits, so
        the selection must compare footprints with a tolerance. Once they tie, the
        fill order of the layout decides (see
        :class:`TestFillOrderRotation`): this is a ``columns`` job, so the layout
        that fills the plate *height* (the 2.8in-tall stack) wins.
        """
        labels = [_make_label(label_id="t", width=1.05, height=2.8, count=3)]
        plates = [PlateSpec(id="s", width=12.0, height=3.0)]
        result = generate_layout(labels, plates, layout=LayoutMode.COLUMNS)
        assert sum(len(p.labels) for p in result) == 3
        assert all(not p.rotated for plate in result for p in plate.labels)

    def test_rotation_improves_footprint(self) -> None:
        """Rotation is used when it strictly improves (here enables) the fit."""
        # Four 10x6 labels do not fit a 24x10 plate unrotated (2 per row x 2
        # rows = 12in tall), but rotated 6x10 they fill one exact row.
        labels = [_make_label(label_id=f"m{i}", width=10.0, height=6.0) for i in range(4)]
        plates = [PlateSpec(id="p", width=24.0, height=10.0)]
        result = generate_layout(labels, plates)
        total_packed = sum(len(p.labels) for p in result)
        assert total_packed == 4
        rotated = [pl for p in result for pl in p.labels if pl.rotated]
        assert len(rotated) == 4
        for packed in rotated:
            assert math.isclose(packed.width, 6.0)
            assert math.isclose(packed.height, 10.0)

    def test_sideways_fit_in_unbounded_mode(self) -> None:
        """A 15x20 label exceeds 24x16 upright but fits rotated."""
        labels = [_make_label(label_id="portrait", width=15.0, height=20.0)]
        plates = generate_layout(labels)
        packed = plates[0].labels[0]
        assert packed.rotated is True
        assert math.isclose(packed.width, 20.0)
        assert math.isclose(packed.height, 15.0)

    def test_oversized_both_orientations_raises(self) -> None:
        """A label too large in both orientations raises with new wording."""
        labels = [_make_label(width=25.0, height=17.0)]
        with pytest.raises(LayoutFitError) as exc_info:
            generate_layout(labels)
        assert "in either orientation" in str(exc_info.value)

    def test_rotation_detection_uses_packing_width(self) -> None:
        """Rendered dimensions wider than nominal must not fake a rotation.

        Regression test: rotation detection compares rect.width against the
        *packing* width (rendered bounds), not the nominal ResolvedLabel
        width. A label whose rendered content overflows its nominal boundary
        (long text, compression disabled) packs unrotated and must report
        rotated=False.

        The pack runs as a ``rows`` job: in a ``columns`` job the fill order
        prefers the sideways orientation at an equal footprint (see
        :class:`TestFillOrderRotation`), which would mask the detection being
        asserted here.
        """
        from plt_optimizer.generate.packing.layout import generate_layout_with_bounds

        label = ResolvedLabel(
            id="overflow",
            count=1,
            width=1.0,
            height=1.0,
            margin=0.1,
            h_margin=0.1,
            v_margin=0.1,
            content=[
                ResolvedTextLine(
                    text="W" * 20,
                    nominal_text_height=0.5,
                    toolpath_text_height=0.47,
                    cutter_diameter=0.03,
                    character_spacing=0.0,
                    line_spacing=0.0,
                )
            ],
        )
        plates, rendered_map = generate_layout_with_bounds([label], layout=LayoutMode.ROWS)
        packed = plates[0].labels[0]
        rendered = rendered_map[label.id]
        # The rendered content must actually overflow for this to be a
        # meaningful regression guard.
        assert rendered.width > label.width + 0.5
        assert packed.rotated is False
        assert math.isclose(packed.width, rendered.width, rel_tol=1e-6)


class TestFillOrderRotation:
    """Rotation follows the fill order -- by a margin, not by a hair.

    ``columns`` fills each plate top-to-bottom, so it prefers the orientation
    that spends the most plate height (and the least plate width); ``rows``
    fills left-to-right, so it prefers the most plate width. The margin is the
    term's band: an orientation that fills the axis better by less than one band
    is "equally full", and the ranking's rotation term below keeps the label
    upright. The footprint stays the primary metric, so this never costs material
    (see :meth:`test_material_economy_beats_the_fill_axis`).
    """

    def test_columns_stand_labels_upright(self) -> None:
        """Two wider-than-tall labels stand up in a column job (the TODO case).

        ``examples/job_specs/2026-11-18 air controls.yaml`` packs two 6x4
        labels on a 24x16 sheet: upright they need 12x4 of plate, on their side
        4x12 -- the same material and a far taller column, so they rotate.
        """
        labels = [_make_label(label_id=f"c{i}", width=6.0, height=4.0) for i in range(2)]
        plates = [PlateSpec(id="p", width=24.0, height=16.0)]
        result = generate_layout(labels, plates, layout=LayoutMode.COLUMNS)
        packed = [pl for plate in result for pl in plate.labels]
        assert len(result) == 1
        assert len(packed) == 2
        assert all(pl.rotated for pl in packed)
        assert all(math.isclose(pl.width, 4.0) and math.isclose(pl.height, 6.0) for pl in packed)
        # The whole set is one 4in-wide column that spends 12in of plate height.
        assert math.isclose(max(pl.x + pl.width for pl in packed), 4.0, abs_tol=0.01)
        assert math.isclose(max(pl.y + pl.height for pl in packed), 12.0, abs_tol=0.01)

    def test_rows_lay_labels_along_the_width(self) -> None:
        """The same pair lies along the plate width in a row job."""
        labels = [_make_label(label_id=f"r{i}", width=6.0, height=4.0) for i in range(2)]
        plates = [PlateSpec(id="p", width=24.0, height=16.0)]
        result = generate_layout(labels, plates, layout=LayoutMode.ROWS)
        packed = [pl for plate in result for pl in plate.labels]
        assert len(result) == 1
        assert all(not pl.rotated for pl in packed)
        assert math.isclose(max(pl.x + pl.width for pl in packed), 12.0, abs_tol=0.01)

    def test_material_economy_beats_the_fill_axis(self) -> None:
        """Six 6x4 labels on a 24x8 sheet stay horizontal: the fill axis loses.

        Lying down the set fills the whole 8in of plate height (two 4in rows) in
        an 18x8 = 144 sq in block; standing them up caps at 6in of height
        (9/16 of the column) for the same 144 sq in. Equal material, so the fill
        axis decides -- in favour of the layout that fills the column more.
        """
        labels = [_make_label(label_id=f"m{i}", width=6.0, height=4.0) for i in range(6)]
        plates = [PlateSpec(id="p", width=24.0, height=8.0)]
        result = generate_layout(labels, plates, layout=LayoutMode.COLUMNS)
        packed = [pl for plate in result for pl in plate.labels]
        assert len(packed) == 6
        assert all(not pl.rotated for pl in packed)
        assert math.isclose(max(pl.y + pl.height for pl in packed), 8.0, abs_tol=0.01)

    def test_allow_rotation_false_is_unaffected(self) -> None:
        """``allow_rotation=False`` keeps every label horizontal (the opt-out)."""
        labels = [_make_label(label_id=f"n{i}", width=6.0, height=4.0) for i in range(2)]
        tight = [PlateSpec(id="p", width=10.0, height=7.0)]
        with pytest.raises(LayoutFitError):
            generate_layout(labels, tight, allow_rotation=False, layout=LayoutMode.COLUMNS)
        roomy = [PlateSpec(id="q", width=24.0, height=16.0)]
        result = generate_layout(labels, roomy, allow_rotation=False, layout=LayoutMode.COLUMNS)
        assert all(not pl.rotated for plate in result for pl in plate.labels)

    def test_fill_axis_decides_an_exact_footprint_tie(self) -> None:
        """At an equal footprint each mode takes its own fill axis.

        Three 1.05x2.8 labels fill 1.05x8.4 (3.15*2.8 = 8.82 sq in) or, rotated,
        8.4x1.05 (2.8*1.05 = the same 8.82). The geometry is a perfect tie, so
        ``rows`` (12x3) keeps the wide row that spends 8.4in of plate width and
        ``columns`` (12x9) takes the tall column that spends 8.4in of height.
        """
        row_job = generate_layout(
            [_make_label(label_id=f"w{i}", width=1.05, height=2.8) for i in range(3)],
            [PlateSpec(id="r", width=12.0, height=3.0)],
            layout=LayoutMode.ROWS,
        )
        wide = [pl for plate in row_job for pl in plate.labels]
        assert all(pl.rotated for pl in wide)
        assert math.isclose(max(pl.x + pl.width for pl in wide), 8.4, abs_tol=0.01)

        column_job = generate_layout(
            [_make_label(label_id=f"h{i}", width=1.05, height=2.8) for i in range(3)],
            [PlateSpec(id="c", width=12.0, height=9.0)],
            layout=LayoutMode.COLUMNS,
        )
        tall = [pl for plate in column_job for pl in plate.labels]
        assert all(not pl.rotated for pl in tall)
        assert math.isclose(max(pl.y + pl.height for pl in tall), 8.4, abs_tol=0.01)

    @pytest.mark.parametrize(
        ("width", "height", "layout", "turns"),
        [
            (6.0, 4.0, LayoutMode.COLUMNS, False),
            (6.0, 4.0, LayoutMode.ROWS, False),
            (2.0, 10.0, LayoutMode.ROWS, True),
            (2.0, 16.0, LayoutMode.ROWS, True),
        ],
    )
    def test_lone_label_turns_only_for_a_fill_gain_over_one_band(
        self,
        width: float,
        height: float,
        layout: LayoutMode,
        turns: bool,
    ) -> None:
        """A lone label turns when the fill axis gains more than one band.

        One label costs the same plate material either way, so orientation
        competes on the fill axis -- and the ranking competes on it in bands, the
        shop's definition of "equally full". Measured on a 24x16 sheet:

        * 6x4 in a column job -- turning LOSES the fill axis (4" of 16" instead
          of 6"), so the label stays upright.
        * 6x4 in a row job -- turning gains 0.083 of the axis, inside the default
          ``fill_axis_band`` of 0.15: both packings are "equally full", and the
          rotation term below keeps the label upright. This is the whole point of
          the setting: the old exact comparison rotated for fractions of an inch.
        * 2x10 in a row job -- turning gains 0.333 of the axis, over two bands:
          a real gain, and it buys the rotation.
        """
        plates = [PlateSpec(id="p", width=24.0, height=16.0)]
        plates_out = generate_layout(
            [_make_label(width=width, height=height)],
            plates,
            layout=layout,
            allow_rotation=True,
        )
        assert plates_out[0].labels[0].rotated is turns


class TestRotationDemoExample:
    """Regression tests for tests_deps/rotation_demo_job.yaml.

    The example is the hand-crafted rotation fixture: its 24x10 scrap sheet
    only fit every label when the packer rotated, and its equal-footprint
    regions must stay horizontal. The fixture pins ``layout: rows`` (the
    historical width-first fill) because its banner-must-rotate expectation is
    row-frame specific.
    """

    def _load(self) -> tuple[list[ResolvedLabel], JobSpec]:
        """Parse and resolve the rotation demo job."""
        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml

        job = parse_yaml(Path("tests_deps/rotation_demo_job.yaml"))
        return resolve_job_spec(job), job

    def test_example_rotates_to_fit(self) -> None:
        """All labels fit with rotation; banners and gap-fillers rotate."""
        labels, job = self._load()
        assert job.allow_rotation is True
        assert job.layout == LayoutMode.ROWS
        plates = generate_layout(
            labels,
            job.plates,
            allow_rotation=job.allow_rotation,
            layout=job.layout,
        )
        packed = [pl for p in plates for pl in p.labels]
        assert len(packed) == 14
        rotated = {pl.label_id for pl in packed if pl.rotated}
        # Both 11"-tall banners can only fit lying down on the 10" sheet.
        assert {"vertical_banner_0", "vertical_banner_1"} <= rotated
        # Equal-footprint regions (the 10x6 machine cards) stay horizontal.
        assert not any(pl.label_id.startswith("machine_card") and pl.rotated for pl in packed)

    def test_dual_axis_fits_the_fixture_without_rotation(self) -> None:
        """The column axis fits the same two plates with zero rotations.

        This fixture used to *require* rotation: its 11"-tall banners only
        fitted lying down on the 10" scrap sheet, so ``allow_rotation=False``
        raised ``LayoutFitError``. Searching the column axis as its own plan
        (U1') tiles them upright instead, so the rotation-free job is now a fit
        - measured ``sheet_2`` 51.8 % and ``scrap_24x10`` 50.0 % covered, 14
        labels, 0 rotated. The rotation-on plan is denser on the first sheet
        (82.9 %), which is why ``prefer_less_rotation`` defaults to false: the
        scorer, not the axis, decides between them.
        """

        labels, job = self._load()
        plans = generate_layout(
            labels,
            job.plates,
            allow_rotation=False,
            layout=job.layout,
        )
        packed = [pl for p in plans for pl in p.labels]
        assert len(packed) == 14
        assert not any(pl.rotated for pl in packed)


class TestColumnsDemoExample:
    """Regression tests for tests_deps/columns_demo_job.yaml.

    The example is the hand-crafted column-major fixture: 16 3x1 labels on a
    24x16 sheet must fill the full plate height with a single stacked column
    (bounding box 3x16), leaving one clean rectangular scrap block on the
    right. The historical row-major fill instead spreads them 24x2.
    """

    def _load(self) -> tuple[list[ResolvedLabel], JobSpec]:
        """Parse and resolve the column-major demo job."""
        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml

        job = parse_yaml(Path("tests_deps/columns_demo_job.yaml"))
        return resolve_job_spec(job), job

    def test_example_fills_height_first(self) -> None:
        """The pinned job packs one full-height column, minimal width."""
        labels, job = self._load()
        assert job.layout is LayoutMode.COLUMNS
        plates = generate_layout(
            labels,
            job.plates,
            allow_rotation=job.allow_rotation,
            layout=job.layout,
        )

        assert len(plates) == 1
        packed = [pl for p in plates for pl in p.labels]
        assert len(packed) == 16
        bbox_w = max(pl.x + pl.width for pl in packed)
        bbox_h = max(pl.y + pl.height for pl in packed)
        assert math.isclose(bbox_h, 16.0)
        assert math.isclose(bbox_w, 3.0)


class TestPackedPlateDataclass:
    """Tests for the PackedPlate dataclass."""

    def test_default_labels_empty(self) -> None:
        """PackedPlate should default to an empty labels list."""
        plate = PackedPlate(plate_id="p1", width=24.0, height=12.0)
        assert plate.labels == []

    def test_packed_label_is_frozen(self) -> None:
        """PackedLabel should be immutable."""
        label = ResolvedLabel(
            id="x", count=1, width=1.0, height=1.0, margin=0.0, h_margin=0.0, v_margin=0.0
        )
        packed = PackedLabel(
            label_id="x_0", x=0.0, y=0.0, width=1.0, height=1.0, rotated=False, source_label=label
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            packed.x = 1.0  # type: ignore[misc]


class TestLayoutFitError:
    """Tests for the LayoutFitError exception."""

    def test_is_exception(self) -> None:
        """LayoutFitError should be an Exception subclass."""
        assert issubclass(LayoutFitError, Exception)

    def test_can_be_raised_with_message(self) -> None:
        """LayoutFitError should carry a descriptive message."""
        with pytest.raises(LayoutFitError) as exc_info:
            raise LayoutFitError("Test error message")
        assert "Test error message" in str(exc_info.value)


class TestBestAlgorithmSelection:
    """Tests for the multi-algorithm best-fit packing selection."""

    def test_selects_tighter_layout_for_mixed_widths(self) -> None:
        """Narrow labels should share rows rather than each getting its own.

        Regression test: MaxRectsBssf alone strands a 3x1 label at the end of
        row 0, wasting vertical space. The best-fit selection across multiple
        heuristics must pack narrow labels together on shared rows. Pinned to
        the row-major frame (``layout=rows``): the column-major default
        stacks labels up the plate height instead, where the 2-row optimum
        does not apply.
        """
        from plt_optimizer.generate.packing.layout import generate_layout_with_bounds

        # Two wide (10") and three narrow (3") plus one medium (6"), all 1" tall.
        labels = [
            _make_label(label_id="test_1", width=3.0, height=1.0),
            _make_label(label_id="test_2", width=3.0, height=1.0),
            _make_label(label_id="test_3", width=3.0, height=1.0),
            _make_label(label_id="alpha_lower", width=10.0, height=1.0),
            _make_label(label_id="alpha_upper", width=10.0, height=1.0),
            _make_label(label_id="digits", width=6.0, height=1.0),
        ]

        plates, _rendered = generate_layout_with_bounds(labels, layout=LayoutMode.ROWS)

        # All labels must fit on a single plate.
        assert len(plates) == 1
        packed = plates[0].labels

        # Compute the bounding-box height actually used by placed content.
        max_y = max(p.y + p.height for p in packed)
        # Optimal layout uses exactly two rows (2 inches).
        assert math.isclose(max_y, 2.0), f"Expected tight 2-row packing, got {max_y}"

    def test_no_overlap_in_selected_layout(self) -> None:
        """The selected best-fit layout must never contain overlapping labels."""
        from plt_optimizer.generate.packing.layout import generate_layout_with_bounds

        labels = [_make_label(label_id=f"l{i}", width=3.0, height=1.0) for i in range(4)] + [
            _make_label(label_id="wide", width=10.0, height=1.0)
        ]

        plates, _rendered = generate_layout_with_bounds(labels)

        for plate in plates:
            for i, a in enumerate(plate.labels):
                for b in plate.labels[i + 1 :]:
                    overlap_x = a.x < b.x + b.width and b.x < a.x + a.width
                    overlap_y = a.y < b.y + b.height and b.y < a.y + a.height
                    assert not (overlap_x and overlap_y), (
                        f"Labels {a.label_id} and {b.label_id} overlap"
                    )

    def test_plate_footprint_rewards_tight_packing(self) -> None:
        """Footprint metric should be smaller for tighter layouts."""
        import rectpack

        from plt_optimizer.generate.packing.layout import PACK_CONFIGS, _plate_footprint

        # Build packers with the same 24x16 bin and confirm footprint is
        # positive (non-empty) across all candidate configurations.
        def build(algo, sort_algo) -> rectpack.packer.Packer:
            p = rectpack.newPacker(
                mode=rectpack.PackingMode.Offline,
                bin_algo=rectpack.PackingBin.BFF,
                pack_algo=algo,
                sort_algo=sort_algo,
                rotation=False,
            )
            for w, h in [(10, 1), (3, 1), (6, 1), (3, 1), (3, 1)]:
                p.add_rect(w, h)
            p.add_bin(24.0, 16.0)
            p.pack()
            return p

        footprints = [_plate_footprint(build(a, s)) for a, s in PACK_CONFIGS]
        assert all(fp > 0 for fp in footprints)


class _FakeRect:
    """Minimal stand-in for a ``rectpack`` placed rectangle."""

    def __init__(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        rid: object,
    ) -> None:
        """Store the placed rectangle geometry and its rid payload."""
        self.x = x
        self.y = y
        self.width = width
        self.height = height
        self.rid = rid


class _FakeBin:
    """Minimal stand-in for a ``rectpack`` bin (plate) of placed rects."""

    def __init__(
        self,
        bid: str,
        rects: list[_FakeRect],
        width: float = 24.0,
        height: float = 16.0,
    ) -> None:
        """Store the bin identity and its placed rectangles."""
        self.bid = bid
        self.width = width
        self.height = height
        self._rects = rects

    def __len__(self) -> int:
        """Return the number of rectangles placed in this bin."""
        return len(self._rects)

    def __iter__(self) -> object:
        """Iterate the placed rectangles."""
        return iter(self._rects)


class _FakePacker:
    """Minimal stand-in for a packed ``rectpack`` packer (iterable of bins)."""

    def __init__(self, bins: list[_FakeBin]) -> None:
        """Store the bins to expose on iteration."""
        self._bins = bins

    def __iter__(self) -> object:
        """Iterate the bins."""
        return iter(self._bins)


class TestRenderLabelsCacheDeduplication:
    """Tests for the ID-based render cache used by rendered-bounds packing."""

    def test_duplicate_ids_rendered_once(self) -> None:
        """A repeated label ID must be served from the cache, not re-rendered."""
        first = _make_label(label_id="dup", width=2.0, height=1.0)
        second = _make_label(label_id="dup", width=2.0, height=1.0)

        cache = _render_labels_cache([first, second])

        assert list(cache) == ["dup"]
        # The first render wins; the duplicate hit the cache (miss branch).
        assert cache["dup"].source_label is first


class TestEmptyBinHandling:
    """Tests for discarding empty bins in packer result translation."""

    def test_extract_packed_plates_skips_empty_bins(self) -> None:
        """Empty auto-allocated bins must not surface as PackedPlates."""
        label = _make_label(label_id="a", width=2.0, height=1.0)
        empty = _FakeBin("default_plate_2", [])
        filled = _FakeBin(
            "default_plate_1",
            [_FakeRect(0.0, 0.0, 2.0, 1.0, rid=("a_0", label, 2.0, 0))],
        )

        plates = _extract_packed_plates(_FakePacker([empty, filled]))

        assert len(plates) == 1
        assert plates[0].plate_id == "default_plate_1"
        assert plates[0].labels[0].label_id == "a_0"

    def test_plate_footprint_ignores_empty_bins(self) -> None:
        """Empty bins must contribute zero to the footprint metric."""
        empty = _FakeBin("default_plate_2", [])
        filled = _FakeBin(
            "default_plate_1",
            [
                _FakeRect(0.0, 0.0, 2.0, 1.0, rid=("a_0", None)),
                _FakeRect(2.0, 0.0, 3.0, 1.0, rid=("b_0", None)),
            ],
        )

        footprint = _plate_footprint(_FakePacker([empty, filled]))

        # Bounding box of placed content: 5in wide x 1in tall.
        assert footprint == pytest.approx(5.0)


class TestGenerateLayoutWithBoundsFitErrors:
    """LayoutFitError paths of generate_layout_with_bounds (rendered dims)."""

    def test_constrained_overflow_raises(self) -> None:
        """Constrained plates too small must raise the constrained-fit error."""
        labels = [_make_label(width=10.0, height=10.0)]
        plates = [PlateSpec(id="tiny", width=5.0, height=5.0)]
        with pytest.raises(LayoutFitError) as exc_info:
            generate_layout_with_bounds(labels, plates)
        assert "Could only fit" in str(exc_info.value)

    def test_unbounded_label_exceeding_default_plate_raises(self) -> None:
        """A rendered label larger than 24x16 must raise the size error."""
        labels = [_make_label(width=25.0, height=17.0)]
        with pytest.raises(LayoutFitError) as exc_info:
            generate_layout_with_bounds(labels)
        assert "exceed the maximum plate size" in str(exc_info.value)


def _plate_bbox(plate: PackedPlate) -> tuple[float, float]:
    """Return the (width, height) bounding box of a plate's placed labels."""
    if not plate.labels:
        return (0.0, 0.0)
    return (
        max(p.x + p.width for p in plate.labels),
        max(p.y + p.height for p in plate.labels),
    )


class TestLayoutFillOrder:
    """Fill-order behavior of the ``layout`` mode (rows vs columns)."""

    @staticmethod
    def _scrap(width: float = 24.0, height: float = 16.0) -> list[PlateSpec]:
        """A zero-margin/zero-padding plate of the given size."""
        return [
            PlateSpec(
                id="scrap",
                width=width,
                height=height,
            )
        ]

    def test_default_fills_height_first(self) -> None:
        """Default (columns): 16 3x1 labels fill the full plate height.

        The used bounding box must span the full 16" height while extending
        only 3" to the right -- one full column, no width spill.
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=16)]
        plates = generate_layout(labels, self._scrap(), allow_rotation=False)

        assert len(plates) == 1
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_h, 16.0)
        assert math.isclose(bbox_w, 3.0)

    def test_rows_fill_width_first(self) -> None:
        """layout=rows: labels fill the full plate width before extending down.

        Mirror image of the columns default: 40 3x1 labels keep the tight
        24"-wide x 5"-tall row-major block (the columns frame would
        instead produce a 9x16 column-major block).
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=40)]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.ROWS
        )

        assert len(plates) == 1
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_w, 24.0)
        assert math.isclose(bbox_h, 5.0)

    def test_columns_extend_rightward_column_by_column(self) -> None:
        """With more labels than one column holds, columns extend rightward."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=20)]
        plates = generate_layout(labels, self._scrap(), allow_rotation=False)

        assert len(plates) == 1
        bbox_w, bbox_h = _plate_bbox(plates[0])
        # First 16 fill the height, the remaining 4 start the next column.
        assert math.isclose(bbox_h, 16.0)
        assert math.isclose(bbox_w, 6.0)

    def test_columns_carry_sequential_ids_top_of_column(self) -> None:
        """Instance ids advance bottom-to-top within a column (y-up frame)."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=16)]
        plates = generate_layout(labels, self._scrap(), allow_rotation=False)

        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["lbl_0"] == pytest.approx((0.0, 0.0))
        assert positions["lbl_1"] == pytest.approx((0.0, 1.0))
        assert positions["lbl_15"] == pytest.approx((0.0, 15.0))

    def test_columns_with_rotation_keeps_slot_math(self) -> None:
        """Rotation inside the columns frame lands labels inside their slot.

        2x5 labels on a 4x10 scrap: the columns frame fits 5 upright per
        column (x=0 and x=2). With rotation allowed, the packer may turn
        labels; every placement (rotated or not) must stay within the plate
        and never overlap.
        """
        labels = [_make_label(label_id="r", width=2.0, height=5.0, count=4)]
        plates = generate_layout(labels, self._scrap(width=4.0, height=10.0), allow_rotation=True)

        assert len(plates) == 1
        plate = plates[0]
        for p in plate.labels:
            assert 0.0 <= p.x and p.x + p.width <= plate.width + 1e-9
            assert 0.0 <= p.y and p.y + p.height <= plate.height + 1e-9
        for i, a in enumerate(plate.labels):
            for b in plate.labels[i + 1 :]:
                overlap_x = a.x < b.x + b.width and b.x < a.x + a.width
                overlap_y = a.y < b.y + b.height and b.y < a.y + a.height
                assert not (overlap_x and overlap_y)

    def test_rotation_detection_in_columns_frame(self) -> None:
        """A rect rotated inside the transposed frame is flagged rotated.

        1x4 labels on a 4x3 scrap: upright they need 4" of height (frame
        width); only lying down (rotated) do they fit. The rotated flag must
        be set and the un-transposed dims swapped.
        """
        labels = [_make_label(label_id="tall", width=1.0, height=4.0, count=3)]
        plates = generate_layout(labels, self._scrap(width=4.0, height=3.0), allow_rotation=True)

        assert len(plates) == 1
        packed = plates[0].labels
        assert len(packed) == 3
        assert all(p.rotated for p in packed)
        assert all(math.isclose(p.width, 4.0) and math.isclose(p.height, 1.0) for p in packed)

    def test_plate_layout_override_wins(self) -> None:
        """A per-plate layout override beats the job-level value."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=40)]
        plate = PlateSpec(
            id="rowster",
            width=24.0,
            height=16.0,
            layout=LayoutMode.ROWS,
        )
        plates = generate_layout(labels, [plate], allow_rotation=False, layout=LayoutMode.COLUMNS)

        assert len(plates) == 1
        bbox_w, bbox_h = _plate_bbox(plates[0])
        # Plate override -> row-major despite the columns job default.
        assert math.isclose(bbox_w, 24.0)
        assert math.isclose(bbox_h, 5.0)

    def test_mixed_modes_pack_sequentially(self) -> None:
        """Mixed plate modes cascade leftovers in declaration order.

        Plate 1 (rows, 24x1) holds exactly 8 3x1 labels filling its width;
        the 4 leftovers flow to plate 2 (columns, 24x16) and fill its height.
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=12)]
        plates_spec = [
            PlateSpec(id="rows1", width=24.0, height=1.0),
            PlateSpec(
                id="cols1",
                width=24.0,
                height=16.0,
                layout=LayoutMode.COLUMNS,
            ),
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False, layout=LayoutMode.ROWS)

        assert [p.plate_id for p in plates] == ["rows1", "cols1"]
        assert len(plates[0].labels) == 8
        assert len(plates[1].labels) == 4
        bbox_w, bbox_h = _plate_bbox(plates[1])
        assert math.isclose(bbox_h, 4.0)  # column of 4: height-first
        assert math.isclose(bbox_w, 3.0)

    def test_mixed_modes_overflow_raises(self) -> None:
        """Leftovers after the last mixed-mode group abort with the fit error."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=12)]
        plates_spec = [
            PlateSpec(id="rows1", width=24.0, height=1.0),
            PlateSpec(
                id="cols1",
                width=3.0,
                height=3.0,
                layout=LayoutMode.COLUMNS,
            ),
        ]
        with pytest.raises(LayoutFitError, match="Could only fit 11 of 12"):
            generate_layout(labels, plates_spec, allow_rotation=False, layout=LayoutMode.ROWS)

    def test_columns_unbounded_uses_job_layout(self) -> None:
        """Unbounded mode honours the job-level layout (columns default)."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=16)]
        plates = generate_layout(labels, allow_rotation=False)

        assert len(plates) == 1
        assert plates[0].plate_id == "default_plate_1"
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_h, 16.0)
        assert math.isclose(bbox_w, 3.0)

    def test_columns_overflow_spills_to_next_default_plate(self) -> None:
        """Unbounded columns fill plate 1's capacity before opening plate 2.

        A 24x16 plate holds 8 columns of 16 stacked 3x1 labels (128); the
        129th instance lands on the second auto-allocated sheet.
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=129)]
        plates = generate_layout(labels, allow_rotation=False)

        assert [p.plate_id for p in plates] == ["default_plate_1", "default_plate_2"]
        assert len(plates[0].labels) == 128
        assert len(plates[1].labels) == 1

    def test_columns_error_wording_unbounded(self) -> None:
        """Oversized labels in unbounded columns mode keep the size wording."""
        labels = [_make_label(width=25.0, height=17.0)]
        with pytest.raises(LayoutFitError, match="in either orientation"):
            generate_layout(labels)

    def test_bounds_path_fills_height_first(self) -> None:
        """generate_layout_with_bounds honours the columns default too."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=16)]
        plates, _rendered = generate_layout_with_bounds(labels, self._scrap(), allow_rotation=False)

        assert len(plates) == 1
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_h, 16.0)
        assert math.isclose(bbox_w, 3.0)

    def test_columns_transpose_entries_swaps_rid_width(self) -> None:
        """The transposed rid payload carries the packer-space width."""
        from plt_optimizer.generate.packing.layout import _transpose_entries

        label = _make_label(label_id="a", width=3.0, height=1.0)
        entries = [(3.0, 1.0, ("a_0", label, 3.0, 0))]

        transposed = _transpose_entries(entries, transpose=True)

        assert transposed == [(1.0, 3.0, ("a_0", label, 1.0, 0))]
        # Identity passthrough when disabled.
        assert _transpose_entries(entries, transpose=False) is entries

    def test_extract_packed_plates_transposes_back(self) -> None:
        """Transposed extraction maps slot (x, y, w, h) to plate space."""
        label = _make_label(label_id="a", width=3.0, height=1.0)
        # Packer-space: bin offered as (16, 24); rect 1x3 at (5, 2).
        fake_bin = _FakeBin(
            "p1",
            [_FakeRect(5.0, 2.0, 1.0, 3.0, rid=("a_0", label, 1.0, 0))],
            width=16.0,
            height=24.0,
        )

        plates = _extract_packed_plates(_FakePacker([fake_bin]), transpose=True)

        assert plates[0].width == 24.0
        assert plates[0].height == 16.0
        packed = plates[0].labels[0]
        assert (packed.x, packed.y) == (2.0, 5.0)
        assert (packed.width, packed.height) == (3.0, 1.0)
        assert packed.rotated is False

    def test_extract_packed_plates_applies_clearances(self) -> None:
        """Clearances shift placements and are recorded on the plate."""
        label = _make_label(label_id="a", width=3.0, height=1.0)
        fake_bin = _FakeBin(
            "p1",
            [_FakeRect(0.0, 0.0, 3.0, 1.0, rid=("a_0", label, 3.0, 0))],
        )

        plates = _extract_packed_plates(_FakePacker([fake_bin]), clearances={"p1": (0.5, 1.25)})

        assert math.isclose(plates[0].left_clearance, 0.5)
        assert math.isclose(plates[0].top_clearance, 1.25)
        packed = plates[0].labels[0]
        assert (packed.x, packed.y) == (0.5, 1.25)

    def test_extract_packed_plates_clearances_after_transpose(self) -> None:
        """Transposed placements gain the clearance in real plate space."""
        label = _make_label(label_id="a", width=3.0, height=1.0)
        # Packer-space: bin offered as (16, 24); rect 1x3 at (5, 2).
        fake_bin = _FakeBin(
            "p1",
            [_FakeRect(5.0, 2.0, 1.0, 3.0, rid=("a_0", label, 1.0, 0))],
            width=16.0,
            height=24.0,
        )

        plates = _extract_packed_plates(
            _FakePacker([fake_bin]), transpose=True, clearances={"p1": (0.5, 0.75)}
        )

        packed = plates[0].labels[0]
        # Real-space slot (2, 5) shifted by (left=0.5, top=0.75).
        assert (packed.x, packed.y) == (2.5, 5.75)

    def test_extract_packed_plates_unknown_bin_gets_zero_clearance(self) -> None:
        """Bins missing from the clearance map fall back to (0, 0)."""
        label = _make_label(label_id="a", width=3.0, height=1.0)
        fake_bin = _FakeBin(
            "p1",
            [_FakeRect(0.0, 0.0, 3.0, 1.0, rid=("a_0", label, 3.0, 0))],
        )

        plates = _extract_packed_plates(_FakePacker([fake_bin]), clearances={"other": (9.0, 9.0)})

        assert math.isclose(plates[0].left_clearance, 0.0)
        assert math.isclose(plates[0].top_clearance, 0.0)
        packed = plates[0].labels[0]
        assert (packed.x, packed.y) == (0.0, 0.0)


class TestReaderOrderReassignment:
    """Text-oriented (reader-frame) id ordering in ``columns`` mode.

    ``layout: columns`` must mean column-major *as the reader sees the
    engraved labels*: an unrotated label's column is a plate-X band, a
    rotated label's column is a plate-Y band read right-to-left in plate
    X (true top-to-bottom after turning the sheet 90 degrees CCW). The
    reassignment permutes only interchangeable ``(label_id, source_label)``
    pairs onto unchanged slots.
    """

    @staticmethod
    def _scrap(width: float = 24.0, height: float = 16.0) -> list[PlateSpec]:
        """A zero-clearance plate of the given size."""
        return [PlateSpec(id="scrap", width=width, height=height)]

    @staticmethod
    def _pos_map(plate: PackedPlate) -> dict[str, tuple[float, float]]:
        """Map instance id to slot corner for assertions."""
        return {p.label_id: (p.x, p.y) for p in plate.labels}

    def test_rotated_columns_ids_follow_reader_bands(self) -> None:
        """Rotated columns layout: ids fill plate-Y bands, x descending.

        The sunwest-shaped repro: 117 3x1 labels on a 24x16 sheet. The
        rotated candidate wins the footprint ranking, so most labels lie
        sideways in 1x3 plate slots; the winning pack also keeps seven
        upright labels along the bottom strip. Reader-frame column-major
        then pins the deterministic id-to-slot mapping:

        - ids 0..21 fill the plate band y=0 right-to-left (x=21..0) —
          the reader's first column, top-to-bottom;
        - id 22 is the upright slot at plate (0, 15): same reader column
          (x=0), further down the column, so it interleaves before the
          next rotated band;
        - ids 23.. continue into the next rotated band (plate y=3).
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=117)]
        plates = generate_layout(labels, self._scrap(), allow_rotation=True)

        assert len(plates) == 1
        packed = plates[0].labels
        assert len(packed) == 117
        assert sum(1 for p in packed if p.rotated) == 110

        pos = self._pos_map(plates[0])
        # First reader column = plate band y=0, filled right-to-left.
        assert pos["lbl_0"] == pytest.approx((21.0, 0.0))
        assert pos["lbl_1"] == pytest.approx((20.0, 0.0))
        assert pos["lbl_21"] == pytest.approx((0.0, 0.0))
        # The upright slot at plate (0, 15) shares reader column 0 and
        # sorts after the rotated band (row 15 > rows -21..0).
        assert pos["lbl_22"] == pytest.approx((0.0, 15.0))
        upright = [p for p in packed if not p.rotated]
        assert any(math.isclose(p.x, 0.0) and math.isclose(p.y, 15.0) for p in upright)
        # Next rotated band (reader column 1) continues at plate y=3.
        assert pos["lbl_23"] == pytest.approx((21.0, 3.0))
        # Rotated slots are 1x3 plate slots; ids never move geometry.
        for p in packed:
            if p.rotated:
                assert math.isclose(p.width, 1.0) and math.isclose(p.height, 3.0)
            else:
                assert math.isclose(p.width, 3.0) and math.isclose(p.height, 1.0)

    def test_pure_unrotated_columns_keep_historical_ids(self) -> None:
        """No-op guard: an all-horizontal columns pack keeps id-to-slot map.

        The reader key of unrotated slots is plate ``(x, y)`` — exactly the
        historical placement order — so ids must land exactly as before the
        reader-order reassignment existed (bottom-to-top within a column).
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=20)]
        plates = generate_layout(labels, self._scrap(), allow_rotation=False)

        pos = self._pos_map(plates[0])
        assert pos["lbl_0"] == pytest.approx((0.0, 0.0))
        assert pos["lbl_1"] == pytest.approx((0.0, 1.0))
        assert pos["lbl_15"] == pytest.approx((0.0, 15.0))
        # Second column starts rightward once the first is full.
        assert pos["lbl_16"] == pytest.approx((3.0, 0.0))

    def test_labels_list_sorted_in_reader_order(self) -> None:
        """``plate.labels`` itself follows reader order (assembly/TSP gain).

        All 117 slots of the sunwest-shaped repro demand the same natural
        dims (3x1), so one interchangeable group spans rotated and
        upright slots alike and the id sequence is exactly reader order.
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=117)]
        plates = generate_layout(labels, self._scrap(), allow_rotation=True)

        ids_in_order = [p.label_id for p in plates[0].labels]
        assert ids_in_order == [f"lbl_{i}" for i in range(117)]

    def test_mixed_orientations_interleave_in_reader_order(self) -> None:
        """Rotated and unrotated same-size slots share one id sequence.

        Hand-built extraction (bypassing the packer) with three slots of
        natural dims 3x1: two unrotated at plate x=0 (y=0, 1) and one
        rotated at plate (x=5, y=0). Reader keys: unrotated ``(x, y)`` ->
        (0,0), (0,1); rotated ``(y, -x)`` -> (0, -5). Global reader sort:
        the rotated slot (reader column 0, topmost row) gets id 0, then
        the unrotated slots get ids 1 and 2.
        """
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0),
            _make_label(label_id="b", width=3.0, height=1.0),
            _make_label(label_id="c", width=3.0, height=1.0),
        ]
        # Packer-space rects (transposed frame: plate (x, y, w, h) comes
        # from packer (y, x, h, w)); rid pack_width is the packer-space
        # width an *unrotated* 3x1 label was offered with (1.0), so a
        # placed width of 3.0 flags rotation.
        rects = [
            # Unrotated slot: plate dims 3x1 at (0, 0).
            _FakeRect(0.0, 0.0, 1.0, 3.0, rid=("a_0", labels[0], 1.0, 0)),
            # Unrotated slot: plate dims 3x1 at (0, 1).
            _FakeRect(1.0, 0.0, 1.0, 3.0, rid=("b_0", labels[1], 1.0, 1)),
            # Rotated slot: plate dims 1x3 at (5, 0).
            _FakeRect(0.0, 5.0, 3.0, 1.0, rid=("c_0", labels[2], 1.0, 2)),
        ]
        fake_bin = _FakeBin("p1", rects, width=16.0, height=24.0)

        plates = _extract_packed_plates(_FakePacker([fake_bin]), transpose=True)

        pos = self._pos_map(plates[0])
        # Reader keys: rotated slot (plate (5, 0)) -> (0, -5) topmost;
        # then the unrotated slots (0, 0) and (0, 1). Ids follow.
        assert pos["a_0"] == pytest.approx((5.0, 0.0))
        assert pos["b_0"] == pytest.approx((0.0, 0.0))
        assert pos["c_0"] == pytest.approx((0.0, 1.0))
        # Slot geometry is untouched: dims/rotated flags ride with slots.
        by_id = {p.label_id: p for p in plates[0].labels}
        assert by_id["a_0"].rotated is True
        assert math.isclose(by_id["a_0"].width, 1.0)
        assert by_id["b_0"].rotated is False
        assert math.isclose(by_id["b_0"].width, 3.0)
        # source_label travels with the id (assembly keys on it).
        assert by_id["a_0"].source_label.id == "a"

    def test_different_sizes_never_swap(self) -> None:
        """Labels of different packing dims are not interchangeable.

        Slots of natural dims 3x1 and 2x2 form separate groups; ids may
        permute only inside their own group, so every label still lands on
        a slot it actually fits.
        """
        labels = [
            _make_label(label_id="wide", width=3.0, height=1.0),
            _make_label(label_id="square", width=2.0, height=2.0),
        ]
        # Packer-space: plate (x, y, w, h) from packer (y, x, h, w).
        rects = [
            # wide slot: plate dims 3x1 at (0, 0).
            _FakeRect(0.0, 0.0, 1.0, 3.0, rid=("wide_0", labels[0], 1.0, 0)),
            # square slot: plate dims 2x2 at (0, 1).
            _FakeRect(1.0, 0.0, 2.0, 2.0, rid=("square_0", labels[1], 2.0, 1)),
        ]
        fake_bin = _FakeBin("p1", rects, width=16.0, height=24.0)

        plates = _extract_packed_plates(_FakePacker([fake_bin]), transpose=True)

        pos = self._pos_map(plates[0])
        assert pos["wide_0"] == pytest.approx((0.0, 0.0))
        assert pos["square_0"] == pytest.approx((0.0, 1.0))

    def test_rows_mode_never_reorders(self) -> None:
        """``rows`` mode keeps historical placement-order ids even when rotated."""
        label = _make_label(label_id="tall", width=1.0, height=4.0, count=3)
        plates = generate_layout(
            [label], self._scrap(width=4.0, height=3.0), layout=LayoutMode.ROWS
        )

        packed = plates[0].labels
        assert all(p.rotated for p in packed)
        # Placement order (rectpack) is preserved verbatim, ids unmoved.
        assert [p.label_id for p in packed] == ["tall_0", "tall_1", "tall_2"]

    def test_per_plate_reassignment_across_spill(self) -> None:
        """Reassignment is per-plate: each plate's id set is unchanged.

        130 3x1 labels spill past one 24x16 sheet; both plates keep the
        exact id sets the packer assigned (no cross-plate swaps), the
        first plate holding the earliest ids, and every plate's labels
        are ordered by reader key.
        """
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=130)]
        plates = generate_layout(labels, allow_rotation=True)

        assert len(plates) == 2
        first = [p.label_id for p in plates[0].labels]
        second = [p.label_id for p in plates[1].labels]
        assert sorted(first + second) == sorted(f"lbl_{i}" for i in range(130))
        # Permutation never moves ids across plates: plate 1's ids are
        # exactly the packer-assigned prefix, plate 2's the remainder.
        assert sorted(first) == sorted(f"lbl_{i}" for i in range(len(first)))
        assert sorted(second) == sorted(
            f"lbl_{i}" for i in range(len(first), len(first) + len(second))
        )
        for plate in plates:
            keys = [(p.y, -p.x) if p.rotated else (p.x, p.y) for p in plate.labels]
            assert keys == sorted(keys)


class TestPlateClearances:
    """Tests for the ``_plate_clearances`` helper."""

    def test_zero_clearance_plates_omitted(self) -> None:
        """All-zero plates stay out of the map (no-op shifting)."""
        plates = [PlateSpec(id="p1", width=24.0, height=16.0)]

        assert _plate_clearances(plates) == {}

    def test_nonzero_plates_collected(self) -> None:
        """Plates with any clearance map to their (left, top) pair."""
        plates = [
            PlateSpec(id="p1", width=24.0, height=16.0),
            PlateSpec(
                id="p2",
                width=24.0,
                height=16.0,
                left_clearance=0.5,
            ),
        ]

        assert _plate_clearances(plates) == {"p2": (0.5, 0.0)}

    def test_none_plates_returns_empty(self) -> None:
        """Unbounded mode (no provided plates) has no clearances."""
        assert _plate_clearances(None) == {}


class TestPlateEdgeClearances:
    """Placements shift by the plate's left/top edge clearances."""

    @staticmethod
    def _plate(
        left: float = 0.0,
        top: float = 0.0,
        width: float = 24.0,
        height: float = 16.0,
        layout: LayoutMode | None = None,
    ) -> list[PlateSpec]:
        """A zero-padding plate with the given edge clearances."""
        return [
            PlateSpec(
                id="scrap",
                width=width,
                height=height,
                left_clearance=left,
                top_clearance=top,
                layout=layout,
            )
        ]

    def test_usable_area_dimensions_reported(self) -> None:
        """``PackedPlate.width/height`` stay the usable area, not the material."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0)]
        plates = generate_layout(labels, self._plate(left=1.0, top=2.0))

        assert len(plates) == 1
        assert math.isclose(plates[0].width, 24.0)
        assert math.isclose(plates[0].height, 16.0)
        assert math.isclose(plates[0].left_clearance, 1.0)
        assert math.isclose(plates[0].top_clearance, 2.0)

    def test_rows_mode_shifts_placements(self) -> None:
        """Row-major placements shift right/down by the clearance pair."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=8)]
        plates = generate_layout(
            labels,
            self._plate(left=1.5, top=0.75, layout=LayoutMode.ROWS),
            allow_rotation=False,
            layout=LayoutMode.ROWS,
        )

        assert len(plates) == 1
        for packed in plates[0].labels:
            assert packed.x >= 1.5 - 1e-9
            assert packed.y >= 0.75 - 1e-9
        # The usable area's corner is occupied: some label sits flush.
        assert math.isclose(min(p.x for p in plates[0].labels), 1.5)
        assert math.isclose(min(p.y for p in plates[0].labels), 0.75)

    def test_columns_mode_shifts_placements(self) -> None:
        """Column-major (transposed-frame) placements shift in plate space."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=16)]
        plates = generate_layout(
            labels,
            self._plate(left=2.0, top=1.0),
            allow_rotation=False,
            layout=LayoutMode.COLUMNS,
        )

        assert len(plates) == 1
        for packed in plates[0].labels:
            assert packed.x >= 2.0 - 1e-9
            assert packed.y >= 1.0 - 1e-9
        # The bottom of the first column lands flush with the usable area.
        first = min(plates[0].labels, key=lambda p: (p.x, p.y))
        assert math.isclose(first.x, 2.0)
        assert math.isclose(first.y, 1.0)

    def test_clearances_never_crowd_the_material_edges(self) -> None:
        """Content spans the usable area only: right/bottom edges stay clear."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=16)]
        plates = generate_layout(labels, self._plate(left=2.0, top=1.0))

        plate = plates[0]
        for packed in plate.labels:
            assert packed.x + packed.width <= plate.left_clearance + plate.width + 1e-9
            assert packed.y + packed.height <= plate.top_clearance + plate.height + 1e-9

    def test_zero_clearance_matches_unspecified(self) -> None:
        """Explicit zero clearances reproduce the historical placements."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=20)]
        baseline = generate_layout(labels, self._plate(), allow_rotation=False)
        explicit = generate_layout(
            labels,
            self._plate(left=0.0, top=0.0),
            allow_rotation=False,
        )

        before = sorted((p.label_id, p.x, p.y) for p in baseline[0].labels)
        after = sorted((p.label_id, p.x, p.y) for p in explicit[0].labels)
        assert before == after

    def test_clearances_shift_without_changing_layout(self) -> None:
        """Packing is unchanged: shifting preserves relative positions."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=20)]
        plain = generate_layout(labels, self._plate(), allow_rotation=False)
        shifted = generate_layout(labels, self._plate(left=1.25, top=0.5), allow_rotation=False)

        base = {(p.label_id): (p.x, p.y) for p in plain[0].labels}
        moved = {(p.label_id): (p.x, p.y) for p in shifted[0].labels}
        assert base.keys() == moved.keys()
        for label_id, (x, y) in base.items():
            assert math.isclose(moved[label_id][0], x + 1.25)
            assert math.isclose(moved[label_id][1], y + 0.5)

    def test_bounds_path_applies_clearances(self) -> None:
        """``generate_layout_with_bounds`` honours the clearance pair too."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=4)]
        plates, _rendered = generate_layout_with_bounds(labels, self._plate(left=1.0, top=0.5))

        assert len(plates) == 1
        for packed in plates[0].labels:
            assert packed.x >= 1.0 - 1e-9
            assert packed.y >= 0.5 - 1e-9

    def test_unbounded_mode_has_no_clearances(self) -> None:
        """Auto-allocated default plates pack flush at the origin."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0)]
        plates = generate_layout(labels)

        assert math.isclose(plates[0].left_clearance, 0.0)
        assert math.isclose(plates[0].top_clearance, 0.0)
        assert math.isclose(plates[0].labels[0].x, 0.0)


class TestDefaultClearanceMap:
    """Tests for the ``_default_clearance_map`` helper (unbounded bins)."""

    def test_none_clearance_returns_empty(self) -> None:
        """No configured clearance keeps the map empty (no-op shifting)."""
        groups = [([(24.0, 16.0, "default_plate_1")], LayoutMode.COLUMNS)]

        assert _default_clearance_map(groups, None) == {}

    def test_zero_clearance_returns_empty(self) -> None:
        """An all-zero clearance pair is a no-op and stays out of the map."""
        groups = [([(24.0, 16.0, "default_plate_1")], LayoutMode.COLUMNS)]

        assert _default_clearance_map(groups, (0.0, 0.0)) == {}

    def test_maps_every_auto_bin(self) -> None:
        """Every auto-allocated bin across all groups gets the clearance."""
        groups = [
            (
                [
                    (24.0, 16.0, "default_plate_1"),
                    (24.0, 16.0, "default_plate_2"),
                ],
                LayoutMode.COLUMNS,
            ),
            ([(12.0, 8.0, "default_plate_3")], LayoutMode.ROWS),
        ]

        assert _default_clearance_map(groups, (1.0, 2.0)) == {
            "default_plate_1": (1.0, 2.0),
            "default_plate_2": (1.0, 2.0),
            "default_plate_3": (1.0, 2.0),
        }


class TestUnboundedDefaultClearance:
    """``default_plate_clearance`` shifts auto-allocated unbounded plates."""

    def test_default_clearance_shifts_placements(self) -> None:
        """Unbounded placements shift right/down by the configured pair."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=8)]
        plates = generate_layout(
            labels,
            layout=LayoutMode.ROWS,
            default_plate_clearance=(1.5, 0.75),
        )

        assert len(plates) == 1
        plate = plates[0]
        assert math.isclose(plate.left_clearance, 1.5)
        assert math.isclose(plate.top_clearance, 0.75)
        for packed in plate.labels:
            assert packed.x >= 1.5 - 1e-9
            assert packed.y >= 0.75 - 1e-9
        # The usable area's corner is occupied: some label sits flush.
        assert math.isclose(min(p.x for p in plate.labels), 1.5)
        assert math.isclose(min(p.y for p in plate.labels), 0.75)

    def test_default_clearance_applies_to_every_auto_plate(self) -> None:
        """Overflowed sheets all carry the configured clearance."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=40)]
        plates = generate_layout(
            labels,
            allow_rotation=False,
            layout=LayoutMode.ROWS,
            default_plate_size=(12.0, 8.0),
            default_plate_clearance=(1.0, 2.0),
        )

        assert len(plates) >= 2
        for plate in plates:
            assert math.isclose(plate.left_clearance, 1.0)
            assert math.isclose(plate.top_clearance, 2.0)
            for packed in plate.labels:
                assert packed.x >= 1.0 - 1e-9
                assert packed.y >= 2.0 - 1e-9

    def test_zero_clearance_matches_unspecified(self) -> None:
        """An explicit zero clearance reproduces the flush-origin layout."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=20)]
        baseline = generate_layout(labels, allow_rotation=False, layout=LayoutMode.ROWS)
        explicit = generate_layout(
            labels,
            allow_rotation=False,
            layout=LayoutMode.ROWS,
            default_plate_clearance=(0.0, 0.0),
        )

        before = sorted((p.label_id, p.x, p.y) for p in baseline[0].labels)
        after = sorted((p.label_id, p.x, p.y) for p in explicit[0].labels)
        assert before == after

    def test_bounds_path_applies_default_clearance(self) -> None:
        """``generate_layout_with_bounds`` honours the default clearance too."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=4)]
        plates, _rendered = generate_layout_with_bounds(labels, default_plate_clearance=(1.0, 0.5))

        assert len(plates) == 1
        for packed in plates[0].labels:
            assert packed.x >= 1.0 - 1e-9
            assert packed.y >= 0.5 - 1e-9


def _make_pinned_label(
    plate_id: str,
    label_id: str = "lbl",
    width: float = 2.0,
    height: float = 1.0,
    count: int = 1,
) -> ResolvedLabel:
    """Helper to create a plate-pinned ResolvedLabel."""
    label = _make_label(label_id=label_id, width=width, height=height, count=count)
    return dataclasses.replace(label, plate_id=plate_id)


class TestPinnedPlatePacking:
    """Labels pinned via ``ResolvedLabel.plate_id`` pack exclusively."""

    def test_pinned_labels_stay_on_their_plate(self) -> None:
        """Pinned labels pack only onto the declaring plate."""
        labels = [
            _make_pinned_label(label_id="pa", plate_id="p1", width=3.0, height=1.0, count=4),
            _make_label(label_id="free", width=3.0, height=1.0, count=2),
        ]
        plates_spec = [
            PlateSpec(id="p1", width=6.0, height=4.0),
            PlateSpec(id="p2", width=24.0, height=16.0),
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False)

        by_id = {p.plate_id: p for p in plates}
        assert set(by_id) == {"p1", "p2"}
        assert all(lab.source_label.plate_id == "p1" for lab in by_id["p1"].labels)
        assert len(by_id["p1"].labels) == 4
        assert all(lab.source_label.plate_id is None for lab in by_id["p2"].labels)
        assert len(by_id["p2"].labels) == 2

    def test_pinned_plate_rejects_unpinned_labels(self) -> None:
        """Unpinned labels never share a pinned plate, even when it has room."""
        labels = [
            _make_pinned_label(label_id="pa", plate_id="p1", width=3.0, height=1.0),
            _make_label(label_id="free", width=3.0, height=1.0),
        ]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0)]
        with pytest.raises(LayoutFitError, match="declare an additional"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_pinned_labels_overflowing_their_plate_raise(self) -> None:
        """Pinned labels never spill onto other plates: the job aborts."""
        # A 6x4 plate holds eight 3x1 labels (no rotation); nine cannot fit.
        labels = [_make_pinned_label(label_id="pa", plate_id="p1", width=3.0, height=1.0, count=9)]
        plates_spec = [
            PlateSpec(id="p1", width=6.0, height=4.0),  # holds 4
            PlateSpec(id="p2", width=24.0, height=16.0),
        ]
        with pytest.raises(LayoutFitError, match="pinned to plate 'p1'"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_undeclared_pinned_plate_raises(self) -> None:
        """Pinning to a plate the job does not declare aborts packing."""
        labels = [_make_pinned_label(label_id="pa", plate_id="ghost")]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0)]
        with pytest.raises(LayoutFitError, match="undeclared plate"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_pinning_without_plates_raises(self) -> None:
        """Unbounded mode cannot honor pinning."""
        labels = [_make_pinned_label(label_id="pa", plate_id="p1")]
        with pytest.raises(LayoutFitError, match="require an explicit plate list"):
            generate_layout(labels)

    def test_pinned_plates_come_first_in_declaration_order(self) -> None:
        """Pinned plates are emitted before the normal packing result."""
        labels = [
            _make_label(label_id="free", width=3.0, height=1.0),
            _make_pinned_label(label_id="pb", plate_id="pz", width=3.0, height=1.0),
        ]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=16.0),
            PlateSpec(id="pz", width=24.0, height=16.0),
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False)
        assert [p.plate_id for p in plates] == ["pz", "p1"]

    def test_all_plates_pinned_with_unpinned_labels_raises(self) -> None:
        """When every plate is pinned, leftover unpinned labels abort clearly."""
        labels = [
            _make_pinned_label(label_id="pa", plate_id="p1"),
            _make_label(label_id="free"),
        ]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0)]
        with pytest.raises(LayoutFitError, match="unpinned label"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_bounds_path_honours_pinning(self) -> None:
        """``generate_layout_with_bounds`` respects plate pinning too."""
        labels = [
            _make_pinned_label(label_id="pa", plate_id="p1", width=3.0, height=1.0, count=2),
            _make_label(label_id="free", width=3.0, height=1.0),
        ]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=16.0),
            PlateSpec(id="p2", width=24.0, height=16.0),
        ]
        plates, _rendered = generate_layout_with_bounds(labels, plates_spec, allow_rotation=False)
        by_id = {p.plate_id: p for p in plates}
        assert len(by_id["p1"].labels) == 2
        assert len(by_id["p2"].labels) == 1

    def test_pinned_plate_clearances_apply(self) -> None:
        """Pinned placements shift by the plate's edge clearances."""
        labels = [_make_pinned_label(label_id="pa", plate_id="p1", width=3.0, height=1.0)]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=16.0, left_clearance=1.0, top_clearance=0.5)
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False)
        assert len(plates) == 1
        packed = plates[0].labels[0]
        assert math.isclose(packed.x, 1.0)
        assert math.isclose(packed.y, 0.5)

    def test_no_pinned_labels_is_bit_identical_to_plain(self) -> None:
        """Jobs without pinning pack exactly like before the feature."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=6)]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0)]
        a = generate_layout(labels, plates_spec, allow_rotation=False)
        b = generate_layout(labels, plates_spec, allow_rotation=False)
        pos_a = [(p.plate_id, lab.label_id, lab.x, lab.y) for p in a for lab in p.labels]
        pos_b = [(p.plate_id, lab.label_id, lab.x, lab.y) for p in b for lab in p.labels]
        assert pos_a == pos_b


def _make_material_label(
    material: Optional[str],
    label_id: str = "lbl",
    width: float = 2.0,
    height: float = 1.0,
    count: int = 1,
) -> ResolvedLabel:
    """Helper to create a ResolvedLabel carrying a stock material."""
    return dataclasses.replace(_make_label(label_id, width, height, count), material=material)


class TestMaterialGrouping:
    """Labels partition by ``ResolvedLabel.material``; a plate carries one."""

    def test_materials_never_share_a_plate(self) -> None:
        """Two materials on one declared plate pack onto separate sheets."""
        labels = [
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0, count=2),
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0, count=2),
        ]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0, material="wk")]
        with pytest.raises(LayoutFitError, match="no plate to pack onto"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_declared_material_plates_pack_their_group(self) -> None:
        """Each material packs onto the plates declaring that material."""
        labels = [
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0, count=2),
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0, count=2),
        ]
        plates_spec = [
            PlateSpec(id="p_wk", width=24.0, height=16.0, material="wk"),
            PlateSpec(id="p_uv", width=24.0, height=16.0, material="wk(uv)"),
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False)

        by_id = {p.plate_id: p for p in plates}
        assert set(by_id) == {"p_wk", "p_uv"}
        assert by_id["p_wk"].material == "wk"
        assert by_id["p_uv"].material == "wk(uv)"
        assert all(lab.source_label.material == "wk" for lab in by_id["p_wk"].labels)
        assert all(lab.source_label.material == "wk(uv)" for lab in by_id["p_uv"].labels)

    def test_material_matching_is_case_insensitive(self) -> None:
        """`WK(UV)` labels pack onto a `wk(uv)` plate."""
        labels = [_make_material_label("WK(UV)", label_id="uv", width=3.0, height=1.0)]
        plates_spec = [PlateSpec(id="p_uv", width=24.0, height=16.0, material="wk(uv)")]
        plates = generate_layout(labels, plates_spec, allow_rotation=False)
        assert [p.plate_id for p in plates] == ["p_uv"]
        # The plate's own spelling is preserved for display.
        assert plates[0].material == "wk(uv)"

    def test_material_less_plate_is_claimed_by_first_group(self) -> None:
        """A plate without material is claimed by the first group packed."""
        labels = [
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0, count=2),
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0, count=2),
        ]
        plates_spec = [
            PlateSpec(id="p_a", width=24.0, height=16.0),  # claimed by "wk"
            PlateSpec(id="p_b", width=24.0, height=16.0),  # claimed by "wk(uv)"
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False)

        by_id = {p.plate_id: p for p in plates}
        assert set(by_id) == {"p_a", "p_b"}
        # The first group in content order claims the first material-less
        # plate; the second group claims the next one. A claimed plate
        # accepts no other material.
        assert by_id["p_a"].material == "wk"
        assert by_id["p_b"].material == "wk(uv)"
        assert all(lab.source_label.material == "wk" for lab in by_id["p_a"].labels)
        assert all(lab.source_label.material == "wk(uv)" for lab in by_id["p_b"].labels)

    def test_material_less_plate_claim_is_exclusive(self) -> None:
        """One material-less plate cannot serve two material groups."""
        labels = [
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0),
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0),
        ]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0)]
        with pytest.raises(LayoutFitError, match="no plate to pack onto"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_material_group_overflow_raises(self) -> None:
        """A material that overflows its claimed plates aborts the job."""
        # A 6x4 plate holds eight 3x1 labels (no rotation); nine cannot fit.
        labels = [_make_material_label("wk", label_id="wk", width=3.0, height=1.0, count=9)]
        plates_spec = [PlateSpec(id="p1", width=6.0, height=4.0, material="wk")]
        with pytest.raises(LayoutFitError, match="Materials never share a plate"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_material_group_overflow_leaves_no_partial_leftover(self) -> None:
        """Overflowing groups raise instead of reporting generic leftovers."""
        labels = [
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0, count=9),
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0),
        ]
        plates_spec = [
            PlateSpec(id="p1", width=6.0, height=4.0, material="wk"),
            PlateSpec(id="p2", width=24.0, height=16.0, material="wk(uv)"),
        ]
        with pytest.raises(LayoutFitError, match="with material 'wk'"):
            generate_layout(labels, plates_spec, allow_rotation=False)

    def test_unbounded_mode_gets_one_sheet_pool_per_material(self) -> None:
        """Unbounded mode auto-allocates a separate bin pool per material."""
        labels = [
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0, count=2),
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0, count=2),
        ]
        plates = generate_layout(labels, allow_rotation=False)

        assert len(plates) == 2
        materials = [p.material for p in plates]
        assert materials == ["wk", "wk(uv)"]
        # Auto bin ids carry the material prefix, keeping them unique.
        assert plates[0].plate_id.startswith("wk_default_plate_")
        assert plates[1].plate_id.startswith("wkuv_default_plate_")

    def test_unbounded_overflow_leftovers_report_per_instance(self) -> None:
        """Oversized labels in every group still surface as leftovers."""
        labels = [
            _make_material_label("wk", label_id="wk", width=30.0, height=20.0),
            _make_material_label("wk(uv)", label_id="uv", width=30.0, height=20.0),
        ]
        with pytest.raises(LayoutFitError, match="exceed the maximum plate size"):
            generate_layout(labels)

    def test_pinned_label_material_conflict_raises(self) -> None:
        """Pinning a label onto a plate of a different material aborts."""
        label = dataclasses.replace(
            _make_material_label("wk(uv)", label_id="uv", width=3.0, height=1.0),
            plate_id="p1",
        )
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0, material="wk")]
        with pytest.raises(LayoutFitError, match="conflicting material"):
            generate_layout([label], plates_spec, allow_rotation=False)

    def test_pinned_plate_material_is_stamped(self) -> None:
        """Pinned plates report their material on the packed plate."""
        label = dataclasses.replace(
            _make_material_label("wk", label_id="wk", width=3.0, height=1.0),
            plate_id="p1",
        )
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0, material="wk")]
        plates = generate_layout([label], plates_spec, allow_rotation=False)
        assert plates[0].material == "wk"

    def test_no_materials_is_bit_identical_to_plain(self) -> None:
        """A job without materials packs exactly like the historical path."""
        plain = [
            _make_label(label_id="a", width=3.0, height=1.0, count=3),
            _make_label(label_id="b", width=2.0, height=2.0, count=2),
        ]
        material_less = [dataclasses.replace(label, material=None) for label in plain]
        plates_spec = [PlateSpec(id="p1", width=24.0, height=16.0)]

        baseline = generate_layout(plain, plates_spec)
        result = generate_layout(material_less, plates_spec)

        assert len(baseline) == len(result)
        for base_plate, plate in zip(baseline, result):
            assert base_plate.plate_id == plate.plate_id
            assert plate.material is None
            assert base_plate.width == plate.width
            assert base_plate.height == plate.height
            assert [lab.label_id for lab in base_plate.labels] == [
                lab.label_id for lab in plate.labels
            ]
            for base_lab, lab in zip(base_plate.labels, plate.labels):
                assert (base_lab.x, base_lab.y) == (lab.x, lab.y)
                assert base_lab.rotated == lab.rotated

    def test_unused_plate_material_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """A plate material no label uses leaves the plate unused (WARNING)."""
        labels = [_make_material_label("wk", label_id="wk", width=3.0, height=1.0)]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=16.0, material="wk"),
            PlateSpec(id="p_ghost", width=24.0, height=16.0, material="acrylic"),
        ]
        with caplog.at_level(logging.WARNING):
            plates = generate_layout(labels, plates_spec, allow_rotation=False)

        assert [p.plate_id for p in plates] == ["p1"]
        assert "p_ghost" in caplog.text


class TestMaterialDemoExample:
    """Regression tests for tests_deps/material_demo_job.yaml.

    The fixture is the hand-crafted mixed-stock demo: one job, two
    materials, one plate per material. The packer must run one pass per
    material and never mix the two label groups on a sheet.
    """

    def _load(self) -> tuple[list[ResolvedLabel], JobSpec]:
        """Parse and resolve the material demo job."""
        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml

        job = parse_yaml(Path("tests_deps/material_demo_job.yaml"))
        return resolve_job_spec(job), job

    def test_example_partitions_labels_by_material(self) -> None:
        """The job-level default and the label overrides resolve as declared."""
        labels, _job = self._load()
        by_family: dict[str, set[Optional[str]]] = {}
        for label in labels:
            family = re.sub(r"_\d{4}$", "", label.id)
            by_family.setdefault(family, set()).add(label.material)
        assert by_family == {
            "wk_tag": {"wk"},
            "uv_placard": {"wk(uv)"},
            "uv_placard_deep": {"wk(uv)"},
        }

    def test_example_packs_one_material_per_plate(self) -> None:
        """Each plate carries exactly its own material's labels."""
        labels, job = self._load()
        plates = generate_layout(
            labels,
            job.plates,
            allow_rotation=job.allow_rotation,
            layout=job.layout,
        )
        by_id = {p.plate_id: p for p in plates}
        assert set(by_id) == {"scrap_wk", "scrap_uv"}
        assert by_id["scrap_wk"].material == "wk"
        assert by_id["scrap_uv"].material == "wk(uv)"
        assert len(by_id["scrap_wk"].labels) == 8
        assert len(by_id["scrap_uv"].labels) == 4
        for plate in plates:
            assert plate.material is not None
            assert {packed.source_label.material for packed in plate.labels} == {plate.material}


def _make_round_label(
    label_id: str = "round",
    width: float = 2.0,
    height: float = 1.0,
    count: int = 1,
    **kwargs: object,
) -> ResolvedLabel:
    """Helper creating a ``type: round`` ResolvedLabel."""
    label = _make_label(label_id=label_id, width=width, height=height, count=count)
    return dataclasses.replace(label, shape_type="round", **kwargs)  # type: ignore[arg-type]


class TestRoundLabelPacking:
    """The adjacent ellipse pipeline packs ``shape_type='round'`` labels."""

    @staticmethod
    def _used_width(plates: list[PackedPlate]) -> float:
        """Right-most engraved extent (device frame: x is frame-invariant)."""
        return max(packed.x + packed.width for plate in plates for packed in plate.labels)

    @staticmethod
    def _used_height(plates: list[PackedPlate]) -> float:
        """Bottom-most engraved extent, measured from the usable area's top edge.

        The device frame is y-down (the frame the ellipse packer fills in),
        so the used height is simply the largest ``y + height``.
        """
        return max(packed.y + packed.height for plate in plates for packed in plate.labels)

    @staticmethod
    def _kerf(label: ResolvedLabel) -> float:
        """The inter-label kerf the round pipeline uses for ``label``."""
        return label.hole_cutter_diameter

    @classmethod
    def _ellipse(cls, plate: PackedPlate, packed: PackedLabel) -> object:
        """The placed label's buffered ellipse polygon (usable-area, y-up)."""
        from shapely.affinity import translate as shapely_translate

        from plt_optimizer.generate.packing.ellipse_packer import ellipse_polygon

        center_x = packed.x + packed.width / 2.0 - plate.left_clearance
        center_y = packed.y + packed.height / 2.0 - plate.top_clearance
        return shapely_translate(
            ellipse_polygon(
                packed.width / 2.0, packed.height / 2.0, cls._kerf(packed.source_label)
            ),
            xoff=center_x,
            yoff=center_y,
        )

    @staticmethod
    def _rect_box(plate: PackedPlate, packed: PackedLabel) -> object:
        """The placed rectangular label's box in the usable-area frame."""
        from shapely.geometry import box as shapely_box

        x_min = packed.x - plate.left_clearance
        y_min = packed.y - plate.top_clearance
        # Shrink by a hair: rectpack packs labels *touching*, and shapely
        # counts shared boundaries as an intersection.
        return shapely_box(x_min, y_min, x_min + packed.width, y_min + packed.height).buffer(-1e-9)

    def test_round_labels_pack_through_the_ellipse_pipeline(self) -> None:
        labels = [_make_round_label("c0", 2.0, 2.0, count=4)]
        plates = generate_layout(labels, [PlateSpec(id="p0", width=24.0, height=16.0)])
        assert len(plates) == 1
        assert len(plates[0].labels) == 4
        for packed in plates[0].labels:
            assert packed.source_label.shape_type == "round"
            # The packed slot is the ellipse's enclosing rectangle.
            assert packed.width == pytest.approx(2.0)
            assert packed.height == pytest.approx(2.0)

    def test_round_labels_do_not_overlap(self) -> None:
        labels = [_make_round_label("c0", 4.0, 4.0, count=3)]
        plates = generate_layout(labels, [PlateSpec(id="p0", width=12.0, height=8.0)])
        plate = plates[0]
        assert len(plate.labels) == 3
        for i, first in enumerate(plate.labels):
            for second in plate.labels[i + 1 :]:
                assert not self._ellipse(plate, first).intersects(self._ellipse(plate, second))

    def test_prefer_width_leaves_one_clean_column(self) -> None:
        """``columns`` mode minimizes used width: one column, clean scrap strip."""
        labels = [_make_round_label("c0", 3.0, 3.0, count=4)]
        plates = generate_layout(
            labels, [PlateSpec(id="p0", width=24.0, height=16.0)], layout=LayoutMode.COLUMNS
        )
        xs = {round(packed.x, 6) for packed in plates[0].labels}
        assert len(xs) == 1
        # One column of 3in circles: used width is a single circle plus the
        # half-kerf the buffered ellipse keeps from the plate's left edge.
        kerf = self._kerf(plates[0].labels[0].source_label)
        assert self._used_width(plates) == pytest.approx(3.0 + kerf / 2.0)

    def test_mixed_shapes_keep_their_geometry_clear(self) -> None:
        """Round labels nest beside rectangles; geometry (not boxes) stays clear."""
        labels = [
            _make_label("rect0", 4.0, 2.0, count=2),
            _make_round_label("round0", 3.0, 3.0, count=3),
        ]
        plates = generate_layout(
            labels, [PlateSpec(id="p0", width=12.0, height=8.0)], layout=LayoutMode.COLUMNS
        )
        plate = plates[0]
        assert len(plate.labels) == 5
        rects = [p for p in plate.labels if p.source_label.shape_type == "rect"]
        rounds = [p for p in plate.labels if p.source_label.shape_type == "round"]
        assert len(rects) == 2 and len(rounds) == 3
        # Rectpack's own boxes never overlap.
        for i, first in enumerate(rects):
            for second in rects[i + 1 :]:
                assert not self._rect_box(plate, first).intersects(self._rect_box(plate, second))
        # Every ellipse keeps the kerf from every rectangle and ellipse.
        for round_label in rounds:
            ellipse = self._ellipse(plate, round_label)
            for rect_label in rects:
                assert not ellipse.intersects(self._rect_box(plate, rect_label))
            for other in rounds:
                if other is round_label:
                    continue
                assert not ellipse.intersects(self._ellipse(plate, other))

    def test_round_label_oversizing_the_plate_raises_layout_fit_error(self) -> None:
        labels = [_make_round_label("big", 30.0, 30.0)]
        with pytest.raises(LayoutFitError):
            generate_layout(labels, [PlateSpec(id="p0", width=12.0, height=8.0)])

    def test_rectangular_only_job_is_unchanged(self) -> None:
        """No round labels: the rectpack path runs and the shape split is a no-op."""
        labels = [_make_label("r0", 3.0, 2.0, count=5)]
        plates = generate_layout(labels, [PlateSpec(id="p0", width=24.0, height=16.0)])
        assert len(plates) == 1
        assert len(plates[0].labels) == 5

    def test_round_labels_overflow_onto_multiple_unbounded_sheets(self) -> None:
        labels = [_make_round_label("c0", 6.0, 6.0, count=3)]
        plates = generate_layout(labels, default_plate_size=(12.0, 8.0))
        assert len(plates) == 2
        assert sum(len(plate.labels) for plate in plates) == 3
        for plate in plates:
            assert plate.plate_id.startswith("round_default_plate_")

    def test_pinned_round_labels_stay_on_their_plate(self) -> None:
        plates_spec = [
            PlateSpec(id="a", width=12.0, height=8.0),
            PlateSpec(id="b", width=12.0, height=8.0),
        ]
        labels = [dataclasses.replace(_make_round_label("p", 3.0, 3.0, count=2), plate_id="b")]
        plates = generate_layout(labels, plates_spec)
        assert {plate.plate_id for plate in plates} == {"b"}
        assert len(plates[0].labels) == 2

    def test_pinned_round_label_to_undeclared_plate_raises(self) -> None:
        labels = [dataclasses.replace(_make_round_label("p", 3.0, 3.0), plate_id="ghost")]
        with pytest.raises(LayoutFitError, match="undeclared plate"):
            generate_layout(labels, [PlateSpec(id="real", width=12.0, height=8.0)])

    def test_material_round_groups_never_share_a_plate(self) -> None:
        plates_spec = [
            PlateSpec(id="wk_sheet", width=24.0, height=16.0, material="wk"),
            PlateSpec(id="uv_sheet", width=24.0, height=16.0, material="uv"),
        ]
        labels = [
            dataclasses.replace(_make_round_label("wk", 3.0, 3.0, count=2), material="wk"),
            dataclasses.replace(_make_round_label("uv", 3.0, 3.0, count=2), material="uv"),
        ]
        plates = generate_layout(labels, plates_spec)
        by_id = {plate.plate_id: plate for plate in plates}
        assert set(by_id) == {"wk_sheet", "uv_sheet"}
        assert {p.source_label.material for p in by_id["wk_sheet"].labels} == {"wk"}
        assert {p.source_label.material for p in by_id["uv_sheet"].labels} == {"uv"}

    def test_rows_mode_prefers_height(self) -> None:
        labels = [_make_round_label("c0", 2.0, 2.0, count=4)]
        rows = generate_layout(
            labels, [PlateSpec(id="p0", width=24.0, height=16.0)], layout=LayoutMode.ROWS
        )
        columns = generate_layout(
            labels, [PlateSpec(id="p0", width=24.0, height=16.0)], layout=LayoutMode.COLUMNS
        )
        # rows fills width first (one row: short height, wide); columns is
        # the mirror image.
        assert self._used_height(rows) < self._used_height(columns)
        assert self._used_width(columns) < self._used_width(rows)

    def test_clearances_shift_round_placements(self) -> None:
        plates_spec = [
            PlateSpec(id="p", width=12.0, height=8.0, left_clearance=1.0, top_clearance=2.0)
        ]
        labels = [_make_round_label("c", 2.0, 2.0)]
        plates = generate_layout(labels, plates_spec)
        packed = plates[0].labels[0]
        # Flush into the usable area's corner, offset by the kerf/2 the
        # buffered ellipse keeps from the plate edges. The kerf is the
        # label's boundary/hole cutter (0.015in default).
        kerf = self._kerf(_make_round_label("c", 2.0, 2.0)) / 2.0
        assert packed.x == pytest.approx(1.0 + kerf, abs=1e-6)
        assert packed.y == pytest.approx(2.0 + kerf, abs=1e-6)

    def test_round_labels_keep_the_boundary_cutter_kerf(self) -> None:
        """Two adjacent circles keep the boundary cutter edge-to-edge."""
        labels = [_make_round_label("c0", 2.0, 2.0, count=2)]
        plates = generate_layout(labels, [PlateSpec(id="p0", width=12.0, height=8.0)])
        plate = plates[0]
        first, second = plate.labels
        centre_distance = math.hypot(
            (first.x + first.width / 2.0) - (second.x + second.width / 2.0),
            (first.y + first.height / 2.0) - (second.y + second.height / 2.0),
        )
        kerf = first.source_label.hole_cutter_diameter
        assert centre_distance >= 2.0 + kerf - 1e-9


class TestRoundLabelPlateBounds:
    """Round labels are placed **on** the plate in every fill-order mode.

    ``rows`` / ``rows-simple`` map to the ellipse packer's ``PREFER_HEIGHT``
    scrap direction, where the scan walks the plate's height axis first. Binding
    the axis BOUNDS to the scan roles (instead of to the plate) transposes the
    plate -- x bounded by the plate's height, y by its width, each axis inset by
    the other's half extent -- and engraved round labels off the material at
    ``y = -1.9375`` on a 24x16 sheet.
    """

    @staticmethod
    def _boxes(plates: list[PackedPlate]) -> list[tuple[str, float, float, float, float]]:
        """Placed labels as ``(label_id, x_min, y_min, x_max, y_max)``, plate frame."""
        return [
            (packed.label_id, packed.x, packed.y, packed.x + packed.width, packed.y + packed.height)
            for plate in plates
            for packed in plate.labels
        ]

    @classmethod
    def _assert_on_material(cls, plates: list[PackedPlate]) -> None:
        """Fail with the offending box when a placed label leaves its plate."""
        placed = cls._boxes(plates)
        assert placed, "the fixture must place at least one label"
        for plate in plates:
            for packed in plate.labels:
                box = (
                    round(packed.x, 4),
                    round(packed.y, 4),
                    round(packed.x + packed.width, 4),
                    round(packed.y + packed.height, 4),
                )
                assert packed.x >= -1e-9, f"{packed.label_id} hangs off the left edge: {box}"
                assert packed.y >= -1e-9, f"{packed.label_id} hangs off the bottom edge: {box}"
                assert packed.x + packed.width <= plate.width + 1e-9, (
                    f"{packed.label_id} passes the right edge: {box} > plate {plate.width}"
                )
                assert packed.y + packed.height <= plate.height + 1e-9, (
                    f"{packed.label_id} passes the top edge: {box} > plate {plate.height}"
                )

    @pytest.mark.parametrize("layout", list(LayoutMode))
    def test_round_label_stays_on_the_material_in_every_layout(self, layout: LayoutMode) -> None:
        plates = generate_layout(
            [_make_round_label("wide", 6.0, 2.0)],
            [PlateSpec(id="p0", width=24.0, height=16.0)],
            layout=layout,
        )
        self._assert_on_material(plates)

    @pytest.mark.parametrize("layout", list(LayoutMode))
    def test_round_cohort_stays_on_the_material_in_every_layout(self, layout: LayoutMode) -> None:
        plates = generate_layout(
            [_make_round_label("c", 4.0, 2.0, count=6)],
            [PlateSpec(id="p0", width=24.0, height=16.0)],
            layout=layout,
        )
        assert sum(len(plate.labels) for plate in plates) == 6
        self._assert_on_material(plates)

    @pytest.mark.parametrize("layout", list(LayoutMode))
    def test_mixed_rect_and_round_cohort_stays_on_the_material(self, layout: LayoutMode) -> None:
        """The shared-pool pass (rectangles + ellipses) never leaves the sheet."""
        plates = generate_layout(
            [
                _make_label("rect-a", 6.0, 2.0),
                _make_round_label("round-a", 6.0, 2.0),
                _make_round_label("round-b", 4.0, 4.0, count=3),
            ],
            [PlateSpec(id="p0", width=24.0, height=16.0)],
            layout=layout,
        )
        self._assert_on_material(plates)

    def test_rows_layout_grows_round_labels_along_the_width(self) -> None:
        """``rows`` minimizes used height: ellipses fill the WIDTH in one row."""
        plates = generate_layout(
            [_make_round_label("c", 4.0, 2.0, count=4)],
            [PlateSpec(id="p0", width=24.0, height=16.0)],
            layout=LayoutMode.ROWS,
        )

        # The kerf the round pass keeps between labels is the group's widest
        # effective hole cutter; the packer insets each axis by half of it.
        kerf = _make_round_label("c", 4.0, 2.0).effective_hole_cutter_diameter
        assert kerf > 0.0
        boxes = self._boxes(plates)
        used_w = max(box[3] for box in boxes)
        used_h = max(box[4] for box in boxes)
        # One row tall: a single 2in ellipse plus the half-kerf edge inset, and
        # the four labels run along the plate's width.
        assert used_h == pytest.approx(2.0 + kerf / 2.0, abs=1e-6)
        assert used_w > 12.0
        self._assert_on_material(plates)


class TestKerfBufferedRoundPacking:
    """The inter-label round kerf is the ENGRAVED border width.

    Adjacent ellipse borders are cut by the boundary/hole tool, so two labels
    keep the widest engraved border stroke of the group edge-to-edge -- the
    tool plus its ``cutter_buffer_routing`` kerf buffer, not the nominal
    diameter. A 0.0 buffer is the identity, which is why every round-packing
    test above is unchanged.
    """

    @staticmethod
    def _rounds(cutter: float, buffer: float, **kwargs: object) -> list[ResolvedLabel]:
        """Build three 3in round labels sharing a hole tool and kerf buffer."""
        return [
            _make_round_label(
                "c0",
                3.0,
                3.0,
                count=3,
                hole_cutter_diameter=cutter,
                hole_cutter_buffer=buffer,
            )
        ]

    def test_buffer_widens_the_kerf(self) -> None:
        """A 0.015 tool engraving 0.06 keeps 0.06 of border kerf."""
        labels = self._rounds(0.015, 0.045)
        plates = generate_layout(
            labels, [PlateSpec(id="p0", width=24.0, height=16.0)], layout=LayoutMode.COLUMNS
        )
        # One column of 3in circles: used width = one circle + half the kerf.
        used = max(packed.x + packed.width for packed in plates[0].labels)
        assert used == pytest.approx(3.0 + 0.06 / 2.0)

    def test_zero_buffer_keeps_the_nominal_kerf(self) -> None:
        """The legacy spacing: the kerf is exactly the physical tool."""
        labels = self._rounds(0.015, 0.0)
        plates = generate_layout(
            labels, [PlateSpec(id="p0", width=24.0, height=16.0)], layout=LayoutMode.COLUMNS
        )
        used = max(packed.x + packed.width for packed in plates[0].labels)
        assert used == pytest.approx(3.0 + 0.015 / 2.0)

    def test_group_kerf_is_the_widest_engraved_border(self) -> None:
        """``_round_clearance`` takes the max ENGRAVED width of the pass."""
        from plt_optimizer.generate.packing.layout import _round_clearance

        legacy = _make_round_label(
            "a", 3.0, 3.0, hole_cutter_diameter=0.015, hole_cutter_buffer=0.0
        )
        buffered = _make_round_label(
            "b", 3.0, 3.0, hole_cutter_diameter=0.015, hole_cutter_buffer=0.045
        )
        # The entry payload is (rectpack id, label); only the label is read.
        entries = [(3.0, 3.0, (0, legacy)), (3.0, 3.0, (1, buffered))]
        assert _round_clearance(entries[:1]) == pytest.approx(0.015)
        assert _round_clearance(entries) == pytest.approx(0.06)
        assert _round_clearance([]) == pytest.approx(DEFAULT_ROUND_CLEARANCE_IN)


class TestSimpleLayout:
    """The ``columns-simple`` / ``rows-simple`` grid-fill engines.

    Simple modes bypass ``rectpack``: labels are placed one at a time in
    strict content order (top-to-bottom then rightward, resp.
    left-to-right then downward), flush, never rotated. A column spans the
    widest label it received (a row the tallest), fixed for its whole
    length. Round labels are exempt (they keep the ellipse pipeline).

    A label may declare ``order`` to jump the content queue (see
    :attr:`plt_optimizer.generate.schema.LabelSpec.order`); the
    ``TestSimpleLayoutOrder`` group below pins that.
    """

    @staticmethod
    def _scrap(width: float = 24.0, height: float = 16.0) -> list[PlateSpec]:
        """A zero-clearance plate of the given size."""
        return [PlateSpec(id="scrap", width=width, height=height)]

    def test_columns_simple_fills_top_to_bottom_then_right(self) -> None:
        """20 3x1 labels: 16 stack down the first column, 4 open the second."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=20)]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        assert len(plates) == 1
        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["lbl_0"] == pytest.approx((0.0, 0.0))
        assert positions["lbl_15"] == pytest.approx((0.0, 15.0))
        # Second column starts at x=3 (the first column's fixed width).
        assert positions["lbl_16"] == pytest.approx((3.0, 0.0))
        assert positions["lbl_19"] == pytest.approx((3.0, 3.0))
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_w, 6.0)
        assert math.isclose(bbox_h, 16.0)

    def test_rows_simple_fills_left_to_right_then_down(self) -> None:
        """Mirror image: 3-wide labels fill each row, then extend downward."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=10)]
        plates = generate_layout(
            labels,
            self._scrap(width=10.0),
            allow_rotation=False,
            layout=LayoutMode.ROWS_SIMPLE,
        )

        assert len(plates) == 1
        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["lbl_0"] == pytest.approx((0.0, 0.0))
        assert positions["lbl_2"] == pytest.approx((6.0, 0.0))
        # Second row starts at y=1 (the first row's fixed height).
        assert positions["lbl_3"] == pytest.approx((0.0, 1.0))
        assert positions["lbl_9"] == pytest.approx((0.0, 3.0))

    def test_columns_simple_fixes_column_width_to_widest_label(self) -> None:
        """The TODO scenario: a 3-wide + 4-wide column starts the next at x=4.

        Six labels (three 3x1, three 4x1) stack in one column of a 24x6
        plate; the column's width is fixed to the widest label it received
        (4"), so a seventh label opens the second column at x=4 for the
        whole column (the flush x=3 ragged variant is deliberately not
        implemented).
        """
        labels = [
            _make_label(label_id="s", width=3.0, height=1.0, count=3),
            _make_label(label_id="l", width=4.0, height=1.0, count=4),
        ]
        plates = generate_layout(
            labels,
            self._scrap(width=24.0, height=6.0),
            allow_rotation=False,
            layout=LayoutMode.COLUMNS_SIMPLE,
        )

        assert len(plates) == 1
        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["s_0"] == pytest.approx((0.0, 0.0))
        assert positions["l_0"] == pytest.approx((0.0, 3.0))
        assert positions["l_2"] == pytest.approx((0.0, 5.0))
        # The column overflowed: the last 4x1 opens column 2 at x=4.
        assert positions["l_3"] == pytest.approx((4.0, 0.0))

    def test_rows_simple_fixes_row_height_to_tallest_label(self) -> None:
        """Mirror: a 1-tall + 2-tall row fixes the next row at y=2."""
        labels = [
            _make_label(label_id="s", width=1.0, height=1.0, count=3),
            _make_label(label_id="t", width=1.0, height=2.0, count=4),
        ]
        plates = generate_layout(
            labels,
            self._scrap(width=6.0, height=16.0),
            allow_rotation=False,
            layout=LayoutMode.ROWS_SIMPLE,
        )

        assert len(plates) == 1
        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["s_0"] == pytest.approx((0.0, 0.0))
        assert positions["t_0"] == pytest.approx((3.0, 0.0))
        assert positions["t_1"] == pytest.approx((4.0, 0.0))
        assert positions["t_2"] == pytest.approx((5.0, 0.0))
        # Row 1 is full (width 6); the next label opens row 2 at y=2, the
        # tallest label of row 1 (the row height stays fixed at 2).
        assert positions["t_3"] == pytest.approx((0.0, 2.0))

    def test_simple_never_rotates(self) -> None:
        """allow_rotation=True at the API level is ignored by simple modes."""
        # 1x4 labels on a 4x3 plate: only rotated would they fit the height.
        labels = [_make_label(label_id="tall", width=1.0, height=4.0, count=3)]
        with pytest.raises(LayoutFitError):
            generate_layout(
                labels,
                self._scrap(width=4.0, height=3.0),
                allow_rotation=True,
                layout=LayoutMode.COLUMNS_SIMPLE,
            )
        # On a plate they DO fit, placements stay unrotated.
        plates = generate_layout(
            labels,
            self._scrap(width=4.0, height=4.0),
            allow_rotation=True,
            layout=LayoutMode.COLUMNS_SIMPLE,
        )
        assert len(plates) == 1
        assert all(not p.rotated for p in plates[0].labels)
        assert all(math.isclose(p.width, 1.0) for p in plates[0].labels)

    def test_simple_labels_are_flush_and_in_content_order(self) -> None:
        """Zero gaps between labels; plate.labels follows content order."""
        labels = [_make_label(label_id="lbl", width=2.0, height=3.0, count=4)]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        placed = plates[0].labels
        assert [p.label_id for p in placed] == [f"lbl_{i}" for i in range(4)]
        for first, second in zip(placed, placed[1:]):
            assert second.y == pytest.approx(first.y + first.height)
            assert second.x == pytest.approx(first.x)

    def test_simple_overflows_to_next_plate(self) -> None:
        """Labels that no longer fit the plate cascade to the next one."""
        # Each 1x10 label takes a whole column of a 24x16 plate (10+10>16):
        # plate 1 hosts 24 columns, plate 2 the remaining 6.
        labels = [_make_label(label_id="lbl", width=1.0, height=10.0, count=30)]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=16.0),
            PlateSpec(id="p2", width=24.0, height=16.0),
        ]
        plates = generate_layout(
            labels, plates_spec, allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        assert [p.plate_id for p in plates] == ["p1", "p2"]
        assert len(plates[0].labels) == 24
        assert len(plates[1].labels) == 6
        assert plates[1].labels[0].label_id == "lbl_24"
        assert (plates[1].labels[0].x, plates[1].labels[0].y) == pytest.approx((0.0, 0.0))

    def test_simple_overflow_beyond_plates_raises(self) -> None:
        """Leftovers after the last plate abort with the fit error."""
        # Each 1x10 label consumes a whole column of the 24x16 plate (two
        # per column would need 20" of height): 24 columns, the 25th label
        # has nowhere to go.
        labels = [_make_label(label_id="lbl", width=1.0, height=10.0, count=25)]
        with pytest.raises(LayoutFitError, match="Could only fit 24 of 25"):
            generate_layout(
                labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
            )

    def test_simple_unbounded_mode(self) -> None:
        """Unbounded mode auto-allocates default sheets in content order."""
        # 128 3x1 labels fill one 24x16 sheet (8 columns x 16); the 129th
        # opens the second auto-allocated sheet.
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=129)]
        plates = generate_layout(labels, allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE)

        assert [p.plate_id for p in plates] == ["default_plate_1", "default_plate_2"]
        assert len(plates[0].labels) == 128
        assert plates[1].labels[0].label_id == "lbl_128"

    def test_simple_unbounded_oversized_label_raises(self) -> None:
        """A label wider than the default plate aborts with the fit error."""
        labels = [_make_label(label_id="big", width=30.0, height=10.0)]
        with pytest.raises(LayoutFitError, match="exceed the maximum plate size"):
            generate_layout(labels, allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE)

    def test_simple_plate_override_mixes_with_rectpack_plates(self) -> None:
        """A per-plate simple override grid-fills just that plate."""
        labels = [_make_label(label_id="lbl", width=3.0, height=1.0, count=52)]
        plates_spec = [
            PlateSpec(id="grid", width=24.0, height=6.0, layout=LayoutMode.COLUMNS_SIMPLE),
            PlateSpec(id="bin", width=24.0, height=16.0),
        ]
        plates = generate_layout(labels, plates_spec, allow_rotation=False, layout=LayoutMode.ROWS)

        assert [p.plate_id for p in plates] == ["grid", "bin"]
        # The simple plate fills exactly: 6 per column x 8 columns = 48.
        assert len(plates[0].labels) == 48
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_w, 24.0)
        assert math.isclose(bbox_h, 6.0)
        # The rectpack plate takes the 4 leftovers.
        assert len(plates[1].labels) == 4

    def test_simple_plate_applies_edge_clearances(self) -> None:
        """Clearances shift simple placements exactly like rectpack ones."""
        labels = [_make_label(label_id="lbl", width=2.0, height=2.0, count=3)]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=16.0, left_clearance=0.5, top_clearance=0.25)
        ]
        plates = generate_layout(
            labels, plates_spec, allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        positions = [(p.x, p.y) for p in plates[0].labels]
        assert positions[0] == pytest.approx((0.5, 0.25))
        assert positions[1] == pytest.approx((0.5, 2.25))
        assert positions[2] == pytest.approx((0.5, 4.25))

    def test_simple_pinned_label_packs_on_its_plate(self) -> None:
        """Pinning flows through the simple engine unchanged."""
        labels = [
            _make_pinned_label(label_id="pa", plate_id="p1", width=2.0, height=2.0, count=3),
            _make_label(label_id="free", width=2.0, height=2.0, count=1),
        ]
        plates_spec = [
            PlateSpec(id="p1", width=24.0, height=5.0, layout=LayoutMode.COLUMNS_SIMPLE),
            PlateSpec(id="p2", width=24.0, height=16.0),
        ]
        plates = generate_layout(
            labels, plates_spec, allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        by_id = {p.plate_id: p for p in plates}
        # p1 is pinned-exclusive: its 3 labels grid-fill (2 per column of
        # the 5"-tall plate; the third opens column 2) and the free label
        # lands on p2.
        assert [pl.label_id for pl in by_id["p1"].labels] == ["pa_0", "pa_1", "pa_2"]
        assert by_id["p1"].labels[2].x == pytest.approx(2.0)
        assert [pl.label_id for pl in by_id["p2"].labels] == ["free_0"]

    def test_simple_pinned_overflow_raises(self) -> None:
        """Pinned simple labels that do not fit their plate abort."""
        labels = [
            _make_pinned_label(label_id="pa", plate_id="p1", width=2.0, height=2.0, count=3),
        ]
        plates_spec = [
            PlateSpec(id="p1", width=2.0, height=5.0, layout=LayoutMode.COLUMNS_SIMPLE),
            PlateSpec(id="p2", width=24.0, height=16.0),
        ]
        with pytest.raises(LayoutFitError, match="pinned to plate 'p1'"):
            generate_layout(
                labels, plates_spec, allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
            )

    def test_simple_round_labels_keep_the_ellipse_pipeline(self) -> None:
        """Round labels are exempt: they pack through the ellipse engine."""
        labels = [_make_round_label("c0", 3.0, 3.0, count=4)]
        plates = generate_layout(labels, self._scrap(), layout=LayoutMode.COLUMNS_SIMPLE)

        assert len(plates) == 1
        assert len(plates[0].labels) == 4
        # PREFER_WIDTH scrap (the columns mapping): one clean column, the
        # ellipse kerf spacing (not a flush grid) proves the ellipse engine.
        xs = {round(p.x, 6) for p in plates[0].labels}
        assert len(xs) == 1
        ys = sorted(round(p.y, 6) for p in plates[0].labels)
        assert ys[1] - ys[0] > 3.0  # kerf-separated, unlike the flush grid

    def test_simple_fixture_job_pins_the_mixed_size_grid(self) -> None:
        """tests_deps/simple_layout_job.yaml packs the pinned 4"-column grid."""
        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml

        job = parse_yaml(Path("tests_deps/simple_layout_job.yaml"))
        assert job.layout is LayoutMode.COLUMNS_SIMPLE
        labels = resolve_job_spec(job)
        plates = generate_layout(
            labels,
            job.plates,
            allow_rotation=job.allow_rotation,
            layout=job.layout,
        )

        assert len(plates) == 1
        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        # Ten 3x1 small labels stack down column 1 (y = 0..9).
        assert positions["small_0"] == pytest.approx((0.0, 0.0))
        assert positions["small_9"] == pytest.approx((0.0, 9.0))
        # Six 4x1 large labels finish column 1 (y = 10..15).
        assert positions["large_0"] == pytest.approx((0.0, 10.0))
        assert positions["large_5"] == pytest.approx((0.0, 15.0))
        # The column's width is fixed to the widest label (4"): the four
        # remaining large labels open column 2 at x = 4.
        assert positions["large_6"] == pytest.approx((4.0, 0.0))
        assert positions["large_9"] == pytest.approx((4.0, 3.0))
        bbox_w, bbox_h = _plate_bbox(plates[0])
        assert math.isclose(bbox_w, 8.0)
        assert math.isclose(bbox_h, 16.0)


class TestSimpleLayoutOrder:
    """``order`` drives the fill sequence of the ``*-simple`` grid engines.

    The grid engines place one label at a time, so a declared rank is an exact
    instruction: the lowest rank takes the head of the first plate. Labels that
    omit ``order`` keep declaration order and place after every declared rank,
    so a job that declares nothing packs byte-identically to before.
    """

    @staticmethod
    def _scrap(width: float = 24.0, height: float = 16.0) -> list[PlateSpec]:
        """A zero-clearance plate of the given size."""
        return [PlateSpec(id="scrap", width=width, height=height)]

    @staticmethod
    def _ids(plate: object) -> list[str]:
        """The plate's placements in fill order."""
        return [p.label_id for p in plate.labels]  # type: ignore[attr-defined]

    def test_order_places_the_lowest_rank_at_the_head(self) -> None:
        """Declared ranks reorder the fill: b(1), c(2), a(3) down column 1."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0, count=2, order=3),
            _make_label(label_id="b", width=3.0, height=1.0, count=2, order=1),
            _make_label(label_id="c", width=3.0, height=1.0, count=2, order=2),
        ]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        assert len(plates) == 1
        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["b_0"] == pytest.approx((0.0, 0.0))
        assert positions["b_1"] == pytest.approx((0.0, 1.0))
        assert positions["c_0"] == pytest.approx((0.0, 2.0))
        assert positions["c_1"] == pytest.approx((0.0, 3.0))
        assert positions["a_0"] == pytest.approx((0.0, 4.0))
        assert positions["a_1"] == pytest.approx((0.0, 5.0))

    def test_unset_labels_place_last_in_declaration_order(self) -> None:
        """Sparse rank: the one declared label leads, the rest keep content order."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0),
            _make_label(label_id="b", width=3.0, height=1.0, order=5),
            _make_label(label_id="c", width=3.0, height=1.0),
        ]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["b_0"] == pytest.approx((0.0, 0.0))
        assert positions["a_0"] == pytest.approx((0.0, 1.0))
        assert positions["c_0"] == pytest.approx((0.0, 2.0))

    def test_large_rank_still_beats_an_unset_label(self) -> None:
        """A rank is absolute: 9999 beats an omitted ``order``, not content order."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0),
            _make_label(label_id="b", width=3.0, height=1.0, order=9999),
        ]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["b_0"] == pytest.approx((0.0, 0.0))
        assert positions["a_0"] == pytest.approx((0.0, 1.0))

    def test_equal_ranks_keep_declaration_order(self) -> None:
        """A rank tie is broken by content order, never by id or size."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0, order=1),
            _make_label(label_id="b", width=3.0, height=1.0, order=1),
            _make_label(label_id="c", width=3.0, height=1.0, order=0),
        ]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        assert self._ids(plates[0]) == ["c_0", "a_0", "b_0"]

    def test_negative_rank_places_first(self) -> None:
        """``order`` is a plain int: a negative rank leads."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0),
            _make_label(label_id="b", width=3.0, height=1.0, order=0),
            _make_label(label_id="c", width=3.0, height=1.0, order=-5),
        ]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        assert self._ids(plates[0]) == ["c_0", "b_0", "a_0"]

    def test_count_instances_stay_contiguous_in_expansion_order(self) -> None:
        """A ranked label's ``count`` instances keep their order, as one block."""
        labels = [
            _make_label(label_id="u", width=3.0, height=1.0, count=2),
            _make_label(label_id="t", width=3.0, height=1.0, count=3, order=0),
        ]
        plates = generate_layout(
            labels, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS_SIMPLE
        )

        assert self._ids(plates[0]) == ["t_0", "t_1", "t_2", "u_0", "u_1"]

    def test_rows_simple_honours_order(self) -> None:
        """The rank drives the row-major fill the same way."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0, order=2),
            _make_label(label_id="b", width=3.0, height=1.0, order=1),
        ]
        plates = generate_layout(
            labels,
            self._scrap(width=10.0),
            allow_rotation=False,
            layout=LayoutMode.ROWS_SIMPLE,
        )

        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        assert positions["b_0"] == pytest.approx((0.0, 0.0))
        assert positions["a_0"] == pytest.approx((3.0, 0.0))

    def test_order_decides_which_plate_a_label_lands_on(self) -> None:
        """The rank cascades across plates: the head label is on plate 1."""
        labels = [
            _make_label(label_id="a", width=3.0, height=1.0, count=5),
            _make_label(label_id="z", width=3.0, height=1.0, count=2, order=0),
        ]
        # A 3x6 plate hosts exactly one column of six 1"-tall labels, so the
        # plate boundary lands mid-sequence: z_0/z_1 + a_0..a_3, then a_4.
        plates = generate_layout(
            labels,
            [
                PlateSpec(id="s1", width=3.0, height=6.0),
                PlateSpec(id="s2", width=3.0, height=6.0),
            ],
            allow_rotation=False,
            layout=LayoutMode.COLUMNS_SIMPLE,
        )

        assert [p.plate_id for p in plates] == ["s1", "s2"]
        assert self._ids(plates[0]) == ["z_0", "z_1", "a_0", "a_1", "a_2", "a_3"]
        assert self._ids(plates[1]) == ["a_4"]

    def test_order_does_not_disturb_the_widest_column_rule(self) -> None:
        """Re-ranking changes the sequence, not the geometry: columns span their widest label."""
        labels = [
            _make_label(label_id="s", width=3.0, height=1.0, count=3, order=1),
            _make_label(label_id="l", width=4.0, height=1.0, count=4),
        ]
        plates = generate_layout(
            labels,
            self._scrap(width=24.0, height=4.0),
            allow_rotation=False,
            layout=LayoutMode.COLUMNS_SIMPLE,
        )

        positions = {p.label_id: (p.x, p.y) for p in plates[0].labels}
        # The ranked small labels take the column head; the column stays fixed
        # to the widest label it received (4"), so column 2 opens at x = 4.
        assert positions["s_0"] == pytest.approx((0.0, 0.0))
        assert positions["l_0"] == pytest.approx((0.0, 3.0))
        assert positions["l_1"] == pytest.approx((4.0, 0.0))

    def test_order_is_inert_for_bin_packing_modes(self) -> None:
        """The packer never reads the rank, only the grid engines do.

        Defense in depth behind the schema gate: a ``ResolvedLabel`` carrying a
        rank (built directly, bypassing validation) must leave a ``columns``
        layout untouched, so a rank can never leak into the heuristic
        ensemble's material ranking.
        """
        plain = [
            _make_label(label_id="a", width=3.0, height=1.0, count=2),
            _make_label(label_id="b", width=3.0, height=1.0, count=2),
        ]
        ranked = [
            _make_label(label_id="a", width=3.0, height=1.0, count=2, order=7),
            _make_label(label_id="b", width=3.0, height=1.0, count=2, order=1),
        ]
        before = generate_layout(
            plain, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS
        )
        after = generate_layout(
            ranked, self._scrap(), allow_rotation=False, layout=LayoutMode.COLUMNS
        )

        assert _plate_bbox(before[0]) == _plate_bbox(after[0])
        assert {p.label_id: (p.x, p.y) for p in before[0].labels} == {
            p.label_id: (p.x, p.y) for p in after[0].labels
        }


class TestPackSimpleGridUnit:
    """Direct unit coverage of the simple grid engine's edges."""

    @staticmethod
    def _entry(
        index: int, width: float, height: float
    ) -> tuple[float, float, tuple[str, ResolvedLabel, float, int]]:
        # A real ResolvedLabel, not None: the engine reads the label's ``order``.
        return (width, height, (f"e{index}", _make_label(f"e{index}", width, height), width, index))

    def test_rejects_non_simple_mode(self) -> None:
        from plt_optimizer.generate.packing.simple_grid import pack_simple_grid

        with pytest.raises(ValueError, match="not a simple layout mode"):
            pack_simple_grid([], [(24.0, 16.0, "p1")], LayoutMode.COLUMNS)

    def test_empty_entries_yields_no_plates(self) -> None:
        from plt_optimizer.generate.packing.simple_grid import pack_simple_grid

        assert pack_simple_grid([], [(24.0, 16.0, "p1")], LayoutMode.COLUMNS_SIMPLE) == []

    def test_oversized_label_stops_the_plate(self) -> None:
        """Content order is sacred: a too-large label cascades everything after it."""
        from plt_optimizer.generate.packing.simple_grid import pack_simple_grid

        entries = [self._entry(0, 1.0, 1.0), self._entry(1, 30.0, 1.0), self._entry(2, 1.0, 1.0)]
        plates = pack_simple_grid(
            entries,
            [(24.0, 16.0, "p1"), (24.0, 16.0, "p2")],
            LayoutMode.COLUMNS_SIMPLE,
        )
        # p1 hosts e0, stops at oversized e1; p2 also stops at e1 (later
        # labels never jump the queue), so e1 and e2 stay unpacked and the
        # caller surfaces them through its LayoutFitError path.
        assert [[pl.label_id for pl in p.labels] for p in plates] == [["e0"]]
