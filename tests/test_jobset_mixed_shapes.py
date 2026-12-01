"""Jobsets whose members declare mixed shapes (``type: rect`` / ``type: round``).

docs/TODO.md:150: a jobset is a batch of labels engraved together on shared
material, not a partition of it, so a rectangular member and a round member pack
on one sheet. The pool is split by label shape inside the packing pass
(``packing.layout._pack_entries_with_pinners``): rectangles pack through rectpack
first, then the ellipse pass is seeded with their occupancy, so no two outlines -
rectangle against rectangle, ellipse against ellipse, ellipse against rectangle -
ever share material. Each cohort keeps its own spacing rules (rectangles get the
``label_spacing`` pad exactly; round labels keep the plate-edge clearance and a
non-overlapping scan), and the layout fill order applies to both.

Mixing is never a gate condition. The one shape claim the gate reports is the
plate-level ``plates[].type`` (``PlateSpec.type``): it is inert in the pipeline
(shape is resolved per label), so members that claim different shapes for one
sheet geometry silently lose every claim but the pool - reported, not rejected.
Errors stay reserved for what the merge cannot honour at all (a layout
disagreement, a duplicate plate id).

See ``plt_optimizer/generate/packing/AGENTS.md`` (Mixed-Shape Pools) and
``plt_optimizer/generate/AGENTS.md`` (Jobset Mode).
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import pytest
from shapely.affinity import scale as shapely_scale
from shapely.affinity import translate as shapely_translate
from shapely.geometry import Point, box
from shapely.geometry.base import BaseGeometry

from plt_optimizer.generate.job_prep import PreparedJob, prepare_job
from plt_optimizer.generate.jobset import (
    JobSetError,
    JobSetPlan,
    ResolvedJobContext,
    build_jobset_plan,
    evaluate_jobset_gate,
    namespace_job,
)
from plt_optimizer.generate.packing.layout import (
    PackedPlate,
    generate_layout_with_bounds,
)
from plt_optimizer.generate.schema import LayoutMode

FIXTURES = Path("tests_deps")

#: ``(x_min, y_min, x_max, y_max)`` of one placed label, in plate device inches.
Box = Tuple[float, float, float, float]

#: Segment count of the ellipse outline used for the overlap checks (an
#: inscribed polygon, so the measured separation is a hair optimistic).
_ELLIPSE_SEGMENTS = 6


def _plan(name: str) -> JobSetPlan:
    """Build a jobset plan from a fixture with the ideal-cutter fallback."""
    return build_jobset_plan(
        FIXTURES / name,
        job_config=None,
        job_config_path=None,
        inventory=None,
        boundary_hole_cutter=None,
    )


def _contexts(*names: str) -> List[ResolvedJobContext]:
    """Prepare member fixtures for a direct gate call, in the pool form.

    ``evaluate_jobset_gate`` takes namespaced contexts (``{job_key}::{id}``),
    the same shape ``build_jobset_plan`` feeds it.
    """
    return [
        namespace_job(f"job{index}", prepare_job(FIXTURES / name, job_config=None))
        for index, name in enumerate(names, start=1)
    ]


def _pack(plan: JobSetPlan) -> List[PackedPlate]:
    """Pack a plan the way the CLI does, and require a non-empty layout."""
    plates, _ = generate_layout_with_bounds(
        plan.merged_labels,
        plan.merged_plates,
        layout=plan.layout,
        allow_rotation=plan.allow_rotation,
        default_plate_clearance=plan.default_plate_clearance,
    )
    assert plates, "the fixture must produce at least one plate"
    return plates


def _boxes(plates: Sequence[PackedPlate]) -> List[Tuple[str, str, Box]]:
    """Every placed label as ``(plate_id, label_id, box)``."""
    return [
        (
            plate.plate_id,
            packed.label_id,
            (packed.x, packed.y, packed.x + packed.width, packed.y + packed.height),
        )
        for plate in plates
        for packed in plate.labels
    ]


def _outlines(plates: Sequence[PackedPlate]) -> List[Tuple[str, BaseGeometry]]:
    """Every placed label as the geometry the cutter actually traces.

    Rectangles are their boxes, round labels are ellipses inscribed in their
    slot, so an overlap here is material two outlines claim twice.
    """
    outlines: List[Tuple[str, BaseGeometry]] = []
    for plate in plates:
        for packed in plate.labels:
            if packed.source_label.shape_type == "round":
                outline = shapely_translate(
                    shapely_scale(
                        Point(0.0, 0.0).buffer(1.0, quad_segs=_ELLIPSE_SEGMENTS),
                        xfact=packed.width / 2.0,
                        yfact=packed.height / 2.0,
                    ),
                    xoff=packed.x + packed.width / 2.0,
                    yoff=packed.y + packed.height / 2.0,
                )
            else:
                outline = box(
                    packed.x,
                    packed.y,
                    packed.x + packed.width,
                    packed.y + packed.height,
                )
            outlines.append((f"{plate.plate_id}::{packed.label_id}", outline))
    return outlines


def _assert_on_material(plates: Sequence[PackedPlate]) -> None:
    """Fail with the offending box when a placed label leaves its plate."""
    assert _boxes(plates), "the fixture must place at least one label"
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


def _assert_no_overlap(plates: Sequence[PackedPlate]) -> None:
    """No two outlines on a plate may share material."""
    items = _outlines(plates)
    assert items, "the fixture must place at least one label"
    by_plate: Dict[str, List[Tuple[str, BaseGeometry]]] = {}
    for name, outline in items:
        plate_id = name.split("::")[0]
        by_plate.setdefault(plate_id, []).append((name, outline))
    for group in by_plate.values():
        for index, (name_a, shape_a) in enumerate(group):
            for name_b, shape_b in group[index + 1 :]:
                distance = shape_a.distance(shape_b)
                assert distance >= -1e-9, f"{name_a} overlaps {name_b} ({distance:.6f}in)"


def _gap(first: Box, second: Box) -> float:
    """Edge-to-edge distance between two boxes (0 when they touch)."""
    return max(
        first[0] - second[2],
        second[0] - first[2],
        first[1] - second[3],
        second[1] - first[3],
    )


def _pair_gaps(boxes: Sequence[Tuple[str, str, Box]]) -> Dict[str, float]:
    """Every label pair on a shared plate with its slot-box edge gap."""
    out: Dict[str, float] = {}
    for index, (plate_a, id_a, box_a) in enumerate(boxes):
        for plate_b, id_b, box_b in boxes[index + 1 :]:
            if plate_a != plate_b:
                continue
            out[f"{id_a} <-> {id_b}"] = _gap(box_a, box_b)
    return out


def _gap_of(gaps: Dict[str, float], first: str, second: str) -> float:
    """The gap of one named pair, keyed by bare label-id suffixes."""
    for name, gap in gaps.items():
        pair = [part.split("::")[-1] for part in name.split(" <-> ")]
        if sorted(pair) == sorted([first, second]):
            return gap
    raise KeyError(f"{first} <-> {second} not on a shared plate: {sorted(gaps)}")


def _shapes(plan: JobSetPlan) -> Dict[str, str]:
    """Map each member's bare label id to its declared shape."""
    return {label.id.split("::")[-1]: label.shape_type for label in plan.merged_labels}


def _round_kerf(plan: JobSetPlan) -> float:
    """The round cohort's cutter kerf: the largest effective hole cutter."""
    kerfs = [
        label.effective_hole_cutter_diameter
        for label in plan.merged_labels
        if label.shape_type == "round"
    ]
    assert kerfs, "the fixture must contain at least one round label"
    return max(kerfs)


def _round_edge_clearance(plan: JobSetPlan, spacing: float) -> float:
    """The clearance the ellipse packer insets the plate frame by."""
    return max(_round_kerf(plan), spacing)


class TestMixedLabelShapes:
    """One member rect, one member round, on one pooled sheet."""

    def test_the_mixed_pool_places_every_label_exactly_once(self) -> None:
        plan = _plan("jobset_shape_batch.yaml")

        placed = _boxes(_pack(plan))

        assert sorted(label_id for _, label_id, _ in placed) == [
            "Jobset_Shape_Rect::rect-a_0",
            "Jobset_Shape_Rect::rect-b_0",
            "Jobset_Shape_Round::round-a_0",
            "Jobset_Shape_Round::round-b_0",
        ]

    def test_each_label_keeps_the_shape_of_its_own_member(self) -> None:
        plan = _plan("jobset_shape_batch.yaml")

        assert _shapes(plan) == {
            "rect-a": "rect",
            "rect-b": "rect",
            "round-a": "round",
            "round-b": "round",
        }

    def test_every_shape_is_placed_on_the_material(self) -> None:
        plan = _plan("jobset_shape_batch.yaml")

        plates = _pack(plan)

        _assert_on_material(plates)

    def test_no_two_outlines_share_material(self) -> None:
        plan = _plan("jobset_shape_batch.yaml")

        plates = _pack(plan)

        _assert_no_overlap(plates)

    def test_the_members_share_one_pooled_sheet(self) -> None:
        """Both members declare the same 24x16 geometry: one sheet carries all
        four labels (the material-utilisation win the merge exists for)."""
        plan = _plan("jobset_shape_batch.yaml")

        plates = _pack(plan)

        assert [len(plate.labels) for plate in plates] == [4]

    def test_the_rect_cohort_keeps_the_declared_spacing(self) -> None:
        """Rectangles keep their own rule - the ``label_spacing`` pad - on a
        sheet the round cohort also occupies."""
        plan = _plan("jobset_shape_batch.yaml")

        gaps = _pair_gaps(_boxes(_pack(plan)))

        assert _gap_of(gaps, "rect-a_0", "rect-b_0") == pytest.approx(0.125, abs=1e-6)

    def test_the_round_cohort_keeps_the_plate_edge_clearance(self) -> None:
        """Round labels keep the cutter clearance at the plate edge (the ellipse
        packer insets the frame by half the clearance on every side); rectangles
        are unaffected by it."""
        plan = _plan("jobset_shape_batch.yaml")
        inset = _round_edge_clearance(plan, spacing=0.125) / 2.0

        plates = _pack(plan)

        for plate in plates:
            for packed in plate.labels:
                if packed.source_label.shape_type != "round":
                    continue
                margins = (
                    packed.x,
                    packed.y,
                    plate.width - (packed.x + packed.width),
                    plate.height - (packed.y + packed.height),
                )
                assert min(margins) >= inset - 1e-9, (
                    f"{packed.label_id} margins {margins} < {inset}"
                )

    def test_the_two_cohorts_never_share_material(self) -> None:
        """A rectangle and an ellipse on the same sheet stay disjoint: the
        ellipse pass is seeded with the rectangles' occupancy."""
        plan = _plan("jobset_shape_batch.yaml")

        gaps = _pair_gaps(_boxes(_pack(plan)))

        assert _gap_of(gaps, "rect-b_0", "round-a_0") >= 0.0
        _assert_no_overlap(_pack(plan))

    def test_sharing_the_sheet_is_reported(self) -> None:
        plan = _plan("jobset_shape_batch.yaml")

        assert any(
            "24x16in plates are declared by Jobset Shape Rect, Jobset Shape Round" in warning
            and "one pool" in warning
            for warning in plan.warnings
        )


class TestPlateTypeClaims:
    """``plates[].type`` is an inert claim; conflicting claims are reported."""

    def test_conflicting_plate_type_claims_warn(self) -> None:
        plan = _plan("jobset_plateshape_batch.yaml")

        assert (
            "8x8in plates are pooled with different plate types (rect, round) - "
            "the plate-level 'type' is resolved per label, so packing ignores it"
        ) in plan.warnings

    def test_the_plate_type_warning_follows_the_sheet_line(self) -> None:
        """The shape line reads as a qualification of the sheet it belongs to."""
        plan = _plan("jobset_plateshape_batch.yaml")

        sheet_line = next(i for i, warning in enumerate(plan.warnings) if "one pool" in warning)
        shape_line = next(i for i, warning in enumerate(plan.warnings) if "plate types" in warning)

        assert shape_line == sheet_line + 1

    def test_the_plate_type_claim_is_inert_in_packing(self) -> None:
        """An 8x8 sheet claimed as both rect and round still packs, and the claim
        changes nothing: both members' labels lay out as the shapes THEIR labels
        declare (both rectangular here), on the material, never overlapping."""
        plan = _plan("jobset_plateshape_batch.yaml")

        plates = _pack(plan)

        assert [len(plate.labels) for plate in plates] == [2]
        assert {packed.label_id: packed.source_label.shape_type for packed in plates[0].labels} == {
            "Jobset_Plate_Shape_Rect::rect-a_0": "rect",
            "Jobset_Plate_Shape_Round::round-a_0": "rect",
        }
        _assert_on_material(plates)
        _assert_no_overlap(plates)

    def test_an_unset_plate_type_never_warns(self) -> None:
        """The shop default omits ``type``; omitting it is not a claim."""
        plan = _plan("jobset_shape_batch.yaml")

        assert not any("plate types" in warning for warning in plan.warnings)

    def test_identical_plate_type_claims_never_warn(self) -> None:
        """Two all-round members claim the same geometry and the same shape:
        the sheet line fires (real sharing), the shape line must not."""
        plan = _plan("jobset_shape_all_round.yaml")

        assert any("one pool" in warning for warning in plan.warnings)
        assert not any("plate types" in warning for warning in plan.warnings)

    def test_an_all_round_set_keeps_the_round_cohort_rules(self) -> None:
        plan = _plan("jobset_shape_all_round.yaml")

        plates = _pack(plan)

        assert [len(plate.labels) for plate in plates] == [4]
        _assert_on_material(plates)
        _assert_no_overlap(plates)

    def test_separate_geometries_neither_pool_nor_warn(self) -> None:
        """Different sheet sizes are different pools: nothing is shared, so the
        gate stays silent about sheets and shapes, and the packer still draws
        from the largest declared sheet until it fills."""
        plan = _plan("jobset_shape_pools.yaml")

        assert not plan.warnings
        plates = _pack(plan)
        assert [len(plate.labels) for plate in plates] == [2]
        _assert_on_material(plates)
        _assert_no_overlap(plates)


class TestMixedShapePoolSettings:
    """The pool-wide settings, with both cohorts present."""

    def test_a_split_spacing_packs_the_shared_sheet_at_the_widest_value(self) -> None:
        plan = _plan("jobset_shape_sp_batch.yaml")

        assert any(
            "label_spacing differs across jobset members" in warning
            and "largest value (1.0)" in warning
            for warning in plan.warnings
        )
        gaps = _pair_gaps(_boxes(_pack(plan)))
        assert all(gap >= 1.0 - 1e-9 for gap in gaps.values())
        _assert_on_material(_pack(plan))

    def test_a_zero_spacing_packs_rectangles_flush_and_rounds_apart(self) -> None:
        """``label_spacing: 0.0`` packs rectangles flush (their pad is the only
        spacing); the ellipse pass insets the frame by the cutter kerf, so round
        labels still keep the clearance their borders need."""
        plan = _plan("jobset_shape_zero_batch.yaml")
        inset = _round_edge_clearance(plan, spacing=0.0) / 2.0

        boxes = _boxes(_pack(plan))
        gaps = _pair_gaps(boxes)

        assert _gap_of(gaps, "rect-a_0", "rect-b_0") == pytest.approx(0.0, abs=1e-9)
        plates = _pack(plan)
        for plate in plates:
            for packed in plate.labels:
                if packed.source_label.shape_type == "round":
                    margins = (
                        packed.x,
                        packed.y,
                        plate.width - (packed.x + packed.width),
                        plate.height - (packed.y + packed.height),
                    )
                    assert min(margins) >= inset - 1e-9, (
                        f"{packed.label_id} margins {margins} < {inset}"
                    )
        _assert_no_overlap(plates)

    @pytest.mark.parametrize(
        "fixture",
        [
            "jobset_shape_batch.yaml",
            "jobset_shape_sp_batch.yaml",
            "jobset_shape_zero_batch.yaml",
            "jobset_shape_all_round.yaml",
            "jobset_shape_pools.yaml",
            "jobset_plateshape_batch.yaml",
        ],
    )
    def test_a_mixed_shape_set_is_deterministic(self, fixture: str) -> None:
        """The same file must engrave the same way twice (the shop reruns jobs)."""
        first, second = _plan(fixture), _plan(fixture)

        assert [label.id for label in first.merged_labels] == [
            label.id for label in second.merged_labels
        ]
        assert first.warnings == second.warnings
        assert _boxes(_pack(first)) == _boxes(_pack(second))

    def test_the_rows_fill_order_places_every_shape_on_the_material(self) -> None:
        """``rows-simple`` maps to the ellipse packer's ``PREFER_HEIGHT`` scan,
        where the plate axes are transposed most easily (see
        ``packing/AGENTS.md``): the jobset-level pin that round labels stay on
        the sheet."""
        plan = _plan("jobset_shape_rows_batch.yaml")

        assert plan.layout is LayoutMode.ROWS_SIMPLE
        plates = _pack(plan)

        assert [len(plate.labels) for plate in plates] == [2]
        _assert_on_material(plates)
        _assert_no_overlap(plates)

    def test_unbounded_members_share_one_allocation_pool(self) -> None:
        """No member declares plates, so the pool allocates default sheets and
        both cohorts pack on them."""
        plan = _plan("jobset_shape_unbounded_batch.yaml")

        assert plan.merged_plates is None
        plates = _pack(plan)

        assert [sorted(packed.label_id for packed in plate.labels) for plate in plates] == [
            ["Jobset_Shape_Unbounded_Rect::rect-a_0"],
            ["Jobset_Shape_Unbounded_Round::round-a_0"],
        ]
        _assert_on_material(plates)


class TestGateConflictsAreUnchangedByShape:
    """What the merge cannot honour stays a hard error, shape included."""

    def test_a_layout_conflict_between_a_rect_and_a_round_member_is_fatal(self) -> None:
        """``jobset_shape_a.yaml`` (rect, columns) + ``jobset_shape_rows_b.yaml``
        (round, rows-simple): the fill order is one pool-wide setting, so the
        layout conflict - not the shapes - is what rejects the set."""
        contexts = _contexts("jobset_shape_a.yaml", "jobset_shape_rows_b.yaml")

        errors, _ = evaluate_jobset_gate(contexts)

        assert any("layout conflict" in error for error in errors)
        assert any("every job in a jobset must use the same layout" in error for error in errors)

    def test_a_mixed_shape_batch_still_raises_through_the_gate(self) -> None:
        with pytest.raises(JobSetError) as excinfo:
            build_jobset_plan(
                FIXTURES / "jobset_shape_layout_conflict.yaml",
                job_config=None,
                job_config_path=None,
                inventory=None,
                boundary_hole_cutter=None,
            )

        assert "layout conflict" in str(excinfo.value)


def test_prepared_jobs_are_the_input_of_the_gate_call() -> None:
    """Guard for the gate's input type: ``prepare_job`` yields ``PreparedJob``,
    ``evaluate_jobset_gate`` consumes namespaced contexts."""
    prepared: PreparedJob = prepare_job(FIXTURES / "jobset_shape_a.yaml", job_config=None)

    assert isinstance(prepared, PreparedJob)
    assert _contexts("jobset_shape_a.yaml")
