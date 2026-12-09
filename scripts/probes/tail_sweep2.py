"""Sweep every job spec: does a 1-2 label forced rotation outrank the plan?

TASK AS OF THIS FILE: measure the degree of freedom the shipped rotation arms do
not cover -- rotating an ARBITRARY small set of labels on the most wasteful
plate, instead of a whole-group prefix of the area-sorted order. The shipped
ensemble pre-rotates the N largest labels of a pack group, so "rotate just the
2x10" is not a candidate it can generate.

Two probe generations were void before this one, and this file exists to avoid
repeating their mistakes (see docs/probes/packing-rotation-arms.md section 7):

* subsets must be enumerated the way the rotation ARM does -- ``allow_rotation``
  **False** plus a pre-rotated id set. With free rotation on,
  :func:`_transpose_entries` transposes every rect and a pre-rotated id comes
  back upright, so the search is a provable no-op.
* the candidate must be ranked on the SAME metric basis as the incumbent: the
  whole job's sheet area and the whole job's plate-major coverage vector, with
  the tail plate's own entries replaced. Measuring one plate and comparing it to
  a whole-job reference makes ``material`` and ``coverage`` decide everything.
* only the tail plate's OWN labels get repacked into that plate's bin; feeding
  the whole pool in is what produced the bogus ``LayoutFitError`` cluster.

Usage: .venv/bin/python scripts/probes/tail_sweep2.py [glob ...]

Raw records land in the gitignored .probe/tail_sweep_corpus.json; copy that to
docs/probes/results/tail_pairs_corpus.json when the sweep becomes evidence (the
roll-up in tail_pairs_summary.py reads the docs/probes/results/ copy).
"""

from __future__ import annotations

import dataclasses
import importlib.util
import itertools
import os
import signal
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]
JOB_SPECS = REPO / "examples/job_specs"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

_spec = importlib.util.spec_from_file_location("packing_benchmark", REPO / "scripts/packing_benchmark.py")
assert _spec is not None and _spec.loader is not None
bench = importlib.util.module_from_spec(_spec)
sys.modules["packing_benchmark"] = bench
_spec.loader.exec_module(bench)

import packing_policy as policy_mod  # noqa: E402  (sibling script, on sys.path)
from plt_optimizer.generate.job_prep import prepare_job  # noqa: E402
from plt_optimizer.generate.packing import layout as L  # noqa: E402
from plt_optimizer.generate.vectorize import build_cutter_pen_map  # noqa: E402

CFG = REPO / "job-config.json"
TOOLS = REPO / "tools.json"
# Caps are env-overridable so a corpus pass can be bounded: pairs of the K
# largest labels mirror production's `_rank_rotation_rects` (area, descending)
# and keep the candidate count quadratic in K, not in the tail's label count.
MAX_TAIL = int(os.environ.get("MAX_TAIL", "30"))
MAX_PAIRS = int(os.environ.get("MAX_PAIRS", "400"))
AREA_TOP_K = int(os.environ.get("AREA_TOP_K", "0"))  # 0 = pair from every label
Term = L.PackingTerm


def pool(path: Path) -> Dict[str, Any]:
    """The packing pool of a spec or a jobset, plus the settings it packs under.

    Args:
        path: Job-spec YAML, or a jobset YAML (root key ``jobs``).

    Returns:
        Labels, plates and the layout/policy/spacing settings production would
        pack them with, resolved from the shop ``job-config.json``.
    """
    from plt_optimizer.generate.job_config import load_job_config
    from plt_optimizer.generate.jobset import build_jobset_plan, is_jobset_file

    config = load_job_config(CFG)
    cutters, hole_cutter = bench.load_tool_inventory(TOOLS)
    if is_jobset_file(path):
        plan = build_jobset_plan(
            path,
            job_config=config,
            job_config_path=CFG,
            inventory=cutters,
            boundary_hole_cutter=hole_cutter,
            stage_timings=None,
        )
        labels, plates = plan.merged_labels, plan.merged_plates
        allow, mode, clearance = plan.allow_rotation, plan.layout, plan.default_plate_clearance
        spec_model = plan.contexts[0].spec
    else:
        prepared = bench.prepare(path, (), config_path=CFG, tools_path=TOOLS)
        job = prepared.job
        labels, plates = prepared.resolved_labels, job.plates
        allow, mode, clearance = job.allow_rotation, job.layout, bench.default_plate_clearance(job)
        spec_model = job
    return {
        "labels": labels,
        "plates": plates,
        "allow_rotation": allow,
        "layout": mode,
        "clearance": clearance,
        "plate_size": bench._config_plate_size(CFG),
        "pen_map": build_cutter_pen_map(labels),
        "policy": L.policy_from_spec(spec_model, L.DEFAULT_PACKING_POLICY),
        "label_spacing": L._group_label_spacing(plates or [], L.DEFAULT_LABEL_SPACING),
    }


def pack(spec: Dict[str, Any], policy: Any) -> List[Any]:
    """Pack a pool through the production layout entry point.

    Args:
        spec: Pool dict from :func:`pool`.
        policy: The packing policy to rank under.

    Returns:
        Produced plates, in plate order.
    """
    plates, _ = L.generate_layout_with_bounds(
        spec["labels"],
        spec["plates"] or None,
        pen_map=spec["pen_map"],
        allow_rotation=spec["allow_rotation"],
        layout=spec["layout"],
        default_plate_size=spec["plate_size"],
        default_plate_clearance=spec["clearance"],
        policy=policy,
        label_spacing=spec["label_spacing"],
    )
    return list(plates)


def with_bands(policy: Any, **updates: float) -> Any:
    """Copy a policy with band overrides.

    Args:
        policy: Policy to copy.
        **updates: Band value per term name (``rotations=0.0``).

    Returns:
        A policy whose ``bands`` tuple carries the overrides.
    """
    bands = dict(policy.bands)
    for name, value in updates.items():
        bands[getattr(Term, name.upper())] = value
    return dataclasses.replace(policy, bands=tuple(sorted(bands.items(), key=lambda kv: kv[0].value)))


def entries(labels: Sequence[Any]) -> List[Tuple[float, float, Tuple[Any, Any, float, int]]]:
    """Build production-shaped pack entries for ``labels``.

    Args:
        labels: Resolved labels.

    Returns:
        ``(w, h, (rect_id, label, pack_width, seq))`` tuples.
    """
    return [(w, h, (r_id, ref, w, seq)) for seq, (w, h, r_id, ref) in enumerate(L.unroll_labels(labels))]


def repack(
    rects: Sequence[Any],
    bins: Sequence[Tuple[float, float, Any]],
    spec: Dict[str, Any],
    subset: frozenset,
) -> Optional[List[Any]]:
    """Pre-rotate ``subset`` and repack into ``bins`` with free rotation off.

    Args:
        rects: The tail plate's entries.
        bins: Single bin = the tail plate's own usable geometry.
        spec: Pool dict (layout, spacing, policy).
        subset: Rect ids to pre-rotate.

    Returns:
        One plate's placements, or ``None`` when the set does not fit.
    """
    try:
        packer = L._pack_best(
            L._pre_rotate(list(rects), subset) if subset else list(rects),
            bins,
            allow_rotation=False,
            layout=spec["layout"].value,
            policy=spec["policy"],
            label_spacing=spec["label_spacing"],
        )
    except Exception:
        return None
    plates = L._extract_packed_plates(packer, transpose=spec["layout"].value == "columns")
    if len(plates) != 1 or len(plates[0].labels) != len(rects):
        return None
    return plates


def sweep(name: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    """Measure the tail-plate subset search for one pool.

    Args:
        name: Label for reporting.
        spec: Pool dict from :func:`pool`.

    Returns:
        Result record.
    """
    is_columns = spec["layout"].value == "columns"
    baseline = pack(spec, spec["policy"])
    ink, rot, plates_used = plan_totals(baseline)
    record: Dict[str, Any] = {
        "name": name,
        "labels": len(spec["labels"]),
        "plates": plates_used,
        "ink": round(ink, 1),
        "rot": rot,
    }
    used = [p for p in baseline if p.labels]
    tail = max(used, key=lambda p: p.width * p.height - envelope(p)[2])
    n = len(tail.labels)
    record["tail"] = f"{n} labels {envelope(tail)[0]:.0f}x{envelope(tail)[1]:.0f}"
    if n > MAX_TAIL:
        record["skipped"] = f"tail {n} > {MAX_TAIL}"
        print(f"=== {name}: skipped ({record['skipped']})", flush=True)
        return record

    # Reference and candidates must share a metric basis: whole-job sheet area and
    # the whole-job coverage vector with the tail plate's entry replaced.
    base_metrics = L._plan_metrics_from_plates(baseline, fill_is_height=is_columns)
    index = used.index(tail)
    others = tuple(a for i, a in enumerate(base_metrics.area_fills) if i != index)
    incumbent_tail = L._plan_metrics_from_plates(
        [tail], fill_is_height=is_columns, sheet_area=base_metrics.sheet_area, area_fills=others
    )

    # Rects come from the PLACEMENTS, in their base orientation: `unroll_labels`
    # expands count>1 labels, so a jobset plate's copy count and the pool's rect
    # count disagree. Rids are made unique per copy for the same reason.
    rects: List[Tuple[float, float, Tuple[Any, Any, float, int]]] = []
    for seq, lb in enumerate(tail.labels):
        width, height = (lb.width, lb.height) if not lb.rotated else (lb.height, lb.width)
        rects.append((width, height, (f"{lb.label_id}#{seq}", lb.source_label, width, seq)))
    ids = {str(r[2][0]) for r in rects}
    bins = [(tail.width, tail.height, tail.plate_id)]
    keys = sorted(r[2][0] for r in rects)
    candidates: List[frozenset] = [frozenset([k]) for k in keys]
    pair_source = keys
    if AREA_TOP_K and AREA_TOP_K < len(keys):
        biggest = sorted(rects, key=lambda r: r[0] * r[1], reverse=True)[:AREA_TOP_K]
        pair_source = [str(r[2][0]) for r in biggest]
    candidates += [frozenset(c) for c in itertools.combinations(pair_source, 2)][:MAX_PAIRS]

    measured: List[Tuple[Any, frozenset]] = []
    start = time.perf_counter()
    for subset in candidates:
        plates = repack(rects, bins, spec, subset)
        if plates is None:
            continue
        measured.append(
            (
                L._plan_metrics_from_plates(
                    plates, fill_is_height=is_columns, sheet_area=base_metrics.sheet_area, area_fills=others
                ),
                subset,
            )
        )
    searched = len(measured)
    seconds = time.perf_counter() - start

    treatments = {
        "shipped": spec["policy"],
        "rot_exact": with_bands(spec["policy"], rotations=0.0),
        "ink_exact": with_bands(spec["policy"], ink_bbox=0.0),
    }
    record["searched"] = searched
    record["seconds"] = round(seconds, 1)
    print(
        f"=== {name}  {len(spec['labels'])} labels, {plates_used} plates, ink {ink:.0f}, rot {rot}; "
        f"tail {record['tail']}; searched {searched} in {seconds:.1f}s",
        flush=True,
    )
    # The reference the shop ships, in TAIL-PLATE terms. Without this a summary
    # cannot compare a treatment's tail ink against the incumbent's, and the job
    # total in `record["ink"]` is the wrong denominator.
    record["ref"] = {
        "bbox": round(incumbent_tail.bbox_area, 1),
        "rot": incumbent_tail.rotations,
        "cross": round(incumbent_tail.cross_axis, 3),
        "fill": round(incumbent_tail.fill_axis, 3),
    }

    for label, policy in treatments.items():
        ref = incumbent_tail
        # The incumbent's key must use the SAME band basis as the candidates.
        # `_plan_rank_key(metrics, policy, reference=ref)` encodes banded terms as
        # band STEPS RELATIVE TO `ref` (so a difference inside one band ties); with
        # `reference=None` the same slot is an absolute step count. Production always
        # shares one reference across the compared plans (layout.py:1506 passes the
        # reference as its own), so the incumbent is keyed against itself. Keying it
        # absolutely made slot 3 (ink_bbox, band 0.05 x plate area) a large number for
        # the incumbent and ~0 for every candidate, i.e. any candidate within nine ink
        # bands of the incumbent passed the ink term outright.
        inc_key = L._plan_rank_key(ref, policy, reference=ref)
        wins = [(m, s) for m, s in measured if L._plan_rank_key(m, policy, reference=ref) < inc_key]
        # The winner is the ensemble's own pick: the minimum rank key under this
        # policy, not the minimum ink. ink_bbox sits sixth in the shop priority,
        # so the plan the ranker prefers can carry more ink and fewer rotations.
        best = min(wins, key=lambda w: L._plan_rank_key(w[0], policy, reference=ref), default=None)
        record[label] = {
            "accepts": len(wins),
            "best_bbox": round(best[0].bbox_area, 1) if best else None,
            "best_rot": best[0].rotations if best else None,
            "best_size": len(best[1]) if best else None,
            "best_cross": round(best[0].cross_axis, 3) if best else None,
        }
        note = ""
        if best:
            note = (
                f" winner ink {best[0].bbox_area:.0f} (from {incumbent_tail.bbox_area:.0f}) "
                f"rot {best[0].rotations} (from {incumbent_tail.rotations}) "
                f"cross {best[0].cross_axis:.3f} (from {incumbent_tail.cross_axis:.3f}) size {len(best[1])}"
            )
        print(f"    {label:10s} accepts {len(wins):4d}/{searched}{note}", flush=True)
    return record


def envelope(plate: Any) -> Tuple[float, float, float]:
    """Return ``(used_width, used_height, ink_area)`` for one plate.

    Args:
        plate: A produced plate.

    Returns:
        Envelope extents and area, inches / sq in.
    """
    if not plate.labels:
        return 0.0, 0.0, 0.0
    right = max(lb.x + lb.width for lb in plate.labels)
    top = max(lb.y + lb.height for lb in plate.labels)
    return right, top, right * top


def plan_totals(plates: Sequence[Any]) -> Tuple[float, int, int]:
    """Return ``(ink_area, rotations, non_empty_plate_count)`` for a plan.

    Args:
        plates: Produced plates.

    Returns:
        Plan totals.
    """
    ink = sum(envelope(p)[2] for p in plates)
    rot = sum(1 for p in plates for lb in p.labels if lb.rotated)
    return ink, rot, sum(1 for p in plates if p.labels)


def main() -> None:
    bench.quiet_logging()
    patterns = sys.argv[1:] or ["*.yaml", "*.yml", "job_sets/*.yaml", "job_sets/*.yml"]
    paths: List[Path] = []
    for pattern in patterns:
        paths.extend(sorted(JOB_SPECS.glob(pattern)))
        paths.extend(sorted(JOB_SPECS.glob(f"job_sets/{Path(pattern).name}")))
    paths = sorted(set(p for p in paths if p.is_file()))
    # Per-spec wall-clock guard: a handful of specs spend minutes in the
    # production pack (rotation_arms: 34 on a 174-label pool), and a corpus pass
    # must finish. SIGALRM is main-thread Unix-only, which is all probes need.
    limit = int(os.environ.get("TIMEOUT_PER_SPEC", "180"))

    class _Timeout(Exception):
        """Raised by the per-spec alarm."""

    def _fire(signum: int, frame: Any) -> None:
        raise _Timeout(f"exceeded {limit}s")

    signal.signal(signal.SIGALRM, _fire)
    results: List[Dict[str, Any]] = []
    for index, path in enumerate(paths, 1):
        print(f"[{index}/{len(paths)}]", flush=True)
        signal.alarm(limit)
        try:
            spec = pool(path)
            results.append(sweep(path.name, spec))
        except _Timeout:
            print(f"    TIMEOUT after {limit}s", flush=True)
            results.append({"name": path.name, "error": f"timeout {limit}s"})
        except Exception as exc:
            print(f"    FAILED {type(exc).__name__}: {str(exc)[:120]}", flush=True)
            results.append({"name": path.name, "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
        finally:
            signal.alarm(0)
    out = REPO / ".probe" / "tail_sweep_corpus.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1))
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
