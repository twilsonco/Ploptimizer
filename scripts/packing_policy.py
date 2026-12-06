#!/usr/bin/env python3
"""Dev-only ranking-policy shim: measure a customizable packing priority.

The shipped plan ranking (:func:`plt_optimizer.generate.packing.layout._plate_fill_rank_key`)
hard-codes one term order and one tolerance band (:data:`PLATE_FILL_BAND`). This
module reproduces that ranking with an *arbitrary* term order and *per-term*
bands so candidate policies can be measured over the shop's real job specs
before any of it is promoted into the schema. Nothing under ``plt_optimizer/``
is modified: the shim is injected into the running process by
:func:`policy_scope` (and :func:`arms_scope`), and the shipped ranking returns
as soon as the scope exits.

Vocabulary (the shop-English names proposed for ``packing_priority``):

``material``
    Nominal plate area consumed (plates used x plate area). Lower wins.
``plate_fill``
    Per-plate fill ratio ALONG the layout's fill axis, plate 1 first. The
    greedy prefix: plate 1 flush beats a packing that spreads out. Higher wins.
``coverage``
    Per-plate label-area / plate-area, plate 1 first. Higher wins.
``fill_axis``
    Least-filled plate's fill ratio on the fill axis. Higher wins.
``cross_axis``
    That same plate's ratio on the other axis. Lower wins.
``ink_bbox``
    Sum of per-plate ink envelopes (what the layout really occupies). Lower wins.
``rotations``
    Labels turned 90 degrees. Lower wins.

Bands: a term compares in steps of ``band``, so a difference smaller than the
band is a tie and the rest of the priority gets to speak (a band of ``0.1`` on
``plate_fill`` absorbs "plate 2 is 8% fuller", ``0.25`` absorbs 20%). A band is
read *relative to the group's reference plan* (the first plan measured for the
group, see :func:`reset_reference`) rather than on an absolute grid, which is
what "ignore a difference under the band" means: an absolute grid would let a
0.03 coverage difference straddle a bucket boundary and veto everything below
it. Because the mapping stays monotone, a band can only absorb a shipped
difference — it can never invert one.
Band units are per term class: ``material`` / ``ink_bbox`` in plate areas
(``0.1`` absorbs a tenth of a sheet), ``plate_fill`` / ``coverage`` /
``fill_axis`` / ``cross_axis`` as a fraction of the axis, ``rotations`` as a
label count. ``band=0.0`` means "the shipped reading" for every term:
``round(…, 4)`` on areas, ``round(…, 6)`` on coverage, the shipped
:data:`PLATE_FILL_BAND` quantization on the axis terms.

Arms: the shipped ensemble is all-or-nothing per plan (every label upright, or
every label rotated), so a packing that rotates exactly the one label spoiling
the plate's width is never produced. :func:`arms_scope` widens the ensemble in
the running process by re-running the shipped candidate sweep with the N
largest labels of each group pre-transposed, and keeps such a plan only when
the policy being measured prefers it.
"""

from __future__ import annotations

import enum
import math
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from plt_optimizer.generate.packing import layout as _layout_mod
from plt_optimizer.generate.packing.layout import (
    DEFAULT_LABEL_SPACING,
    PLATE_FILL_BAND,
    _PlanMetrics,
)
from plt_optimizer.generate.schema import LayoutMode, PlateFill, RotationPreference


class Term(enum.Enum):
    """One measurable ranking term of a packing policy (values are YAML-facing)."""

    MATERIAL = "material"
    PLATE_FILL = "plate_fill"
    COVERAGE = "coverage"
    FILL_AXIS = "fill_axis"
    CROSS_AXIS = "cross_axis"
    INK_BBOX = "ink_bbox"
    ROTATIONS = "rotations"


#: The vocabulary in canonical (shipped ``rotation_preference: fill_axis``) order.
CANONICAL: Tuple[Term, ...] = (
    Term.MATERIAL,
    Term.PLATE_FILL,
    Term.COVERAGE,
    Term.FILL_AXIS,
    Term.CROSS_AXIS,
    Term.INK_BBOX,
    Term.ROTATIONS,
)

#: Shipped ``rotation_preference: fill_axis`` == the canonical order.
LEGACY_FILL_AXIS: Tuple[Term, ...] = CANONICAL
#: Shipped ``rotation_preference: minimize`` == rotations promoted to slot 2.
LEGACY_MINIMIZE: Tuple[Term, ...] = (
    Term.MATERIAL,
    Term.ROTATIONS,
    Term.PLATE_FILL,
    Term.COVERAGE,
    Term.FILL_AXIS,
    Term.CROSS_AXIS,
    Term.INK_BBOX,
)

#: Terms the historical whole-layout (``plate_fill: global``) path can measure;
#: it only ever produces these scalars, so vector terms are neutral there.
SCALAR_TERMS: Tuple[Term, ...] = (
    Term.MATERIAL,
    Term.FILL_AXIS,
    Term.CROSS_AXIS,
    Term.INK_BBOX,
    Term.ROTATIONS,
)

#: True for the terms where a bigger value is the better plan.
HIGHER_IS_BETTER: Dict[Term, bool] = {
    Term.MATERIAL: False,
    Term.PLATE_FILL: True,
    Term.COVERAGE: True,
    Term.FILL_AXIS: True,
    Term.CROSS_AXIS: False,
    Term.INK_BBOX: False,
    Term.ROTATIONS: False,
}


def term_names() -> Tuple[str, ...]:
    """Return the vocabulary as YAML-facing strings, in canonical order."""
    return tuple(term.value for term in CANONICAL)


def policy_from_names(names: Sequence[str]) -> Tuple[Term, ...]:
    """Parse a priority list from YAML-facing names.

    Args:
        names: Vocabulary strings (see :func:`term_names`).

    Returns:
        The corresponding terms, in the given order.

    Raises:
        ValueError: If a name is not in the vocabulary.
    """
    by_name = {term.value: term for term in Term}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        raise ValueError(f"unknown packing term(s) {unknown}; vocabulary: {list(by_name)}")
    return tuple(by_name[name] for name in names)


@dataclass(frozen=True)
class BandSet:
    """Per-term comparison bands; ``0.0`` is the shipped reading.

    Attributes:
        material: Band in plate areas (``0.1`` = a tenth of a sheet).
        plate_fill: Band as a fraction of the fill axis.
        coverage: Band as a fraction of plate area.
        fill_axis: Band as a fraction of the fill axis.
        cross_axis: Band as a fraction of the cross axis.
        ink_bbox: Band in plate areas.
        rotations: Band in labels.
    """

    material: float = 0.0
    plate_fill: float = PLATE_FILL_BAND
    coverage: float = 0.0
    fill_axis: float = PLATE_FILL_BAND
    cross_axis: float = PLATE_FILL_BAND
    ink_bbox: float = 0.0
    rotations: float = 0.0

    def for_term(self, term: Term) -> float:
        """Return this band set's band for ``term``."""
        return float(getattr(self, term.value))

    def as_dict(self) -> Dict[str, float]:
        """Return the band set as a JSON-friendly mapping."""
        return {term.value: self.for_term(term) for term in CANONICAL}


#: Bands that reproduce the shipped ranking reading term-for-term.
LEGACY_BANDS = BandSet()

#: The band set proposed as the shipped default (validated by the Phase 1 sweep).
#: ``plate_fill=0.25`` is the load-bearing term: the seer plate-2 pair shows the
#: shipped 0.1 band vetoes a 20%-narrower upright packing before coverage, ink
#: envelope or rotation count ever get compared (see ``--band-probe``).
PROPOSED_BANDS = BandSet(
    material=0.0,
    plate_fill=0.25,
    # Coverage stays exact: plate 1 at 100% vs 97.4% is the strongest "this
    # plate is genuinely full" signal the metrics carry, and banding it 0.1
    # buries the upright plan again (lexicographic ranking means banding a
    # lower term cannot rescue a decision a higher term already made).
    coverage=0.0,
    fill_axis=PLATE_FILL_BAND,
    cross_axis=PLATE_FILL_BAND,
    ink_bbox=0.05,
    rotations=1.0,
)


# --------------------------------------------------------------------------- #
# Reference plan: the anchor band-relative comparisons are measured from
# --------------------------------------------------------------------------- #

_REFERENCE: Optional[_PlanMetrics] = None


def reset_reference(metrics: Optional[_PlanMetrics] = None) -> None:
    """Set (or clear) the reference plan bands are measured against.

    The packing code compares every candidate of a group against the group's
    incumbent, so banding is anchored to one plan per group: the first plan
    measured after the reset. :func:`arms_scope` resets at every group, so a
    band means the same thing for every candidate the group compares.
    """
    global _REFERENCE  # noqa: PLW0603 - the shim's band anchor, process-scoped by design.

    _REFERENCE = metrics


def current_reference() -> Optional[_PlanMetrics]:
    """Return the reference plan in force (``None`` before the first plan)."""
    return _REFERENCE


# --------------------------------------------------------------------------- #
# Ranking policy
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RankingPolicy:
    """An ordered priority plus the band each term compares in."""

    priority: Tuple[Term, ...] = LEGACY_FILL_AXIS
    bands: BandSet = LEGACY_BANDS

    @property
    def name(self) -> str:
        """Short human label for reports (``material>plate_fill>…``)."""
        return ">".join(term.value for term in self.priority)

    def as_dict(self) -> Dict[str, Any]:
        """Return the policy as a JSON-friendly mapping."""
        return {"priority": [term.value for term in self.priority], **self.bands.as_dict()}

    def key(
        self,
        metrics: _PlanMetrics,
        *,
        reference: Optional[_PlanMetrics] = None,
        scalar_only: bool = False,
    ) -> Tuple[Any, ...]:
        """Build the comparison key: banded prefix, then the exact shipped tail.

        Args:
            metrics: The plan's measured terms.
            reference: Band anchor; defaults to :func:`current_reference` (and,
                with no reference in force, to ``metrics`` itself, which makes
                every banded component 0 for the first plan measured).
            scalar_only: Rank with the scalar terms only (the historical
                whole-layout path, which has no per-plate vectors).

        Returns:
            A tuple comparable across plans of the same group; lower is better.
        """
        anchor = _REFERENCE if reference is None else reference
        anchor = metrics if anchor is None else anchor
        prefix: List[Any] = []
        for term in self.priority:
            if scalar_only and term not in SCALAR_TERMS:
                continue
            prefix.extend(_components(term, metrics, anchor, self.bands))
        tail = _scalar_tail(metrics) if scalar_only else _shipped_key(metrics)
        return tuple(prefix) + tail


def _plate_area(metrics: _PlanMetrics) -> float:
    """Mean plate area implied by a plan's nominal sheet area."""
    plates = len(metrics.fill_bands)
    return metrics.sheet_area / plates if plates else 0.0


def _raw_value(term: Term, metrics: _PlanMetrics) -> Any:
    """The term's raw measure in band units (ratios, plate areas, labels).

    ``fill_bands`` arrives pre-quantized at :data:`PLATE_FILL_BAND`, so the fill
    axis is measured in those shipped band units (see :func:`_band_size`);
    recovering the ratios by multiplying would put every value on a float
    boundary and lose a step to rounding.
    """
    if term is Term.MATERIAL:
        return metrics.sheet_area
    if term is Term.PLATE_FILL:
        return metrics.fill_bands
    if term is Term.COVERAGE:
        return metrics.area_fills
    if term is Term.FILL_AXIS:
        return metrics.fill_axis
    if term is Term.CROSS_AXIS:
        return metrics.cross_axis
    if term is Term.INK_BBOX:
        return metrics.bbox_area
    return metrics.rotations


def _band_size(term: Term, band: float, metrics: _PlanMetrics) -> float:
    """Convert a band from its documented unit into ``_raw_value`` units."""
    if term in (Term.MATERIAL, Term.INK_BBOX):
        return band * _plate_area(metrics)
    if term is Term.PLATE_FILL:
        # Band is a fraction of the axis; the measure is in PLATE_FILL_BAND steps.
        return band / PLATE_FILL_BAND
    return band


def _components(
    term: Term,
    metrics: _PlanMetrics,
    reference: _PlanMetrics,
    bands: BandSet,
) -> Tuple[Any, ...]:
    """Ranking components for one term: 0 when the band absorbs the difference."""
    band = bands.for_term(term)
    if band == 0.0:
        return _shipped_components(term, metrics)
    values = _raw_value(term, metrics)
    anchors = _raw_value(term, reference)
    step = _band_size(term, band, metrics)
    if term in (Term.PLATE_FILL, Term.COVERAGE):
        # One component per plate THIS plan uses, nested like the shipped key, so
        # plans are compared plate-by-plate and a plan with fewer plates loses no
        # component it does not have (a prefix tie goes to the shorter vector,
        # exactly as the shipped nested tuples compare).
        components: List[float] = []
        for index, value in enumerate(values):
            anchor = anchors[index] if index < len(anchors) else value
            components.append(_delta(value, anchor, step, better_high=HIGHER_IS_BETTER[term]))
        return (tuple(components),)
    return (
        _delta(
            float(values),
            float(anchors),
            step,
            better_high=HIGHER_IS_BETTER[term],
        ),
    )


def _delta(value: float, anchor: float, step: float, *, better_high: bool) -> float:
    """Quantized, sign-corrected distance from the reference; 0 inside the band.

    Truncation toward zero is what gives the knob its documented meaning: any
    difference *smaller than the band* ties (an absolute grid, or rounding, would
    absorb only half a band and put the tie boundary wherever the reference
    happened to land). The mapping stays monotone in ``value``, so a band can
    turn a shipped win into a tie and let the rest of the priority speak, but it
    can never invert a shipped comparison.
    """
    difference = 0.0 if not step else _truncate((value - anchor) / step)
    return -difference if better_high else difference


def _truncate(ratio: float) -> float:
    """Truncate toward zero, counting a value on the band edge as a full band."""
    nudged = ratio + (1e-9 if ratio >= 0.0 else -1e-9)
    return float(int(nudged))


def _shipped_components(term: Term, metrics: _PlanMetrics) -> Tuple[Any, ...]:
    """The shipped ranking reading of one term, exactly as ``layout.py`` computes it."""
    if term is Term.MATERIAL:
        return (round(metrics.sheet_area, 4),)
    if term is Term.PLATE_FILL:
        return (tuple(-band for band in metrics.fill_bands),)
    if term is Term.COVERAGE:
        return (tuple(-round(area, 6) for area in metrics.area_fills),)
    if term is Term.FILL_AXIS:
        return (-int(round(metrics.fill_axis / PLATE_FILL_BAND)),)
    if term is Term.CROSS_AXIS:
        return (int(round(metrics.cross_axis / PLATE_FILL_BAND)),)
    if term is Term.INK_BBOX:
        return (round(metrics.bbox_area, 4),)
    return (metrics.rotations,)


def _shipped_key(metrics: _PlanMetrics) -> Tuple[Any, ...]:
    """The shipped plate-major key in canonical order (the exact-value tail)."""
    tail: List[Any] = []
    for term in CANONICAL:
        tail.extend(_shipped_components(term, metrics))
    return tuple(tail)


def _scalar_tail(metrics: _PlanMetrics) -> Tuple[Any, ...]:
    """Exact tail for the whole-layout path (no per-plate vectors exist there)."""
    return (
        round(metrics.sheet_area, 4),
        -round(metrics.fill_axis, 4),
        round(metrics.cross_axis, 4),
        metrics.rotations,
    )


@contextmanager
def policy_scope(policy: RankingPolicy) -> Iterator[RankingPolicy]:
    """Rank plans by ``policy`` for the duration of the block.

    Replaces the two ranking-key helpers in
    :mod:`plt_optimizer.generate.packing.layout` (both are called by module
    global name, so the replacement takes effect everywhere in the packing
    module, including the flush-grid comparison). The shipped helpers are
    restored on exit.

    Args:
        policy: The policy to rank with.

    Yields:
        The same policy, for the caller's convenience.
    """

    def plate_major_key(
        metrics: _PlanMetrics,
        rotation_preference: RotationPreference = RotationPreference.FILL_AXIS,
    ) -> Tuple[Any, ...]:
        if _REFERENCE is None:
            reset_reference(metrics)
        return policy.key(metrics)

    def whole_layout_key(
        footprint: float,
        fill_axis: float,
        cross_axis: float,
        rotations: int,
        rotation_preference: RotationPreference = RotationPreference.FILL_AXIS,
    ) -> Tuple[Any, ...]:
        metrics = _PlanMetrics(
            sheet_area=footprint,
            fill_bands=(),
            fill_axis=fill_axis,
            cross_axis=cross_axis,
            area_fills=(),
            bbox_area=footprint,
            rotations=rotations,
        )
        return policy.key(metrics, scalar_only=True)

    previous = (_layout_mod._plate_fill_rank_key, _layout_mod._fill_rank_key)
    _layout_mod._plate_fill_rank_key = plate_major_key
    _layout_mod._fill_rank_key = whole_layout_key
    try:
        yield policy
    finally:
        (
            _layout_mod._plate_fill_rank_key,
            _layout_mod._fill_rank_key,
        ) = previous


# --------------------------------------------------------------------------- #
# Selective-rotation arms (prototype of the Phase 3 ensemble widening)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ArmsSpec:
    """Which selective-rotation arms to add to the ensemble.

    Attributes:
        enabled: When False the ensemble stays as shipped.
        sizes: For each ``n``, one arm that pre-transposes the ``n`` largest
            labels of the group (area descending, then rect id).
        max_rects: Skip arms for groups larger than this (cost guard).
    """

    enabled: bool = False
    sizes: Tuple[int, ...] = (1, 2, 3, 5)
    max_rects: int = 400

    def as_dict(self) -> Dict[str, Any]:
        """Return the arm spec as a JSON-friendly mapping."""
        return {"enabled": self.enabled, "sizes": list(self.sizes), "max_rects": self.max_rects}


#: Every plan the arm sweep measured, for the report's ensemble histogram.
ARM_LOG: List[Dict[str, Any]] = []

#: Recording switch for :data:`ARM_LOG` (the ordering sweep does not need it).
_RECORD_ARM_PLANS = True


def reset_arm_log() -> None:
    """Clear :data:`ARM_LOG` (call before each measured run)."""
    ARM_LOG.clear()


@contextmanager
def arm_logging(enabled: bool = True) -> Iterator[None]:
    """Enable/disable :data:`ARM_LOG` recording inside the block."""
    global _RECORD_ARM_PLANS  # noqa: PLW0603 - process-scoped measurement switch.

    previous = _RECORD_ARM_PLANS
    _RECORD_ARM_PLANS = enabled
    try:
        yield None
    finally:
        _RECORD_ARM_PLANS = previous


def _arm_subsets(
    rectangles_with_rid: Sequence[Tuple[float, float, Any]],
    sizes: Sequence[int],
) -> List[Tuple[Any, ...]]:
    """Deterministic pre-transposed subsets: the n largest labels, for each n.

    Ranking is area descending then rect id ascending, so arm membership never
    depends on dictionary order. A subset that covers the whole group is
    skipped: that is the shipped all-rotated candidate, already in the ensemble.
    """
    ranked = sorted(rectangles_with_rid, key=lambda entry: (-entry[0] * entry[1], str(entry[2][0])))
    subsets: List[Tuple[Any, ...]] = []
    for size in sizes:
        if size <= 0 or size >= len(ranked):
            continue
        subsets.append(tuple(entry[2][0] for entry in ranked[:size]))
    return subsets


def _arm_metrics(
    packer: Any,
    transpose: bool,
    pad: float,
    pre_transposed: Tuple[Any, ...],
) -> _PlanMetrics:
    """Measure an arm's packer, counting pre-transposed labels as rotations.

    The arm fed the packer swapped rectangles that keep the upright ``rid``
    payload, so ``_plan_metrics_from_packer`` measures the geometry correctly
    while its rotation count misses exactly the labels this arm swapped before
    the packer saw them.
    """
    metrics = _layout_mod._plan_metrics_from_packer(packer, transpose, pad)
    if not pre_transposed:
        return metrics
    swapped = set(pre_transposed)
    extra = sum(
        1
        for bin_obj in packer
        for rect in bin_obj
        if rect.rid[0] in swapped and math.isclose(rect.width - pad, rect.rid[2], rel_tol=1e-9)
    )
    return replace(metrics, rotations=metrics.rotations + extra)


def _record(policy: RankingPolicy, arm: str, metrics: _PlanMetrics, key: Tuple[Any, ...]) -> None:
    """Append one measured ensemble member to :data:`ARM_LOG`."""
    if not _RECORD_ARM_PLANS:
        return
    ARM_LOG.append(
        {
            "policy": policy.name,
            "arm": arm,
            "plates": len(metrics.fill_bands),
            "sheet_area": metrics.sheet_area,
            "fill_bands": list(metrics.fill_bands),
            "area_fills": [round(area, 6) for area in metrics.area_fills],
            "fill_axis": metrics.fill_axis,
            "cross_axis": metrics.cross_axis,
            "bbox_area": metrics.bbox_area,
            "rotations": metrics.rotations,
            "key_head": [round(part, 6) if isinstance(part, float) else part for part in key[:9]],
        }
    )


@contextmanager
def arms_scope(policy: RankingPolicy, arms: ArmsSpec) -> Iterator[None]:
    """Widen every group's ensemble with selective-rotation arms for a block.

    Wraps :func:`plt_optimizer.generate.packing.layout._pack_best`: the shipped
    sweep runs first (the incumbent), then one shipped sweep per arm with that
    arm's labels pre-transposed, and an arm's plan replaces the incumbent only
    when ``policy`` prefers it. Cost is ``1 + len(arms.sizes)`` shipped sweeps
    per group. The ``columns`` (transposed) frame is left exactly as shipped.

    Entering the scope also anchors the band reference per group, so an arm's
    plan and the incumbent's are banded against the same plan.

    Args:
        policy: Ranking used to accept or reject an arm's plan.
        arms: Which arms to run.

    Yields:
        ``None``.
    """
    base = _layout_mod._pack_best

    def pack_best(
        rectangles_with_rid: List[Any],
        bin_specs: List[Tuple[float, float, str]],
        allow_rotation: bool = True,
        layout: LayoutMode = LayoutMode.ROWS,
        rotation_preference: RotationPreference = RotationPreference.FILL_AXIS,
        plate_fill: PlateFill = PlateFill.PLATE_MAJOR,
        label_spacing: float = DEFAULT_LABEL_SPACING,
    ) -> Any:
        reset_reference()
        incumbent = base(
            rectangles_with_rid,
            bin_specs,
            allow_rotation=allow_rotation,
            layout=layout,
            rotation_preference=rotation_preference,
            plate_fill=plate_fill,
            label_spacing=label_spacing,
        )
        transpose = layout == LayoutMode.COLUMNS
        if (
            not arms.enabled
            or not allow_rotation
            or transpose
            or len(rectangles_with_rid) > arms.max_rects
        ):
            return incumbent

        pad = max(label_spacing, 0.0)
        reference = _REFERENCE
        best_packer = incumbent
        incumbent_metrics = _arm_metrics(incumbent, transpose, pad, ())
        best_key = policy.key(incumbent_metrics, reference=reference)
        _record(policy, "shipped", incumbent_metrics, best_key)

        for subset in _arm_subsets(rectangles_with_rid, arms.sizes):
            swapped = set(subset)
            arm_rects = [
                (height, width, rid) if rid[0] in swapped else (width, height, rid)
                for width, height, rid in rectangles_with_rid
            ]
            packer = base(
                arm_rects,
                bin_specs,
                allow_rotation=allow_rotation,
                layout=layout,
                rotation_preference=rotation_preference,
                plate_fill=plate_fill,
                label_spacing=label_spacing,
            )
            metrics = _arm_metrics(packer, transpose, pad, subset)
            key = policy.key(metrics, reference=reference)
            _record(policy, f"rotate_top{len(subset)}", metrics, key)
            if key < best_key:
                best_packer, best_key = packer, key
        return best_packer

    _layout_mod._pack_best = pack_best
    try:
        yield None
    finally:
        _layout_mod._pack_best = base
