"""Yield probe: what does an ARBITRARY forced rotation buy over an area prefix?

TASK AS OF THIS FILE: the shipped rotation arms pre-rotate a prefix of the
area-sorted pack group (`_rotation_arm_subsets`, layout.py:1226), so "rotate just
the 2x10" is not a candidate when a bigger label leads the sort. This probe
measures the yield of that missing degree of freedom across the corpus.

Method: reuse the SHIPPED arm machinery instead of reimplementing the ensemble.
`_pack_best` runs one sweep per arm and ranks every arm's plan under one
incumbent, so monkeypatching `_rotation_arm_subsets` to return
``[frozenset(), frozenset(subset)]`` asks the production question verbatim: "if
this exact subset were an arm, would the ensemble take it, and what plan comes
out?" The unmodified arm stays first, exactly as production builds it, so a
candidate can only win.

The incumbent is `rotation_arms: 0` (free rotation on, no selective arms), which
is what the ensemble produces today before selective rotation exists. Each
candidate is scored under the shop policy and two tightened variants, so
"would the ranker have taken it?" is answered per policy.

Usage: .venv/bin/python scripts/probes/yield_sweep.py [--singles N] [--pairs N]
                                                       [name-substring ...]
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]
JOB_SPECS = REPO / "examples/job_specs"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts/probes"))

from tail_sweep2 import pack, plan_totals, pool, with_bands  # noqa: E402  (sibling probe harness)
from plt_optimizer.generate.packing import layout as L  # noqa: E402


@contextlib.contextmanager
def forced_arms(subsets: Sequence[frozenset]) -> Iterator[None]:
    """Make the ensemble offer exactly ``[unmodified] + subsets`` as arms.

    Args:
        subsets: Label-id sets to offer, in addition to the unmodified group.

    Yields:
        Nothing; the patch is active for the duration.
    """
    arms = [frozenset()] + [frozenset(s) for s in subsets]

    def fake(rectangles: Sequence[Any], size: int) -> List[frozenset]:
        del rectangles, size
        return list(arms)

    original = L._rotation_arm_subsets
    L._rotation_arm_subsets = fake  # type: ignore[assignment]
    try:
        yield
    finally:
        L._rotation_arm_subsets = original  # type: ignore[assignment]


def summarize(chosen: Any, incumbent: Any, rotations: int, subsets: Sequence[frozenset]) -> Dict[str, Any]:
    """Describe one chosen plan relative to the incumbent.

    Args:
        chosen: Metrics of the plan the ensemble picked.
        incumbent: Metrics of the `rotation_arms: 0` plan.
        rotations: Rotated labels in the chosen plan.
        subsets: The subsets offered as arms.

    Returns:
        Report fields for this candidate.
    """
    gained = incumbent.bbox_area - chosen.bbox_area
    matched = [len(s) for s in subsets if chosen.rotations == len(s)]
    return {
        "ink": round(chosen.bbox_area, 1),
        "rot": chosen.rotations,
        "d_ink": round(gained, 2),
        "d_rot": chosen.rotations - incumbent.rotations,
        "took": bool(gained > 1e-6 or chosen.rotations < incumbent.rotations),
        "matched_arm_size": min(matched) if matched else 0,
    }


def sweep(name: str, spec: Dict[str, Any], max_singles: int, max_pairs: int) -> Dict[str, Any]:
    """Measure single- and pair-arm yield for one pool.

    Args:
        name: Label for reporting.
        spec: Pool dict from ``tail_sweep2.pool``.
        max_singles: Cap on single-label arms (largest labels first).
        max_pairs: Cap on pair arms (all pairs among the 12 largest).

    Returns:
        Result record.
    """
    is_columns = spec["layout"].value == "columns"
    flat = with_bands(spec["policy"], rotations=0.0)
    base_policy = dataclasses.replace(flat, rotation_arms=0)
    baseline = pack(spec, base_policy)
    ink, rot, used = plan_totals(baseline)
    incumbent = L._plan_metrics_from_plates(baseline, fill_is_height=is_columns)
    rects = L.unroll_labels(spec["labels"])
    by_area = sorted(rects, key=lambda r: -(r[0] * r[1]))
    singles = [[str(r[2][0])] for r in by_area[:max_singles]]
    top = [str(r[2][0]) for r in by_area[:12]]
    pairs = [[a, b] for i, a in enumerate(top) for b in top[i + 1 :]][:max_pairs]
    policies = {"shipped": dataclasses.replace(spec["policy"], rotation_arms=1), "rot_exact": flat}
    print(
        f"=== {name}: {len(rects)} labels into {used} plates, ink {ink:.0f}, rot {rot}; "
        f"incumbent bbox {incumbent.bbox_area:.0f}; {len(singles)} singles, {len(pairs)} pairs",
        flush=True,
    )
    record: Dict[str, Any] = {
        "name": name,
        "labels": len(rects),
        "plates": used,
        "ink": round(ink, 1),
        "rot": rot,
        "incumbent_bbox": round(incumbent.bbox_area, 1),
    }
    for tag, subsets, cap in (("single", singles, max_singles), ("pair", pairs, max_pairs)):
        if cap <= 0 or not subsets:
            continue
        per_policy: Dict[str, List[Dict[str, Any]]] = {k: [] for k in policies}
        start = time.perf_counter()
        for subset in subsets:
            for label, policy in policies.items():
                with forced_arms([frozenset(subset)]):
                    plates = pack(spec, policy)
                chosen = L._plan_metrics_from_plates(plates, fill_is_height=is_columns)
                row = summarize(chosen, incumbent, sum(1 for p in plates for lb in p.labels if lb.rotated), [frozenset(subset)])
                row["arm"] = subset
                per_policy[label].append(row)
        for label, rows in per_policy.items():
            took = [r for r in rows if r["took"]]
            best = max(rows, key=lambda r: (r["d_ink"], -r["rot"]))
            record[f"{tag}_{label}"] = {
                "tried": len(rows),
                "accepted": len(took),
                "best": best,
                "ink_wins": sum(1 for r in rows if r["d_ink"] > 1e-6),
                "rot_wins": sum(1 for r in rows if r["d_rot"] < 0),
            }
            print(
                f"    {tag}/{label}: {len(took)}/{len(rows)} accepted in "
                f"{time.perf_counter() - start:.0f}s; ink wins {record[f'{tag}_{label}']['ink_wins']}, "
                f"rotation wins {record[f'{tag}_{label}']['rot_wins']}; best d_ink {best['d_ink']} "
                f"d_rot {best['d_rot']} (arm {best['arm']})",
                flush=True,
            )
    return record


def main() -> None:
    """Run the yield sweep over the corpus, writing results incrementally."""
    import packing_benchmark as bench  # noqa: PLC0415  (heavy import, probe only)

    bench.quiet_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help="Substring filter on spec file names")
    parser.add_argument("--singles", type=int, default=60, help="Single-label arms per spec (0 = skip)")
    parser.add_argument("--pairs", type=int, default=0, help="Pair arms per spec (0 = skip)")
    parser.add_argument(
        "--json",
        default=str(REPO / ".probe" / "yield_sweep.json"),
        help="Result JSON path (gitignored scratch by default)",
    )
    args = parser.parse_args()

    paths = sorted(JOB_SPECS.glob("*.yaml")) + sorted((JOB_SPECS / "job_sets").glob("*.yaml"))
    if args.names:
        paths = [p for p in paths if any(n.lower() in p.name.lower() for n in args.names)]
    results: List[Dict[str, Any]] = []
    for index, path in enumerate(paths, 1):
        print(f"\n[{index}/{len(paths)}] {path.name}", flush=True)
        try:
            results.append(sweep(path.name, pool(path), args.singles, args.pairs))
        except Exception as exc:
            note = f"{type(exc).__name__}: {str(exc)[:150]}"
            print(f"    FAILED {note}", flush=True)
            results.append({"name": path.name, "error": note})
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(results, indent=1))
    print(f"\nwrote {args.json} ({len(results)} specs)")


if __name__ == "__main__":
    main()
