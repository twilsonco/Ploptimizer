"""Measure tool-width blindness in PLT auto-kerning; score dilated-envelope models.

Read-only: monkeypatches (in memory) ``plt_font_renderer._walk_line`` so every
kerned pair of a real ``generate`` run is captured with its true glyph geometry,
then reports

  advance   origin-to-origin inches the walk used
  ink_gap   min centreline distance between the two PLACED glyphs minus
            (r_left + r_right)  ->  0.0 means the engraved strokes touch

and re-scores candidate kerning models on the SAME captured pairs, so a design
is measured against the production layout without editing the package. The
``base`` model is the production kernel re-evaluated on the captured inputs:
its advance matches the emitted layout to 4 decimals, which is the fidelity
proof for every number below.

Evidence: docs/probes/kerning-tool-width.md (and
docs/probes/results/kerning-tool-width/*.log).

Usage:
  .venv/bin/python scripts/probes/kern_tool_width.py <spec.yaml> \
      --output .probe/out --models base,rect,rectb [--catalog DIR] \
      [--heights 0.5,2] [--sweep cutter_diameter_text=0.03125,0.075,0.15625] \
      [--set cutter_diameter_text=0.075]   (job-key overrides; --set applies to all runs)

Models: base (production), rect/rectA/rectb (envelopes dilated by the tool
radius: y-grow r, tool structural, y-grow r + half band step), rect_kern
(exact swept disc), dil-k / dil-w02 / dil-wmean / dil-band (window variants: the
window as a function of the tool radius, a fixed em fraction, the mean pair
radius, and the band-aware pad). Env KERN_PROBE_CATALOG overrides
the font catalog directory (same as --catalog).
"""

from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402

from plt_optimizer.generate import plt_font_renderer as P  # noqa: E402

MIN_GAP_IN = 0.007  # a hair of air: below this two strokes read as one blob
MIN_GAP_EM = 0.04  # a pair this tight reads as a kerning failure to the eye


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------
def chains(block: P.TextBlock) -> List[np.ndarray]:
    """Flatten a glyph block to polylines (arcs included), design inches."""
    out: List[np.ndarray] = []
    for stroke in block.strokes:
        pts: List[List[float]] = []
        for seg in stroke.segments:
            flat = [[p.real, p.imag] for p in seg.flattened()]
            if pts and flat and abs(flat[0][0] - pts[-1][0]) < 1e-12:
                flat = flat[1:]
            pts.extend(flat)
        if len(pts) >= 2:
            out.append(np.array(pts, float))
    return out


def seg_seg(p0: np.ndarray, p1: np.ndarray, q0: np.ndarray, q1: np.ndarray) -> float:
    """Min distance between two segments."""
    u, v, w = p1 - p0, q1 - q0, p0 - q0
    a, b, c = float(u @ u), float(u @ v), float(v @ v)
    d, e = float(u @ w), float(v @ w)
    denom = a * c - b * b
    sc = (b * e - c * d) / denom if denom > 1e-18 else (-e / b if abs(b) > 1e-12 else 0.0)
    sc = min(1.0, max(0.0, sc))
    tc = (b * sc + e) / c if c > 1e-18 else 0.0
    tc = min(1.0, max(0.0, tc))
    return float(np.linalg.norm(p0 + sc * u - (q0 + tc * v)))


def poly_dist(a: np.ndarray, b: np.ndarray) -> float:
    """Min distance between two polylines."""
    best = float("inf")
    for p, q in zip(a[:-1], a[1:]):
        for r, s in zip(b[:-1], b[1:]):
            best = min(best, seg_seg(p, q, r, s))
    return best


def interp(pts: Sequence[Tuple[float, float]], y: float) -> Optional[float]:
    """Envelope interpolation (mirrors ``interpolate_envelope``)."""
    pts = sorted(pts, key=lambda p: p[1])
    if not pts:
        return None
    if y <= pts[0][1]:
        return pts[0][0]
    if y >= pts[-1][1]:
        return pts[-1][0]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if y0 <= y <= y1:
            return x0 if y1 == y0 else x0 + (x1 - x0) * (y - y0) / (y1 - y0)
    return pts[-1][0]


def dilate_x(env: Sequence[Tuple[float, float]], side: int, r: float) -> List[Tuple[float, float]]:
    """Tool-swept envelope: x shifted by ``side * r``, y-extent grown by ``r``.

    The radius-``r`` disc swept along a silhouette moves every sample outward
    (x + side*r) and adds tangential extrema at the top and bottom (the band
    the tool sweeps past the end of the stroke, x clamped to the end sample).
    """
    if not env:
        return []
    pts = sorted(env, key=lambda q: q[1])
    lo, hi = pts[0][1] - r, pts[-1][1] + r
    end_x = pts[0][0] + side * r if side < 0 else pts[-1][0] + side * r
    return sorted(
        [(x + side * r, y) for x, y in pts] + [(end_x, lo), (end_x, hi)], key=lambda q: q[1]
    )


def ygrow(env: Sequence[Tuple[float, float]], r: float) -> List[Tuple[float, float]]:
    """Same x values, y-extent grown by ``r`` at both ends (x clamps outward)."""
    if not env:
        return []
    pts = sorted(env, key=lambda q: q[1])
    return [(pts[0][0], pts[0][1] - r)] + pts + [(pts[-1][0], pts[-1][1] + r)]


def _penetration(
    ra: Sequence[Tuple[float, float]],
    rb: Sequence[Tuple[float, float]],
    y_low: float,
    y_high: float,
    box_low: float,
    box_high: float,
    window: float,
) -> Optional[float]:
    """Production windowed penetration on the given (possibly dilated) envelopes."""
    if not ra or not rb:
        return None
    s_low = max(y_low - window, box_low)
    s_high = min(y_high + window, box_high)
    ys: List[float] = []
    rxs: List[float] = []
    lxs: List[float] = []
    for y in sorted(
        {s_low, s_high}
        | {y for _x, y in ra if s_low <= y <= s_high}
        | {y for _x, y in rb if s_low <= y <= s_high}
    ):
        rx = interp(ra, y)
        lx = interp(rb, y)
        if rx is None or lx is None:
            continue
        ys.append(y)
        rxs.append(rx)
        lxs.append(lx)
    if not rxs:
        return None
    best = -1e18
    lo = 0
    for k, (y_k, rx) in enumerate(zip(ys, rxs)):
        while ys[lo] < y_k - window:
            lo += 1
        hi = k
        while hi + 1 < len(ys) and ys[hi + 1] <= y_k + window:
            hi += 1
        best = max(best, rx - min(lxs[lo : hi + 1]))
    return best


def _band_pad(env: Sequence[Tuple[float, float]]) -> float:
    """Half the vertical sample step of a band-extreme envelope.

    Derived from the envelope's own extent by default (``(y_max - y_min) /
    (n - 1) / 2``), so the model needs no catalog metadata and works at any
    band count. ``KERN_PROBE_BAND_STEP`` overrides it with an explicit step so
    the density sweep is reproducible from one catalog.
    """
    override = os.environ.get("KERN_PROBE_BAND_STEP")
    if override:
        return float(override) / 2.0
    ys = [y for _x, y in env if math.isfinite(y)]
    if len(ys) < 2:
        return 0.0
    return (max(ys) - min(ys)) / (len(ys) - 1) / 2.0


def dilate_band(
    env: Sequence[Tuple[float, float]], side: int, r: float
) -> List[Tuple[float, float]]:
    """Tool disc + band quantisation: x by ``side*r``, y by ``r + step/2``."""
    pts = sorted(
        (q for q in env if math.isfinite(q[0]) and math.isfinite(q[1])), key=lambda q: q[1]
    )
    if not pts:
        return []
    pad = r + _band_pad(pts)
    lo, hi = pts[0][1] - pad, pts[-1][1] + pad
    end_x = pts[0][0] + side * r if side < 0 else pts[-1][0] + side * r
    return sorted(
        [(x + side * r, y) for x, y in pts] + [(end_x, lo), (end_x, hi)], key=lambda q: q[1]
    )


def make_model(
    x_dilate: bool = True,
    y_dilate: bool = True,
    clearance: bool = False,
    window_floor: float = 0.0,
    ps: Optional[float] = None,
    window_from_tool: bool = False,
    ps_ink_only: bool = False,
    band: bool = False,
    rule: str = "none",
    mpf: float = 0.0,
    cap_fraction: Optional[float] = None,
    cap_clip: bool = False,
):
    """Factory for candidate kerning models over the captured pairs.

    Args:
        x_dilate: shift the facing envelopes outward by the tool radius.
        y_dilate: grow every envelope's y-extent by the tool radius.
        clearance: keep production's inch clearance translation (rL + rR).
        window_floor: floor for the comparison window, em units.
        ps: override for ``kerning_penetration_scale``.
        window_from_tool: floor the window at the pair's tool diameter, which
            makes the windowed scan the exact rectilinear Minkowski overlap of
            the two ink envelopes.
        ps_ink_only: scale only the raw-ink part of the penetration by
            ``penetration_scale``/``recession_scale`` and leave the tool
            allowance structural, so ``ps < 1`` cannot cancel the tool width.
        rule: closure control applied to the kerning offset, which is the
            origin-to-origin **advance** in design (em) units where the line's
            cap height is 1.0 (see ``adv_em``). ``"none"`` (default) = the
            uncapped behaviour; ``"floor"`` = the user's capline-minus-baseline
            floor, ``advance >= (rL + rR) + mpf * cap`` — the pair may not be
            pulled closer than the tool diameter plus a fraction of the cap
            height; ``"floor_em"`` = the same floor without the tool term;
            ``"ceil"`` = an upper bound on the advance (``advance <=
            (1 - mpf) * cap``), i.e. the over-spacing guard;
            ``"R3"`` = the geometric recession bound, ``closure <=
            max(pen_full_window, 0) * rs`` (the penetration re-scanned across
            the pair's full bbox y-range, so the recession branch can no longer
            subtract a y-blind amount).
        mpf: the ``kerning_max_penetration_fraction`` argument used by the rules.

    Returns:
        ``(offset_design, extra_inches)`` for a pair.
    """

    def model(p: Pair) -> Tuple[float, float]:
        rL, rR = p.rL / p.h, p.rR / p.h
        if band:
            grow = lambda e, r, s=-1: dilate_band(e, s, r)  # noqa: E731
            face = lambda e: dilate_band(e, +1, rL)  # noqa: E731
            inf = (
                (lambda r: lambda b: (b[0] - r, b[1] - r, b[2] + r, b[3] + r))(rL),
                (lambda r: lambda b: (b[0] - r, b[1] - r, b[2] + r, b[3] + r))(rR),
            )
        elif x_dilate:
            grow = lambda e, r, s=-1: dilate_x(e, s, r)  # noqa: E731
            face = lambda e: dilate_x(e, +1, rL)  # noqa: E731
            inf = (
                (lambda r: lambda b: (b[0] - r, b[1] - r, b[2] + r, b[3] + r))(rL),
                (lambda r: lambda b: (b[0] - r, b[1] - r, b[2] + r, b[3] + r))(rR),
            )
        elif y_dilate:
            grow = lambda e, r, s=-1: ygrow(e, r)  # noqa: E731
            face = lambda e: ygrow(e, rL)  # noqa: E731
            inf = (
                (lambda b: (b[0], b[1] - rL, b[2], b[3] + rL)),
                (lambda b: (b[0], b[1] - rR, b[2], b[3] + rR)),
            )
        else:
            grow = lambda e, r, s=-1: list(e)  # noqa: E731
            face = lambda e: list(e)  # noqa: E731
            inf = (lambda b: b), (lambda b: b)
        lb_l = inf[0](p.gl.bounding_box)
        lb_r = inf[1](p.gr.bounding_box)
        ra = face(p.gl.right_envelope)
        rb = grow(p.gr.left_envelope, rR)
        if not (ra and rb):
            return (p.fallback_em, p.clearance if clearance else 0.0)
        y_low = max(lb_l[1], lb_r[1])
        y_high = min(lb_l[3], lb_r[3])
        if y_high < y_low:
            return (p.fallback_em, p.clearance if clearance else 0.0)
        box_low = min(lb_l[1], lb_r[1])
        box_high = max(lb_l[3], lb_r[3])
        win = max(p.window, window_floor, (rL + rR) if window_from_tool else 0.0)
        pen = _penetration(ra, rb, y_low, y_high, box_low, box_high, win)
        if pen is None:
            return (p.fallback_em, p.clearance if clearance else 0.0)
        tool = (rL + rR) if x_dilate else 0.0
        if ps_ink_only and pen >= 0:
            scaled = max(pen - tool, 0.0) * (p.ps if ps is None else ps) + min(pen, tool)
        elif ps_ink_only:
            scaled = pen * p.rs
        else:
            scaled = pen * (p.ps if ps is None else ps) if pen >= 0 else pen * p.rs
        if rule == "floor":
            scaled = max(scaled, tool + mpf)
        elif rule == "floor_em":
            scaled = max(scaled, mpf)
        elif rule == "ceil":
            scaled = min(scaled, 1.0 - mpf)
        elif rule == "R3":
            full = _penetration(ra, rb, y_low, y_high, box_low, box_high, box_high - box_low)
            bound = max(full, 0.0) * (p.ps if ps is None else ps)
            scaled = min(scaled, bound) if pen < 0 else scaled
        left_w = p.gl.bounding_box[2] - p.gl.bounding_box[0]
        offset = max(scaled, min(p.min_w, left_w))
        if cap_fraction is not None:
            # Mirror the shipped kernel: FLOOR the advance at the un-kerned ink
            # advance minus (cap_fraction * cap height), where the cap height is
            # 1 em in this frame. A pair that never receded that far is untouched.
            extra = (p.clearance + p.spacing + p.min_gap) / p.h
            want = p.ink_advance_em(cap_clip) - cap_fraction
            offset = max(offset, want - extra)
        return (offset, p.clearance if clearance else 0.0)

    return model


def m_base(p: Pair) -> Tuple[float, float]:
    """Production: raw centreline envelopes, clearance added in the inch frame."""
    return (p.offset, p.clearance)


MODELS: Dict[str, Callable[[Pair], Tuple[float, float]]] = {
    "base": m_base,
    "cap00": make_model(cap_fraction=0.0),
    "clip00": make_model(cap_fraction=0.0, cap_clip=True),
    "clip15": make_model(cap_fraction=0.15, cap_clip=True),
    "clip20": make_model(cap_fraction=0.20, cap_clip=True),
    "cap10": make_model(cap_fraction=0.10),
    "cap15": make_model(cap_fraction=0.15),
    "cap20": make_model(cap_fraction=0.20),
    "cap30": make_model(cap_fraction=0.30),
    "rect": make_model(window_from_tool=True),
    "rectA": make_model(window_from_tool=True, ps_ink_only=True),
    "rectb": make_model(window_from_tool=True, ps_ink_only=True, band=True),
    "rect90": make_model(window_from_tool=True, ps=0.9),
    "rectA90": make_model(window_from_tool=True, ps_ink_only=True, ps=0.9),
    "nowin": make_model(window_from_tool=True, window_floor=1e9),
    "dil": make_model(),
    "dil_x": make_model(y_dilate=False),
    "dil_y": make_model(x_dilate=False, clearance=True),
    "dil_keepclr": make_model(clearance=True),
    "dil_w0": make_model(window_floor=0.0),
    "dil_w08": make_model(window_floor=0.08),
    "dil_ps1": make_model(ps=1.0),
    "port": make_model(x_dilate=False, y_dilate=False),
    "port_clr": make_model(x_dilate=False, y_dilate=False, clearance=True),
    # Closure-control candidates (U6) on top of the proposed rectb geometry.
    "floor0": make_model(window_from_tool=True, ps_ink_only=True, band=True, rule="floor"),
    "floor02": make_model(
        window_from_tool=True, ps_ink_only=True, band=True, rule="floor", mpf=0.02
    ),
    "floor05": make_model(
        window_from_tool=True, ps_ink_only=True, band=True, rule="floor", mpf=0.05
    ),
    "floor10": make_model(
        window_from_tool=True, ps_ink_only=True, band=True, rule="floor", mpf=0.10
    ),
    "floor15": make_model(
        window_from_tool=True, ps_ink_only=True, band=True, rule="floor", mpf=0.15
    ),
    "floor20": make_model(
        window_from_tool=True, ps_ink_only=True, band=True, rule="floor", mpf=0.20
    ),
    "R3": make_model(window_from_tool=True, ps_ink_only=True, band=True, rule="R3"),
    "R1b": make_model(window_from_tool=True, ps_ink_only=True, band=True, rule="ceil", mpf=0.75),
}


# --------------------------------------------------------------------------
# capture
# --------------------------------------------------------------------------
@dataclass
class Pair:
    row: int
    font: str
    text: str
    index: int
    left: str
    right: str
    h: float
    rL: float
    rR: float
    spacing: float
    min_gap: float
    window: float
    min_w: float
    ps: float
    rs: float
    ff: float
    offset: float
    prod_kw: Dict[str, float] = field(default_factory=dict)
    gl: object = None
    gr: object = None
    cl: List[np.ndarray] = field(default_factory=list)
    cr: List[np.ndarray] = field(default_factory=list)

    def ink_advance_em(self, clip: bool = False) -> float:
        """The pair's un-kerned advance in em, the anchor a recession cap needs.

        The shipped kernel anchors this on the leading glyph's *design ink
        width* (bounding box AND envelope extremes) plus one pair diameter,
        measured on the pen centreline, so a negative side bearing counts.
        ``clip=True`` is the diagnostic variant: the width the ink actually
        occupies once the pair is closed to the left glyph's own right edge
        (chains clipped at the bbox right edge), which subtracts the bearing.
        """
        bx = self.gl.bounding_box
        if clip:
            xs = [min(float(pt[0]), bx[2]) for chain in self.cl for pt in chain]
            lo, hi = min(xs), bx[2]
        else:
            xs = [float(pt[0]) for chain in self.cl for pt in chain]
            lo, hi = min(min(xs), bx[0]), bx[2]
        return (hi - lo) + (self.rL + self.rR)

    @property
    def clearance(self) -> float:
        """Production pair floor, inches: 0.5*(dL+dR) = rL + rR."""
        return self.rL + self.rR

    def adv_em(self, offset: float, extra_in: float) -> float:
        """Origin-to-origin advance in design (em) units."""
        return offset + (extra_in + self.spacing + self.min_gap) / self.h

    def ink_gap(self, offset: float, extra_in: float) -> float:
        """True engraved-ink clearance of the pair, inches (0 = touching)."""
        adv = self.adv_em(offset, extra_in)
        shift = np.array([adv, 0.0])
        best = float("inf")
        for a in self.cl:
            for b in self.cr:
                best = min(best, poly_dist(a, b + shift))
        return best * self.h - (self.rL + self.rR)


PAIRS: List[Pair] = []
_CTX: List[dict] = []


def _patch() -> None:
    import os

    import plt_optimizer.generate.font_registry as FR

    cat = os.environ.get("KERN_PROBE_CATALOG")
    if cat:
        FR.PLT_FONT_CATALOG_DIR = Path(cat)
    orig_walk = P._walk_line
    orig_kern = P.kerning_offset

    def walk(
        text,
        target_height_inches,
        font_name,
        cutter_diameter=0.0,
        character_spacing=0.0,
        *args,
        **kw,
    ):  # type: ignore[no-untyped-def]
        frac = kw.get("kerning_min_gap_fraction")
        _CTX.append(
            {
                "text": text,
                "h": target_height_inches,
                "font": font_name,
                "cutter": cutter_diameter,
                "spacing": character_spacing,
                "cutters": kw.get("cutter_diameters"),
                "row_index": kw.get("row_index", 0),
                "min_gap": (P.KERNING_MIN_GAP_FRACTION if frac is None else frac)
                * target_height_inches,
                "pair": 0,
            }
        )
        try:
            return orig_walk(
                text,
                target_height_inches,
                font_name,
                cutter_diameter,
                character_spacing,
                *args,
                **kw,
            )
        finally:
            _CTX.pop()

    def kern(
        left,
        right,
        min_glyph_width_design=0.0,
        window_design=0.0,
        penetration_scale=1.0,
        recession_scale=1.0,
        fallback_fraction=1.0,
        **prod_kw,  # type: ignore[no-untyped-def]
    ):
        """Record the pair, then return the REAL kernel's offset.

        ``prod_kw`` carries the tool-silhouette arguments the production caller
        passes (``tool_radius`` / ``right_tool_radius`` / ``pair_floor_design``),
        so the captured ``offset`` is the implemented advance and the probe's
        ``base`` model measures the shipped behaviour, not a replay of it.
        """
        out = orig_kern(
            left,
            right,
            min_glyph_width_design,
            window_design,
            penetration_scale,
            recession_scale,
            fallback_fraction,
            **prod_kw,
        )
        ctx = _CTX[-1] if _CTX else {}
        text = str(ctx.get("text", ""))
        seq: List[Tuple[int, str, str]] = []
        pos = 0
        for word in text.split(" "):
            seq.extend((pos + i, word[i], word[i + 1]) for i in range(len(word) - 1))
            pos += len(word) + 1
        k = int(ctx.get("pair", 0))
        ctx["pair"] = k + 1
        li = seq[k][0] if k < len(seq) else None
        left_c, right_c = (seq[k][1], seq[k][2]) if k < len(seq) else ("?", "?")
        d = ctx.get("cutters")
        rL = rR = float(ctx.get("cutter", 0.0)) / 2.0
        if d is not None and li is not None and li + 1 < len(d):
            rL, rR = float(d[li]) / 2.0, float(d[li + 1]) / 2.0
        PAIRS.append(
            Pair(
                row=int(ctx.get("row_index", 0)),
                font=str(ctx.get("font", "?")),
                text=text,
                index=k,
                left=left_c,
                right=right_c,
                h=float(ctx.get("h", 1.0)),
                rL=rL,
                rR=rR,
                spacing=float(ctx.get("spacing", 0.0)),
                min_gap=float(ctx.get("min_gap", 0.0)),
                window=float(window_design),
                min_w=float(min_glyph_width_design),
                ps=float(penetration_scale),
                rs=float(recession_scale),
                ff=float(fallback_fraction),
                offset=float(out),
                prod_kw={k: float(v) for k, v in prod_kw.items() if isinstance(v, (int, float))},
                gl=left,
                gr=right,
                cl=chains(left.block),
                cr=chains(right.block),
            )
        )
        return out

    P._walk_line = walk  # type: ignore[assignment]
    P.kerning_offset = kern  # type: ignore[assignment]


def main() -> None:
    import os

    argv = list(sys.argv[1:])
    models = ["base", "dil"]
    verbose = "--verbose" in argv
    runs: List[Dict[str, float]] = [{}]
    if "--heights" in argv:
        i = argv.index("--heights")
        runs = [{"text_height": float(v)} for v in argv[i + 1].split(",")]
        del argv[i : i + 2]
    if "--sweep" in argv:
        i = argv.index("--sweep")
        key, _, vals = argv[i + 1].partition("=")
        runs = [{key: float(v)} for v in vals.split(",")]
        del argv[i : i + 2]
    fixed: Dict[str, float] = {}
    for tok in list(argv):
        if tok.startswith("--set"):
            i = argv.index(tok)
            key, _, val = argv[i + 1].partition("=")
            fixed[key] = float(val)
            del argv[i : i + 2]
    runs = [{**fixed, **r} for r in runs]
    if "--catalog" in argv:
        i = argv.index("--catalog")
        os.environ["KERN_PROBE_CATALOG"] = argv[i + 1]
        del argv[i : i + 2]
    if "--models" in argv:
        i = argv.index("--models")
        models = argv[i + 1].split(",")
        del argv[i : i + 2]
    debug = None
    if "--debug" in argv:
        i = argv.index("--debug")
        debug = argv[i + 1]
        del argv[i : i + 2]
    if verbose:
        argv = [a for a in argv if a != "--verbose"]
    _patch()
    dbg = debug
    if any(runs):
        import yaml

        spec_path = Path([a for a in argv if not a.startswith("--")][0])
        raw = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        for ri, over in enumerate(runs):
            job = yaml.safe_load(spec_path.read_text(encoding="utf-8"))["job"]
            job.update(over)
            job.pop("material", None)
            hgt = float(job.get("text_height", 1.0))
            job["width"] = 12.0 + 6.0 * hgt
            job["height"] = 3.0 + 3.0 * hgt
            for lab in job.get("labels", []):
                lab["text_height"] = hgt
                lab.pop("width", None)
                lab.pop("height", None)
            tmp = REPO / ".probe" / f"run{ri}_{spec_path.stem}.yaml"
            tmp.write_text(yaml.safe_dump({**raw, "job": job}), encoding="utf-8")
            rc = _generate([a if a != str(spec_path) else str(tmp) for a in argv], models)
            if rc not in (0, None):
                raise SystemExit(f"generate exited with {rc}")
            label = " ".join(f"{k}={v:g}" for k, v in sorted(over.items()))
            print(f"\n{'=' * 30} {label} {'=' * 30}")
            report(models)
            if dbg:
                font_name, _, pr = dbg.partition(":")
                debug_pair(font_name, pr)
        return
    if "--no-plots" not in argv:
        argv = [*argv, "--no-plots"]
    rc = _generate(argv, models)
    if rc not in (0, None):
        raise SystemExit(f"generate exited with {rc}")
    report(models)
    if debug:
        font_name, _, pr = debug.partition(":")
        debug_pair(font_name, pr)


def _generate(argv: List[str], models: List[str]) -> object:
    """Run the CLI generate pipeline with the capture patch installed."""
    _patch()
    PAIRS.clear()
    _CTX.clear()
    if "--no-plots" not in argv:
        argv = [*argv, "--no-plots"]
    sys.argv = ["main.py", "generate", *argv]
    import main as cli  # noqa: E402

    return cli.main()


def report(models: List[str]) -> None:
    """Print the per-pair gap/advance table for the captured pairs."""
    print(f"\ncaptured {len(PAIRS)} kerned pairs")
    rows: Dict[Tuple[str, str], List[Pair]] = {}
    for p in PAIRS:
        rows.setdefault((p.font, p.left + p.right), []).append(p)

    hdr = f"{'pair':>6} {'font':>8} {'h':>6} {'r/h':>6} {'clg':>6} | "
    hdr += " | ".join(f"{m:>15}" for m in models)
    print(hdr)
    worst: Dict[str, Dict[Tuple[str, str], float]] = {m: {} for m in models}
    advs: Dict[str, Dict[Tuple[str, str], float]] = {m: {} for m in models}
    for (font, pair), ps in sorted(rows.items()):
        cells = []
        for m in models:
            gaps, adv = [], []
            for p in ps:
                off, extra = MODELS[m](p)
                gaps.append(p.ink_gap(off, extra))
                adv.append(p.adv_em(off, extra) * p.h)
            g = min(gaps)
            cells.append(f"{g:>+8.4f} {max(adv):>6.4f}")
            worst[m][(font, pair)] = g
            advs[m][(font, pair)] = max(adv)
        p0 = ps[0]
        print(
            f"{pair:>6} {font:>8} {p0.h:>6.3f} {p0.rL / p0.h:>6.3f} {p0.clearance:>6.3f} | "
            + " | ".join(cells)
        )

    print("\nWorst ink gap per pair across fonts (negative = strokes overlap):")
    fonts = sorted({f for f, _ in worst[models[0]]})
    pairs = sorted({p for _, p in worst[models[0]]})
    print(f"{'pair':>6} " + " ".join(f"{m:>12}" for m in models) + "   d_adv(last vs first)")
    for pr in pairs:
        cells = []
        for m in models:
            v = [worst[m][(f, pr)] for f in fonts if (f, pr) in worst[m]]
            cells.append(f"{min(v):>+12.4f}" if v else f"{'-':>12}")
        da = [
            advs[models[-1]][(f, pr)] - advs[models[0]][(f, pr)]
            for f in fonts
            if (f, pr) in advs[models[0]] and (f, pr) in advs[models[-1]]
        ]
        d = f"{min(da):+.4f}..{max(da):+.4f}" if da else "-"
        print(f"{pr:>6} " + " ".join(cells) + f"   {d}")
    print(f"\nthresholds: ink gap < {MIN_GAP_IN:.3f} in = overlap; < {MIN_GAP_EM:.3f} = too tight")
    if "base" in models and len(models) > 1:
        ref = models[-1]
        print(f"\nadvance cost, {ref} vs base (all {len(advs['base'])} captured pairs, em units):")
        deltas = sorted(
            advs[ref][k] - advs["base"][k]
            for k in advs["base"]
            if k in advs[ref] and advs["base"][k] > 0
        )
        n = len(deltas)
        if n:
            hs = [p.h for p in PAIRS]
            h_mean = sum(hs) / len(hs)
            print(
                f"  mean {sum(deltas) / n:+.4f} em ({100 * sum(deltas) / n / h_mean:+.1f}% of cap)"
                f"  median {deltas[n // 2]:+.4f}  min {deltas[0]:+.4f}  max {deltas[-1]:+.4f}"
            )
            print(
                f"  pairs widened: {sum(1 for d in deltas if d > 1e-6)}"
                f"  unchanged: {sum(1 for d in deltas if abs(d) <= 1e-6)}"
                f"  tightened: {sum(1 for d in deltas if d < -1e-6)}"
            )
            for cut in (0.005, 0.02, 0.05, 0.1):
                k = sum(1 for d in deltas if abs(d) > cut)
                print(f"  |delta| > {cut:.3f} em: {k:4d} / {n}")
    for m in models:
        bad = sorted(k for k, v in worst[m].items() if v < MIN_GAP_IN)
        tight = sorted(k for k, v in worst[m].items() if MIN_GAP_IN <= v < MIN_GAP_EM)
        print(f"  {m:>9}: {len(bad):3d} overlap, {len(tight):3d} too tight, of {len(worst[m])}")
        if bad:
            print(f"             overlap: {', '.join(f'{f}-{p}' for f, p in bad)}")


def debug_pair(font: str, pair: str) -> None:
    """Dump every captured detail of one pair for model debugging."""
    for p in PAIRS:
        if p.font != font or p.left + p.right != pair:
            continue
        rL, rR = p.rL / p.h, p.rR / p.h
        print(
            f"\n{font} {pair!r} text={p.text!r} h={p.h} rL={rL:.4f} rR={rR:.4f} "
            f"win={p.window:.4f} min_w={p.min_w} ps={p.ps} rs={p.rs}"
        )
        print(
            f"  L bbox={tuple(round(v, 3) for v in p.gl.bounding_box)} "
            f"R bbox={tuple(round(v, 3) for v in p.gr.bounding_box)}"
        )
        print(f"  L.right_env={[(round(x, 4), round(y, 4)) for x, y in p.gl.right_envelope]}")
        print(f"  R.left_env ={[(round(x, 4), round(y, 4)) for x, y in p.gr.left_envelope]}")
        for name, (off, extra) in (
            ("base", m_base(p)),
            ("dil", MODELS["dil"](p)),
            ("dil_w0", MODELS["dil_w0"](p)),
            ("dil_x", MODELS["dil_x"](p)),
            ("dil_y", MODELS["dil_y"](p)),
            ("dil_keepclr", MODELS["dil_keepclr"](p)),
            ("dil_w08", MODELS["dil_w08"](p)),
            ("rectA90", MODELS["rectA90"](p)),
        ):
            print(
                f"  {name:>7}: off={off:.4f} extra={extra:.4f} "
                f"adv_in={p.adv_em(off, extra) * p.h:.4f} ink_gap={p.ink_gap(off, extra):+.4f} "
                f"[off*h={off * p.h:.4f} sp={p.spacing:.4f} mg={p.min_gap:.4f} r/h={p.rL / p.h:.4f}]"
            )
        # Exact-rect (Minkowski) requirement: the bbox separation, in em, that
        # leaves the two dilated silhouettes exactly touching, per sample height.
        rL, rR = p.rL / p.h, p.rR / p.h
        lb_l = (
            p.gl.bounding_box[0] - rL,
            p.gl.bounding_box[1] - rL,
            p.gl.bounding_box[2] + rL,
            p.gl.bounding_box[3] + rL,
        )
        lb_r = (
            p.gr.bounding_box[0] - rR,
            p.gr.bounding_box[1] - rR,
            p.gr.bounding_box[2] + rR,
            p.gr.bounding_box[3] + rR,
        )
        lo = max(lb_l[1], lb_r[1])
        hi = min(lb_l[3], lb_r[3])
        yl = p.gl.right_envelope
        yr = p.gr.left_envelope
        ys = sorted({v[1] for v in yl} | {v[1] for v in yr})
        ys = [y for y in ys if lo - 1e-9 <= y <= hi + 1e-9]
        rows = []
        for y in ys:
            xl = interp(yl, y)
            xr = interp(yr, y)
            if xl is None or xr is None:
                continue
            rows.append((xl + rL + xr + rR, y, xl, xr))
        if rows:
            rows.sort(reverse=True)
            req = rows[0][0]
            print(
                f"  bbox+tool separation required (no ink contact): {req:.4f} em "
                f"= {req * p.h:.4f} in; band height = cap/29 = {1 / 29:.4f} em"
            )
            for need, y, xl, xr in rows[:4]:
                print(
                    f"    y={y:.4f} xl={xl:.4f} xr={xr:.4f} required={need:.4f} "
                    f"deficit_vs_dil={need - MODELS['dil'](p)[0]:+.4f}"
                )


if __name__ == "__main__":
    main()
