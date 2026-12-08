#!/usr/bin/env python3
"""Dev-only packing-policy harness: A/B a ranking policy over the shop's specs.

Packing ranks candidate plans by ``packing_priority`` -- a list of vocabulary
terms plus a per-term slack (``<term>_band``). This module describes a policy in
that vocabulary, applies it to a real job by writing the real schema fields onto
its plates (no monkeypatching: the numbers a policy sweep prints are the numbers
the shipped ranking code produced), and measures the result.

Vocabulary (``plt_optimizer.generate.schema.PackingTerm``):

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
band is a tie and the next term gets to speak. Band units are per term class:
``material`` / ``ink_bbox`` as a fraction of one plate's area (``0.1`` absorbs a
tenth of a sheet), ``plate_fill`` / ``fill_axis`` / ``cross_axis`` as a fraction
of the plate's extent on that axis (``0.1`` absorbs ten inches on a 100-inch
plate), ``coverage`` as a fraction of the plate (``0.1`` absorbs ten points of
coverage), ``rotations`` in labels. ``band=0.0`` compares exactly at float
resolution -- the granularity the shipped ranking used before bands existed.

Arms: the shipped ensemble rotates every label of a group or none of them, so a
packing that turns exactly the labels spoiling a plate's width is never produced
(the shipped selective-rotation arms add the wide-label groups; :func:`arms_scope`
adds the exploratory ones this harness is still measuring).
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Sequence, Tuple

from plt_optimizer.generate.packing import layout as _layout
from plt_optimizer.generate.packing.layout import (
    DEFAULT_PACKING_POLICY,
    PackingPolicy,
    _plan_metrics_from_packer,
    _PlanMetrics,
)
from plt_optimizer.generate.schema import (
    DEFAULT_PACKING_BANDS,
    DEFAULT_PACKING_PRIORITY,
    PACKING_BAND_FIELDS_BY_TERM,
    PackingTerm,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, typing only
    from plt_optimizer.generate.resolution import ResolvedJob

#: The vocabulary, in canonical order.
TERMS: Tuple[PackingTerm, ...] = DEFAULT_PACKING_PRIORITY

#: The priority the shipped ranking used before bands existed: the canonical
#: vocabulary order, compared exactly (every band 0.0).
LEGACY_FILL_AXIS: Tuple[PackingTerm, ...] = DEFAULT_PACKING_PRIORITY

#: ``rotation_preference: minimize`` expressed in the new vocabulary -- the same
#: canonical order with rotations promoted to the first decisive term.
LEGACY_MINIMIZE: Tuple[PackingTerm, ...] = (
    PackingTerm.ROTATIONS,
    PackingTerm.MATERIAL,
    PackingTerm.PLATE_FILL,
    PackingTerm.COVERAGE,
    PackingTerm.FILL_AXIS,
    PackingTerm.CROSS_AXIS,
    PackingTerm.INK_BBOX,
)

#: The band set that compares exactly: the granularity the shipped ranking used
#: (square-inch terms at 1e-4, ratios at 1e-6, rotations as whole labels).
EXACT_BANDS: Dict[PackingTerm, float] = dict.fromkeys(PackingTerm, 0.0)

#: The measured shop defaults (``docs/packing-ranking-defaults.md``): the band
#: widths that keep every measured spec's material and plate count while
#: preferring a squarer, less overhanging layout.
DEFAULT_BANDS: Dict[PackingTerm, float] = dict(DEFAULT_PACKING_BANDS)


#: The shipped ranking expressed as a policy: canonical order, exact comparison.
def term_names() -> Tuple[str, ...]:
    """The vocabulary names, in canonical order."""
    return tuple(term.value for term in PackingTerm)


def policy_from_names(names: Sequence[str]) -> Tuple[PackingTerm, ...]:
    """Parse a priority list, rejecting unknown terms and duplicates.

    Args:
        names: Vocabulary names, most important first.

    Returns:
        The terms they name, in the given order.

    Raises:
        ValueError: A name is not in the vocabulary, or repeats.
    """
    known = {term.value: term for term in PackingTerm}
    terms: List[PackingTerm] = []
    for name in names:
        key = name.strip().lower()
        if key not in known:
            raise ValueError(
                f"unknown packing ranking term {name!r}; known: {', '.join(term_names())}"
            )
        term = known[key]
        if term in terms:
            raise ValueError(f"ranking term {key!r} listed twice")
        terms.append(term)
    if not terms:
        raise ValueError("packing priority needs at least one term")
    return tuple(terms)


def exact_bands() -> Dict[PackingTerm, float]:
    """A band set that compares every term exactly (all bands 0.0)."""
    return dict(EXACT_BANDS)


def default_bands() -> Dict[PackingTerm, float]:
    """The measured shop default band set."""
    return dict(DEFAULT_BANDS)


# --------------------------------------------------------------------------------
# Sweep-table conveniences: the report's band table is written as a named band per
# vocabulary term, and its sweeps talk about "the canonical order".
# --------------------------------------------------------------------------------
@dataclass(frozen=True)
class BandSet:
    """One band per vocabulary term (the shape the report's band table is written in).

    Attributes:
        material: Slack on ``material``, as a fraction of one plate's area.
        head_fill: Slack on ``head_fill``, as a fraction of the fill axis. The
            greedy counterpart of ``plate_fill``: the FIRST plate, not the least
            filled one.
        head_coverage: Slack on ``head_coverage``, as a fraction of the plate.
            The greedy counterpart of ``coverage``.
        plate_fill: Slack on ``plate_fill``, as a fraction of the fill axis.
        coverage: Slack on ``coverage``, as a fraction of the plate.
        fill_axis: Slack on ``fill_axis``, as a fraction of the fill axis.
        cross_axis: Slack on ``cross_axis``, as a fraction of the cross axis.
        ink_bbox: Slack on ``ink_bbox``, as a fraction of one plate's area.
        rotations: Slack on ``rotations``, in labels.
    """

    material: float = 0.0
    head_fill: float = 0.0
    head_coverage: float = 0.0
    plate_fill: float = 0.0
    coverage: float = 0.0
    fill_axis: float = 0.0
    cross_axis: float = 0.0
    ink_bbox: float = 0.0
    rotations: float = 0.0

    def for_term(self, term: PackingTerm) -> float:
        """The band this set declares for ``term``."""
        return float(getattr(self, term.value))

    def as_dict(self) -> Dict[str, float]:
        """JSON-ready form (vocabulary names)."""
        return {term.value: self.for_term(term) for term in PackingTerm}

    def as_map(self) -> Dict[PackingTerm, float]:
        """The bands keyed by term (what :class:`RankingPolicy` carries)."""
        return {term: self.for_term(term) for term in PackingTerm}


#: Every term exact -- the granularity the shipped ranking compares at.
LEGACY_BANDS = BandSet()

#: The measured shop defaults (``docs/packing-ranking-defaults.md``).
PROPOSED_BANDS = BandSet(**{term.value: DEFAULT_PACKING_BANDS[term] for term in PackingTerm})


@dataclass(frozen=True)
class RankingPolicy:
    """A packing ranking policy: the term order plus the per-term slack.

    Attributes:
        priority: The terms to rank by, most important first.
        bands: Slack per term; a difference inside one band is a tie. A
            :class:`BandSet` or a mapping keyed by term both work.
        name: Short label used in reports and on the command line; derived from
            the priority when it is not given.
    """

    priority: Tuple[PackingTerm, ...] = DEFAULT_PACKING_PRIORITY
    bands: Dict[PackingTerm, float] = field(default_factory=dict)
    name: str = ""

    def __post_init__(self) -> None:
        """Normalize the band container and derive a name when none was given."""
        bands = self.bands.as_map() if isinstance(self.bands, BandSet) else dict(self.bands)
        object.__setattr__(
            self,
            "bands",
            {
                (term if isinstance(term, PackingTerm) else PackingTerm(term)): float(band)
                for term, band in bands.items()
            },
        )
        if not self.name:
            object.__setattr__(self, "name", ",".join(term.value for term in self.priority))

    def as_dict(self) -> Dict[str, Any]:
        """JSON-ready form (vocabulary names)."""
        return {
            "name": self.name,
            "priority": [term.value for term in self.priority],
            "bands": {term.value: self.bands.get(term, 0.0) for term in self.priority},
        }

    def overrides(self) -> Dict[str, Any]:
        """The schema fields this policy writes, keyed by field name.

        Returns:
            ``packing_priority`` (a list of vocabulary names) plus every
            ``<term>_band`` value -- ready to merge into a raw job dict.
        """
        out: Dict[str, Any] = {"packing_priority": [term.value for term in self.priority]}
        for term, field_name in PACKING_BAND_FIELDS_BY_TERM.items():
            out[field_name] = float(self.bands.get(term, 0.0))
        return out


# The policies this harness names. The two LEGACY_* presets carry exact bands and
# reproduce the shipped ranking term-for-term, which is what the parity check
# measures; the rest are the measured defaults and the exploratory variants.
SHIPPED_POLICY = RankingPolicy(LEGACY_FILL_AXIS, exact_bands(), "shipped")
MINIMIZE_POLICY = RankingPolicy(LEGACY_MINIMIZE, exact_bands(), "minimize")
DEFAULT_POLICY = RankingPolicy(LEGACY_FILL_AXIS, default_bands(), "default")

#: The presets ``--check-equivalence`` measures: each must reproduce the
#: recorded baseline plate map exactly (bands 0.0 == the shipped granularity).
LEGACY_PRESETS: Dict[str, RankingPolicy] = {
    "fill_axis": SHIPPED_POLICY,
    "minimize": MINIMIZE_POLICY,
}

#: The policy with the shipped term order and the shipped bands (a no-op override
#: against the code defaults) -- the baseline a policy delta is measured against.
BASELINE_POLICY = SHIPPED_POLICY


def policy_by_name(name: str) -> RankingPolicy:
    """Look a policy up by name, falling back to an explicit term list.

    Args:
        name: A preset name (``shipped`` / ``minimize`` / ``default``) or a comma
            separated priority list (``coverage,fill_axis,cross_axis``).

    Returns:
        The policy it names, with the measured default bands (exact bands for the
        legacy presets).

    Raises:
        ValueError: An unknown preset name, or a term list with a bad term.
    """
    key = name.strip().lower()
    if key in LEGACY_PRESETS:
        return LEGACY_PRESETS[key]
    if key in {"default", "measured"}:
        return DEFAULT_POLICY
    return RankingPolicy(policy_from_names(key.split(",")), default_bands(), key)


def bands_from_env(overrides: Sequence[str]) -> Dict[PackingTerm, float]:
    """Parse ``term=band`` overrides (``--band coverage=0.05``).

    Args:
        overrides: ``term=value`` strings.

    Returns:
        The band per term for every term (unlisted terms keep band 0.0).

    Raises:
        ValueError: A malformed override, or an unknown term.
    """
    bands = exact_bands()
    known = {term.value: term for term in PackingTerm}
    for item in overrides:
        if "=" not in item:
            raise ValueError(f"--band expects term=band, got {item!r}")
        raw_term, _, raw_band = item.partition("=")
        key = raw_term.strip().lower()
        if key not in known:
            raise ValueError(
                f"unknown term {raw_term!r} in --band; known: {', '.join(term_names())}"
            )
        bands[known[key]] = float(raw_band)
    return bands


def policy_scope(job: ResolvedJob, policy: RankingPolicy) -> Iterator[ResolvedJob]:
    """Apply ``policy`` to a prepared job by writing the real schema fields.

    The fields cascade job -> plate exactly as a YAML job-level value would, and
    packing reads them off the plates, so every number measured inside this scope
    came out of the shipped ranking code with this policy in force.

    Args:
        job: A prepared job (mutated in place, then restored).
        policy: The policy to apply.

    Yields:
        The same job, with ``policy`` in force on every plate.
    """
    targets: List[Any] = [job.spec, *job.plates]
    saved: List[Dict[str, Any]] = []
    fields = policy.overrides()
    for target in targets:
        snapshot = {name: getattr(target, name, None) for name in fields}
        saved.append(snapshot)
        for name, value in fields.items():
            if hasattr(target, name):
                setattr(target, name, value)
    try:
        yield job
    finally:
        for target, snapshot in zip(targets, saved):
            for name, value in snapshot.items():
                setattr(target, name, value)


# --------------------------------------------------------------------------------

#: The vocabulary, under the short name the report's tables use.
Term = PackingTerm

#: The canonical order (the shipped term order).
CANONICAL: Tuple[PackingTerm, ...] = DEFAULT_PACKING_PRIORITY


# --------------------------------------------------------------------------------
# Arms: candidate plans the shipped ensemble never produces.
# --------------------------------------------------------------------------------


# --------------------------------------------------------------------------------
# Arms: candidate plans the shipped ensemble never produces.
# --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmsSpec:
    """Which exploratory selective-rotation arms to add to the ensemble.

    The shipped ensemble already adds the wide-label arms
    (:func:`plt_optimizer.generate.packing.layout._rotation_arms`). This spec adds
    the arms the sweep is still measuring on top of those: "rotate the n largest
    labels of the group", for each ``n``.

    Attributes:
        enabled: When False the ensemble stays exactly as shipped.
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


def _packing_policy(policy: RankingPolicy) -> PackingPolicy:
    """The harness policy as the policy object packing ranks by."""
    return PackingPolicy(priority=policy.priority, bands=dict(policy.bands))


def _arm_subsets(
    rectangles_with_rid: Sequence[Tuple[float, float, Any]],
    sizes: Sequence[int],
) -> List[Tuple[Any, ...]]:
    """Deterministic pre-transposed subsets: the n largest labels, for each n.

    Ranking is area descending then rect id ascending, so arm membership never
    depends on dictionary order. A subset that covers the whole group is skipped:
    that is the shipped all-rotated candidate, already in the ensemble.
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
    payload, so :func:`_plan_metrics_from_packer` measures the geometry correctly
    while its rotation count misses exactly the labels this arm swapped before the
    packer saw them.
    """
    metrics = _plan_metrics_from_packer(packer, transpose, pad)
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
            "plates": len(metrics.fill_ratios),
            "sheet_area": metrics.sheet_area,
            "fill_ratios": [round(ratio, 6) for ratio in metrics.fill_ratios],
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
    """Add the exploratory selective-rotation arms for a block.

    Wraps :func:`plt_optimizer.generate.packing.layout._pack_best`: the shipped
    sweep runs first (the incumbent, shipped arms included), then one shipped
    sweep per exploratory arm with that arm's labels pre-transposed, and an arm's
    plan replaces the incumbent only when the real ranking prefers it -- the same
    acceptance rule the shipped arms use, so what the sweep measures is what
    ships.

    Args:
        policy: The policy in force for the run (used for the arm log).
        arms: Which exploratory arms to run.

    Yields:
        ``None``.
    """
    base = _layout._pack_best
    rank_policy = _packing_policy(policy)

    def pack_best(
        rectangles_with_rid: List[Any],
        bin_specs: List[Tuple[float, float, str]],
        allow_rotation: bool = True,
        layout: Any = None,
        policy_rank: PackingPolicy = DEFAULT_PACKING_POLICY,
        label_spacing: float = 0.125,
    ) -> Any:
        incumbent = base(
            rectangles_with_rid,
            bin_specs,
            allow_rotation=allow_rotation,
            layout=layout,
            policy=policy_rank,
            label_spacing=label_spacing,
        )
        transpose = layout == _layout.LayoutMode.COLUMNS
        if (
            not arms.enabled
            or not allow_rotation
            or transpose
            or len(rectangles_with_rid) > arms.max_rects
        ):
            return incumbent

        pad = max(label_spacing, 0.0)
        best_packer = incumbent
        incumbent_metrics = _arm_metrics(incumbent, transpose, pad, ())
        best_key = _layout._plan_rank_key(incumbent_metrics, rank_policy)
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
                policy=policy_rank,
                label_spacing=label_spacing,
            )
            metrics = _arm_metrics(packer, transpose, pad, subset)
            key = _layout._plan_rank_key(metrics, rank_policy)
            _record(policy, f"rotate_top{len(subset)}", metrics, key)
            if key < best_key:
                best_packer, best_key = packer, key
        return best_packer

    _layout._pack_best = pack_best
    try:
        yield None
    finally:
        _layout._pack_best = base
