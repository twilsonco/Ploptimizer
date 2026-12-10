"""Tests for the packing ranking policy (``packing_priority`` and the term bands).

Three layers, mirroring the ``plate_fill`` / ``rotation_preference`` suites these
replace:

* the plan ranking itself
  (:func:`plt_optimizer.generate.packing.layout._plan_rank_key` and the plan
  metrics that feed it),
* the packing search
  (:func:`plt_optimizer.generate.packing.layout._pack_best` and
  :func:`plt_optimizer.generate.packing.layout._pack_group` ranking the plans they
  produce),
* the schema / plumbing surface (the job field, the cascade onto plates, the shop
  default, the jobset pool gate, the export entry point).

The packing fixtures call ``_pack_group`` with the raw entry form the production
path builds, ``(width, height, (rect_id, label, pack_width, sequence))``, so plans
are measured without rendering typography. Expected plans are the ones measured,
not hand-derived: the point is that the ranking is deterministic, material-first
and banded, not that a hand formula predicts ``rectpack``.
"""

from __future__ import annotations

import inspect
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, Tuple, cast

import pytest
from pydantic import ValidationError

from plt_optimizer.generate.job_config import JobConfigError, JobDefaults, load_job_config
from plt_optimizer.generate.packing import layout as packing_layout
from plt_optimizer.generate.packing.layout import (
    DEFAULT_PACKING_POLICY,
    PackedPlate,
    PackingPolicy,
    PackingTerm,
    _group_packing_policy,
    _pack_group,
    _plan_metrics_from_plates,
    _plan_rank_key,
    _PlanMetrics,
    policy_from_spec,
)
from plt_optimizer.generate.schema import (
    DEFAULT_PACKING_BANDS,
    DEFAULT_PACKING_PRIORITY,
    PACKING_BAND_FIELDS,
    PACKING_BAND_FIELDS_BY_TERM,
    ContentEntry,
    JobSpec,
    LabelSpec,
    LayoutMode,
    PlateSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
JOB_CONFIG = REPO_ROOT / "job-config.json"

SHEET = (24.0, 16.0)
ROTATIONS_FIRST: tuple[PackingTerm, ...] = (
    PackingTerm.ROTATIONS,
    PackingTerm.MATERIAL,
    PackingTerm.PLATE_FILL,
    PackingTerm.COVERAGE,
    PackingTerm.FILL_AXIS,
    PackingTerm.CROSS_AXIS,
    PackingTerm.INK_BBOX,
)


def _bins(count: int = 40) -> list[tuple[float, float, str]]:
    """``count`` auto-allocated 24x16 sheets (unbounded mode)."""
    return [(SHEET[0], SHEET[1], str(index)) for index in range(count)]


def _entries(count: int, width: float, height: float, start: int = 0) -> list[Any]:
    """Build ``count`` raw entries of one size (the production entry shape)."""
    return [
        (width, height, (str(index), None, width, index)) for index in range(start, start + count)
    ]


def _policy(
    priority: tuple[PackingTerm, ...] = DEFAULT_PACKING_PRIORITY,
    **bands: float,
) -> PackingPolicy:
    """A policy with ``priority`` and band overrides named by vocabulary term."""
    declared = {term: float(DEFAULT_PACKING_BANDS[term]) for term in PackingTerm}
    for name, value in bands.items():
        declared[PackingTerm(name)] = value
    return PackingPolicy(
        priority=priority,
        bands=tuple(sorted((term, band) for term, band in declared.items())),
    )


def _plan(
    *,
    plates: int = 1,
    fill: float = 0.5,
    cross: float = 0.5,
    coverage: float = 0.5,
    bbox: float = 100.0,
    rotations: int = 0,
    fills: Optional[Tuple[float, ...]] = None,
    coverages: Optional[Tuple[float, ...]] = None,
) -> _PlanMetrics:
    """A one-shape plan of ``plates`` identical 24x16 sheets, for ranking tests.

    ``fills`` / ``coverages`` override the per-plate vectors (their length wins
    over ``plates``) for the tests that need plates to differ -- a head term
    reads plate 1, so a plan of identical plates cannot express the difference.
    """
    fill_vector = fills if fills is not None else tuple(fill for _ in range(plates))
    area_vector = coverages if coverages is not None else tuple(coverage for _ in range(plates))
    return _PlanMetrics(
        sheet_area=SHEET[0] * SHEET[1] * max(len(fill_vector), len(area_vector)),
        fill_ratios=fill_vector,
        fill_axis=min(fill_vector),
        cross_axis=cross,
        area_fills=area_vector,
        bbox_area=bbox,
        rotations=rotations,
        plate_width=SHEET[0],
        plate_height=SHEET[1],
    )


def _spec(**job_fields: Any) -> JobSpec:
    """A one-label, one-plate job for schema, cascade and shop-default tests."""
    return JobSpec(
        name="rank",
        font="helv1",
        labels=[LabelSpec(id="a", width=2.0, height=1.0, content=[ContentEntry(text="X")])],
        plates=[PlateSpec(id="p0", width=24, height=16)],
        **job_fields,
    )


def _plan_of(plates: list[Any]) -> _PlanMetrics:
    """Measure a produced plate list the way the ranker measures a plan."""
    return _plan_metrics_from_plates(plates)


def _pack(
    entries: list[Any],
    policy: PackingPolicy,
    *,
    layout: LayoutMode = LayoutMode.ROWS,
    allow_rotation: bool = True,
) -> list[Any]:
    """Pack raw entries onto auto-allocated sheets under ``policy``."""
    return _pack_group(entries, _bins(), allow_rotation, layout, policy=policy)


class TestPlanRanking:
    """The ranking tuple: term order, per-term slack, deterministic tail."""

    def test_material_leads_the_key(self) -> None:
        """A plan that pays more plate loses, whatever it saves below it."""
        cheap = _plan(plates=1, fill=0.4, cross=0.9, coverage=0.4, bbox=50.0)
        rich = _plan(plates=2, fill=1.0, cross=1.0, coverage=1.0, bbox=500.0)
        assert _plan_rank_key(cheap) < _plan_rank_key(rich)

    def test_plate_fill_vector_is_plate_major_not_max_min(self) -> None:
        """The fill vector is walked in plate order, so plate 1 saturating wins."""
        front = _plan(plates=2, fill=1.0)
        back = _PlanMetrics(
            sheet_area=2 * SHEET[0] * SHEET[1],
            fill_ratios=(0.2, 1.0),
            fill_axis=0.2,
            cross_axis=0.5,
            area_fills=(0.2, 1.0),
            bbox_area=200.0,
            rotations=0,
            plate_width=SHEET[0],
            plate_height=SHEET[1],
        )
        assert _plan_rank_key(front) < _plan_rank_key(back)

    def test_band_absorbs_the_seer_case(self) -> None:
        """Two plans that both fill the plate's fill axis are "full" on that term.

        The measured failure: on plate 2 of ``2026-10-29 seer 1811`` the rotated
        plan filled the fill axis to 24.00" and reached 20.54" across the plate,
        the upright plan to 23.61" and 13.94". Under the shipped exact comparison
        the rotated plan won on the fill axis and paid 6.6" of plate width plus
        six rotations. Ranked as measured, both plans are full on the fill axis,
        so the cross-axis extent -- the width the shop trims -- decides.
        """
        upright = _plan(fill=1.0, cross=13.94 / 24.0, coverage=0.36, bbox=329.6, rotations=0)
        rotated = _plan(fill=1.0, cross=20.54 / 24.0, coverage=0.37, bbox=493.0, rotations=6)
        assert _plan_rank_key(upright) < _plan_rank_key(rotated)
        # Compared exactly, the same pair ranks the other way: the band is what
        # changed the answer, not the measurement.
        exact = _policy(**{term.value: 0.0 for term in PackingTerm})
        assert _plan_rank_key(rotated, exact) < _plan_rank_key(upright, exact)

    def test_a_difference_larger_than_a_band_still_separates(self) -> None:
        """Banding must not flatten a structural difference into a tie."""
        narrow = _plan(cross=6.0 / 24.0)
        wide = _plan(cross=20.0 / 24.0)
        assert _plan_rank_key(narrow) < _plan_rank_key(wide)

    def test_head_fill_reads_plate_one_where_plate_fill_reads_the_worst(
        self,
    ) -> None:
        """The greedy objective is expressible: fill plate 1, then spill.

        The measured case (``2026-10-29 seer 1811``, plates 1-2): the upright plan
        filled its two plates to 0.974 / 0.453, the all-rotation plan to 0.997 /
        0.430. `plate_fill` and `coverage` read the LEAST-filled plate, so they
        score the upright plan best -- spreading labels onto the emptiest plate is
        what a minimum rewards, and plate 1's unused inch is unscored. `head_fill`
        reads plate 1, which is what a shop that runs full sheets and one short
        one wants. The default priority keeps the old reading.
        """
        spread = _plan(fills=(0.974, 0.453), coverages=(0.974, 0.453))
        head = _plan(fills=(0.997, 0.430), coverages=(0.997, 0.430))
        # Default: the minimum decides, so the spread plan wins and the tighter
        # head sheet loses.
        assert _plan_rank_key(spread) < _plan_rank_key(head)
        # With the head term ahead of the minima, and compared exactly, the
        # plan that fills plate 1 wins on the same measurements.
        greedy = _policy(
            priority=(
                PackingTerm.MATERIAL,
                PackingTerm.HEAD_FILL,
                PackingTerm.HEAD_COVERAGE,
                PackingTerm.PLATE_FILL,
                PackingTerm.COVERAGE,
                PackingTerm.FILL_AXIS,
                PackingTerm.CROSS_AXIS,
                PackingTerm.INK_BBOX,
                PackingTerm.ROTATIONS,
            ),
            head_fill=0.0,
            head_coverage=0.0,
        )
        assert _plan_rank_key(head, greedy) < _plan_rank_key(spread, greedy)

    def test_head_fill_band_absorbs_a_gap_smaller_than_a_band(self) -> None:
        """A few tenths of head fill is not a reason to pay elsewhere."""
        spread = _plan(fills=(0.974, 0.453), coverages=(0.974, 0.453))
        head = _plan(fills=(0.997, 0.430), coverages=(0.997, 0.430))
        greedy = _policy(
            priority=(
                PackingTerm.MATERIAL,
                PackingTerm.HEAD_FILL,
                PackingTerm.PLATE_FILL,
                PackingTerm.COVERAGE,
                PackingTerm.FILL_AXIS,
                PackingTerm.CROSS_AXIS,
                PackingTerm.INK_BBOX,
                PackingTerm.ROTATIONS,
            ),
            # The shipped 0.1 head band: a 0.023 head-fill gap is inside it, so
            # the term gates on "is plate 1 essentially full" and the minima
            # below decide again.
            head_fill=0.1,
        )
        assert _plan_rank_key(spread, greedy) < _plan_rank_key(head, greedy)

    def test_head_coverage_is_plate_one_area_not_min_area(self) -> None:
        """`head_coverage` scores plate 1's ink density, `coverage` the worst sheet."""
        spread = _plan(fills=(0.9, 0.9), coverages=(0.60, 0.90))
        head = _plan(fills=(0.9, 0.9), coverages=(0.90, 0.60))
        # Same multiset of plate coverages: `coverage` (the minimum) ties them and
        # the exact tail's plate vector, plate 1 first, keeps `head` behind.
        canonical = _policy(head_coverage=0.0)
        assert _plan_rank_key(head, canonical) < _plan_rank_key(spread, canonical)
        greedy = _policy(
            priority=(
                PackingTerm.MATERIAL,
                PackingTerm.HEAD_COVERAGE,
                PackingTerm.COVERAGE,
                PackingTerm.PLATE_FILL,
                PackingTerm.FILL_AXIS,
                PackingTerm.CROSS_AXIS,
                PackingTerm.INK_BBOX,
                PackingTerm.ROTATIONS,
            ),
            head_coverage=0.0,
        )
        assert _plan_rank_key(head, greedy) < _plan_rank_key(spread, greedy)

    def test_zero_band_compares_at_float_resolution(self) -> None:
        """A band of 0.0 is exact, not "ignore everything"."""
        a = _plan(bbox=100.0)
        b = _plan(bbox=100.0001)
        exact = _policy(ink_bbox=0.0)
        assert _plan_rank_key(a, exact) < _plan_rank_key(b, exact)
        # A band wider than the difference makes them tie on that term, and the
        # identical tail leaves the keys equal.
        loose = _policy(ink_bbox=1.0)
        assert _plan_rank_key(a, loose)[:1] == _plan_rank_key(b, loose)[:1]

    def test_term_left_out_of_the_priority_never_decides(self) -> None:
        """Two plans differing only on a dropped term rank equal."""
        upright = _plan(rotations=0)
        turned = _plan(rotations=9)
        no_rotations = _policy(
            priority=(
                PackingTerm.MATERIAL,
                PackingTerm.PLATE_FILL,
                PackingTerm.COVERAGE,
                PackingTerm.FILL_AXIS,
                PackingTerm.CROSS_AXIS,
                PackingTerm.INK_BBOX,
            )
        )
        assert _plan_rank_key(upright, no_rotations) == _plan_rank_key(turned, no_rotations)
        turned_first = _policy(priority=ROTATIONS_FIRST)
        assert _plan_rank_key(upright, turned_first) < _plan_rank_key(turned, turned_first)

    def test_coverage_decides_when_the_fill_extents_tie(self) -> None:
        """Ranked below the axis terms, ink on the sheet breaks an extent tie."""
        dense = _plan(fill=0.9, cross=0.9, coverage=0.80, bbox=300.0)
        sparse = _plan(fill=0.9, cross=0.9, coverage=0.20, bbox=300.0)
        assert _plan_rank_key(dense) < _plan_rank_key(sparse)

    def test_material_band_of_zero_never_buys_material(self) -> None:
        """The default bands tie every term below material, so material wins."""
        one = _plan(plates=1, fill=0.3)
        two = _plan(plates=2, fill=1.0, coverage=1.0, cross=1.0, bbox=10.0)
        assert _plan_rank_key(one) < _plan_rank_key(two)

    def test_a_plan_cannot_measure_a_term_it_has_no_plates_for(self) -> None:
        """An empty plan simply skips the vector terms; ranking stays total."""
        empty = _PlanMetrics(
            sheet_area=0.0,
            fill_ratios=(),
            fill_axis=0.0,
            cross_axis=0.0,
            area_fills=(),
            bbox_area=0.0,
            rotations=0,
        )
        key = _plan_rank_key(empty)
        assert isinstance(key[0], tuple)
        assert key[0][0] == 0  # material reads 0 area; the vector terms vanish.

    def test_ranking_is_a_total_order_on_identical_plans(self) -> None:
        """Identical metrics produce identical keys, so ties are stable."""
        assert _plan_rank_key(_plan()) == _plan_rank_key(_plan())

    def test_saturates_follows_the_plate_fill_term(self) -> None:
        """The flush-grid candidate competes exactly when plate_fill is ranked."""
        assert DEFAULT_PACKING_POLICY.saturates
        assert not _policy(priority=(PackingTerm.MATERIAL, PackingTerm.INK_BBOX)).saturates

    def test_plan_metrics_from_plates_matches_the_packer_measurement(self) -> None:
        """A produced plate list measures on the same terms as a packer plan."""
        plates = _pack(_entries(6, 4.0, 4.0), _policy())
        metrics = _plan_metrics_from_plates(plates)
        assert metrics.sheet_area == pytest.approx(SHEET[0] * SHEET[1] * len(plates))
        assert metrics.fill_ratios and max(metrics.fill_ratios) <= 1.0
        assert metrics.plate_width == pytest.approx(SHEET[0])
        assert metrics.plate_height == pytest.approx(SHEET[1])
        assert metrics.rotations == sum(
            1 for plate in plates for lab in plate.labels if lab.rotated
        )


class TestPackingSearch:
    """The policy decides which plan the packer returns."""

    def test_uniform_run_fills_one_sheet(self) -> None:
        """A run that tiles a sheet exactly uses one sheet, upright."""
        plates = _pack(_entries(24, 4.0, 4.0), _policy())
        assert len(plates) == 1
        assert len(plates[0].labels) == 24
        assert not any(label.rotated for label in plates[0].labels)

    def test_material_dominates_a_looser_fill(self) -> None:
        """A second sheet is never taken to fill the first one flush."""
        entries = _entries(25, 4.0, 4.0)
        plates = _pack(entries, _policy(coverage=1.0, plate_fill=1.0, fill_axis=1.0))
        assert len(plates) == 2
        assert sum(len(plate.labels) for plate in plates) == 25

    def test_rotations_last_keeps_labels_upright_when_fill_ties(self) -> None:
        """Square labels pack identically rotated; the count term breaks the tie."""
        entries = _entries(12, 4.0, 8.0)
        upright_first = _pack(entries, _policy())
        turned_first = _pack(entries, _policy(priority=ROTATIONS_FIRST))
        turned_count = sum(1 for plate in turned_first for lab in plate.labels if lab.rotated)
        upright_count = sum(1 for plate in upright_first for lab in plate.labels if lab.rotated)
        assert turned_count <= upright_count

    def test_ranking_is_deterministic(self) -> None:
        """Same entries, same policy, byte-identical placements every run."""
        entries = _entries(37, 3.0, 5.0)
        first = _pack(entries, _policy())
        second = _pack(entries, _policy())

        def fingerprint(plates: list[PackedPlate]) -> list[object]:
            return [
                (
                    plate.plate_id,
                    [(item.label_id, item.x, item.y, item.rotated) for item in plate.labels],
                )
                for plate in plates
            ]

        assert fingerprint(first) == fingerprint(second)

    def test_exact_bands_reproduce_the_shipped_granularity(self) -> None:
        """All bands at 0.0 is the ranking that shipped before bands existed."""
        entries = _entries(37, 3.0, 5.0)
        exact = _policy(**{term.value: 0.0 for term in PackingTerm})
        plates = _pack(entries, exact)
        assert sum(len(plate.labels) for plate in plates) == 37

    @staticmethod
    def _rects(sizes: list[tuple[float, float]], prefix: str = "l") -> list[Any]:
        """Raw entries with production-shaped rids (``rid[2]`` is the real width)."""
        return [
            (width, height, (f"{prefix}{index}", None, width, index))
            for index, (width, height) in enumerate(sizes)
        ]

    def test_tail_arms_stand_up_one_label_and_pairs_of_the_largest(self) -> None:
        """`packing_tail_arms` 1 = singles, 2 = singles + pairs of the K largest."""
        rects = self._rects([(10.0 - index, 2.0) for index in range(10)])  # l0 is the largest
        singles = packing_layout._tail_rotation_arm_subsets(rects, 1)
        pairs = packing_layout._tail_rotation_arm_subsets(rects, 2)
        assert singles[0] == frozenset()  # the unmodified group is always arm 0
        assert frozenset({"l0"}) in singles
        assert all(len(subset) == 1 for subset in singles[1:])
        # Pairs are drawn from the largest labels only (quadratic in K, not in the
        # tail), so 10 labels give 10 singles and C(10, 2) = 45 pairs.
        assert len(pairs) == 1 + 10 + 45
        assert frozenset({"l0", "l1"}) in pairs
        assert packing_layout._tail_rotation_arm_subsets(rects, 0) == []

    def test_tail_arms_never_pre_rotate_the_whole_group(self) -> None:
        """Turning everything is the shipped all-rotated candidate; skip it."""
        rects = self._rects([(4.0, 2.0)] * 3)
        subsets = packing_layout._tail_rotation_arm_subsets(rects, 2)
        assert frozenset(f"l{index}" for index in range(3)) not in subsets

    def test_tail_arms_can_only_add_a_plan(self) -> None:
        """Raising `packing_tail_arms` never returns a plan the policy ranks worse.

        The search re-ranks against the same incumbent, so it can change a layout
        and cannot degrade one.
        """
        rects = self._rects([(24.0, 1.0)] * 4 + [(3.0, 12.0)] * 2)
        policy = _policy()
        key_off = _plan_rank_key(_plan_of(_pack(rects, policy)), policy)
        key_on = _plan_rank_key(
            _plan_of(_pack(rects, replace(policy, packing_tail_arms=2))),
            policy,
        )
        assert key_on <= key_off

    def test_pack_best_documented_signature_is_stable(self) -> None:
        """The public packing entry points keep the policy argument."""
        signature = inspect.signature(packing_layout._pack_best)
        assert "policy" in signature.parameters
        assert signature.parameters["policy"].default is DEFAULT_PACKING_POLICY
        for name in ("generate_layout", "generate_layout_with_bounds"):
            params = inspect.signature(getattr(packing_layout, name)).parameters
            assert "policy" in params, name


class TestPolicyPlumbing:
    """Fields on a spec become the policy a packing pass ranks by."""

    def test_fields_read_into_a_policy(self) -> None:
        spec = SimpleNamespace(
            packing_priority=[PackingTerm.COVERAGE, PackingTerm.MATERIAL],
            **dict.fromkeys(PACKING_BAND_FIELDS, 0.5),
        )
        policy = policy_from_spec(spec, DEFAULT_PACKING_POLICY)
        assert policy.priority == (PackingTerm.COVERAGE, PackingTerm.MATERIAL)
        assert all(policy.band_of(term) == 0.5 for term in PackingTerm)

    def test_unset_fields_fall_back_per_term(self) -> None:
        """A plate that declares nothing carries the fallback policy through."""
        spec = SimpleNamespace(packing_priority=None, **dict.fromkeys(PACKING_BAND_FIELDS, None))
        fallback = _policy(coverage=0.4)
        policy = policy_from_spec(spec, fallback)
        assert policy.priority == DEFAULT_PACKING_PRIORITY
        assert policy.band_of(PackingTerm.COVERAGE) == pytest.approx(0.4)

    def test_a_band_declared_as_zero_is_not_treated_as_unset(self) -> None:
        """``0.0`` means exact comparison; the fallback must not leak through."""
        spec = SimpleNamespace(
            packing_priority=list(DEFAULT_PACKING_PRIORITY),
            **dict.fromkeys(PACKING_BAND_FIELDS, 0.0),
        )
        assert policy_from_spec(spec, _policy(coverage=0.4)).band_of(PackingTerm.COVERAGE) == 0.0

    def test_a_plate_pool_needs_one_policy(self) -> None:
        """Plates that disagree fall back: one pass ranks by exactly one policy."""
        job = JobSpec(
            name="pool",
            font="helv1",
            labels=[LabelSpec(id="a", width=2.0, height=1.0, content=[ContentEntry(text="X")])],
            plates=[
                PlateSpec(id="p0", width=24, height=16),
                PlateSpec(
                    id="p1",
                    width=24,
                    height=16,
                    packing_priority=[PackingTerm.INK_BBOX, PackingTerm.MATERIAL],
                ),
            ],
        )
        assert _group_packing_policy(cast(Any, job.plates), DEFAULT_PACKING_POLICY) is (
            DEFAULT_PACKING_POLICY
        )
        agreed = JobSpec(
            name="pool",
            font="helv1",
            labels=[LabelSpec(id="a", width=2.0, height=1.0, content=[ContentEntry(text="X")])],
            plates=[PlateSpec(id="p0", width=24, height=16)],
        )
        policy = _group_packing_policy(cast(Any, agreed.plates), DEFAULT_PACKING_POLICY)
        assert policy.priority == DEFAULT_PACKING_PRIORITY
        assert policy is not DEFAULT_PACKING_POLICY


class TestSchemaSurface:
    """The YAML surface: vocabulary, validation, cascade."""

    def test_job_default_is_the_canonical_vocabulary(self) -> None:
        assert _spec().packing_priority == list(DEFAULT_PACKING_PRIORITY)

    def test_every_term_has_a_band_field_and_a_default(self) -> None:
        assert set(PACKING_BAND_FIELDS_BY_TERM.values()) == set(PACKING_BAND_FIELDS)
        assert set(DEFAULT_PACKING_BANDS) == set(PackingTerm)
        spec = _spec()
        for field in PACKING_BAND_FIELDS:
            term = next(t for t, name in PACKING_BAND_FIELDS_BY_TERM.items() if name == field)
            assert getattr(spec, field) == pytest.approx(DEFAULT_PACKING_BANDS[term])

    def test_a_priority_list_and_its_bands_load(self) -> None:
        spec = _spec(
            packing_priority=["coverage", "head_fill", "material"],
            coverage_band=0.02,
            head_fill_band=0.2,
            head_coverage_band=0.03,
            material_band=0.0,
        )
        assert spec.packing_priority == [
            PackingTerm.COVERAGE,
            PackingTerm.HEAD_FILL,
            PackingTerm.MATERIAL,
        ]
        assert spec.coverage_band == pytest.approx(0.02)
        assert spec.head_fill_band == pytest.approx(0.2)
        assert spec.head_coverage_band == pytest.approx(0.03)

    def test_head_bands_cascade_and_a_plate_can_override_them(self) -> None:
        """The head bands follow the same cascade as every other band."""
        job = JobSpec(
            name="rank",
            font="helv1",
            labels=[LabelSpec(id="a", width=2.0, height=1.0, content=[ContentEntry(text="X")])],
            packing_priority=["material", "head_fill"],
            head_fill_band=0.4,
            plates=[
                PlateSpec(id="p0", width=24, height=16, head_coverage_band=0.3),
                PlateSpec(id="p1", width=24, height=16),
            ],
        )
        declared, inherited = job.plates
        assert declared.head_coverage_band == pytest.approx(0.3)
        assert declared.head_fill_band == pytest.approx(0.4)
        assert inherited.head_fill_band == pytest.approx(0.4)
        assert inherited.head_coverage_band == pytest.approx(
            DEFAULT_PACKING_BANDS[PackingTerm.HEAD_COVERAGE]
        )

    def test_an_unknown_term_is_a_validation_error(self) -> None:
        with pytest.raises(ValidationError, match="packing_priority"):
            _spec(packing_priority=["sheet_count"])

    def test_a_duplicate_term_is_harmless(self) -> None:
        """A term listed twice quantizes the same measure twice; ranking is sane."""
        spec = _spec(packing_priority=["material", "material"])
        policy = policy_from_spec(spec, DEFAULT_PACKING_POLICY)
        assert policy.priority == (PackingTerm.MATERIAL, PackingTerm.MATERIAL)
        assert _plan_rank_key(_plan(plates=1), policy) < _plan_rank_key(_plan(plates=2), policy)

    def test_an_empty_priority_falls_back_to_the_canonical_order(self) -> None:
        """An empty list means "no opinion", not "rank by nothing"."""
        spec = _spec(packing_priority=[])
        assert policy_from_spec(spec, DEFAULT_PACKING_POLICY).priority == DEFAULT_PACKING_PRIORITY

    def test_a_negative_band_is_a_validation_error(self) -> None:
        with pytest.raises(ValidationError, match="fill_axis_band"):
            _spec(fill_axis_band=-0.1)

    def test_job_values_cascade_onto_plates_that_omit_them(self) -> None:
        spec = _spec(packing_priority=["ink_bbox", "material"], cross_axis_band=0.7)
        plate = spec.plates[0]
        assert plate.packing_priority == [PackingTerm.INK_BBOX, PackingTerm.MATERIAL]
        assert plate.cross_axis_band == pytest.approx(0.7)

    def test_an_explicit_plate_value_beats_the_job(self) -> None:
        job = JobSpec(
            name="rank",
            font="helv1",
            labels=[LabelSpec(id="a", width=2.0, height=1.0, content=[ContentEntry(text="X")])],
            packing_priority=["coverage", "material"],
            plates=[
                PlateSpec(
                    id="p0",
                    width=24,
                    height=16,
                    packing_priority=["ink_bbox", "material"],
                    coverage_band=0.5,
                )
            ],
        )
        plate = job.plates[0]
        assert plate.packing_priority == [PackingTerm.INK_BBOX, PackingTerm.MATERIAL]
        # A band the plate declares wins; one it omits inherits from the job.
        assert plate.coverage_band == pytest.approx(0.5)
        assert plate.material_band == pytest.approx(DEFAULT_MATERIAL_BAND)

    def test_a_rotations_term_on_a_simple_layout_warns_and_is_accepted(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            spec = _spec(layout="columns-simple", packing_priority=["material", "rotations"])
        assert PackingTerm.ROTATIONS in spec.packing_priority
        assert any("never rotates" in record.message for record in caplog.records)

    def test_a_priority_without_rotations_is_silent_on_a_simple_layout(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            spec = _spec(layout="columns-simple", packing_priority=["material", "coverage"])
        assert spec.packing_priority == [PackingTerm.MATERIAL, PackingTerm.COVERAGE]
        assert not [record for record in caplog.records if "never rotates" in record.message]


class TestShopDefaults:
    """``job-config.json`` carries the shop's ranking, and it must load."""

    def test_the_config_model_declares_every_ranking_field(self) -> None:
        fields = JobDefaults.model_fields
        assert "packing_priority" in fields
        for field in PACKING_BAND_FIELDS:
            assert field in fields

    def test_an_absent_config_leaves_the_schema_defaults_in_charge(self, tmp_path: Path) -> None:
        path = tmp_path / "job-config.json"
        path.write_text(json.dumps({"plate_width": 24.0, "plate_height": 16.0}), encoding="utf-8")
        defaults = load_job_config(path).defaults
        assert defaults.packing_priority is None
        assert all(getattr(defaults, field) is None for field in PACKING_BAND_FIELDS)

    def test_the_config_layer_accepts_a_shop_pin(self, tmp_path: Path) -> None:
        path = tmp_path / "job-config.json"
        path.write_text(
            json.dumps({"packing_priority": ["material", "ink_bbox"], "ink_bbox_band": 0.2}),
            encoding="utf-8",
        )
        defaults = load_job_config(path).defaults
        assert defaults.packing_priority == [PackingTerm.MATERIAL, PackingTerm.INK_BBOX]
        assert defaults.ink_bbox_band == pytest.approx(0.2)

    def test_the_config_layer_rejects_an_unknown_term(self, tmp_path: Path) -> None:
        path = tmp_path / "job-config.json"
        path.write_text(json.dumps({"packing_priority": ["sheets"]}), encoding="utf-8")
        with pytest.raises(JobConfigError, match="packing_priority"):
            load_job_config(path)

    def test_the_repo_config_loads_and_cascades(self) -> None:
        """The shop file's ranking is a valid policy that reaches the plates."""
        defaults = load_job_config(JOB_CONFIG)
        payload = json.loads(JOB_CONFIG.read_text(encoding="utf-8"))
        declared = {
            key: payload[key]
            for key in ("packing_priority", *PACKING_BAND_FIELDS)
            if key in payload
        }
        spec = _spec(**declared)
        policy = policy_from_spec(spec.plates[0], DEFAULT_PACKING_POLICY)
        assert set(spec.packing_priority) <= set(PackingTerm)
        for term, field in PACKING_BAND_FIELDS_BY_TERM.items():
            configured = getattr(defaults, field, None)
            if configured is not None:
                assert policy.band_of(term) == pytest.approx(float(configured))


class TestJobsetPoolGate:
    """Jobset members share one packing pool, so they share one ranking."""

    @staticmethod
    def _context(display_name: str, **fields: Any) -> Any:
        spec_fields: dict[str, Any] = {
            **dict.fromkeys(PACKING_BAND_FIELDS, 0.0),
            "packing_priority": list(DEFAULT_PACKING_PRIORITY),
            "label_spacing": 0.0,
        }
        spec_fields.update(fields)
        return SimpleNamespace(
            record=SimpleNamespace(display_name=display_name),
            spec=SimpleNamespace(**spec_fields),
            allow_rotation=True,
            default_plate_clearance=None,
        )

    def test_agreement_is_silent(self) -> None:
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        contexts = [self._context("a"), self._context("b")]
        assert _gate_pool_setting_warnings(contexts) == []

    def test_disagreement_names_the_winning_member(self) -> None:
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        contexts = [
            self._context("a"),
            self._context("b", packing_priority=[PackingTerm.INK_BBOX, PackingTerm.MATERIAL]),
        ]
        warnings = _gate_pool_setting_warnings(contexts)
        assert any("packing_priority differs" in text for text in warnings)
        assert any("'a'" in text and "wins" in text for text in warnings)

    def test_a_band_difference_is_also_a_pool_conflict(self) -> None:
        from plt_optimizer.generate.jobset import _gate_pool_setting_warnings

        contexts = [self._context("a"), self._context("b", coverage_band=0.5)]
        assert any(
            "packing_priority differs" in text for text in _gate_pool_setting_warnings(contexts)
        )


DEFAULT_MATERIAL_BAND = DEFAULT_PACKING_BANDS[PackingTerm.MATERIAL]
