#!/usr/bin/env python3
"""Recession *ceiling* experiment (goal e3d6607b, plan 2026-12-13).

The shipped tool-aware kernel lets a pair close until its engraved silhouettes
touch, with no ceiling on how far a glyph may slide towards its predecessor.
This probe measures what a ceiling would do, replaying captured production pairs
and measuring the result **disc-for-disc** with the job's engraved tool, so a
negative gap means the two tools' ink overlaps on the machine.

Three ceiling rules are compared, all against the production advance:

``ceil_em=X``
    Ceiling on the *recession* -- the distance the pair closes below the leading
    glyph's **design ink advance** (bounding-box advance + one pair diameter, the
    quantity the pre-kerning cursor used before the tool-aware rewrite). A pair
    may not recede more than ``X`` em (cap heights). This is the anchor the plan
    proposed, and it is the one the user framed as "how far below the normal
    advance may a glyph slide".

``ceilink_em=X``
    Same ceiling measured from the leading glyph's **ink width** (bounding box
    AND envelope extremes, so a positive side bearing -- the gap between the ink
    and the advance -- does not count as room to slide). The distinction matters
    for exactly the pairs in the report: ``L`` in Dino has a wide advance and ink
    that stops short of it, so an advance-anchored ceiling lets the ``4`` sit
    inside the ``L``'s advance and above its foot.

``ceilingink_em=X``
    Ceiling anchored on the ink the pair *occupies* once closed: the leading
    glyph's ink extent clipped at its own right edge (the bearing removed). The
    tightest of the three anchors.

Usage:
    MPLBACKEND=Agg .venv/bin/python scripts/probes/kern_ceiling.py SPEC.yaml \
        [--models base,ceil_em0.10,ceilink_em0.10,ceilingink_em0.10] [--output DIR]
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import kern_tool_width as KT  # noqa: E402

MIN_GAP_IN = 0.007
MIN_GAP_EM = 0.040


def _anchors(p: KT.Pair) -> Tuple[float, float, float]:
    """Return the three ceiling anchors (advance, design ink, clipped ink) in em.

    Frames: the catalogue geometry is normalized (cap height = 1.0 design unit),
    so an em IS a design unit here -- dividing by ``p.h`` (inches) would inflate
    the anchor by the text height, which is how a first version of this probe
    concluded the cap was inert. Radii are inches per pair; ``p.h`` converts them
    to em.
    """
    box = p.gl.bounding_box
    xs: List[float] = [float(pt[0]) for chain in p.cl for pt in chain]
    lo = min(min(xs), box[0]) if xs else box[0]
    design = max(max(xs), box[2]) - lo  # ink width, negative bearings count
    clipped = box[2] - min(lo, box[2])  # ink width with the bearing removed
    advance = box[2] - box[0]  # catalogue advance
    pair = (p.rL + p.rR) / p.h
    return (advance + pair, design + pair, clipped + pair)


def _name(anchored: str, fraction: float) -> str:
    return f"{anchored}_em{fraction:.2f}"


def _model(anchored: str, fraction: Optional[float]) -> Callable[[KT.Pair], Tuple[float, float]]:
    """Build a replay model for one anchor/fraction pair.

    Args:
        anchored: ``base`` (production, untouched), ``ceil`` / ``ceilink`` /
            ``ceilingink`` (the three anchors, pure ceiling -- the rejected
            design, kept as a control) or ``floor`` (the shipped kernel's
            recession cap: the advance may not fall below ``ink_advance - cap``).
        fraction: the cap in em (cap heights); ``None`` = production.
    """

    def model(p: KT.Pair) -> Tuple[float, float]:
        extra = (p.clearance + p.spacing + p.min_gap) / p.h
        if fraction is None:
            return (p.offset, p.clearance)
        anchors = _anchors(p)
        value = anchors[{"ceil": 0, "ceilink": 1, "ceilingink": 2, "floor": 0}[anchored]]
        limit = value - fraction - extra
        if anchored == "floor":
            return (max(p.offset, limit), p.clearance)
        return (min(p.offset, limit), p.clearance)

    return model


def _parse(model: str) -> Callable[[KT.Pair], Tuple[float, float]]:
    if model == "base":
        return _model("base", None)
    match = re.fullmatch(r"(ceil|ceilink|ceilingink|floor)_em([0-9.]+)", model)
    if not match:
        raise SystemExit(f"unknown model {model!r}")
    return _model(match.group(1), float(match.group(2)))


def report(models: List[str]) -> None:
    """Print the per-pair gap table, the anchors, and the advance cost."""
    fn: Dict[str, Callable[[KT.Pair], Tuple[float, float]]] = {m: _parse(m) for m in models}
    per: Dict[str, List[Tuple[float, float]]] = {m: [] for m in models}
    print(f"\ncaptured pairs: {len(KT.PAIRS)}")
    for p in KT.PAIRS:
        advance, design, clipped = _anchors(p)
        print(
            f"  {p.left!r}+{p.right!r} {p.font[:6]:6} h={p.h:.3f} tool={p.rL + p.rR:.4f}"
            f" | anchors adv={advance:.4f} ink={design:.4f} clip={clipped:.4f}"
            f" bearing={advance - design:+.4f} prod_adv={p.adv_em(p.offset, p.clearance):.4f}"
            f" gap={p.ink_gap(p.offset, p.clearance):+.4f}"
        )
        for m in models:
            off, extra = fn[m](p)
            per[m].append((p.adv_em(off, extra), p.ink_gap(off, extra)))

    print("\nWorst engraved ink gap per pair (negative = the tools' ink overlaps):")
    print(f"  {'pair':>10} {'font':7} " + " ".join(f"{m:>16}" for m in models))
    for left, right, font in sorted({(p.left, p.right, p.font) for p in KT.PAIRS}):
        cells = []
        for m in models:
            idx = [
                i for i, p in enumerate(KT.PAIRS) if (p.left, p.right, p.font) == (left, right, font)
            ]
            cells.append(f"{min(per[m][i][1] for i in idx):+16.4f}")
        print(f"  {left + right:>10} {font[:7]:7} " + " ".join(cells))

    base = per["base"]
    print(f"\nthresholds: ink gap < {MIN_GAP_IN:.3f} in = overlap; < {MIN_GAP_EM:.3f} = too tight")
    for m in models:
        rows = per[m]
        overlap = sum(1 for r in rows if r[1] < MIN_GAP_IN)
        tight = sum(1 for r in rows if r[1] < MIN_GAP_EM)
        cost = sum(r[0] - b[0] for r, b in zip(rows, base)) / len(rows)
        worst = min(r[1] for r in rows)
        moved = sum(1 for r, b in zip(rows, base) if abs(r[0] - b[0]) > 1e-6)
        print(
            f"  {m:16} overlap={overlap:3}  tight={tight:3}  worst={worst:+.4f}"
            f"  mean advance cost={cost:+.4f} in  pairs moved={moved}/{len(rows)}"
        )


def main(argv: List[str]) -> int:
    """Run generate with the capture patched in, then report."""
    argv = list(argv)
    if "--output" in argv:
        i = argv.index("--output")
        del argv[i : i + 2]
    models = ["base", "floor_em0.05", "floor_em0.10", "floor_em0.15", "floor_em0.20", "floor_em0.30"]
    if "--models" in argv:
        i = argv.index("--models")
        models = argv[i + 1].split(",")
        del argv[i : i + 2]
    os.environ.setdefault("MPLBACKEND", "Agg")
    KT._patch()
    KT.PAIRS.clear()
    KT._CTX.clear()
    rc = KT._generate([a for a in argv if a != "--no-plots"] + ["--no-plots"], models)
    if rc not in (0, None):
        raise SystemExit(f"generate exited with {rc}")
    report(models)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
