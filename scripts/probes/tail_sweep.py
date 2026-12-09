"""Tail-plate rotation SUBSETS, judged by the shipped ranking (bands included).

Treatments, per job (jobsets + every datestamped spec):
  A  baseline = shipped ensemble (shop policy, rotation_arms as configured);
     search = re-pack the most-wasted plate forcing every subset of size <= 2,
     accepted only when the SHIPPED rank key beats the incumbent plan.
  B  same plans, `ink_bbox_band` tightened to 0.02.
  C  baseline re-packed with rotation_arms capped at 5 rungs (cost check).

Reports, per job: incumbent envelope/rotations, how many candidates the ranking
accepts, and the envelope/rotation delta it would actually take.

Usage: .venv/bin/python scripts/probes/tail_sweep.py
"""

from __future__ import annotations

import dataclasses
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import packing_benchmark as bench  # noqa: E402
from plt_optimizer.generate.job_config import load_job_config  # noqa: E402
from plt_optimizer.generate.jobset import build_jobset_plan, is_jobset_file  # noqa: E402
from plt_optimizer.generate.packing import layout as L  # noqa: E402
from plt_optimizer.generate.vectorize import build_cutter_pen_map  # noqa: E402

CFG = REPO / "job-config.json"
TOOLS = REPO / "tools.json"
EPS = 1e-6
MAX_SUBSET = 2


def with_bands(policy: Any, **updates: float) -> Any:
    """Copy a policy with band overrides (bands are a tuple of (term, value) pairs)."""
    bands = dict(policy.bands)
    for name, value in updates.items():
        bands[L.PackingTerm(name)] = value
    return dataclasses.replace(policy, bands=tuple(sorted(bands.items(), key=lambda kv: kv[0].value)))


def pool(path: Path) -> Dict[str, Any]:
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
        if clearance is None:
            clearance = bench.default_plate_clearance(config.defaults)
        # Production resolves the packing policy per member spec; the merged pool
        # packs under the first member's settings, overlaid by per-plate fields.
        base = L.policy_from_spec(plan.contexts[0].spec)
    else:
        prepared = bench.prepare(path, (), config_path=CFG, tools_path=TOOLS)
        job = prepared.job
        labels, plates = prepared.resolved_labels, job.plates
        allow, mode, clearance = job.allow_rotation, job.layout, bench.default_plate_clearance(job)
        base = L.policy_from_spec(job)
    return {
        "labels": labels,
        "plates": plates,
        "allow_rotation": allow,
        "layout": mode,
        "clearance": clearance,
        "plate_size": bench._config_plate_size(CFG),
        "pen_map": build_cutter_pen_map(labels),
        "policy": L._group_packing_policy(plates or [], base),
        "label_spacing": L._group_label_spacing(plates or [], L.DEFAULT_LABEL_SPACING),
    }


def pack(spec: Dict[str, Any], policy: Any) -> List[Any]:
    plates, _ = L.generate_layout_with_bounds(
        spec["labels"],
        spec["plates"],
        pen_map=spec["pen_map"],
        allow_rotation=spec["allow_rotation"],
        layout=spec["layout"],
        default_plate_size=spec["plate_size"],
        default_plate_clearance=spec["clearance"],
        policy=policy,
        label_spacing=spec["label_spacing"],
    )
    return plates


def envelope(plate: Any) -> tuple:
    right = max(item.x + item.width for item in plate.labels)
    top = max(item.y + item.height for item in plate.labels)
    return right, top, right * top


def totals(plates: List[Any]) -> tuple:
    filled = [p for p in plates if p.labels]
    bbox = sum(envelope(p)[2] for p in filled)
    rot = sum(1 for p in filled for item in p.labels if item.rotated)
    return bbox, rot, len(filled)


def sweep(path: Path) -> None:
    bench.quiet_logging()
    spec = pool(path)
    name = path.name
    started = time.perf_counter()
    base = pack(spec, spec["policy"])
    base_seconds = time.perf_counter() - started
    bbox0, rot0, plates0 = totals(base)
    bands = dict(spec["policy"].bands)
    ink_band = bands.get(L.PackingTerm.INK_BBOX, 0.0)
    cross_band = bands.get(L.PackingTerm.CROSS_AXIS, 0.0)
    print(
        f"\n=== {name}  ({len(spec['labels'])} labels, {plates0} plates, {bbox0:.0f} sq_in, {rot0} rot, "
        f"pack {base_seconds:.1f}s; arms={spec['policy'].rotation_arms}, ink_band={ink_band}, "
        f"cross_band={cross_band})"
    )
    if plates0 == 0:
        return
    transpose = spec["layout"] is L.LayoutMode.COLUMNS
    tail = max((p for p in base if p.labels), key=lambda p: p.width * p.height - envelope(p)[2])
    right, top, tbbox = envelope(tail)
    rects = [(item.width, item.height, item.label_id) for item in tail.labels]
    bins = [(tail.width, tail.height, "tail")]
    incumbent = L._plan_metrics_from_plates([tail], fill_is_height=transpose)
    inc_key = L._plan_rank_key(incumbent, spec["policy"], incumbent)
    n = len(rects)
    subsets: List[frozenset] = [frozenset({r[2]}) for r in rects]
    subsets += [frozenset({a[2], b[2]}) for i, a in enumerate(rects) for b in rects[i + 1 :]]
    tightened = with_bands(spec["policy"], ink_bbox=0.02)
    inc_key_b = L._plan_rank_key(incumbent, tightened, incumbent)
    print(f"    tail {tail.plate_id}: {n} labels {right:.1f}x{top:.1f} = {tbbox:.0f}/{tail.width * tail.height:.0f} sq_in")
    print(f"    candidates: {len(subsets)} (subsets <= {MAX_SUBSET})")

    accepted_a = 0
    accepted_b = 0
    best_a: Optional[tuple] = None
    best_b: Optional[tuple] = None
    searched = time.perf_counter()
    arms_off = dataclasses.replace(spec["policy"], rotation_arms=0)
    tight_off = dataclasses.replace(tightened, rotation_arms=0)
    for arm in subsets:
        try:
            packer = L._pack_best(
                L._pre_rotate(rects, arm),
                bins,
                allow_rotation=spec["allow_rotation"],
                layout=spec["layout"],
                policy=arms_off,
                label_spacing=spec["label_spacing"],
            )
        except Exception:  # noqa: BLE001 - a subset that will not fit is a non-candidate
            continue
        metrics = L._plan_metrics_from_packer(packer, transpose, spec["label_spacing"])
        key = L._plan_rank_key(metrics, spec["policy"], incumbent)
        if key < inc_key:
            accepted_a += 1
            if best_a is None or key < best_a[0]:
                best_a = (key, metrics, arm)
        key_b = L._plan_rank_key(metrics, tightened, incumbent)
        if key_b < inc_key_b:
            accepted_b += 1
            if best_b is None or key_b < best_b[0]:
                best_b = (key_b, metrics, arm)
    elapsed = time.perf_counter() - searched
    print(f"    searched {len(subsets)} in {elapsed:.1f}s ({elapsed / max(1, len(subsets)) * 1000:.1f} ms each)")
    for label, count, best in (("A shipped bands", accepted_a, best_a), ("B ink_bbox_band 0.02", accepted_b, best_b)):
        if best is None:
            print(f"    {label}: ranking accepts {count} of {len(subsets)}")
            continue
        _, metrics, arm = best
        print(
            f"    {label}: accepts {count}; best takes bbox {metrics.bbox_area:.0f} (from {tbbox:.0f},"
            f" {metrics.bbox_area - tbbox:+.0f}) rot {metrics.rotations} (was {incumbent.rotations})"
        )
    capped = dataclasses.replace(spec["policy"], rotation_arms=5)
    started = time.perf_counter()
    try:
        bbox_c, rot_c, _ = totals(pack(spec, capped))
        print(f"    C arms<=5: bbox {bbox_c:.0f} ({bbox_c - bbox0:+.0f}) rot {rot_c} ({rot_c - rot0:+d}) in {time.perf_counter() - started:.1f}s")
    except Exception as exc:  # noqa: BLE001
        print(f"    C arms<=5: FAILED {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    jobsets = sorted((REPO / "examples/job_specs/job_sets").glob("*.yaml"))
    specs = sorted(p for p in (REPO / "examples/job_specs").glob("*.yaml") if p.name[:4].isdigit())
    paths = jobsets + specs
    print(f"sweeping {len(paths)} inputs ({len(jobsets)} jobsets, {len(specs)} datestamped specs)")
    for index, path in enumerate(paths, 1):
        print(f"[{index}/{len(paths)}]", flush=True)
        try:
            sweep(path)
        except Exception as exc:  # noqa: BLE001
            print(f"=== {path.name}: FAILED {type(exc).__name__}: {exc}", flush=True)
