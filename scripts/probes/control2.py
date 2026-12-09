"""Control probe: does the ranking accept a 1-2 label forced rotation?

TASK AS OF THIS FILE: scripts/probes/tail_sweep.py reported 0 accepts in 37,960 candidates
and was proven BLIND -- it enumerated subsets with ``allow_rotation=True``, and
:func:`_transpose_entries` transposes every rect when a rotation config is on,
so pre-rotated ids come back in their ORIGINAL orientation. This file enumerates
the way the shipped rotation ARM does -- ``allow_rotation=False`` plus a
pre-rotated id set, one bin, the tail plate -- and asks the SHIPPED ranker under
three band settings. Baseline/tail selection reuses scripts/probes/tail_sweep.py
verbatim.

Streams progress to stdout and writes .probe/control2.json (gitignored scratch;
copy it to docs/probes/results/ when the numbers become cited evidence).
"""

from __future__ import annotations

import dataclasses
import importlib.util
import itertools
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
SPECS = REPO / "examples/job_specs"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

_spec = importlib.util.spec_from_file_location(
    "tail_sweep", REPO / "scripts/probes/tail_sweep.py"
)
assert _spec is not None and _spec.loader is not None
S = importlib.util.module_from_spec(_spec)
sys.modules["tail_sweep"] = S
_spec.loader.exec_module(S)

L = S.L
Term = L.PackingTerm

JOBS = [
    SPECS / "job_sets/jobset example.yaml",
    SPECS / "job_sets/jobset example A.yaml",
    SPECS / "job_sets/jobset example C.yaml",
    SPECS / "2026-10-29 seer 1811.yaml",
    SPECS / "2026-10-07 coolsys 1 big label sc.yaml",
]
MAX_PAIRS = 400


def exact(policy: Any, **terms: float) -> Any:
    """Copy a policy with the named bands overridden (bands are (term, value) pairs)."""
    bands = dict(policy.bands)
    for name, value in terms.items():
        bands[getattr(Term, name.upper())] = value
    return dataclasses.replace(policy, bands=tuple(sorted(bands.items(), key=lambda kv: kv[0].value)))


def probe(name: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    base = S.pack(spec, spec["policy"])
    tail = max((p for p in base if p.labels), key=lambda p: p.width * p.height - S.envelope(p)[2])
    transpose = spec["layout"].value == "columns"
    incumbent = L._plan_metrics_from_plates([tail], fill_is_height=transpose)
    inc_w, inc_h, inc_area = S.envelope(tail)
    bins = [(tail.width, tail.height, tail.plate_id)]

    rect_index = {lb.label_id: (lb.width, lb.height, lb) for lb in tail.labels}
    rects = [(w, h, (rid, lb)) for rid, (w, h, lb) in rect_index.items()]

    def pack(subset: frozenset) -> Optional[Any]:
        entries = L._pre_rotate(rects, subset) if subset else list(rects)
        try:
            packer = L._pack_best(
                entries,
                bins,
                allow_rotation=False,
                layout=spec["layout"].value,
                policy=spec["policy"],
                label_spacing=spec["label_spacing"],
            )
        except Exception:
            return None
        out = L._extract_packed_plates(packer, transpose)
        if len(out) != 1 or len(out[0].labels) != len(rects):
            return None
        return L._plan_metrics_from_plates(out, fill_is_height=transpose)

    candidates: List[frozenset] = [frozenset([rid]) for rid in rect_index]
    for combo in list(itertools.combinations(sorted(rect_index), 2))[:MAX_PAIRS]:
        candidates.append(frozenset(combo))

    out: Dict[str, Any] = {
        "name": name,
        "tail": f"{len(rects)} labels {inc_w:.1f}x{inc_h:.1f}={inc_area:.0f} rot {incumbent.rotations}",
        "plate": f"{tail.width:.0f}x{tail.height:.0f}",
        "n": len(candidates),
    }
    variants = {
        "shipped": spec["policy"],
        "rot_exact": exact(spec["policy"], rotations=0.0),
        "rot_exact_ink_exact": exact(spec["policy"], rotations=0.0, ink_bbox=0.0),
    }
    for label, policy in variants.items():
        reference = incumbent
        accepted: List[Tuple[float, int]] = []
        start = time.perf_counter()
        for subset in candidates:
            metrics = pack(subset)
            if metrics is None:
                continue
            if L._plan_rank_key(metrics, policy, reference=reference) < L._plan_rank_key(
                reference, policy
            ):
                accepted.append((metrics.bbox_area, metrics.rotations))
        best = min(accepted) if accepted else None
        out[label] = {
            "accepts": len(accepted),
            "best_bbox": round(best[0], 1) if best else None,
            "best_rot": best[1] if best else None,
            "sec": round(time.perf_counter() - start, 1),
        }
        print(
            f"  {name[:40]:40s} {label:21s} accepts {len(accepted):4d}/{len(candidates)} "
            f"best bbox {out[label]['best_bbox']} rot {out[label]['best_rot']} "
            f"({out[label]['sec']}s)",
            flush=True,
        )
    return out


def main() -> None:
    results = []
    for path in JOBS:
        if not path.exists():
            print(f"skip missing {path.name}", flush=True)
            continue
        print(f"=== {path.name}", flush=True)
        try:
            spec = S.pool(path)
        except Exception as exc:
            print(f"  pool FAILED {type(exc).__name__}: {str(exc)[:100]}", flush=True)
            continue
        try:
            results.append(probe(path.name, spec))
        except Exception as exc:
            import traceback

            traceback.print_exc()
    out = REPO / ".probe" / "control2.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
