"""Pins for the own-art tour MODEL: a design's tour cost, measured not apportioned.

`tour_share` (see :mod:`tests.test_usage_relayout`) answers "what did this design
cost the machine?" by splitting the plate's measured tour rapid across the designs
on it. That number is right for the machine and wrong for the art: it moves when a
NEIGHBOUR moves. These tests pin the second model beside it
(:func:`plt_optimizer.generate.usage_stats.own_art_tour_in`):

* the model reads the design's OWN strokes and nothing else, so a layout change
  that touches no art cannot move it - which is the property the apportionment
  structurally cannot have;
* it is a MODEL: its sum over a job's designs is NOT the machine's tour rapid, and
  the additive ``travel_normalized_in`` half of the row keeps reconciling with
  ``distance.total`` exactly as before;
* a design too large to model is reported as ``null`` with
  ``tour_model_capped`` true, never as a partial tour of the strokes that fit.

Fixture builders come from :mod:`tests.test_usage_stats`.
"""

from __future__ import annotations

import itertools
import math
import random
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import pytest

from plt_optimizer.generate import usage_stats
from plt_optimizer.generate.usage_stats import (
    PLATE_FRAME_LABEL,
    TOUR_MODEL_CAPPED_FIELD,
    TOUR_MODEL_FIELD,
    TOUR_MODEL_MAX_STROKES,
    measure_label_travel,
    own_art_tour_in,
)
from tests.test_usage_stats import (  # noqa: PLC2701 - the fixture builders live there
    document,
    label,
    line,
    placement,
    plate,
    rect_path,
    section,
    stats_for,
    u,
    write_plt,
)

ABS = 2e-3


def _runs(*runs: Tuple[float, float, float, float]) -> List[float]:
    """Flat ``(x0, y0, x1, y1)`` spans, inches turned into device units.

    Args:
        *runs: One ``(x0, y0, x1, y1)`` per pen-down run, inches.

    Returns:
        The flat span list :func:`own_art_tour_in` consumes.
    """
    out: List[float] = []
    for x0, y0, x1, y1 in runs:
        out.extend((u(x0), u(y0), u(x1), u(y1)))
    return out


def _brute_force(runs: Sequence[Tuple[float, float, float, float]]) -> float:
    """The shortest open tour over ``runs``, entering each run at either end.

    Args:
        runs: One ``(x0, y0, x1, y1)`` per run, inches, none sharing an endpoint.

    Returns:
        The optimal inter-run air travel in inches (run lengths cost no air).
    """
    start_x = min(min(run[0], run[2]) for run in runs)
    start_y = min(min(run[1], run[3]) for run in runs)

    def squared(point: Tuple[float, float]) -> float:
        return (point[0] - start_x) ** 2 + (point[1] - start_y) ** 2

    # The model's canonical start: the run/end nearest the art's lower-left
    # corner. The route's cost does not depend on the start, so pinning it here
    # only removes the (n x 2)-fold symmetry from the search.
    starts = [
        (index, end, (run[end * 2], run[end * 2 + 1]))
        for index, run in enumerate(runs)
        for end in (0, 1)
    ]
    start_index, start_end, start_point = min(starts, key=lambda item: (squared(item[2]), item))
    # The start run is engraved first, so the tour is standing at its FAR end.
    position = (runs[start_index][2 - start_end * 2], runs[start_index][3 - start_end * 2])
    order = [index for index in range(len(runs)) if index != start_index]

    def hop(a: Tuple[float, float], b: Tuple[float, float]) -> float:
        return math.hypot(a[0] - b[0], a[1] - b[1])

    best = math.inf
    for permutation in itertools.permutations(order):
        for faces in itertools.product((0, 1), repeat=len(permutation)):
            total = 0.0
            point = position
            for index, face in zip(permutation, faces):
                run = runs[index]
                entry = (run[face * 2], run[face * 2 + 1])
                exit_end = (run[2 - face * 2], run[3 - face * 2])
                total += hop(point, entry)
                point = exit_end
            best = min(best, total)
    return best


class TestOwnArtTourModel:
    """The arithmetic of :func:`own_art_tour_in`."""

    def test_one_run_costs_no_air(self) -> None:
        """One visit flies nothing, however long the run is."""
        assert own_art_tour_in([]) == 0.0
        assert own_art_tour_in(_runs((0.0, 0.0, 12.0, 7.0))) == 0.0

    def test_contiguous_strokes_are_one_visit(self) -> None:
        """A closed contour is one chain, so a design of contours costs runs.

        Chaining is what keeps a relief fill (tens of thousands of arcs, one
        serpentine run) at one node: the tool never lifts between strokes whose
        exit is the next entrance, so it has no hop to pay.
        """
        frame = rect_path(0.0, 0.0, 2.0, 1.0)
        spans: List[float] = []
        # The rectangle's four sides, chained: each side starts where the last
        # one ended.
        sides = ((0, 0, 2, 0), (2, 0, 2, 1), (2, 1, 0, 1), (0, 1, 0, 0))
        for x0, y0, x1, y1 in sides:
            spans.extend((u(x0), u(y0), u(x1), u(y1)))
        assert frame  # the builder is the one the plate fixtures use
        assert own_art_tour_in(spans) == 0.0
        # The same four sides, detached from each other, are four visits.
        detached = _runs((0, 0, 2, 0), (5, 5, 5, 6), (10, 0, 12, 0), (15, 5, 15, 6))
        assert own_art_tour_in(detached) > 0.0

    def test_two_runs_cost_the_hop_between_them(self) -> None:
        """Two runs 1.5 in apart owe exactly that hop, once."""
        assert own_art_tour_in(_runs((0.0, 0.0, 1.0, 0.0), (2.5, 0.0, 3.0, 0.0))) == pytest.approx(
            1.5, abs=ABS
        )

    def test_no_air_is_charged_from_the_plotter_origin(self) -> None:
        """Where the machine parks is plate context, so it is not in the model.

        Two runs an inch apart cost an inch wherever they sit: the same strokes
        moved to a corner of a 40-inch sheet, or to the origin, price identically.
        """
        near = _runs((0.0, 0.0, 1.0, 0.0), (2.0, 0.0, 3.0, 0.0))
        far = _runs((30.0, 22.0, 31.0, 22.0), (32.0, 22.0, 33.0, 22.0))
        assert own_art_tour_in(near) == pytest.approx(own_art_tour_in(far), abs=ABS)

    def test_the_model_reads_the_art_not_where_the_art_sits(self) -> None:
        """Translation and rotation are isometries: the number cannot move.

        This is the invariance the apportioned number does not have, and it is
        what makes the model a property of a DESIGN: the packer's 90-degree
        rotation, a wider sheet, a bigger gap - none of them can move it.
        """
        art = _runs((0.0, 0.0, 1.0, 0.4), (1.6, 0.2, 2.4, 1.1), (0.3, 1.5, 1.2, 2.0))
        original = own_art_tour_in(art)
        dx, dy = u(7.0), u(3.0)

        def remap(points: Sequence[float]) -> List[float]:
            """Flat spans with each endpoint turned by ``convert``.

            Args:
                points: The spans to transform.

            Returns:
                Flat spans of the transformed art.
            """
            out: List[float] = []
            for i in range(0, len(points), 4):
                out.extend(convert(points[i], points[i + 1], points[i + 2], points[i + 3]))
            return out

        def translate(x0: float, y0: float, x1: float, y1: float) -> Tuple[float, ...]:
            return (x0 + dx, y0 + dy, x1 + dx, y1 + dy)

        def rotate(x0: float, y0: float, x1: float, y1: float) -> Tuple[float, ...]:
            # A 90-degree rotation about the origin: an isometry of the plane.
            return (-y0, x0, -y1, x1)

        def reverse(x0: float, y0: float, x1: float, y1: float) -> Tuple[float, ...]:
            # Reversed stroke direction: the plotter may cut either way.
            return (x1, y1, x0, y0)

        for convert in (translate, rotate, reverse):  # type: ignore[assignment]
            assert own_art_tour_in(remap(art)) == pytest.approx(original, abs=ABS), convert

    def test_the_first_run_is_engraved_not_flown_to(self) -> None:
        """The tour begins at the first run's FAR end, not at its entrance.

        A run engraves pen-down from the point the tool entered it by, so the air
        the model charges starts where that run ends. Charging it from the
        entrance would bill a flight the machine made with the pen down.
        """
        # Runs 1.0 in long, entrance at the art's corner: the hop is the 0.5 in
        # gap between the runs, not the 1.5 in from the corner to the next run.
        assert own_art_tour_in(_runs((0.0, 0.0, 1.0, 0.0), (1.5, 0.0, 2.5, 0.0))) == pytest.approx(
            0.5, abs=ABS
        )

    def test_the_route_is_a_local_optimum_not_a_claim_of_perfection(self) -> None:
        """The refinement is a local search, and the bound is the contract.

        2-opt is not a solver, and the model says so: measured against an exact
        Held-Karp optimum on 60 random artworks of 5-9 chains it ran 1.042x the
        optimum on average and 1.356x at worst (greedy nearest-neighbour alone:
        1.080x and 1.666x). A report number that quietly over-priced a design by
        60% would be worse than the apportionment it sits beside, so the shipped
        heuristic is pinned inside the range it documents - never cheaper than the
        true optimum, never more than 1.36x it, on art whose runs never touch.
        """
        rng = random.Random(20261129)
        for _ in range(12):
            runs: List[Tuple[float, float, float, float]] = []
            while len(runs) < 6:
                candidate = (
                    round(rng.uniform(0, 9), 2),
                    round(rng.uniform(0, 9), 2),
                    round(rng.uniform(0, 9), 2),
                    round(rng.uniform(0, 9), 2),
                )
                points = {(x, y) for run in runs for x, y in ((run[0], run[1]), (run[2], run[3]))}
                if (candidate[0], candidate[1]) in points or (candidate[2], candidate[3]) in points:
                    continue
                if candidate[0] == candidate[2] and candidate[1] == candidate[3]:
                    continue
                runs.append(candidate)
            spans = _runs(*runs)
            model = own_art_tour_in(spans)
            optimum = _brute_force(runs)
            assert model >= optimum - ABS, runs
            assert model <= optimum * 1.36 + ABS, runs

    def test_the_refinement_only_ever_shortens_a_route(self) -> None:
        """2-opt is monotone, and it converges - so the number is stable.

        Every accepted move strictly shortens the hops, so the sweep terminates and
        re-refining a converged route changes nothing. Reached through the private
        helpers on purpose: the contract being pinned is the search's, not the
        report's.
        """
        rng = random.Random(20261203)
        for _ in range(10):
            runs = [
                (
                    round(rng.uniform(0, 9), 2),
                    round(rng.uniform(0, 9), 2),
                    round(rng.uniform(0, 9), 2),
                    round(rng.uniform(0, 9), 2),
                )
                for _ in range(7)
            ]
            chains = usage_stats._chain_spans(_runs(*runs))  # noqa: PLC2701 - internal contract
            visits = [(index, 0) for index in range(len(chains))]
            shuffled = list(reversed(visits))
            for start in (visits, shuffled):
                length_before = usage_stats._route_hops_in(  # noqa: PLC2701 - internal contract
                    chains, start
                )
                refined = usage_stats._two_opt_route(chains, list(start))  # noqa: PLC2701
                length_after = usage_stats._route_hops_in(chains, refined)  # noqa: PLC2701
                assert length_after <= length_before + ABS, runs
                again = usage_stats._two_opt_route(chains, list(refined))  # noqa: PLC2701
                assert usage_stats._route_hops_in(chains, again) == pytest.approx(  # noqa: PLC2701
                    length_after, abs=ABS
                )
                assert sorted(index for index, _ in refined) == list(range(len(chains)))

    def test_the_refusal_to_model_is_explicit(self) -> None:
        """Above the cap the model returns None; at the cap it returns a number."""
        spans = _runs(*[(3.0 * i, 0.0, 3.0 * i + 1.0, 0.0) for i in range(4)])
        assert own_art_tour_in(spans, max_strokes=4) is not None
        assert own_art_tour_in(spans, max_strokes=3) is None

    def test_the_cap_is_the_documented_one(self) -> None:
        """The shipped cap is a documented constant, not a magic number."""
        assert TOUR_MODEL_MAX_STROKES >= 1_000
        spans = _runs(*[(3.0 * i, 0.0, 3.0 * i + 1.0, 0.0) for i in range(TOUR_MODEL_MAX_STROKES)])
        assert own_art_tour_in(spans) is not None
        spans = _runs(
            *[(3.0 * i, 0.0, 3.0 * i + 1.0, 0.0) for i in range(TOUR_MODEL_MAX_STROKES + 1)]
        )
        assert own_art_tour_in(spans) is None

    def test_the_number_does_not_depend_on_measurement_order(self) -> None:
        """The route is chosen on the art's coordinates, never on file order.

        A report field that moved between two runs of the same job would destroy
        the cross-run comparability the design grain exists to provide.
        """
        spans = _runs(
            (0.0, 0.0, 1.0, 0.0),
            (2.0, 1.0, 3.0, 1.0),
            (1.0, 3.0, 2.0, 4.0),
            (5.0, 0.0, 5.0, 2.0),
            (0.0, 5.0, 2.0, 6.0),
        )
        strokes = [tuple(spans[i : i + 4]) for i in range(0, len(spans), 4)]
        baseline = own_art_tour_in(spans)
        rng = random.Random(7)
        for _ in range(8):
            shuffled = strokes[:]
            rng.shuffle(shuffled)
            flat = [value for stroke in shuffled for value in stroke]
            assert own_art_tour_in(flat) == pytest.approx(baseline, abs=ABS)

    def test_a_degenerate_run_adds_no_air(self) -> None:
        """A zero-length run (a plunge with no cut) costs the hop to reach it, not more."""
        with_dot = _runs((0.0, 0.0, 1.0, 0.0), (2.0, 0.0, 3.0, 0.0), (5.0, 0.0, 5.0, 0.0))
        # 1.0 in from the first run's exit to the second, then 2.0 in to the dot.
        assert own_art_tour_in(with_dot) == pytest.approx(3.0, abs=ABS)
        assert own_art_tour_in(_runs((1.0, 1.0, 1.0, 1.0))) == 0.0


# ==============================================================================
# The rows: the model beside the pool, at every grain
# ==============================================================================


def _two_label_job(tmp_path: Path) -> Dict[str, Any]:
    """Two designs on one sheet, each a run, a 0.3 in gap and a run.

    Args:
        tmp_path: Directory for the emitted PLTs.

    Returns:
        Keywords for :func:`stats_for` / :func:`measure_label_travel`.
    """
    a = label("a", material="uv", width=2.0, height=1.5, lines=[line("AAAA", 0.25, 0.030)])
    b = label("b", material="uv", width=2.0, height=1.5, lines=[line("BBBB", 0.25, 0.030)])
    places = [
        placement(a, label_id="a_0", x=0.5, y=0.5, width=2.0, height=1.5),
        placement(b, label_id="b_0", x=3.0, y=0.5, width=2.0, height=1.5),
    ]
    art = document(
        section(
            f"PU{u(0.6)},{u(0.6)};PD{u(1.6)},{u(0.6)};",
            f"PU{u(1.9)},{u(0.6)};PD{u(2.4)},{u(0.6)};",
            f"PU{u(3.1)},{u(0.6)};PD{u(4.1)},{u(0.6)};",
            f"PU{u(4.4)},{u(0.6)};PD{u(4.9)},{u(0.6)};",
        )
    )
    return {
        "resolved_labels": [a, b],
        "packed_plates": [plate(material="uv", width=6.0, height=4.0, labels=places)],
        "combined_by_plate": {1: art},
        "plt_files": [write_plt(tmp_path, "uv_p01_30_txt_job.plt", art)],
        "material_by_plate": {1: "uv"},
    }


class TestTourModelRows:
    """The model as a report field: identity, grains, and the pool beside it."""

    def test_a_copy_row_carries_the_model_of_its_own_art(self, tmp_path: Path) -> None:
        """Each label's model is the 0.3 in gap inside its own art.

        The two designs are one run - 0.3 in gap - one run, so each owes exactly
        that hop, and the plate's tour rapid between them is NOT in the number:
        both designs read 0.3 in, a fact about their art.
        """
        measured = measure_label_travel(**_two_label_job(tmp_path))
        rows = {str(row["label_id"]): row for row in measured["per_copy"]}
        assert set(rows) == {"a_0", "b_0"}
        for label_id, row in rows.items():
            assert row[TOUR_MODEL_FIELD] == pytest.approx(0.3, abs=ABS), label_id
            assert row[TOUR_MODEL_CAPPED_FIELD] is False

    def test_the_design_row_is_the_model_of_its_copies(self, tmp_path: Path) -> None:
        """The design grain sums the model over copies, like every other field."""
        measured = measure_label_travel(**_two_label_job(tmp_path))
        rows = {str(row["spec_id"]): row for row in measured["per_design"]}
        assert len(rows) == 2
        for row in rows.values():
            assert row[TOUR_MODEL_FIELD] == pytest.approx(0.3, abs=ABS)
            assert row[TOUR_MODEL_CAPPED_FIELD] is False

    def test_the_sheet_furniture_is_modelled_like_a_design(self, tmp_path: Path) -> None:
        """The sheet's border keeps its pool share and gets its own tour model.

        One closed rectangle is one visit, so the model of the frame is 0.0 - the
        frame costs no air, it costs cutting. Its apportioned pool numbers stay
        what they were: the model is added beside them, never in place of them. The
        frame is sheet furniture, so it is a row at the plate grain
        (``plate_frame``) and in the design rows - not a placed copy in
        ``per_copy``, the design-scope rule the pool numbers already follow.
        """
        job = _two_label_job(tmp_path)
        border = document(section(f"SP2;{rect_path(0.05, 0.05, 5.9, 3.9)}"))
        job["plt_files"].append(write_plt(tmp_path, "uv_p01_60_bh_job.plt", border))
        job["combined_by_plate"] = {1: str(job["combined_by_plate"][1]) + border}
        measured = measure_label_travel(**job)
        frame = measured["plate_frame"]["1"]
        assert frame["label_id"] == PLATE_FRAME_LABEL
        assert frame[TOUR_MODEL_FIELD] == pytest.approx(0.0, abs=ABS)
        assert frame[TOUR_MODEL_CAPPED_FIELD] is False
        assert float(frame["tour_share"]) == pytest.approx(0.607756, abs=ABS)
        assert float(frame["travel_normalized_in"]) == pytest.approx(20.206181, abs=ABS)
        design = [row for row in measured["per_design"] if row["spec_id"] == PLATE_FRAME_LABEL]
        assert len(design) == 1
        assert design[0][TOUR_MODEL_FIELD] == pytest.approx(0.0, abs=ABS)

    def test_a_design_too_large_to_model_reports_null(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A capped design is `null` + a flag, never a partial tour of what fit.

        The cap is faked low (the fixture's art is four runs), because the
        contract is the SHAPE of a refusal: no number, and a flag that says why.
        """
        monkeypatch.setattr(usage_stats, "TOUR_MODEL_MAX_STROKES", 1)
        measured = measure_label_travel(**_two_label_job(tmp_path))
        for row in measured["per_copy"]:
            assert row[TOUR_MODEL_FIELD] is None, row["label_id"]
            assert row[TOUR_MODEL_CAPPED_FIELD] is True
        for row in measured["per_design"]:
            assert row[TOUR_MODEL_FIELD] is None
            assert row[TOUR_MODEL_CAPPED_FIELD] is True
            # The reconciliation the model cannot touch: the additive half of the
            # row still prices the design, cap or no cap.
            assert float(row["travel_normalized_in"]) > 0.0

    def test_the_model_ignores_a_neighbour_that_moves_the_apportionment(
        self, tmp_path: Path
    ) -> None:
        """The regression this whole field exists for, at unit scale - and the pool
        number moves even when the plate's tour rapid does not.

        Design `a` is untouched: same art, same slot. Its NEIGHBOUR grows three
        more strokes. The plate's measured tour rapid is IDENTICAL in both runs
        (0.700787 in - the tour between the two designs did not move by a
        thousandth of an inch), yet `a`'s `tour_share` falls 0.350394 -> 0.194642
        and its `travel_normalized_in` with it, because a share of a fixed pool
        shrank when the neighbour's cutting grew. `a`'s model moves 0.0, because
        nothing about `a` moved. This is the whole reason the field exists: an
        apportionment moves on a design's row for reasons that are not on that row.
        """
        base = stats_for(**_two_label_job(tmp_path))["distance"]
        grown = stats_for(**_grown_neighbour_job(tmp_path))["distance"]

        def design_row(distance: Dict[str, Any], spec_id: str) -> Dict[str, Any]:
            rows = [row for row in distance["by_design_travel"] if row["spec_id"] == spec_id]
            assert len(rows) == 1
            return rows[0]

        before, after = design_row(base, "a"), design_row(grown, "a")
        assert after[TOUR_MODEL_FIELD] == pytest.approx(0.299213, abs=ABS)
        assert after[TOUR_MODEL_FIELD] == pytest.approx(before[TOUR_MODEL_FIELD], abs=ABS)
        assert after["own_cutting"] == pytest.approx(before["own_cutting"], abs=ABS)
        assert after["rapid_intra"] == pytest.approx(before["rapid_intra"], abs=ABS)
        assert before["tour_share"] == pytest.approx(0.350394, abs=ABS)
        assert after["tour_share"] == pytest.approx(0.194642, abs=ABS)
        assert after["travel_normalized_in"] == pytest.approx(1.993855, abs=ABS)
        assert float(base["total"]["rapid_tour"]) == pytest.approx(
            float(grown["total"]["rapid_tour"]), abs=ABS
        )


def _grown_neighbour_job(tmp_path: Path) -> Dict[str, Any]:
    """The two-label job with three extra strokes added to design `b`'s art.

    The extra strokes lie inside `b`'s slot (x 3.2-4.0, y 1.6-1.9) and inside the
    plate, so the neighbour's cutting more than doubles while the tour between the
    two designs has no reason in the world to move.

    Args:
        tmp_path: Directory for the emitted PLTs.

    Returns:
        Keywords for :func:`stats_for`.
    """
    job = _two_label_job(tmp_path)
    extra = "".join(f"PU{u(3.2)},{u(y)};PD{u(4.0)},{u(y)};" for y in (1.6, 1.75, 1.9))
    grown = str(job["combined_by_plate"][1]) + extra
    job["combined_by_plate"] = {1: grown}
    job["plt_files"] = [write_plt(tmp_path, "uv_p01_30_txt_grown.plt", grown)]
    return job


class TestTourModelDoesNotReconcile:
    """The model is additive in NOTHING the machine measures."""

    def test_the_sum_of_design_models_is_not_the_machines_tour(self, tmp_path: Path) -> None:
        """A real tour shares hops between designs; the model prices each design alone.

        Two designs side by side fly ONE hop between them and the sheet border
        flies one of its own, for a measured tour rapid of 0.701 in. Modelled
        alone, each design prices only the air INSIDE its own art - 0.30 in each -
        so the sum of the models (0.598 in) is neither the tour rapid nor any fixed
        fraction of it: a shared hop belongs to no single design. The direction of
        the difference is a property of the job, not a law, which is exactly why no
        arithmetic may be built on the sum - and why the field ships beside
        ``tour_share`` instead of inside ``travel_normalized_in``.
        """
        usage = stats_for(**_two_label_job(tmp_path))["distance"]
        models = [
            float(row[TOUR_MODEL_FIELD])
            for row in usage["by_design_travel"]
            if row["spec_id"] != PLATE_FRAME_LABEL
        ]
        tour = float(usage["total"]["rapid_tour"])
        assert models == [pytest.approx(0.299213, abs=ABS)] * 2
        assert tour == pytest.approx(0.700787, abs=ABS)
        assert abs(sum(models) - tour) > 0.05

    def test_the_pool_half_still_reconciles_with_the_total(self, tmp_path: Path) -> None:
        """Adding a second model must not disturb the first one's accounting.

        ``by_design_travel`` is the one counter that sums to ``distance.total``
        over the job's designs, and a design the model refuses to price is still
        priced by the pool.
        """
        usage = stats_for(**_two_label_job(tmp_path))["distance"]
        rows = [row for row in usage["by_design_travel"] if row["spec_id"] != PLATE_FRAME_LABEL]
        assert sum(float(row["travel_normalized_in"]) for row in rows) == pytest.approx(
            float(usage["total"]["travel_normalized_in"]), abs=ABS
        )
        assert (
            sum(float(row["tour_share"]) for row in rows)
            <= float(usage["total"]["rapid_tour"]) + ABS
        )
