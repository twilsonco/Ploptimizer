#!/usr/bin/env python3
"""Recession-cap anchor experiment (goal e3d6607b, plan 2026-12-13).

The recession cap floors a kerned pair's advance at

    ink_advance - cap_fraction * cap_height

where ``ink_advance`` is the leading glyph's *design* ink width (bounding box
AND envelope extremes, so a negative side bearing counts) plus one engraved pair
diameter -- the advance the pair would have had with kerning switched off.

This probe measures the two things the plan flagged as assumed rather than
established:

1. **Does the anchor overshoot because the design width excludes the leading
   glyph's side bearing?** The catalogue advance of Dino's ``L`` is 757 design
   units while its ink extent is 631: the bearing is +126 units, and a pair
   closed to silhouette contact keeps that much *air* over the ``4``'s foot. The
   un-kerned advance is therefore NOT the advance at which the ink separates, so
   a cap anchored on it can only push a pair wider. ``clip*`` models anchor the
   cap on the ink the pair occupies once closed to the leading glyph's own right
   edge, i.e. with the bearing subtracted, and the report prints the bearing per
   pair so the two anchors can be compared on the pairs that matter.
2. **Where does the cap bind, and what does it cost?** Sweeping the fraction
   reports, per pair, the engraved ink gap and the advance; the summary reports
   the worst kerned pair and the mean advance cost. Both replay the production
   advance and measure the ink gap disc-for-disc with the job's *engraved* tool,
   so "gap" means the same thing in every column.

Usage:
    MPLBACKEND=Agg .venv/bin/python scripts/probes/kern_cap_anchor.py SPEC.yaml \
        [--output DIR] [--models base,cap00,cap10,cap15,cap20,cap30,cap50]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))


import kern_tool_width as KT  # noqa: E402
from kern_tool_width import Pair  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def ink_extent_em(p: Pair) -> Tuple[float, float, float]:
    """Return ``(design_width, bearing, closed_width)`` in em for the left glyph.

    ``design_width`` is the shipped anchor's ink width (bounding box AND
    envelope extremes on the centreline). ``bearing`` is how far the catalogue
    advance sits past that ink width -- the air a closed pair keeps over the
    trailing glyph. ``closed_width`` is the ink the pair occupies once closed to
    the left glyph's own right edge, i.e. the design width clipped at that edge.
    """
    box = p.gl.bounding_box
    xs: List[float] = [float(pt[0]) for chain in p.cl for pt in chain]
    if not xs:
        return (max(0.0, box[2] - box[0]), 0.0, max(0.0, box[2] - box[0]))
    design = max(max(xs), box[2]) - min(min(xs), box[0])
    clipped = box[2] - min(min(min(xs), box[0]), box[2])
    advance_width = box[2] - box[0]
    return (design, advance_width - clipped, clipped)


def model_cap(
    fraction: Optional[float], clip: bool = False
) -> Callable[[Pair], Tuple[float, float]]:
    """Replay production's advance, flooring it at ``ink_advance - fraction``.

    Args:
        fraction: cap in em (cap heights); ``None`` leaves production untouched.
        clip: anchor on the closed ink width (bearing subtracted) instead of the
            shipped design ink width.
    """

    def model(p: Pair) -> Tuple[float, float]:
        extra = (p.clearance + p.spacing + p.min_gap) / p.h
        if fraction is None:
            return (p.offset, p.clearance)
        design, _bearing, clipped = ink_extent_em(p)
        width = clipped if clip else design
        ink_advance = width + (p.rL + p.rR)
        want = max(p.offset, ink_advance - fraction - extra)
        return (want, p.clearance)

    return model


MODELS: Dict[str, Callable[[Pair], Tuple[float, float]]] = {
    "base": model_cap(None),
    "cap00": model_cap(0.0),
    "cap10": model_cap(0.10),
    "cap15": model_cap(0.15),
    "cap20": model_cap(0.20),
    "cap30": model_cap(0.30),
    "cap50": model_cap(0.50),
    "clip00": model_cap(0.0, clip=True),
    "clip15": model_cap(0.15, clip=True),
    "clip20": model_cap(0.20, clip=True),
}

MIN_GAP_IN = 0.007
MIN_GAP_EM = 0.040


def _report(models: List[str]) -> None:
    """Print the per-pair gap table, the anchor diagnostics and the cost."""
    print(f"\ncaptured pairs: {len(KT.PAIRS)}")
    per: Dict[str, List[Tuple[float, float]]] = {m: [] for m in models}
    for p in KT.PAIRS:
        design, bearing, clipped = ink_extent_em(p)
        row = f"  {p.left!r}+{p.right!r} {p.font[:6]:6} h={p.h:.3f} r={p.rL:.4f}"
        row += f" | ink_adv(design)={design + p.rL + p.rR:+.4f}"
        row += f" ink_adv(clip)={clipped + p.rL + p.rR:+.4f} bearing={bearing:+.4f}"
        print(row)
        for m in models:
            off, extra = MODELS[m](p)
            per[m].append((p.adv_em(off, extra), p.ink_gap(off, extra)))

    header = f"  {'pair':>10} {'font':6} " + " ".join(f"{m:>12}" for m in models)
    print("\nWorst engraved ink gap per pair (negative = the tools' ink overlaps):")
    print(header)
    pairs = sorted({(p.left, p.right, p.font) for p in KT.PAIRS})
    for left, right, font in pairs:
        cells = []
        for m in models:
            idx = [
                i for i, p in enumerate(KT.PAIRS) if (p.left, p.right, p.font) == (left, right, font)
            ]
            gap = min(per[m][i][1] for i in idx)
            cells.append(f"{gap:+12.4f}")
        print(f"  {left + right:>10} {font[:6]:6} " + " ".join(cells))

    base = per["base"]
    print(f"\nthresholds: ink gap < {MIN_GAP_IN:.3f} in = overlap; < {MIN_GAP_EM:.3f} = too tight")
    for m in models:
        rows = per[m]
        overlap = sum(1 for g in (r[1] for r in rows) if g < MIN_GAP_IN)
        tight = sum(1 for g in (r[1] for r in rows) if g < MIN_GAP_EM)
        kerned = [
            i
            for i, p in enumerate(KT.PAIRS)
            if p.offset > 0.0
            and abs(p.offset - (p.gl.bounding_box[2] - p.gl.bounding_box[0])) > 1e-9
        ]
        worst = min((rows[i][1] for i in kerned), default=float("nan"))
        cost = sum(rows[i][0] - base[i][0] for i in kerned) / len(kerned) if kerned else 0.0
        print(
            f"  {m:8} kerned={len(kerned):4}/{len(rows)}  overlap={overlap:3}  tight={tight:3}"
            f"  worst kerned gap={worst:+.4f}  mean advance cost={cost:+.4f} in"
        )


def main(argv: List[str]) -> int:
    """Run the generate pipeline with the capture patched in, then report."""
    argv = list(argv)
    if "--output" in argv:
        i = argv.index("--output")
        del argv[i : i + 2]
    models = ["base", "cap00", "cap10", "cap15", "cap20", "cap30", "clip00", "clip15", "clip20"]
    if "--models" in argv:
        i = argv.index("--models")
        models = argv[i + 1].split(",")
        del argv[i : i + 2]
    for m in models:
        if m not in MODELS:
            print(f"unknown model {m!r}; have {sorted(MODELS)}", file=sys.stderr)
            return 2
    os.environ.setdefault("MPLBACKEND", "Agg")
    KT._patch()
    KT.PAIRS.clear()
    KT._CTX.clear()
    rc = KT._generate([a for a in argv if a != "--no-plots"] + ["--no-plots"], models)
    if rc not in (0, None):
        raise SystemExit(f"generate exited with {rc}")
    _report(models)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
