"""How much envelope is hiding in tail-plate rotation SUBSETS?

Baseline: the shipped ensemble (whole-pool arms, shop policy). Search: re-pack
the single most-wasted plate with 1 and 2 labels force-rotated, which is the
shape a "tail pass" would ship. Reports the gain and the search cost.

Usage: .venv/bin/python scripts/probes/tail_probe.py <spec-or-jobset.yaml> [...]
"""

from __future__ import annotations

import dataclasses
import sys
import time
from pathlib import Path
from typing import Any, Optional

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


def pool(path: Path) -> dict[str, Any]:
    """The packing pool of a spec or a jobset, plus the settings it packs under."""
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
        allow, layout_mode, clearance = plan.allow_rotation, plan.layout, plan.default_plate_clearance
        spec_model = plan.contexts[0].spec
    else:
        prepared = bench.prepare(path, (), config_path=CFG, tools_path=TOOLS)
        job = prepared.job
        labels, plates = prepared.resolved_labels, job.plates
        allow, layout_mode, clearance = job.allow_rotation, job.layout, bench.default_plate_clearance(job)
        spec_model = job
    return {
        "labels": labels,
        "plates": plates,
        "allow_rotation": allow,
        "layout": layout_mode,
        "clearance": clearance,
        "plate_size": bench._config_plate_size(CFG),
        "pen_map": build_cutter_pen_map(labels),
        "policy": L.policy_from_spec(spec_model, L.DEFAULT_PACKING_POLICY),
        "label_spacing": L._group_label_spacing(plates or [], L.DEFAULT_LABEL_SPACING),
    }


def envelope(plate: Any) -> tuple[float, float, float]:
    right = max(item.x + item.width for item in plate.labels)
    top = max(item.y + item.height for item in plate.labels)
    return right, top, right * top


def probe(path: Path) -> Optional[dict[str, float]]:
    bench.quiet_logging()
    spec = pool(path)
    started = time.perf_counter()
    plates, _ = L.generate_layout_with_bounds(
        spec["labels"],
        spec["plates"],
        pen_map=spec["pen_map"],
        allow_rotation=spec["allow_rotation"],
        layout=spec["layout"],
        default_plate_size=spec["plate_size"],
        default_plate_clearance=spec["clearance"],
        policy=spec["policy"],
        label_spacing=spec["label_spacing"],
    )
    baseline_seconds = time.perf_counter() - started
    filled = [p for p in plates if p.labels]
    print(f"\n=== {path.name}  ({len(spec['labels'])} labels, {spec['layout'].value}, arms={spec['policy'].rotation_arms})")
    for plate in filled:
        right, top, bbox = envelope(plate)
        rot = sum(1 for item in plate.labels if item.rotated)
        print(
            f"    {plate.plate_id:>4s}: {len(plate.labels):3d} labels  {right:5.1f}x{top:5.1f}"
            f"  bbox {bbox:6.0f}  rot {rot:3d}  (plate {plate.width:.0f}x{plate.height:.0f})"
        )
    baseline_bbox = sum(envelope(p)[2] for p in filled)
    baseline_rot = sum(1 for p in filled for item in p.labels if item.rotated)
    print(f"    baseline: bbox {baseline_bbox:.0f}  rotations {baseline_rot}  packing {baseline_seconds:.1f}s")
    if not filled:
        return None

    # The most-wasted plate: largest gap between its ink envelope and the plate area.
    tail = max(filled, key=lambda p: p.width * p.height - envelope(p)[2])
    right, top, bbox = envelope(tail)
    # rid payload = (instance id, source label, packing width, order index) -
    # the shape _pre_rotate / _count_rotated / _extract_packed_plates unpack.
    rects = [
        (item.width, item.height, (item.label_id, item.source_label, item.width, index))
        for index, item in enumerate(tail.labels)
    ]
    bins = [(tail.width, tail.height, "tail")]
    transpose = spec["layout"] is L.LayoutMode.COLUMNS
    n = len(rects)
    pairs = n * (n - 1) // 2
    base_rot = sum(1 for item in tail.labels if item.rotated)
    print(
        f"    tail plate {tail.plate_id}: {n} labels, envelope {right:.1f}x{top:.1f} = {bbox:.0f}"
        f" of {tail.width * tail.height:.0f}  rot {base_rot}  ->  {n} singletons, {pairs} pairs"
    )

    baseline = L._plan_metrics_from_plates([tail], fill_is_height=transpose)
    best: Optional[tuple[float, frozenset[str], int, float]] = None
    tried = 0
    skips: list[str] = []
    searched = time.perf_counter()
    ids = [str(r[2][0]) for r in rects]
    subsets: list[frozenset[str]] = [frozenset({i}) for i in ids]
    subsets += [frozenset({a, b}) for i, a in enumerate(ids) for b in ids[i + 1 :]]
    arms_off = dataclasses.replace(spec["policy"], rotation_arms=0)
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
        except Exception as exc:  # noqa: BLE001 - a subset that will not fit is a non-candidate
            skips.append(f"{type(exc).__name__}: {exc}")
            continue
        metrics = L._plan_metrics_from_packer(packer, transpose, spec["label_spacing"])
        tried += 1
        if metrics.cross_axis > baseline.cross_axis + EPS:  # gives up cross-axis width
            continue
        if metrics.bbox_area > bbox - EPS:  # a tie is not a win: demand a shrink
            continue
        if best is None or (metrics.bbox_area, metrics.rotations) < (best[0], best[2]):
            best = (metrics.bbox_area, arm, metrics.rotations, metrics.cross_axis)
    elapsed = time.perf_counter() - searched
    per = elapsed / max(1, tried) * 1000
    print(f"    searched {tried} subsets in {elapsed:.2f}s ({per:.1f} ms each)")
    if skips:
        print(f"    {len(skips)} subsets rejected, e.g. {skips[0][:110]}")
    if best is None:
        print("    no subset of size 1-2 shrinks the tail envelope")
        return {"gain": 0.0, "ms": per, "n": n}
    area, arm, rot, cross = best
    print(
        f"    BEST: bbox {area:.0f} (from {bbox:.0f}, -{bbox - area:.0f} sq_in)"
        f"  turns {rot} vs today's placement  cross {cross:.2f}  by rotating {sorted(arm)}"
    )
    return {"gain": bbox - area, "ms": per, "n": n}


if __name__ == "__main__":
    strict = "PROBE_TRACEBACK" in __import__("os").environ
    for arg in sys.argv[1:]:
        try:
            probe(Path(arg))
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise
            print(f"\n=== {Path(arg).name}: FAILED {type(exc).__name__}: {exc}")
