"""Control probe: is the RANKING the blocker for selective tail rotation?

TASK AS OF THIS FILE: the seer's tail plate (19 labels on a 24x16 plate) has
three candidate plans the shop cares about -- the upright incumbent, plan A
(rotate ONLY the 2x10, same envelope, narrower), and plan B (rotate everything).
The user's question is whether the shipped ranker would accept A. This packs the
tail plate three ways through the production entry point and prints the tuples
:func:`_plan_rank_key` compares, so the deciding term is named, not guessed.

Entries are built by :func:`_packing_entries`, so the payload shape
``(id, label, pack_width, seq)`` matches production exactly.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))


def load(name: str, path: str) -> Any:
    """Load a probe module by path (probes are scripts, not an importable package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


TS = load("tail_sweep", str(REPO / "scripts/probes/tail_sweep.py"))
L = TS.L
Term = L.PackingTerm

SPEC = REPO / "examples/job_specs/2026-10-29 seer 1811.yaml"
MAX_LABELS = 30


def tail_group(spec: Dict[str, Any]) -> Tuple[List[Any], Any, Any]:
    """Return the job's most wasteful plate's labels plus that plate and its baseline.

    Args:
        spec: A pool dict from :func:`tail_sweep.pool`.

    Returns:
        ``(labels, baseline_plate, baseline_plan)``.
    """
    baseline = TS.pack(spec, spec["policy"])
    plate = max((p for p in baseline if p.labels), key=lambda p: p.width * p.height - TS.envelope(p)[2])
    labels = [lb.source_label for lb in plate.labels if lb.source_label is not None]
    return labels, plate, baseline


def repack(
    labels: List[Any],
    plate: Any,
    spec: Dict[str, Any],
    *,
    force_rotate_ids: frozenset,
    free_rotation: bool,
) -> Any:
    """Pack one plate's labels and return its metrics, or ``None`` if they do not fit.

    Args:
        labels: The labels on the plate, as rendered label objects.
        plate: The baseline plate (supplies the plate geometry and id).
        spec: The pool dict (layout, spacing, policy).
        force_rotate_ids: Labels to pre-rotate; only applied with free rotation off.
        free_rotation: True runs the free-rotation ensemble, like production.

    Returns:
        Metrics for the single plate, or ``None``.
    """
    rectangles = L.unroll_labels(labels)
    entries = [(w, h, (r_id, ref, w, seq)) for seq, (w, h, r_id, ref) in enumerate(rectangles)]
    prepped = L._pre_rotate(entries, force_rotate_ids) if force_rotate_ids else entries
    bins = [(plate.width, plate.height, plate.plate_id)]
    try:
        packer = L._pack_best(
            prepped,
            bins,
            allow_rotation=free_rotation,
            layout=spec["layout"].value,
            policy=spec["policy"],
            label_spacing=spec["label_spacing"],
        )
    except Exception:
        return None
    plates = L._extract_packed_plates(packer, transpose=spec["layout"].value == "columns")
    if len(plates) != 1 or len(plates[0].labels) != len(labels):
        return None
    return L._plan_metrics_from_plates(
        plates,
        fill_is_height=spec["layout"].value == "columns",
    )


def main() -> None:
    spec = TS.pool(SPEC)
    labels, plate, baseline = tail_group(spec)
    print(
        f"tail plate {plate.plate_id}: {len(plate.labels)} labels on "
        f"{plate.width:.0f}x{plate.height:.0f}; job baseline "
        f"{TS.totals(baseline)[0]:.0f} sq_in / {TS.totals(baseline)[1]} rot"
    )
    if len(plate.labels) > MAX_LABELS:
        print(f"tail has {len(plate.labels)} labels > {MAX_LABELS}; skipping")
        return
    policy = spec["policy"]
    print(f"priority: {[t.value for t in policy.priority]}")
    print(f"bands: { {t.value: b for t, b in policy.bands} }")

    incumbent = repack(labels, plate, spec, force_rotate_ids=frozenset(), free_rotation=False)
    plan_b = repack(labels, plate, spec, force_rotate_ids=frozenset(), free_rotation=True)
    rectangles = L.unroll_labels(labels)
    widest = max(rectangles, key=lambda r: r[0] * r[1])
    print(f"biggest label: {widest[0]:.0f}x{widest[1]:.0f}")
    plan_a = repack(labels, plate, spec, force_rotate_ids=frozenset({widest[2]}), free_rotation=False)

    plans = {"incumbent (all upright)": incumbent, "A (biggest only)": plan_a, "B (free rotation)": plan_b}
    for name, metrics in plans.items():
        if metrics is None:
            print(f"  {name:24s} DOES NOT FIT")
            continue
        print(
            f"  {name:24s} ink {metrics.bbox_area:6.1f}  rot {metrics.rotations:3d}  "
            f"fill_ratios {tuple(round(f, 3) for f in metrics.fill_ratios)}  "
            f"area_fills {tuple(round(a, 3) for a in metrics.area_fills)}"
        )
    if not (incumbent and plan_a and plan_b):
        print("a plan did not fit; no ranking comparison")
        return

    print("\nrank keys (lower tuple wins), each relative to the incumbent:")
    keys = {
        name: L._plan_rank_key(metrics, policy, reference=incumbent)
        for name, metrics in plans.items()
        if metrics is not None
    }
    for name, key in keys.items():
        print(f"  {name:24s} {key}")
    print(f"\nA beats incumbent: {keys['A (biggest only)'] < keys['incumbent (all upright)']}")
    print(f"B beats A:           {keys['B (free rotation)'] < keys['A (biggest only)']}")
    print(f"A beats B:           {keys['A (biggest only)'] < keys['B (free rotation)']}")

    print("\nfirst differing term (A vs incumbent), by priority position:")
    for index, term in enumerate(policy.priority):
        left = keys["A (biggest only)"][index]
        right = keys["incumbent (all upright)"][index]
        flag = "  <-- decides" if left != right else ""
        print(f"  {index} {term.value:14s} A={left!r:22} inc={right!r:22}{flag}")
        if left != right:
            break
    print("\nfirst differing term (B vs A):")
    for index, term in enumerate(policy.priority):
        left = keys["B (free rotation)"][index]
        right = keys["A (biggest only)"][index]
        flag = "  <-- decides" if left != right else ""
        print(f"  {index} {term.value:14s} B={left!r:22} A={right!r:22}{flag}")
        if left != right:
            break


if __name__ == "__main__":
    main()
