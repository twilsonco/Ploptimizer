"""Pins for the travel model that makes per-label ``usage`` rows survive a re-layout.

:mod:`tests.test_usage_stats` owns the counters; this file owns the MODEL:

* a row's ``rapid`` is a tour number - a re-layout moves it - and the block says
  so by shipping the parts separately (``own_cutting`` / ``rapid_intra`` /
  ``tour_share`` / ``travel_normalized_in``, :data:`NORM_FIELDS`);
* those parts are a partition, not a second measurement: intra + tour + the
  unattributed remainder is the job's rapid, and every counter still sums to it;
* ``tour_share`` is an apportionment by own cutting, so two equal designs on one
  sheet split the plate's tour travel equally;
* the sheet's own furniture is a row of its own (``__plate_frame__``,
  ``scope: plate_art``), never a cost buried in a label's row;
* the per-COPY measurement the re-layout harness reads
  (:func:`measure_label_travel`) projects onto the per-design row the report
  ships - they are the same numbers, so the block cannot lie about one of them.

The fixture builders are imported from ``tests.test_usage_stats`` (the module
that owns them).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from plt_optimizer.generate.usage_stats import (
    DESIGN_SCOPE,
    LABEL_SCOPE,
    NORM_FIELDS,
    PLATE_ART_SCOPE,
    PLATE_FRAME_LABEL,
    PLATE_TOTAL_SCOPE,
    TOUR_MODEL_CAPPED_FIELD,
    TOUR_MODEL_FIELD,
    measure_label_travel,
)
from scripts.usage_relayout_harness import (
    BASELINE_PATH,
    CASES,
    FIXTURE_SPEC,
    RunResult,
    _moved,  # noqa: PLC2701 - the rig's own movement rule, pinned here
    mutate,
    resolve_knobs,
    summarize,
)
from tests.test_usage_stats import (  # noqa: PLC2701 - the fixture builders live there
    document,
    label,
    placement,
    plate,
    rect_path,
    section,
    stats_for,
    u,
    write_plt,
)

# ==============================================================================
# Fixtures: two labels on one sheet, with and without the sheet's own border
# ==============================================================================

A_SLOT = (0.5, 0.5)
B_SLOT = (3.0, 0.5)
#: Each label's art: two strokes (1.0in + 0.5in = 1.5in of cutting), so each
#: label owes ONE gap of its own, and the gap lies inside its slot.
INTRA_IN = 0.3
OWN_CUTTING_IN = 1.5
#: The sheet's own border: a closed rectangle in no slot, 0.45in clear of every
#: slot so its own geometry, not a proximity fallback, decides who owns it.
BORDER_RECT = (0.05, 0.05, 5.9, 3.9)
BORDER_CUTTING_IN = 2 * (5.9 + 3.9)
#: The fixture's coordinates round to whole device units (1016/inch), so an
#: expected inch value is only accurate to a few ten-thousandths.
ABS = 2e-3


def _art(slot: Tuple[float, float]) -> str:
    """Two strokes of one label's art, drawn inside a slot.

    Args:
        slot: The slot's lower-left corner, inches.

    Returns:
        The HPGL for the label's two strokes.
    """
    x, y = slot
    return (
        f"PU{u(x + 0.1)},{u(y + 0.1)};PD{u(x + 1.1)},{u(y + 0.1)};"
        f"PU{u(x + 1.4)},{u(y + 0.1)};PD{u(x + 1.9)},{u(y + 0.1)};"
    )


def _job(tmp_path: Path, *, with_sheet_border: bool = False) -> Dict[str, Any]:
    """Two labels on one 5x3 sheet, as the keyword arguments of the engine.

    Args:
        tmp_path: Directory to write the emitted PLTs into.
        with_sheet_border: Add the sheet's own border (a closed rectangle in no
            slot) as a second, structural file.

    Returns:
        Keywords accepted by both :func:`stats_for` and
        :func:`measure_label_travel`.
    """
    a = label("a", material="uv", width=2.0, height=1.5)
    b = label("b", material="uv", width=2.0, height=1.5)
    places = [
        placement(a, label_id="a_0", x=A_SLOT[0], y=A_SLOT[1], width=2.0, height=1.5),
        placement(b, label_id="b_0", x=B_SLOT[0], y=B_SLOT[1], width=2.0, height=1.5),
    ]
    art = document(section(_art(A_SLOT), _art(B_SLOT)))
    plt_files = [write_plt(tmp_path, "uv_p01_30_txt_job.plt", art)]
    combined = {1: art}
    if with_sheet_border:
        # A closed rectangle the plate's own, on the BOUNDARY PEN (`SP2;`) like the
        # production `_bh_` file: the structural signature is what lets the engine
        # see it as sheet furniture at all. Bigger than every slot together, so it
        # is plate furniture, and it lives in the structural (bh) file.
        border = document(section(f"SP2;{rect_path(*BORDER_RECT)}"))
        art = art + border
        combined = {1: art}
        plt_files.append(write_plt(tmp_path, "uv_p01_60_bh_job.plt", border))
    return {
        "resolved_labels": [a, b],
        "packed_plates": [plate(material="uv", width=6.0, height=4.0, labels=places)],
        "combined_by_plate": combined,
        "plt_files": plt_files,
        "material_by_plate": {1: "uv"},
    }


def _measured(tmp_path: Path, *, with_sheet_border: bool = False) -> Dict[str, Any]:
    """The per-copy ground truth of :func:`_job`.

    Args:
        tmp_path: Directory to write the emitted PLTs into.
        with_sheet_border: See :func:`_job`.

    Returns:
        The ``measure_label_travel`` payload.
    """
    job = _job(tmp_path, with_sheet_border=with_sheet_border)
    return measure_label_travel(
        plt_files=list(job["plt_files"]),
        packed_plates=list(job["packed_plates"]),
        combined_by_plate=dict(job["combined_by_plate"]),
        material_by_plate=dict(job["material_by_plate"]),
        resolved_labels=list(job["resolved_labels"]),
    )


def _rows(distance: Dict[str, Any], key: str) -> Dict[str, Dict[str, Any]]:
    """Index a counter's rows by ``label_id``.

    Args:
        distance: The ``usage`` block's ``distance`` section.
        key: The row list to index.

    Returns:
        Identity value to row.
    """
    return {str(row["label_id"]): row for row in distance[key]}


def _sum(rows: List[Dict[str, Any]], field: str) -> float:
    """Sum a field over rows, treating a missing key as zero.

    Args:
        rows: The rows to add up.
        field: The numeric field.

    Returns:
        The sum, inches.
    """
    return sum(float(row.get(field, 0.0)) for row in rows)


# ==============================================================================
# The split is a partition of the measured travel
# ==============================================================================


class TestTravelSplit:
    def test_the_parts_add_up_to_the_row_they_came_from(self, tmp_path: Path) -> None:
        """``travel_normalized_in`` is own + intra + tour, on every row."""
        distance = stats_for(**_job(tmp_path))["distance"]
        for row in distance["by_label"] + distance["by_plate"]:
            assert row["travel_normalized_in"] == pytest.approx(
                row["own_cutting"] + row["rapid_intra"] + row["tour_share"]
            ), row

    def test_intra_plus_tour_plus_unattributed_is_the_jobs_rapid(self, tmp_path: Path) -> None:
        """The split loses and invents nothing.

        ``rapid_intra`` is travel that never left a row's footprint;
        ``tour_share`` is the plate's remaining rapid, apportioned; the rest is
        the ``unattributed`` bucket (the writer's pen-up return home, which ends
        in no slot). The three add to the job's rapid.
        """
        distance = stats_for(**_job(tmp_path))["distance"]
        total = distance["total"]
        intra = _sum(distance["by_label"], "rapid_intra")
        tour = _sum(distance["by_label"], "tour_share")
        assert intra + tour + distance["unattributed"]["rapid"] == pytest.approx(total["rapid"])
        assert intra > 0.0 and tour > 0.0

    def test_a_gap_inside_the_slot_is_intra_and_a_move_between_slots_is_not(
        self, tmp_path: Path
    ) -> None:
        """Each label pays its own 0.3in gap; the hop to the next label does not.

        This is the invariant half of a row: the gap is a property of the art (the
        pen lifts between two strokes of the same design), so it survives any
        layout change, while the row's ``rapid`` does not.
        """
        distance = stats_for(**_job(tmp_path))["distance"]
        rows = _rows(distance, "by_label")
        for label_id in ("a_0", "b_0"):
            assert rows[label_id]["own_cutting"] == pytest.approx(OWN_CUTTING_IN, abs=ABS)
            assert rows[label_id]["rapid_intra"] == pytest.approx(INTRA_IN, abs=ABS)
            assert rows[label_id]["rapid"] >= INTRA_IN - ABS
        # The hop from a's last stroke to b's first leaves a's slot, so it is in
        # neither label's intra - it is the tour pool that both share.
        assert _sum(distance["by_label"], "rapid_intra") == pytest.approx(2 * INTRA_IN, abs=2 * ABS)

    def test_tour_travel_is_apportioned_by_own_cutting(self, tmp_path: Path) -> None:
        """Equal designs on one sheet share the plate's tour travel equally.

        The tour is a property of the plate's route, not of a design, so it is
        apportioned in proportion to the art each row contributed. Two identical
        designs therefore get identical shares - and a design twice the size gets
        twice the share.
        """
        distance = stats_for(**_job(tmp_path))["distance"]
        rows = _rows(distance, "by_label")
        # Equal art -> equal share (the apportionment is proportional to own
        # cutting), up to the 6-decimal rounding of the reported numbers.
        assert rows["a_0"]["tour_share"] == pytest.approx(rows["b_0"]["tour_share"], abs=1e-4)
        pool = (
            float(distance["total"]["rapid"])
            - _sum(distance["by_label"], "rapid_intra")
            - float(distance["unattributed"]["rapid"])
        )
        assert rows["a_0"]["tour_share"] + rows["b_0"]["tour_share"] == pytest.approx(pool)

    def test_the_sheet_furniture_is_the_plates_own_row_not_a_labels_cost(
        self, tmp_path: Path
    ) -> None:
        """The sheet's border is a row of its own, never a label's cost.

        Its travel reaches the furniture band, not a slot, so it lands on
        ``__plate_frame__``. A label's ``own_cutting`` is unchanged by the sheet
        growing furniture - which is exactly the movement this task removed.
        """
        plain = stats_for(**_job(tmp_path))["distance"]
        framed = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        sheet = _rows(framed, "by_label")[PLATE_FRAME_LABEL]
        assert sheet["scope"] == PLATE_ART_SCOPE
        assert sheet["plate_frame"] is True
        assert sheet["own_cutting"] == pytest.approx(BORDER_CUTTING_IN, abs=ABS)
        assert sheet["label_id"] == PLATE_FRAME_LABEL
        # The label rows are untouched by the sheet's furniture.
        for label_id in ("a_0", "b_0"):
            assert (
                _rows(framed, "by_label")[label_id]["own_cutting"]
                == _rows(plain, "by_label")[label_id]["own_cutting"]
            )
            assert "plate_frame" not in _rows(framed, "by_label")[label_id]
        # The plate pays for its frame: the plate row's cutting grew by it.
        assert framed["by_plate"][0]["cutting"] - plain["by_plate"][0]["cutting"] == pytest.approx(
            sheet["own_cutting"], abs=ABS
        )

    def test_scope_marks_what_each_counter_prices(self, tmp_path: Path) -> None:
        """A consumer reads ``scope`` and knows what a row's grain is."""
        distance = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        for row in distance["by_label"]:
            assert row["scope"] == (
                PLATE_ART_SCOPE if row["label_id"] == PLATE_FRAME_LABEL else LABEL_SCOPE
            )
        assert [row["scope"] for row in distance["by_plate"]] == [PLATE_TOTAL_SCOPE]

    def test_every_counter_still_reconciles_with_the_total(self, tmp_path: Path) -> None:
        """The 2026-11-16 invariant, with the split in place.

        ``by_label`` carries the sheet's furniture on its plate-frame row, so the
        list still adds up to the job; ``by_material`` is the deliberate
        exception (a tour move crosses stocks, so no material may claim a share
        of it), and it is the only list allowed to come in under.
        """
        distance = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        for key in ("by_cutter", "by_plate", "by_label"):
            assert _sum(distance[key], "cutting") == pytest.approx(distance["total"]["cutting"]), (
                key
            )
            assert _sum(distance[key], "rapid") == pytest.approx(distance["total"]["rapid"]), key
        assert _sum(distance["by_material"], "cutting") == pytest.approx(
            distance["total"]["cutting"]
        )
        assert _sum(distance["by_material"], "rapid") <= distance["total"]["rapid"] + 1e-6

    def test_the_split_never_touches_a_count(self, tmp_path: Path) -> None:
        """The split re-projects travel; it never re-measures the job."""
        usage = stats_for(**_job(tmp_path, with_sheet_border=True))
        assert usage["distance"]["total"]["cutting"] == pytest.approx(
            2 * OWN_CUTTING_IN + BORDER_CUTTING_IN, abs=ABS
        )
        assert usage["labels"]["specs"] == 2
        assert usage["labels"]["instances"] == 2
        assert set(usage["distance"]["total"]) >= {"cutting", "rapid", "total"}


# ==============================================================================
# Per copy is the measured unit; per design is a projection of it
# ==============================================================================


class TestPerCopyMeasurement:
    def test_one_row_per_placement(self, tmp_path: Path) -> None:
        """Two placements of two designs -> two rows, one copy each."""
        measured = _measured(tmp_path)
        assert [row["label_id"] for row in measured["per_copy"]] == ["a_0", "b_0"]
        assert all(row["per_copy_count"] == 1 for row in measured["per_copy"])
        assert {row["spec_id"] for row in measured["per_copy"]} == {"a", "b"}

    def test_the_per_copy_rows_sum_to_the_reported_design_row(self, tmp_path: Path) -> None:
        """The projection is the sum, so a consumer can divide a row by copies.

        This is the property the report alone cannot show, and the reason the
        harness reads ``measure_label_travel`` and not the report block: a
        per-design row masks the spread of its copies.
        """
        measured = _measured(tmp_path)
        design = {str(row["spec_id"]): row for row in measured["per_design"]}
        for spec_id in ("a", "b"):
            copies = [row for row in measured["per_copy"] if row["spec_id"] == spec_id]
            for field in ("own_cutting", "rapid_intra", "tour_share", "cutting", "rapid"):
                assert design[spec_id][field] == pytest.approx(
                    sum(float(row[field]) for row in copies)
                ), f"{spec_id}.{field}"

    def test_copies_of_one_design_are_measured_separately(self, tmp_path: Path) -> None:
        """Three copies of one design get three rows, each with its own tour number.

        The fact the harness exists to catch. Each copy's own cutting is
        identical (it is the same art) and so is its apportioned share - equal
        art claims an equal share of the plate's tour, by construction - while
        the RAW `rapid` of the three copies is not equal at all: it is the air
        travel the route spent reaching each slot, and a re-layout permutes it.
        A per-design row is the sum, so the report alone cannot show it.
        """
        spec = label("trio", material="uv", width=1.5, height=1.0, count=3)
        places = [
            placement(
                spec, label_id=f"trio_{index}", x=0.2 + 1.7 * index, y=0.2, width=1.5, height=1.0
            )
            for index in range(3)
        ]
        art = document(
            section(
                *[
                    f"PU{u(0.3 + 1.7 * index)},{u(0.3)};PD{u(1.2 + 1.7 * index)},{u(0.3)};"
                    for index in range(3)
                ]
            )
        )
        measured = measure_label_travel(
            plt_files=[write_plt(tmp_path, "uv_p01_30_txt_job.plt", art)],
            packed_plates=[plate(material="uv", width=6.0, height=2.0, labels=places)],
            combined_by_plate={1: art},
            material_by_plate={1: "uv"},
            resolved_labels=[spec],
        )
        copies = measured["per_copy"]
        assert [row["label_id"] for row in copies] == ["trio_0", "trio_1", "trio_2"]
        assert [row["own_cutting"] for row in copies] == [pytest.approx(0.9, abs=ABS)] * 3
        assert all(row["rapid_intra"] == pytest.approx(0.0, abs=ABS) for row in copies)
        tour = [float(row["tour_share"]) for row in copies]
        assert sum(tour) == pytest.approx(measured["per_design"][0]["tour_share"])
        # Equal art -> equal shares, up to the device-unit rounding of the art
        # itself (0.9in is not an exact number of plotter units). The per-copy
        # spread lives in the RAW tour number, which is the number a re-layout
        # moves - and it is large.
        assert max(tour) - min(tour) < 1e-3
        assert len({round(float(row["rapid"]), 6) for row in copies}) > 1
        # The design's own cutting is 3 copies of the art - the invariant part.
        assert measured["per_design"][0]["own_cutting"] == pytest.approx(2.7, abs=3 * ABS)

    def test_the_plate_frame_is_reported_apart_from_the_designs(self, tmp_path: Path) -> None:
        """The sheet's furniture is not a placed copy, and is priced apart.

        It is absent from ``per_copy`` (it has no placement), and its design row
        carries the plate-frame id as its spec - the furniture is a design of the
        SHEET, so it gets a row of its own rather than being spread over the
        copies it was routed between.
        """
        measured = _measured(tmp_path, with_sheet_border=True)
        assert PLATE_FRAME_LABEL not in {row["label_id"] for row in measured["per_copy"]}
        frame_rows = [row for row in measured["per_design"] if row["spec_id"] == PLATE_FRAME_LABEL]
        assert len(frame_rows) == 1
        designs = [row for row in measured["per_design"] if row["spec_id"] != PLATE_FRAME_LABEL]
        assert designs, "the job's designs must still be priced"
        assert all(row["scope"] == DESIGN_SCOPE for row in designs)
        assert frame_rows[0]["scope"] == PLATE_ART_SCOPE
        frame = measured["plate_frame"]["1"]
        assert frame["label_id"] == PLATE_FRAME_LABEL
        assert frame["own_cutting"] == pytest.approx(BORDER_CUTTING_IN, abs=ABS)

    def test_the_rows_reconcile_with_the_measured_totals(self, tmp_path: Path) -> None:
        """Nothing is lost between the per-copy rows and the job totals."""
        measured = _measured(tmp_path, with_sheet_border=True)
        rows: List[Dict[str, Any]] = [*measured["per_copy"], *measured["plate_frame"].values()]
        assert _sum(rows, "cutting") == pytest.approx(measured["totals"]["cutting"], abs=ABS)
        assert (
            _sum(rows, "rapid_intra")
            + _sum(rows, "tour_share")
            + measured["totals"]["unattributed_rapid"]
        ) == pytest.approx(measured["totals"]["rapid"])

    def test_a_fingerprint_less_run_reports_the_same_rows(self, tmp_path: Path) -> None:
        """The rows are a pure function of the measured geometry.

        Two calls over the same emitted files produce identical rows - so a
        difference the harness reports is a change in the job, never in the
        measurement's order.
        """
        first = _measured(tmp_path, with_sheet_border=True)
        second = _measured(tmp_path, with_sheet_border=True)
        assert first["per_copy"] == second["per_copy"]
        assert first["per_design"] == second["per_design"]
        assert first["plate_frame"] == second["plate_frame"]

    def test_norm_fields_are_the_keys_the_rows_carry(self, tmp_path: Path) -> None:
        """The documented key set is what a row actually carries."""
        measured = _measured(tmp_path, with_sheet_border=True)
        for row in measured["per_copy"]:
            assert set(NORM_FIELDS) <= set(row)
        distance = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        for row in distance["by_label"]:
            assert set(NORM_FIELDS) <= set(row)


# ==============================================================================
# The design-scoped row: the grain a consumption history joins on
# ==============================================================================


class TestDesignTravelRows:
    def test_the_design_row_is_the_sum_of_its_copies(self, tmp_path: Path) -> None:
        """``by_design_travel`` is ``by_label`` rolled up over copies and plates.

        This is the parity the jobset relies on: a member's run and the batch's
        run place the same design on different sheets, and the design row is what
        stays comparable - so it must be a pure roll-up of the copy rows, with no
        plate arithmetic of its own.
        """
        distance = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        by_spec: Dict[str, List[Dict[str, Any]]] = {}
        for row in distance["by_label"]:
            by_spec.setdefault(str(row["spec_id"]), []).append(row)
        rows = {str(row["spec_id"]): row for row in distance["by_design_travel"]}
        # The sheet's furniture is priced as a design row of its own (it is the
        # SHEET's design), so the copy roll-up is everything except that key.
        assert set(rows) - {PLATE_FRAME_LABEL} == set(by_spec) - {PLATE_FRAME_LABEL}
        for spec_id, copies in by_spec.items():
            if spec_id == PLATE_FRAME_LABEL:
                continue
            for field in NORM_FIELDS:
                assert rows[spec_id][field] == pytest.approx(
                    sum(float(row[field]) for row in copies), abs=1e-4
                ), f"{spec_id}.{field}"

    def test_the_design_row_carries_no_plate_field(self, tmp_path: Path) -> None:
        """No plate, no material: a design that moves sheets is the same design.

        The row is a job-level roll-up, so a key that names a sheet would make it
        a placement fact again - which is the whole thing this grain exists to
        avoid. A jobset member and the batch place a design on different plate
        NUMBERS, and this row is identical by construction because it has no
        plate number to differ on.
        """
        distance = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        for row in distance["by_design_travel"]:
            assert "plate" not in row
            assert "material" not in row
            assert row["scope"] == DESIGN_SCOPE
            assert row["copies"] == len(row["placements"])
            # Holes are counted from the design for the whole job, not per copy:
            # a 2-copy design bills its drill per copy, so 2 x holes-per-copy.
            assert row["holes"] == row["copies"] * _holes_per_copy(distance, row)

    def test_the_job_total_carries_the_same_split(self, tmp_path: Path) -> None:
        """The total's split is the rows' split, not a second measurement."""
        distance = stats_for(**_job(tmp_path, with_sheet_border=True))["distance"]
        total = distance["total"]
        assert total["rapid_intra"] == pytest.approx(
            _sum(distance["by_label"], "rapid_intra"), abs=1e-4
        )
        assert total["rapid_intra"] + total["rapid_tour"] == pytest.approx(total["rapid"], abs=1e-4)
        assert total["travel_normalized_in"] == pytest.approx(
            total["total"] - distance["unattributed"]["rapid"], abs=1e-4
        )


def _holes_per_copy(distance: Dict[str, Any], design_row: Dict[str, Any]) -> int:
    """The drill-hole count of one copy of a design, from its copy rows.

    Args:
        distance: The ``usage`` block's ``distance`` section.
        design_row: The design's ``by_design_travel`` row.

    Returns:
        Holes per copy.
    """
    copies = [
        row
        for row in distance["by_label"]
        if row["spec_id"] == design_row["spec_id"] and row["scope"] == LABEL_SCOPE
    ]
    assert copies, design_row["spec_id"]
    return int(copies[0]["holes"])


# ==============================================================================
# The re-layout rig: knob binding, no invented mutations
# ==============================================================================


class TestHarnessCases:
    """The rig must mutate the node the spec declares, and never invent one.

    A measurement of a layout the job never asked for is worse than none: it reads
    as a real re-layout. So a knob binds to the level the spec names it on, and a
    knob the spec has no home for is skipped by name.
    """

    def test_every_shipped_case_mutates_the_pinned_fixture(self) -> None:
        """The recorded baseline is reproducible: every case lands."""
        base = _fixture_job()
        for case, knobs in CASES.items():
            assert knobs, f"{case} declares no knob"
            assert mutate(base, knobs) != base, f"{case} is a no-op on the fixture"

    def test_stock_binds_to_the_level_the_spec_declares_it(self) -> None:
        """Job stock means every plate; plate stock means that plate.

        A stock study that edited the job key on a spec naming stock per plate
        would change a field the plates ignore, and the run would report the old
        stock's numbers under the new case's name.
        """
        job_stock = {"material": "kw", "labels": [{"content": "x"}]}
        assert resolve_knobs(job_stock, (("material", "acrylic"),)) == {"material": "acrylic"}
        plate_stock = {"plates": [{"material": "kw"}], "labels": [{"content": "x"}]}
        assert resolve_knobs(plate_stock, (("material", "acrylic"),)) == {
            "plates.0.material": "acrylic"
        }

    def test_a_knob_with_no_home_is_refused_not_invented(self) -> None:
        """No ``plates`` block means no sheet knob, not a synthesized plate.

        A top-level ``width`` / ``height`` is the LABEL box, so editing it on a
        label-level job changes the DESIGN - the opposite of a layout mutation.
        """
        label_box = {"width": 6.0, "height": 4.0, "labels": [{"content": "x"}]}
        assert resolve_knobs(label_box, (("plates.0.width", 14.0),)) == {}
        assert resolve_knobs(label_box, (("plates.0.packing_priority", ["material"]),)) == {}

    def test_a_knob_binds_inside_a_block_the_spec_declares(self) -> None:
        """``label_spacing`` on an existing plate is a real knob, defaulted."""
        spec = {"plates": [{"width": 12.0, "height": 12.0}]}
        assert resolve_knobs(spec, (("label_spacing", 0.5),)) == {"plates.0.label_spacing": 0.5}

    def test_a_removed_knob_is_deleted_not_nulled(self) -> None:
        """A case that drops a field writes a spec the schema accepts."""
        base = {"name": "job", "packing_priority": ["material"]}
        assert mutate(base, {"packing_priority": None}) == {"name": "job"}
        assert base == {"name": "job", "packing_priority": ["material"]}

    def test_the_summary_separates_the_invariant_from_the_tour_number(self) -> None:
        """The rig prints both numbers, so a move reads as layout or consumption.

        One row, identical art, a raw ``rapid`` that moved: the summary keeps
        ``own_cutting`` (the consumption invariant) and ``rapid`` (the tour
        number) in separate keys, which is what lets the table say "the layout
        moved, the art did not".
        """
        row = {
            "spec_id": "d",
            "own_cutting": 5.0,
            "rapid_intra": 1.0,
            "tour_share": 2.0,
            "travel_normalized_in": 8.0,
            "cutting": 5.0,
            "rapid": 3.0,
            "holes": 2,
            "scope": LABEL_SCOPE,
        }
        summary = summarize(RunResult(case="wide", per_design=[dict(row, rapid=9.0)]))
        assert summary["per_design"]["d"]["own_cutting"] == 5.0
        assert summary["per_design"]["d"]["rapid"] == 9.0
        assert summary["per_design"]["d"]["scope"] == LABEL_SCOPE


def _fixture_job() -> Dict[str, Any]:
    """The pinned fixture's ``job`` mapping, as the rig reads it.

    Returns:
        The spec mapping (unwrapped from ``job``).
    """
    import yaml

    return dict(yaml.safe_load(FIXTURE_SPEC.read_text())["job"])


# ==============================================================================
# The shipped baseline: the tour MODEL rides along, and moves only with the art
# ==============================================================================


def _baseline() -> Dict[str, Any]:
    """The committed re-layout baseline, as the rig wrote it.

    Returns:
        The parsed ``tests_deps/usage_relayout_baseline.json``.
    """
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


class TestShippedBaselineCarriesTheTourModel:
    """The second travel model is recorded, and it is an addition, not a rewrite.

    The baseline is the shop's regression record for the re-layout question, so the
    model has to be IN it - and the model must not have disturbed the numbers the
    baseline already pinned. Regenerating the baseline after the model landed added
    70 keys and changed ZERO existing numbers, which is the property these tests
    keep true: the field is additive beside the pool, never inside it.
    """

    def test_every_row_of_the_baseline_carries_the_model(self) -> None:
        """A row without the field would compare nothing, silently.

        If the model ever stopped being measured, the baseline comparison would
        quietly go back to testing only the apportionment - the exact failure this
        feature exists to make visible.
        """
        baseline = _baseline()
        rows: List[Dict[str, Any]] = [
            row
            for case in baseline["cases"].values()
            for copies in case["per_copy"].values()
            for row in copies
        ]
        rows += [row for case in baseline["cases"].values() for row in case["per_design"].values()]
        assert rows, "the baseline records no rows"
        for row in rows:
            assert TOUR_MODEL_FIELD in row, row.get("spec_id") or row.get("label_id")
            assert TOUR_MODEL_CAPPED_FIELD in row

    def test_the_model_never_moves_without_the_rows_own_art_moving(self) -> None:
        """The model's whole contract, measured over every shipped case.

        A design's model is computed from that design's own emitted strokes and
        nothing else, so a layout edit that leaves the copy's art alone cannot move
        it. The cases where the model DOES move are the cases where the sweep and
        merge pass rewrote the art (this fixture's copies are packed touching, so
        spacing, margin, plate size and `packing_priority` all rewrite it) - and each of
        those moves `own_cutting` or `rapid_intra` on the same row, which is the
        art moving. A model that moved on a row whose art sat still would be an
        apportionment wearing a measurement's clothes.
        """
        baseline = _baseline()
        reference = baseline["cases"]["base"]["per_copy"]
        checked = 0
        for case_name, case in baseline["cases"].items():
            for spec_id, rows in case["per_copy"].items():
                copies = reference.get(spec_id)
                if copies is None:
                    continue  # a case whose design key is new has no reference row
                for index, row in enumerate(rows):
                    if index >= len(copies):
                        continue  # `count_2` adds copies; only shared copies compare
                    base_row = copies[index]
                    art_moved = _moved(row["own_cutting"], base_row["own_cutting"]) or _moved(
                        row["rapid_intra"], base_row["rapid_intra"]
                    )
                    model_moved = _moved(row[TOUR_MODEL_FIELD], base_row[TOUR_MODEL_FIELD])
                    assert not model_moved or art_moved, (
                        case_name,
                        spec_id,
                        index,
                        base_row[TOUR_MODEL_FIELD],
                        row[TOUR_MODEL_FIELD],
                    )
                    checked += 1
        assert checked, "no shared copies to compare"

    def test_the_stock_case_moves_the_art_and_the_model_follows_it(self) -> None:
        """A stock change is an ART change, and the model reads it as one.

        Cutting a design in acrylic instead of UV engraves a different cutter set,
        so the emitted strokes differ (51.3462 -> 46.0962 in of own cutting here) and
        the model moves with them. Rows are keyed by design identity, which contains
        the material, so the key changes too. A field that stayed put through this
        would be measuring the design's SOURCE text, not the art the plotter receives
        - which is the thing this model is defined over.
        """
        baseline = _baseline()

        def cutting(case: Dict[str, Any]) -> float:
            return sum(
                float(row["own_cutting"]) for copies in case["per_copy"].values() for row in copies
            )

        def model(case: Dict[str, Any]) -> float:
            return sum(
                float(row[TOUR_MODEL_FIELD])
                for copies in case["per_copy"].values()
                for row in copies
                if row.get(TOUR_MODEL_FIELD) is not None
            )

        case = baseline["cases"]["material_acrylic"]
        reference = baseline["cases"]["base"]
        assert cutting(case) == pytest.approx(46.096204, abs=1e-4)
        assert cutting(reference) == pytest.approx(51.346204, abs=1e-4)
        assert model(case) != pytest.approx(model(reference), abs=1e-3)

    def test_the_baseline_pins_the_models_absolute_numbers(self) -> None:
        """A silent change of convention would move these, and that is the point.

        The tour model is a set of conventions (no entry hop, closures count, the
        canonical entry end, greedy plus 2-opt). Each one changes the number, so the
        fixture's values are pinned here: the twin's three copies price 5.878079 /
        5.878079 / 6.405456 in of air, and the design row is their sum. The design key
        is derived from the fixture, never written down, per `tests/AGENTS.md`.
        """
        baseline = _baseline()["cases"]["base"]
        (design_row,) = list(baseline["per_design"].values())
        assert design_row[TOUR_MODEL_FIELD] == pytest.approx(18.161615, abs=1e-4)
        assert design_row[TOUR_MODEL_CAPPED_FIELD] is False
        copies = [row for copies in baseline["per_copy"].values() for row in copies]
        assert sorted(float(row[TOUR_MODEL_FIELD]) for row in copies) == pytest.approx(
            [5.878079, 5.878079, 6.405456], abs=1e-4
        )
        # Independent by construction: it is neither of the pool numbers it sits
        # beside, so a row cannot be read as reporting the same fact twice.
        assert design_row[TOUR_MODEL_FIELD] != pytest.approx(
            float(design_row["tour_share"]), abs=1e-3
        )
        assert design_row[TOUR_MODEL_FIELD] != pytest.approx(
            float(design_row["rapid_intra"]), abs=1e-3
        )

    def test_the_todo_case_moves_the_hops_and_the_cutting_stays_put(self) -> None:
        """`label_spacing: 0.25 -> 0.5` on the twin, in the numbers the item named.

        The `docs/TODO.md` item described this case as showing movement with "no art and
        no intra travel changed". Re-measured on the current HEAD: the cutting really is
        identical (51.346204 in both cases) and `travel_normalized_in` really moves
        0.152391 in - but `rapid_intra` moves 0.283870 in, and those are hops inside this
        design's own footprint, which the model is defined to price. So the model follows
        them down 0.215815 in. That is the field working: a design whose copies were
        pulled apart costs less air between their strokes, and a model that refused to
        see it would be pricing the design's SOURCE text, not the art on the plate. The
        pure apportionment the item described - a row that moves with nothing at all on it
        changed - is isolated in `tests/test_usage_tour_model.py`, where the art sits
        still and `tour_share` is the only number that moves.
        """
        baseline = _baseline()["cases"]
        (base_key, base) = next(iter(baseline["base"]["per_design"].items()))
        (wide_key, wide) = next(iter(baseline["spacing_0p5"]["per_design"].items()))
        assert base_key == wide_key, "spacing moved the design identity"
        assert float(base["own_cutting"]) == pytest.approx(float(wide["own_cutting"]), abs=1e-6)
        assert float(wide["rapid_intra"]) - float(base["rapid_intra"]) == pytest.approx(
            -0.283870, abs=1e-4
        )
        assert float(wide["tour_share"]) - float(base["tour_share"]) == pytest.approx(
            0.131479, abs=1e-4
        )
        assert float(wide["travel_normalized_in"]) - float(
            base["travel_normalized_in"]
        ) == pytest.approx(-0.152391, abs=1e-4)
        assert float(wide["tour_model_in"]) - float(base["tour_model_in"]) == pytest.approx(
            -0.215815, abs=1e-4
        )

    def test_the_model_sits_out_of_the_sum_that_reconciles(self) -> None:
        """`travel_normalized_in` is still exactly the three pool parts.

        The reconciliation the shop depends on (`docs/DONE.md`, 2026-11-16) says the
        design rows sum to `distance.total`. That only survives if the model is a
        REPORTED field and not a fourth additive part, so the sum is checked row by
        row straight out of the baseline: the model is beside it, never inside it.
        """
        baseline = _baseline()
        for case_name, case in baseline["cases"].items():
            sources = [row for copies in case["per_copy"].values() for row in copies]
            sources += list(case["per_design"].values())
            for row in sources:
                assert float(row["own_cutting"]) + float(row["rapid_intra"]) + float(
                    row["tour_share"]
                ) == pytest.approx(float(row["travel_normalized_in"]), abs=1e-4), (
                    case_name,
                    row.get("spec_id") or row.get("label_id"),
                )
