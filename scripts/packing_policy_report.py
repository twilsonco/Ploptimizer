#!/usr/bin/env python3
"""Packing-policy sweep: measure candidate ``packing_priority`` policies end to end.

Phase 1 of the packing-priority rework. For every job spec this runs the
production packing path once per candidate ranking policy (see
:mod:`packing_policy` for the vocabulary and the bands) and reports, per policy:

``plates``
    Non-empty plates the packing opened. A regression here is never acceptable.
``material``
    Sheets consumed (usable area + clearance strips), sq ft.
``envelope``
    Sum of per-plate ink envelopes, sq ft. What the head actually visits.
``cov%``
    Label area / sheet area.
``widest``
    Widest plate envelope, inches. The plate that decides the nesting width.
``sticker``
    How far the single most-outstanding label sticks past the rest of its
    plate, inches. The symptom that motivated this work: a 10x2 label lying
    crosswise at the right edge inflates an otherwise 12in plate to 18in.
``rot``
    Labels the packer turned 90 degrees.

Three axes are crossed:

* ``--policies`` — term orderings (the two shipped presets, ``rotations`` at
  every slot, and the proposed default).
* ``--bands`` — per-term comparison bands (``legacy``, ``proposed``, ``tight``,
  ``loose``, ``exact``).
* ``--arms`` — the selective-rotation ensemble widening, which is the only way
  a packing that turns exactly one label can win at all.

``--equivalence`` is the safety gate: the shim, run at each spec's own shipped
preset, must reproduce the shipped plate map exactly. Run that first.

Usage::

    python scripts/packing_policy_report.py --equivalence
    python scripts/packing_policy_report.py --policies all --bands proposed
    python scripts/packing_policy_report.py --arms --policies proposed
    python scripts/packing_policy_report.py --json /tmp/policy.json \
        --markdown docs/plans/packing-policy-report.md
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# Repo root (one level above scripts/) so the pipeline imports and the
# repo-root-relative defaults work from any cwd, then scripts/ for the
# packing_benchmark harness this report is built on.
REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT, REPO_ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import packing_benchmark as bench  # noqa: E402
import packing_policy as pp  # noqa: E402
import yaml  # noqa: E402

from plt_optimizer.generate.packing import layout as layout_mod  # noqa: E402
from plt_optimizer.generate.packing.layout import (  # noqa: E402
    PackedPlate,
    _PlanMetrics,
)
from plt_optimizer.generate.schema import (  # noqa: E402
    PlateFill,
    RotationPreference,  # noqa: E402
)
from plt_optimizer.generate.schema import PlateFill as PlateFillEnum  # noqa: E402

if TYPE_CHECKING:  # Imported for the annotation only; bench imports it lazily.
    from plt_optimizer.generate.job_prep import PreparedJob

SQUARE_INCHES_PER_SQUARE_FOOT = 144.0


# --------------------------------------------------------------------------- #
# Policy registry
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Candidate:
    """One named (ordering, bands) policy to measure."""

    name: str
    priority: Tuple[pp.Term, ...]
    bands: pp.BandSet
    note: str = ""

    def policy(self) -> pp.RankingPolicy:
        """Materialize the shim ranking policy for this candidate."""
        return pp.RankingPolicy(priority=self.priority, bands=self.bands)

    def as_dict(self) -> Dict[str, Any]:
        """Return the candidate as a JSON-friendly mapping."""
        return {
            "name": self.name,
            "priority": [term.value for term in self.priority],
            "bands": self.bands.as_dict(),
            "note": self.note,
        }


BAND_SETS: Dict[str, pp.BandSet] = {
    "legacy": pp.LEGACY_BANDS,
    "proposed": pp.PROPOSED_BANDS,
    "exact": pp.BandSet(
        material=0.0,
        plate_fill=0.0,
        coverage=0.0,
        fill_axis=0.0,
        cross_axis=0.0,
        ink_bbox=0.0,
        rotations=0.0,
    ),
    "tight": pp.BandSet(
        material=0.05,
        plate_fill=0.05,
        coverage=0.05,
        fill_axis=0.05,
        cross_axis=0.05,
        ink_bbox=0.05,
        rotations=1.0,
    ),
    "loose": pp.BandSet(
        material=0.20,
        plate_fill=0.20,
        coverage=0.20,
        fill_axis=0.20,
        cross_axis=0.20,
        ink_bbox=0.10,
        rotations=2.0,
    ),
    # Isolates the single relaxation the seer case needs (plate_fill 0.25, every
    # other term exact) so the sweep can price it on its own.
    "plate_fill_only": pp.BandSet(
        material=0.0,
        plate_fill=0.25,
        coverage=0.0,
        fill_axis=0.0,
        cross_axis=0.0,
        ink_bbox=0.0,
        rotations=0.0,
    ),
    # The proposed set minus the rotation/ink relaxations: bands on the fill
    # measures only, rotation stays a tiebreak.
    "fill_bands": pp.BandSet(
        material=0.0,
        plate_fill=0.25,
        coverage=0.10,
        fill_axis=0.10,
        cross_axis=0.10,
        ink_bbox=0.0,
        rotations=0.0,
    ),
    # The tolerance the seer plate-2 pair measurably needs: every fill term in
    # front of ink_bbox has to tie (plate_fill gap 0.20, coverage 0.104,
    # fill_axis 0.125, cross_axis 0.250). Docs: packing_priority_exploration.md.
    "fill_tolerant": pp.BandSet(
        material=0.0,
        plate_fill=0.25,
        coverage=0.15,
        fill_axis=0.15,
        cross_axis=0.30,
        ink_bbox=0.05,
        rotations=1.0,
    ),
}


def candidates(bands_name: str, selection: str) -> List[Candidate]:
    """Build the candidate list for one band set.

    Args:
        bands_name: Key of :data:`BAND_SETS`.
        selection: ``shipped`` (the two presets), ``proposed`` (the proposed
            default only), ``rot-slots`` (``rotations`` inserted at each slot),
            ``all`` (all of the above, deduplicated).

    Returns:
        Candidates in report order, names unique.

    Raises:
        ValueError: If a band set or selection name is unknown.
    """
    if bands_name not in BAND_SETS:
        raise ValueError(f"unknown band set {bands_name!r}; have {sorted(BAND_SETS)}")
    if selection not in {"shipped", "proposed", "rot-slots", "all"}:
        raise ValueError(
            f"unknown selection {selection!r}; choose shipped, proposed, rot-slots, all"
        )
    bands = BAND_SETS[bands_name]
    out: List[Candidate] = []

    def add(name: str, priority: Tuple[pp.Term, ...], note: str) -> None:
        out.append(Candidate(f"{name}@{bands_name}", priority, bands, note))

    add(
        "shipped_fill_axis",
        pp.LEGACY_FILL_AXIS,
        "shipped rotation_preference: fill_axis (canonical order)",
    )
    add(
        "shipped_minimize",
        pp.LEGACY_MINIMIZE,
        "shipped rotation_preference: minimize (rotations at slot 2)",
    )
    add("proposed", pp.LEGACY_FILL_AXIS, "canonical order, this band set")
    if selection in {"rot-slots", "all"}:
        for slot in range(1, len(pp.CANONICAL) + 1):
            rest = tuple(term for term in pp.CANONICAL if term is not pp.Term.ROTATIONS)
            priority = rest[: slot - 1] + (pp.Term.ROTATIONS,) + rest[slot - 1 :]
            add(f"rot_at{slot}", priority, f"rotations compared at slot {slot}")
    if selection in {"shipped", "all"}:
        head = tuple(term for term in pp.CANONICAL if term is not pp.Term.INK_BBOX)
        add(
            "bbox_above_fill",
            head[:2] + (pp.Term.INK_BBOX,) + head[2:],
            "ink envelope ranked above the per-plate fill vector",
        )
        add(
            "material_first_coverage",
            (
                pp.Term.MATERIAL,
                pp.Term.COVERAGE,
                pp.Term.PLATE_FILL,
                pp.Term.FILL_AXIS,
                pp.Term.CROSS_AXIS,
                pp.Term.INK_BBOX,
                pp.Term.ROTATIONS,
            ),
            "coverage ranked above the fill vector",
        )
    # Selection filter BEFORE the priority dedupe: "proposed" is the canonical
    # order, which is also "shipped_fill_axis", and deduping first would drop the
    # proposed row (they are the same priority, so the band set is the difference).
    if selection == "proposed":
        out = [candidate for candidate in out if candidate.name.startswith("proposed@")]
    if selection == "shipped":
        out = [candidate for candidate in out if candidate.name.startswith("shipped_")]

    seen: Dict[str, int] = {}
    unique: List[Candidate] = []
    for candidate in out:
        key = ",".join(term.value for term in candidate.priority)
        if seen.setdefault(key, len(unique)) != len(unique):
            continue
        unique.append(candidate)
    return unique


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PlanMetrics:
    """Job-level metrics of one packing, as reported."""

    plates: int
    material_sq_ft: float
    envelope_sq_ft: float
    used_sq_ft: float
    coverage_pct: float
    widest_in: float
    sticker_in: float
    rotations: int
    empty_plates: int
    labels: int


@dataclass(frozen=True)
class SpecResult:
    """One (spec, candidate, arms) measurement."""

    spec: str
    job: str
    candidate: str
    arms: bool
    metrics: PlanMetrics
    signature: Tuple[Tuple[Any, ...], ...]
    seconds: float
    plate_fill: str
    error: str = ""
    plates_detail: Tuple[str, ...] = ()


def describe_plates(plates: Sequence[PackedPlate]) -> Tuple[str, ...]:
    """Describe every plate and its label placements (``--dump-plates``).

    Labels are grouped by (id, size, rotation) with a count, so a repeat of one
    glyph line reads as one line.

    Args:
        plates: The produced plates.

    Returns:
        One header line per plate followed by its placement lines.
    """
    lines: List[str] = []
    for plate in plates:
        if not plate.labels:
            lines.append(f"{plate.plate_id}: empty")
            continue
        right = max(label.x + label.width for label in plate.labels)
        bottom = max(label.y + label.height for label in plate.labels)
        edges = sorted(label.x + label.width for label in plate.labels)
        sticker = edges[-1] - edges[-2] if len(edges) > 1 else 0.0
        rotated = sum(1 for label in plate.labels if label.rotated)
        lines.append(
            f"{plate.plate_id} {plate.width:.2f}x{plate.height:.2f} n={len(plate.labels)} "
            f"used {right:.2f}x{bottom:.2f} rot {rotated} sticker {sticker:.2f}"
        )
        grouped: Dict[Tuple[str, float, float, bool], int] = {}
        for label in plate.labels:
            key = (label.label_id, round(label.width, 2), round(label.height, 2), label.rotated)
            grouped[key] = grouped.get(key, 0) + 1
        for (label_id, width, height, was_rotated), count in sorted(grouped.items()):
            spots = sorted(
                (label.x, label.y)
                for label in plate.labels
                if label.label_id == label_id
                and round(label.width, 2) == width
                and label.rotated == was_rotated
            )
            first = f"({spots[0][0]:.2f}, {spots[0][1]:.2f})" if spots else ""
            lines.append(
                f"    {label_id} {width:.2f}x{height:.2f} "
                f"{'rot' if was_rotated else 'upright'} x{count} from {first}"
            )
    return tuple(lines)


def sticker_in(plates: Sequence[PackedPlate]) -> float:
    """Return how far one label sticks out past the rest of its plate, inches.

    For each plate, sort the labels' right edges and take the gap between the
    furthest and the second furthest: the width the plate loses to its single
    most-outstanding label. The job metric is the worst plate. 0.0 means the
    plate is rectangular to its right edge.
    """
    worst = 0.0
    for plate in plates:
        edges = sorted(label.x + label.width for label in plate.labels)
        if len(edges) < 2:
            continue
        worst = max(worst, edges[-1] - edges[-2])
    return worst


def plan_metrics(plates: Sequence[PackedPlate]) -> PlanMetrics:
    """Aggregate per-plate benchmark metrics into the reported job totals."""
    rows = [bench.measure_plate(plate) for plate in plates]
    sheets = sum(row.material_sq_in for row in rows)
    used = sum(row.used_sq_in for row in rows)
    envelope = sum(row.bbox_sq_in for row in rows)
    return PlanMetrics(
        plates=sum(1 for row in rows if row.count),
        material_sq_ft=sheets / SQUARE_INCHES_PER_SQUARE_FOOT,
        envelope_sq_ft=envelope / SQUARE_INCHES_PER_SQUARE_FOOT,
        used_sq_ft=used / SQUARE_INCHES_PER_SQUARE_FOOT,
        coverage_pct=used / sheets * 100.0 if sheets else 0.0,
        widest_in=max((row.bbox_w_in for row in rows), default=0.0),
        sticker_in=sticker_in(plates),
        rotations=sum(row.rotated for row in rows),
        empty_plates=sum(1 for row in rows if row.is_empty),
        labels=sum(row.count for row in rows),
    )


def plate_signature(plates: Sequence[PackedPlate]) -> Tuple[Tuple[Any, ...], ...]:
    """Identify a packing exactly: every plate, every label, every slot.

    Used by the equivalence gate, so it must change for any change in plate
    count, plate size, label placement, orientation or plate membership.
    """
    return tuple(
        (
            plate.plate_id,
            round(plate.width, 9),
            round(plate.height, 9),
            tuple(
                (
                    label.label_id,
                    round(label.x, 9),
                    round(label.y, 9),
                    round(label.width, 9),
                    round(label.height, 9),
                    bool(label.rotated),
                )
                for label in plate.labels
            ),
        )
        for plate in plates
    )


def spec_preset(spec_path: Path) -> Tuple[str, str]:
    """Read the spec's own shipped preset (``rotation_preference``, ``plate_fill``)."""
    raw = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    if isinstance(raw.get("jobs"), list):
        raw = raw["jobs"][0]
    return (
        str(raw.get("rotation_preference", RotationPreference.FILL_AXIS.value)),
        str(raw.get("plate_fill", PlateFillEnum.PLATE_MAJOR.value)),
    )


def policy_for_preset(rotation_preference: str) -> Tuple[pp.Term, ...]:
    """Map a shipped ``rotation_preference`` onto its shim ordering."""
    if rotation_preference == RotationPreference.MINIMIZE.value:
        return pp.LEGACY_MINIMIZE
    return pp.LEGACY_FILL_AXIS


# --------------------------------------------------------------------------- #
# Runners
# --------------------------------------------------------------------------- #


def run_candidate(
    prepared: PreparedJob,
    spec_path: Path,
    candidate: Candidate,
    *,
    arms: pp.ArmsSpec,
    plate_fill_override: Optional[str] = None,
    dump_plates: bool = False,
) -> SpecResult:
    """Pack one prepared spec under one policy and measure it.

    Args:
        prepared: The prepared job (parsed, expanded, resolved).
        spec_path: The spec file, for the report row and its shipped preset.
        candidate: The ordering/bands to rank with.
        arms: Selective-rotation ensemble spec (``enabled=False`` = shipped).
        arms: Selective-rotation ensemble spec (``enabled=False`` = shipped).
        plate_fill_override: ``global`` forces the historical whole-layout
            ranking; ``None`` keeps the spec's own value.
        dump_plates: Keep the per-plate placement detail for printing.

    Returns:
        The measurement; ``error`` is set (metrics zeroed) if packing raised.
    """
    policy = candidate.policy()
    name = spec_path.name
    fill_mode = plate_fill_override or spec_preset(spec_path)[1]
    start = time.perf_counter()
    try:
        with pp.policy_scope(policy), pp.arms_scope(policy, arms), pp.arm_logging(arms.enabled):
            if plate_fill_override == PlateFillEnum.GLOBAL.value:
                with force_plate_fill(PlateFill.GLOBAL):
                    plates = bench.pack(prepared, None)
            else:
                plates = bench.pack(prepared, None)
    except Exception as exc:  # A spec that cannot pack is a row, not a crash.
        return SpecResult(
            spec=name,
            job=prepared.name,
            candidate=candidate.name,
            arms=arms.enabled,
            metrics=PlanMetrics(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0),
            signature=(),
            seconds=time.perf_counter() - start,
            plate_fill=fill_mode,
            error=f"{type(exc).__name__}: {exc}",
        )
    return SpecResult(
        spec=name,
        job=prepared.name,
        candidate=candidate.name,
        arms=arms.enabled,
        metrics=plan_metrics(plates),
        signature=plate_signature(plates),
        seconds=time.perf_counter() - start,
        plate_fill=fill_mode,
        plates_detail=describe_plates(plates) if dump_plates else (),
    )


@contextmanager
def force_plate_fill(mode: PlateFill) -> Iterator[None]:
    """Force ``plate_fill`` for every group in the block.

    ``layout`` reads the plate fill from the plate specs via
    :func:`plt_optimizer.generate.packing.layout._group_plate_fill`, so the
    whole-layout (historical) ranking is measured by overriding that resolver.

    Args:
        mode: The plate-fill mode to force.

    Yields:
        ``None``.
    """
    saved = layout_mod._group_plate_fill

    def resolver(plates: Any, fallback: Any) -> PlateFill:
        del plates, fallback
        return mode

    layout_mod._group_plate_fill = resolver
    try:
        yield None
    finally:
        layout_mod._group_plate_fill = saved


def measure_spec(
    spec_path: Path,
    candidate_list: Sequence[Candidate],
    *,
    arms: pp.ArmsSpec,
    plate_fill_override: Optional[str],
    config_path: Path,
    tools_path: Path,
    equivalence: bool,
    overrides: Sequence[str] = (),
    dump_plates: bool = False,
) -> List[SpecResult]:
    """Measure one spec: shipped baseline, then each candidate.

    Args:
        spec_path: The job spec to pack.
        candidate_list: Policies to rank with (skipped in equivalence mode).
        arms: Selective-rotation ensemble spec.
        plate_fill_override: ``global`` forces the historical ranking.
        config_path: Shop config for the unbounded default plate size.
        tools_path: Cutter inventory for the compression cutter downsize.
        equivalence: Run the shipped baseline and the shim at the spec's own
            preset, and report whether the plate maps match.

    Returns:
        Result rows (baseline first).
    """
    results: List[SpecResult] = []
    try:
        prepared = bench.prepare(
            spec_path, overrides, config_path=config_path, tools_path=tools_path
        )
    except Exception as exc:  # Unparseable / unsupported specs are rows too.
        return [
            SpecResult(
                spec=spec_path.name,
                job="",
                candidate="baseline",
                arms=False,
                metrics=PlanMetrics(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0),
                signature=(),
                seconds=0.0,
                plate_fill=plate_fill_override or "n/a",
                error=f"prepare failed: {type(exc).__name__}: {exc}",
            )
        ]

    sentinel = Candidate("baseline", pp.LEGACY_FILL_AXIS, pp.LEGACY_BANDS, "shipped code")
    start = time.perf_counter()
    try:
        plates = bench.pack(prepared, None)
        baseline = SpecResult(
            spec=spec_path.name,
            job=prepared.name,
            candidate=sentinel.name,
            arms=False,
            metrics=plan_metrics(plates),
            signature=plate_signature(plates),
            seconds=time.perf_counter() - start,
            plate_fill=plate_fill_override or spec_preset(spec_path)[1],
        )
    except Exception as exc:
        return [
            SpecResult(
                spec=spec_path.name,
                job=prepared.name,
                candidate=sentinel.name,
                arms=False,
                metrics=PlanMetrics(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0),
                signature=(),
                seconds=time.perf_counter() - start,
                plate_fill=plate_fill_override or spec_preset(spec_path)[1],
                error=f"pack failed: {type(exc).__name__}: {exc}",
            )
        ]
    results.append(baseline)

    if equivalence:
        preference = spec_preset(spec_path)[0]
        shim = run_candidate(
            prepared,
            spec_path,
            Candidate(
                "shim_at_spec_preset",
                policy_for_preset(preference),
                pp.LEGACY_BANDS,
                f"shim ranking for rotation_preference: {preference}",
            ),
            arms=pp.ArmsSpec(enabled=False),
            plate_fill_override=plate_fill_override,
        )
        shim_metrics = shim.metrics
        results.append(
            SpecResult(
                spec=shim.spec,
                job=shim.job,
                candidate="shim_at_spec_preset",
                arms=False,
                metrics=shim_metrics,
                signature=shim.signature,
                seconds=shim.seconds,
                plate_fill=shim.plate_fill,
                error="" if shim.signature == baseline.signature else "PLATE MAP DIFFERS",
            )
        )
        return results

    for candidate in candidate_list:
        pp.reset_arm_log()
        results.append(
            run_candidate(
                prepared,
                spec_path,
                candidate,
                arms=arms,
                plate_fill_override=plate_fill_override,
                dump_plates=dump_plates,
            )
        )
    return results


def measure_spec_job(
    job: Tuple[
        Path,
        Sequence[Candidate],
        pp.ArmsSpec,
        Optional[str],
        Path,
        Path,
        bool,
        bool,
        Sequence[str],
        bool,
    ],
) -> Tuple[List[SpecResult], List[Dict[str, Any]]]:
    """Pack one spec through every candidate (the process-pool entry point).

    Args:
        job: ``(spec path, candidates, arms spec, plate-fill override, config
            path, tools path, equivalence, quiet)``.

    Returns:
        The spec's result rows plus the arm plans the shim measured (tagged
        with the spec name), so the ensemble histogram survives the process
        boundary.
    """
    (
        spec_path,
        candidate_list,
        arms,
        plate_fill_override,
        config_path,
        tools_path,
        equivalence,
        quiet,
        overrides,
        dump_plates,
    ) = job
    # Spawned workers start with logging enabled, and the pipeline logs a
    # WARNING per compressed line / collision retry (tens of thousands).
    if quiet:
        bench.quiet_logging()
    pp.reset_arm_log()
    rows = measure_spec(
        spec_path,
        candidate_list,
        arms=arms,
        plate_fill_override=plate_fill_override,
        config_path=config_path,
        tools_path=tools_path,
        equivalence=equivalence,
        overrides=overrides,
        dump_plates=dump_plates,
    )
    arm_plans = list(pp.ARM_LOG)
    for entry in arm_plans:
        entry["spec"] = spec_path.name
    return rows, arm_plans


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #


def row_dict(result: SpecResult) -> Dict[str, Any]:
    """One result row as a JSON-friendly mapping."""
    data: Dict[str, Any] = {
        "spec": result.spec,
        "job": result.job,
        "policy": result.candidate,
        "arms": result.arms,
        "plate_fill": result.plate_fill,
        "seconds": round(result.seconds, 3),
        "error": result.error,
        "matches_baseline": None,
        **asdict(result.metrics),
    }
    return data


def aggregate(rows: Sequence[SpecResult]) -> Dict[str, Any]:
    """Totals per policy, plus the regression counts against the baseline."""
    baseline: Dict[str, SpecResult] = {row.spec: row for row in rows if row.candidate == "baseline"}
    out: Dict[str, Any] = {}
    for row in rows:
        if row.candidate == "baseline":
            continue
        bucket = out.setdefault(
            row.candidate,
            {
                "specs": 0,
                "plates": 0,
                "material_sq_ft": 0.0,
                "envelope_sq_ft": 0.0,
                "rotations": 0,
                "sticker_in": 0.0,
                "plate_worse": 0,
                "material_worse": 0,
                "envelope_worse_sq_ft": 0.0,
                "errors": 0,
                "seconds": 0.0,
            },
        )
        bucket["specs"] += 1
        bucket["plates"] += row.metrics.plates
        bucket["material_sq_ft"] += row.metrics.material_sq_ft
        bucket["envelope_sq_ft"] += row.metrics.envelope_sq_ft
        bucket["rotations"] += row.metrics.rotations
        bucket["sticker_in"] += row.metrics.sticker_in
        bucket["seconds"] += row.seconds
        base = baseline.get(row.spec)
        if base is not None and not base.error and not row.error:
            if row.metrics.plates > base.metrics.plates:
                bucket["plate_worse"] += 1
            if row.metrics.material_sq_ft > base.metrics.material_sq_ft + 1e-6:
                bucket["material_worse"] += 1
            bucket["envelope_worse_sq_ft"] += max(
                0.0, row.metrics.envelope_sq_ft - base.metrics.envelope_sq_ft
            )
        if row.error:
            bucket["errors"] += 1
    for bucket in out.values():
        for key in ("material_sq_ft", "envelope_sq_ft", "sticker_in", "envelope_worse_sq_ft"):
            bucket[key] = round(float(bucket[key]), 4)
        bucket["seconds"] = round(float(bucket["seconds"]), 2)
    return out


def markdown_report(
    rows: Sequence[SpecResult],
    *,
    arms: pp.ArmsSpec,
    plate_fill_override: Optional[str],
    equivalence: bool,
    arm_log: Sequence[Dict[str, Any]] = (),
    ensemble_spec: Optional[str] = None,
) -> str:
    """Render the sweep as a markdown report."""
    lines: List[str] = ["# Packing policy sweep", ""]
    lines.append(f"- plate_fill override: `{plate_fill_override or 'spec (plate_major)'}`")
    lines.append(f"- arms: `{arms.as_dict()}`")
    lines.append("")

    if equivalence:
        lines += [
            "## Equivalence gate (shim ranking vs shipped ranking)",
            "",
            "| spec | preset | baseline plates | shim plates | plate map |",
            "|---|---|---|---|---|",
        ]
        for row in rows:
            if row.candidate != "shim_at_spec_preset":
                continue
            base = next(
                item for item in rows if item.spec == row.spec and item.candidate == "baseline"
            )
            verdict = "IDENTICAL" if not row.error else f"**{row.error}**"
            lines.append(
                f"| {row.spec} | {row.plate_fill} | {base.metrics.plates} | "
                f"{row.metrics.plates} | {verdict} |"
            )
        failures = [row for row in rows if row.candidate == "shim_at_spec_preset" and row.error]
        lines += ["", f"Failures: {len(failures)} of {len(rows) // 2} specs.", ""]
        return "\n".join(lines)

    lines += [
        "## Per spec",
        "",
        "| spec | policy | plates | material ft2 | envelope ft2 | cov% | widest in |"
        " sticker in | rot | s |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        metric = row.metrics
        if row.error:
            lines.append(f"| {row.spec} | {row.candidate} | error | {row.error} |")
            continue
        lines.append(
            f"| {row.spec} | {row.candidate} | {metric.plates} | {metric.material_sq_ft:.3f} |"
            f" {metric.envelope_sq_ft:.3f} | {metric.coverage_pct:.1f} | {metric.widest_in:.2f} |"
            f" {metric.sticker_in:.2f} | {metric.rotations} | {row.seconds:.2f} |"
        )

    lines += [
        "",
        "## Per policy (all specs)",
        "",
        "| policy | specs | plates | material ft2 | envelope ft2 | rotations | sticker in |"
        " plate-worse | material-worse | envelope worse ft2 | s |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, bucket in sorted(
        aggregate(rows).items(),
        key=lambda item: (item[1]["plate_worse"], item[1]["material_sq_ft"]),
    ):
        lines.append(
            f"| {name} | {bucket['specs']} | {bucket['plates']} | {bucket['material_sq_ft']:.3f} |"
            f" {bucket['envelope_sq_ft']:.3f} | {bucket['rotations']} | {bucket['sticker_in']:.2f} |"
            f" {bucket['plate_worse']} | {bucket['material_worse']} |"
            f" {bucket['envelope_worse_sq_ft']:.3f} | {bucket['seconds']:.1f} |"
        )
    lines.append("")
    lines += _ensemble_sections(arm_log, ensemble_spec)
    return "\n".join(lines)


def _ensemble_sections(
    arm_log: Sequence[Dict[str, Any]],
    ensemble_spec: Optional[str],
) -> List[str]:
    """Reachability of low-rotation plans in the widened ensemble.

    ``shipped`` rows are the best plan the shipped 22-candidate ensemble found
    for a group; ``rotate_topN`` rows are plans from the selective-rotation
    arms. Comparing the two answers whether a tidy packing was vetoed by the
    ranking (the arms found it, the policy rejected it) or simply never existed
    in the shipped ensemble.
    """
    if not arm_log:
        return []
    by_policy: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for entry in arm_log:
        by_policy.setdefault(entry["policy"], {}).setdefault(entry["spec"], []).append(entry)

    lines: List[str] = [
        "## Ensemble reachability",
        "",
        "Per policy: of the plans each spec's packers produced, how many sit at",
        "the spec's best plate count, and how many of those are rotation-free.",
        "",
        "| policy | specs | plans at best plates | specs with a rotation-free best plan"
        " | sum of min rotations | plans total |",
        "|---|---|---|---|---|---|",
    ]
    for policy_name in sorted(by_policy):
        specs = by_policy[policy_name]
        plans_at_best = 0
        zero_specs = 0
        min_rotations = 0
        for entries in specs.values():
            best = min(entry["plates"] for entry in entries)
            at_best = [entry for entry in entries if entry["plates"] == best]
            plans_at_best += len(at_best)
            lowest = min(entry["rotations"] for entry in at_best)
            min_rotations += lowest
            if lowest == 0:
                zero_specs += 1
        lines.append(
            f"| {policy_name} | {len(specs)} | {plans_at_best} | {zero_specs} |"
            f" {min_rotations} | {sum(len(v) for v in specs.values())} |"
        )
    lines.append("")

    if ensemble_spec:
        matched = [
            entry
            for entry in arm_log
            if ensemble_spec.lower() in str(entry.get("spec", "")).lower()
        ]
        lines += [
            f"## Ensemble plans for specs matching `{ensemble_spec}`",
            "",
            "One row per group pack: `shipped` is the shipped ensemble's winner,",
            "`rotate_topN` pre-transposed the N largest labels of that group.",
            "",
            "| spec | policy | arm | plates | fill bands | coverage | fill axis | cross |"
            " bbox in2 | rot |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for entry in sorted(matched, key=lambda item: (item["policy"], item["spec"], item["arm"])):
            coverage = ",".join(f"{area:.3f}" for area in entry["area_fills"])
            lines.append(
                f"| {entry['spec']} | {entry['policy']} | {entry['arm']} | {entry['plates']} |"
                f" {entry['fill_bands']} | {coverage} | {entry['fill_axis']:.3f} |"
                f" {entry['cross_axis']:.3f} | {entry['bbox_area']:.1f} | {entry['rotations']} |"
            )
        lines.append("")
    return lines


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def band_probe() -> int:
    """Which band relaxations make the upright plan win the seer plate-2 pair?

    Grid-searches the per-term bands on the pair from :func:`self_test` (equal
    plates, equal material, plate 1 full in both) and reports how many combos
    pick the narrow upright packing, plus the single-knob changes that are
    sufficient on their own. Design input for the shipped default band set — the
    sweep measures what those relaxations cost across the shop's real jobs.

    Returns:
        Zero (informational).
    """
    grid = {
        "plate_fill": (0.1, 0.15, 0.2, 0.25, 0.3),
        "coverage": (0.0, 0.05, 0.1, 0.15, 0.2),
        "fill_axis": (0.1, 0.15, 0.2, 0.25, 0.3),
        "cross_axis": (0.1, 0.15, 0.2, 0.25, 0.3),
        "ink_bbox": (0.0, 0.02, 0.05, 0.1),
        "rotations": (0.0, 1.0, 2.0),
    }
    narrow = _PlanMetrics(
        sheet_area=576.0,
        fill_bands=(10, 7),
        fill_axis=0.6667,
        cross_axis=1.0,
        area_fills=(1.0, 0.4271),
        bbox_area=430.0,
        rotations=0,
    )
    wide = _PlanMetrics(
        sheet_area=576.0,
        fill_bands=(10, 9),
        fill_axis=0.8889,
        cross_axis=1.0,
        area_fills=(0.974, 0.4531),
        bbox_area=520.0,
        rotations=133,
    )
    base = pp.BandSet()
    keys = list(grid)

    def picks_narrow(bands: pp.BandSet) -> bool:
        policy = pp.RankingPolicy(pp.LEGACY_FILL_AXIS, bands)
        return policy.key(narrow, reference=wide) < policy.key(wide, reference=wide)

    combos = 0
    wins = 0
    for values in itertools.product(*(grid[key] for key in keys)):
        bands = pp.BandSet(**dict(zip(keys, values)))
        combos += 1
        wins += int(picks_narrow(bands))
    print(f"upright plan wins {wins} of {combos} band combinations")

    print("\nsingle-knob relaxations from the shipped bands that flip it:")
    for key in keys:
        flips = [
            value
            for value in grid[key]
            if picks_narrow(pp.BandSet(**{**base.as_dict(), key: value}))
        ]
        print(f"  {key}_band: {flips if flips else 'none of ' + str(grid[key])}")

    print("\nminimum two-knob combinations (shipped bands elsewhere):")
    found = []
    for first, second in itertools.combinations(keys, 2):
        for value_a in grid[first]:
            for value_b in grid[second]:
                bands = pp.BandSet(**{**base.as_dict(), first: value_a, second: value_b})
                if picks_narrow(bands):
                    found.append((first, value_a, second, value_b))
    for entry in found[:12]:
        print(f"  {entry[0]}={entry[1]}, {entry[2]}={entry[3]}")
    print(f"  ({len(found)} two-knob combinations flip it)")
    return 0


def self_test(verbose: bool = False) -> int:
    """Check the shim's ranking against the shipped ranking on synthetic plans.

    Generates random :class:`_PlanMetrics` pairs and asserts that the shim at
    the legacy bands reproduces the shipped comparison for both shipped
    rotation preferences, then checks that the proposed bands let a narrower
    rotation-free plan overtake a wider rotated one.

    Args:
        verbose: Print the pair count.

    Returns:
        Number of mismatches (0 = the shim is a faithful shim).
    """
    import itertools
    import random

    from plt_optimizer.generate.packing.layout import _plate_fill_rank_key

    rng = random.Random(20261206)

    def random_plan(plates: int) -> _PlanMetrics:
        return _PlanMetrics(
            sheet_area=plates * rng.choice([128.0, 192.0, 256.0, 320.0]),
            fill_bands=tuple(rng.randint(2, 10) for _ in range(plates)),
            fill_axis=round(rng.uniform(0.15, 1.0), 4),
            cross_axis=round(rng.uniform(0.15, 1.0), 4),
            area_fills=tuple(round(rng.uniform(0.15, 1.0), 6) for _ in range(plates)),
            bbox_area=round(rng.uniform(60.0, 500.0), 4),
            rotations=rng.randint(0, 250),
        )

    plans = [random_plan(rng.randint(1, 4)) for _ in range(200)]
    mismatches = 0
    pairs = 0
    for preference in (RotationPreference.FILL_AXIS, RotationPreference.MINIMIZE):
        policy = pp.RankingPolicy(policy_for_preset(preference.value), pp.LEGACY_BANDS)
        for left, right in itertools.combinations(plans, 2):
            pairs += 1
            shipped = _plate_fill_rank_key(left, preference) > _plate_fill_rank_key(
                right, preference
            )
            shimmed = policy.key(left, reference=left) > policy.key(right, reference=left)
            if shipped != shimmed:
                mismatches += 1
                if verbose:
                    print(f"MISMATCH {preference}\n  {left}\n  {right}")
    print(f"shim vs shipped: {mismatches} mismatch(es) over {pairs} plan pairs")

    # The measured case (plate 2 of examples/job_specs/2026-10-29 seer 1811.yaml,
    # 18x16 plates, fill axis = width): an upright packing that uses 12in of
    # plate 2's width and a rotated packing that uses 16in of it. Same plate
    # count, same material, plate 1 full in both; the rotated plan fills plate 2
    # harder and covers marginally more of it, and today it wins. Legacy bands
    # must reproduce that, the proposed bands must pick the upright plan.
    narrow = _PlanMetrics(
        sheet_area=576.0,
        fill_bands=(10, 7),
        fill_axis=0.6667,
        cross_axis=1.0,
        area_fills=(1.0, 0.4271),
        bbox_area=430.0,
        rotations=0,
    )
    wide = _PlanMetrics(
        sheet_area=576.0,
        fill_bands=(10, 9),
        fill_axis=0.8889,
        cross_axis=1.0,
        area_fills=(0.974, 0.4531),
        bbox_area=520.0,
        rotations=133,
    )
    legacy = pp.RankingPolicy(pp.LEGACY_FILL_AXIS, pp.LEGACY_BANDS)
    proposed = pp.RankingPolicy(pp.LEGACY_FILL_AXIS, pp.PROPOSED_BANDS)
    legacy_picks_wide = legacy.key(wide, reference=wide) < legacy.key(narrow, reference=wide)
    proposed_picks_narrow = proposed.key(narrow, reference=wide) < proposed.key(
        wide, reference=wide
    )
    print(f"legacy bands pick the wide rotated plan: {legacy_picks_wide}")
    print(f"proposed bands pick the narrow upright plan: {proposed_picks_narrow}")
    if not (legacy_picks_wide and proposed_picks_narrow):
        mismatches += 1
    return mismatches


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the sweep.

    Args:
        argv: Argument overrides (defaults to ``sys.argv``).

    Returns:
        Process exit code (1 when the equivalence gate fails).
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", type=Path, help="Spec files or directories")
    parser.add_argument(
        "--specs",
        type=Path,
        default=REPO_ROOT / "examples" / "job_specs",
        help="Directory of specs (default: examples/job_specs)",
    )
    parser.add_argument(
        "--policies", default="all", choices=("shipped", "proposed", "rot-slots", "all")
    )
    parser.add_argument(
        "--bands",
        default="legacy",
        help=f"Comma list of band sets: {','.join(BAND_SETS)}",
    )
    parser.add_argument(
        "--band-override",
        action="append",
        default=[],
        metavar="TERM=VALUE",
        help="Override one band, e.g. coverage=0.1 (repeatable)",
    )
    parser.add_argument(
        "--set",
        dest="set_overrides",
        action="append",
        default=[],
        metavar="KEY.PATH=VALUE",
        help="Spec override applied before packing, repeatable "
        "(e.g. --set job.rotation_preference=fill_axis)",
    )
    parser.add_argument(
        "--dump-plates",
        action="store_true",
        help="Print every plate's geometry and label placements for each policy",
    )
    parser.add_argument("--arms", action="store_true", help="Enable selective-rotation arms")
    parser.add_argument(
        "--arm-sizes",
        default="1,2,3,5",
        help="Comma list of arm sizes (labels pre-transposed per arm)",
    )
    parser.add_argument(
        "--plate-fill",
        default=None,
        choices=("global",),
        help="Force the historical whole-layout ranking for every group",
    )
    parser.add_argument(
        "--equivalence",
        action="store_true",
        help="Only check that the shim reproduces the shipped plate map",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Substring: keep only specs whose filename contains it",
    )
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=None,
        help="Append one JSON row per spec as it completes (kill-safe progress)",
    )
    parser.add_argument("--jobs", type=int, default=0, help="Limit the number of specs")
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Specs to pack in parallel (each packs every policy serially)",
    )
    parser.add_argument("--json", type=Path, default=None, help="Write machine-readable rows")
    parser.add_argument("--markdown", type=Path, default=None, help="Write the markdown report")
    parser.add_argument(
        "--ensemble-spec",
        default=None,
        help="Substring: dump every ensemble plan measured for the matching specs",
    )
    parser.add_argument(
        "--band-probe",
        action="store_true",
        help="Grid-search the bands that fix the seer plate-2 pair, then exit",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Check the shim against the shipped ranking on synthetic plans and exit",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.band_probe:
        return band_probe()

    if args.self_test:
        return 1 if self_test(verbose=args.verbose) else 0

    if not args.verbose:
        bench.quiet_logging()

    band_names = [name.strip() for name in args.bands.split(",") if name.strip()]
    for name in band_names:
        if name not in BAND_SETS:
            parser.error(f"unknown band set {name!r}; have {sorted(BAND_SETS)}")

    overrides: Dict[str, float] = {}
    for item in args.band_override:
        for pair in item.split(","):
            pair = pair.strip()
            if not pair:
                continue
            name, _, value = pair.partition("=")
            if name not in {term.value for term in pp.Term} or not value:
                parser.error(f"--band-override expects TERM=VALUE, got {pair!r}")
            overrides[name] = float(value)

    arms = pp.ArmsSpec(
        enabled=args.arms,
        sizes=tuple(int(size) for size in args.arm_sizes.split(",") if size.strip()),
    )
    candidate_list: List[Candidate] = []
    if not args.equivalence:
        for band_name in band_names:
            candidate_list.extend(candidates(band_name, args.policies))
        if overrides:
            candidate_list = [
                Candidate(
                    f"{candidate.name.replace('@' + band_name, '')}@ovr",
                    candidate.priority,
                    pp.BandSet(**{**candidate.bands.as_dict(), **overrides}),
                    candidate.note,
                )
                for candidate in candidate_list
                for band_name in band_names
            ]
        seen_names: Dict[str, int] = {}
        unique_candidates: List[Candidate] = []
        for candidate in candidate_list:
            if candidate.name in seen_names:
                continue
            seen_names[candidate.name] = 1
            unique_candidates.append(candidate)
        candidate_list = unique_candidates

    specs = bench.collect_specs(args.paths or [args.specs])
    if args.only:
        specs = [spec for spec in specs if args.only in spec.name]
    if args.jobs:
        specs = specs[: args.jobs]
    print(
        f"{len(specs)} specs, {len(candidate_list) or 'equivalence'} policies, arms={arms.enabled}"
    )

    jobs = [
        (
            spec_path,
            candidate_list,
            arms,
            args.plate_fill,
            bench.REPO_ROOT / "job-config.json",
            bench.REPO_ROOT / "tools.json",
            args.equivalence,
            not args.verbose,
            tuple(args.set_overrides),
            args.dump_plates,
        )
        for spec_path in specs
    ]

    rows: List[SpecResult] = []
    arm_log: List[Dict[str, Any]] = []
    # Incremental sink: one JSON line per spec as it completes, so a long sweep
    # is analysable (and resumable) even if it is interrupted.
    jsonl_path = Path(args.jsonl) if args.jsonl else None
    if jsonl_path is not None:
        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        jsonl_path.write_text("", encoding="utf-8")
    workers = max(1, args.workers)
    completed: Iterable[Tuple[List[SpecResult], List[Dict[str, Any]]]]
    if workers == 1:
        completed = (measure_spec_job(job) for job in jobs)
    else:
        import multiprocessing

        context = multiprocessing.get_context("spawn")
        completed = context.Pool(workers).imap_unordered(measure_spec_job, jobs)
    for index, (results, arms_measured) in enumerate(completed, start=1):
        rows.extend(results)
        arm_log.extend(arms_measured)
        baseline = results[0]
        suffix = f" ({baseline.error})" if baseline.error else ""
        print(
            f"[{index}/{len(specs)}] {baseline.spec}: "
            f"{len(results)} runs, baseline {baseline.metrics.plates} plates{suffix}",
            flush=True,
        )
        if jsonl_path is not None:
            with jsonl_path.open("a", encoding="utf-8") as handle:
                for row in results:
                    handle.write(json.dumps(row_dict(row)) + "\n")
                    handle.flush()
    rows.sort(key=lambda row: (row.spec, row.candidate == "baseline", row.candidate))

    if args.dump_plates:
        for row in rows:
            print(f"\n### {row.spec} — {row.candidate} (arms={row.arms})")
            for line in row.plates_detail:
                print(line)

    report = markdown_report(
        rows,
        arms=arms,
        plate_fill_override=args.plate_fill,
        equivalence=args.equivalence,
        arm_log=arm_log,
        ensemble_spec=args.ensemble_spec,
    )
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(report, encoding="utf-8")
        print(f"wrote {args.markdown}")
    if args.json:
        payload = {
            "arms": arms.as_dict(),
            "plate_fill_override": args.plate_fill,
            "policies": [candidate.as_dict() for candidate in candidate_list],
            "rows": [row_dict(row) for row in rows],
            "aggregate": aggregate(rows),
            "arm_log": arm_log,
        }
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"wrote {args.json}")

    if not args.verbose:
        print(report)

    if args.equivalence:
        failures = [row for row in rows if row.candidate == "shim_at_spec_preset" and row.error]
        print(f"equivalence: {len(failures)} failure(s)")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
