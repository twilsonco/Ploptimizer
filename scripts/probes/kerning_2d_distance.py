"""2D kerning check: the TRUE engraved ink-to-ink air of every pair vs the target.

WHAT THIS MEASURES
==================
For each kerned pair it lays out a real two-character line through the shipped
renderer (``plt_font_renderer._walk_line``, the only caller of
``kerning_offset``) twice -- once with the module's current ``kerning_offset`` (the
baseline kernel: the rectilinear dilation model documented in
``docs/probes/kerning-tool-width.md``, or whatever that kernel has become when this
probe is re-run), once with the disc-sweep ("2D") kernel this probe proposes,
installed by monkeypatching ``P.kerning_offset`` for the duration of the layout --
and reports, per pair, the kernel advance and the pair's **air delta**: how far the
achieved air sits from the air the job mandates. The advance is what the kernel
asked for; the air delta is what the geometry actually leaves, so the two columns
can disagree and that disagreement is the finding.

INK MODEL
=========
A PLT glyph is a set of pen **centrelines**; the finished label is the ink swept
by a disc of the glyph's own *engraved* radius ``(cutter_diameter +
cutter_buffer_text) / 2`` rolling along them. Straight-line air between the two
glyphs' ink is therefore ``dist(centrelines) - (r_left + r_right)``, and the air
a job mandates -- the only separation the cursor adds on top of the kernel's
advance -- is

    G = character_spacing + kerning_min_gap_fraction * text_height

(``character_spacing`` = 1.5x the engraved diameter, the renderer's convention).
The disc kernel solves that constraint directly: with ``D = G + r_left + r_right``
it slides a disc of radius ``D`` along the left glyph's facing centreline
silhouette and asks how far past the right glyph's it reaches,
``S = max_y [ max_{|t-y| <= min(W, D)} (L(t) + sqrt(D^2 - (t-y)^2)) - R(y) ]``,
then advances ``S - G``. At an equal-height contact (``dy = 0``) that reduces to
the shipped penetration, bit-identically, so only oblique pairs move.

METRICS (``--metric``)
=====================
* ``distance`` (default) -- the ground truth: flatten every stroke of each placed
  glyph to ~0.0005 in samples and take the minimum Euclidean centreline distance,
  minus the engraved diameter, minus ``G``. Nothing in this metric knows about
  envelopes, bands or windows, which is what makes it the referee.
* ``flat`` -- the *rectilinear model's own belief* about the same placed pair:
  grow the facing envelopes as ``dilate_envelope`` does (x by the tool radius,
  y by radius + half the catalog band pitch) and take the windowed
  x-separation ``pen = max_y [ L(y) - max{R(y') : |y'-y| <= W} ]``, the
  penetration the shipped kernel charges at zero offset. The cursor places the
  right glyph at ``advance * text_height + character_spacing + min_gap``, so the
  silhouette air that model believes it left is ``(advance - pen) * text_height
  + G``, i.e. its delta vs the mandated air is ``(advance - pen) * text_height``.
  For a rectilinear kernel with no floor binding that delta is 0.000 by
  construction -- the probe's self-check that it reproduces that model -- while a
  disc kernel goes negative by exactly the rectilinear over-charge it declines to
  pay.

The same pair under both metrics is the over-charge, per pair, in inches
(``distance - flat``): the rectilinear scan charges an oblique contact as if it
were at one height, so its number is high and the true one is low. The y-window
is the dominant term; the part attributable to the square dilation alone is
bounded by ``dilate_envelope``'s own docstring at ``(1 - 1 / sqrt(2)) *
(r_left + r_right)``. A run of this probe measures the whole effect on real glyph
pairs instead of quoting the bound.

READING THE ``air`` COLUMN
==========================
Per-pair cells print ``advance_old->advance_new air_old/air_new``, air in inches,
signed: **positive = over-separated** (the pair is looser than the job asked for,
wasted advance), **negative = under-separated** (the ink is closer than the job
asked for; ``< -engraved_diameter`` is a physical overlap). ``0.000`` means the
pair sits exactly on the target. 0.001 in is two plotter steps at the 1016
units/inch device scale, so single-thousandths are at the noise floor; see the
ceiling below. Sums and worst cases below each font are normalised to **em**
(divided by the text height) so heights are comparable, and the run ends with a
greppable ``GATE over_sep_sum=... worst_under=... pairs=...`` line.

ACCURACY CEILING
================
The measurement is only as good as the stored envelopes. A band stands for the
ink within half a pitch above and below its centre, and the stored x is that
band's extreme over its whole span, so the silhouette a catalog describes sits
*outside* the real ink by a band-quantisation margin that no kernel can see.
Measured on the 23-pair census (`.plans/2026-12-13-kerning-2d-distance-check.md`
section 4): the worst pair's residual is **0.009 em at 64 bands** and **0.004 em
at 128** (0.002 in at h = 0.5), and sub-sampling the disc sweep changes nothing
-- 1x/2x/4x subdivision at 64 bands gives byte-identical sums. Densifying the
catalog halves the residual; densifying the sweep buys nothing. Treat any single
pair inside ~0.01 em (64-band catalog) as "on target", and use ``--catalog`` to
point at a denser extraction when a residual has to be attributed.

Usage (from the repo root; ``.venv/bin/python``, stdlib + the package only)::

    .venv/bin/python scripts/probes/kerning_2d_distance.py \
        --fonts Dino --h 0.5 --windows 0.9 --pairs "L- OX"
    .venv/bin/python scripts/probes/kerning_2d_distance.py \
        --all-fonts --windows 0.9 --out .probe/k2d/census        # 17-font census
    .venv/bin/python scripts/probes/kerning_2d_distance.py \
        --fonts Dino --windows 0.0,0.1,0.3,0.6,0.9 --no-floor    # knob sweep
    .venv/bin/python scripts/probes/kerning_2d_distance.py --metric flat

``--out DIR`` writes ``DIR/pair_metrics.csv`` (one row per pair per kernel) plus
``DIR/run.log`` (this stdout, prefixed by every resolved input: font list, h,
cutter, engraved diameter, target air, catalog, window, subdiv, metric). It
defaults to empty -- nothing is written, stdout only -- so a disposable run
leaves no git dirt; copy the log worth citing into
``docs/probes/results/kerning-2d-distance/``.

Evidence: the rectilinear model this probe measures against is documented, with
its measurements, in ``docs/probes/kerning-tool-width.md`` (its addendum cites
this script); the 2D successor chapter ``docs/probes/kerning-2d-distance.md`` is
written when the kernel lands. Plan:
``.plans/2026-12-13-kerning-2d-distance-check.md``.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from plt_optimizer.generate import plt_font_renderer as P  # noqa: E402
from plt_optimizer.generate.font_registry import load_plt_fonts  # noqa: E402

CFG = json.load(open(REPO / "job-config.json"))

# Set by main() from the resolved inputs; kerning_offset_disc reads them so it
# can be handed to _walk_line as a drop-in kerning_offset.
G_DESIGN = 0.24
FLOOR_WINDOW_AT_TARGET = True
USE_EXT = True
SUBDIV = 1


def _extended(env: Tuple[Tuple[float, float], ...], side: str) -> Tuple[Tuple[float, float], ...]:
    """Extend the envelope's y-domain by half a band at each end (x constant)."""
    if not env:
        return env
    step = P.envelope_band_step(env)
    if step <= 0.0 or not USE_EXT:
        return env
    lo = step / 2.0
    pts = sorted(env, key=lambda p: p[1])
    (x_lo, y_lo), (x_hi, y_hi) = pts[0], pts[-1]
    return ((x_lo, y_lo - lo), *tuple(pts), (x_hi, y_hi + lo))


def _curve(
    env: Tuple[Tuple[float, float], ...], s_low: float, s_high: float
) -> Tuple[List[float], List[float]]:
    """Sample the curve strictly inside its OWN height domain.

    ``_kerning_sample_heights`` adds the range endpoints and
    ``interpolate_envelope`` clamps outside the sampled range, which is harmless
    in the flattened scan (a clamped sample is conservative) but fabricates
    phantom silhouette in the disc metric: a hyphen's envelope is one height, so
    sampling "T" against the clamped hyphen at y = 0.72 (no ink there) charges
    the T bar's full reach.
    """
    if not env:
        return [], []
    dom_lo = min(y for _x, y in env)
    dom_hi = max(y for _x, y in env)
    s_low = max(s_low, dom_lo)
    s_high = min(s_high, dom_hi)
    if s_high < s_low:
        return [], []
    heights = P._kerning_sample_heights(env, env, s_low, s_high)
    if SUBDIV > 1:
        step = (s_high - s_low) / (len(heights) * SUBDIV)
        extra = {s_low + step * (i + 0.5) for i in range(len(heights) * SUBDIV)}
        heights = sorted(set(heights) | extra)
    ys: List[float] = []
    xs: List[float] = []
    for y in heights:
        x = P.interpolate_envelope(env, y)
        if x is None:
            continue
        ys.append(y)
        xs.append(x)
    return ys, xs


def kerning_offset_disc(
    left: P._GlyphGeometry,
    right: P._GlyphGeometry,
    min_glyph_width_design: float = 0.0,
    window_design: float = 0.0,
    penetration_scale: float = 1.0,
    recession_scale: float = 1.0,
    fallback_fraction: float = 1.0,
    tool_radius: float = 0.0,
    right_tool_radius: Optional[float] = None,
    pair_floor_design: float = 0.0,
) -> float:
    """Straight-line (disc-sweep) kerning; same signature, units and floors.

    Mirrors :func:`plt_font_renderer.kerning_offset` so ``_walk_line`` can call
    it unmodified: design units, em frame (cap height = 1.0), the same
    penetration/recession scaling applied to the tool-dilated quantity, and the
    same ``min_glyph_width`` / ``pair_floor`` clamps and width-based fallback.
    """
    left_box = left.bounding_box
    right_box = right.bounding_box
    left_width = left_box[2] - left_box[0]
    left_radius = tool_radius if tool_radius > 0.0 else 0.0
    right_radius = (
        left_radius if right_tool_radius is None or right_tool_radius < 0.0 else right_tool_radius
    )
    tool = left_radius + right_radius
    G = G_DESIGN
    D = G + tool  # the centreline curves must be this far apart
    # A contact further apart in y than D can never be the closest pair, so a
    # window narrower than the target blinds the kernel: floor it at D.
    window = max(window_design, D) if FLOOR_WINDOW_AT_TARGET else window_design
    advance_floor = min(left_width, min_glyph_width_design)
    pair_floor = pair_floor_design if pair_floor_design > 0.0 else 0.0
    y_low = max(left_box[1], right_box[1])
    y_high = min(left_box[3], right_box[3])
    if y_high >= y_low and left.right_envelope and right.left_envelope:
        left_env = _extended(left.right_envelope, "right")
        right_env = _extended(right.left_envelope, "left")
        lo_all = min(left_box[1], right_box[1])
        hi_all = max(left_box[3], right_box[3])
        reach = min(window, D)
        r_ys, r_xs = _curve(right_env, max(y_low - reach, lo_all), min(y_high + reach, hi_all))
        l_ys, l_xs = _curve(left_env, lo_all - reach, hi_all + reach)
        if r_ys and l_ys:
            sweep = float("-inf")
            lo = 0
            hi = 0
            for y_k, r_x in zip(r_ys, r_xs):
                while lo < len(l_ys) and l_ys[lo] < y_k - reach:
                    lo += 1
                if lo >= len(l_ys):
                    continue
                hi = max(hi, lo)
                while hi + 1 < len(l_ys) and l_ys[hi + 1] <= y_k + reach:
                    hi += 1
                best = float("-inf")
                for j in range(lo, hi + 1):
                    dy = l_ys[j] - y_k
                    v = l_xs[j] + math.sqrt(max(0.0, D * D - dy * dy))
                    if v > best:
                        best = v
                if best == float("-inf"):
                    continue
                sweep = max(sweep, best - r_x)
            if sweep != float("-inf"):
                penetration = sweep - G  # the shipped-kernel quantity at dy = 0
                scaled = (
                    max(penetration - tool, 0.0) * penetration_scale + min(penetration, tool)
                    if penetration >= 0.0
                    else penetration * recession_scale
                )
                return max(scaled, advance_floor, pair_floor)
    return max(
        max(left_width, min_glyph_width_design) * fallback_fraction + tool,
        pair_floor,
    )


_ORIG = P.kerning_offset

#: The 23-pair census of docs/probes/kerning-tool-width.md (first 23 rows; the
#: tail pairs are the recession controls), plus the 19 recession/oblique controls
#: added while the disc kernel was under study.
PAIRS: List[Tuple[str, str]] = [
    ("L", "-"),
    ("L", "4"),
    ("T", "-"),
    ("F", "-"),
    ("E", "-"),
    ("O", "X"),
    ("Y", "4"),
    ("A", "V"),
    ("V", "A"),
    ("T", "O"),
    ("T", "e"),
    ("P", "a"),
    ("F", "a"),
    ("Y", "A"),
    ("L", "T"),
    ("C", "-"),
    ("-", "3"),
    ("1", "."),
    ("O", "O"),
    ("H", "H"),
    ("n", "n"),
    ("0", "0"),
    ("A", "T"),
    ("r", "y"),
    ("W", "A"),
    ("s", "t"),
    ("x", "Y"),
    ("V", ","),
    ("7", "1"),
    ("S", "7"),
    ("1", "O"),
    ("O", "C"),
    ("O", "G"),
    ("C", "O"),
    ("T", "7"),
    ("1", "T"),
    ("O", "-"),
    ("o", "-"),
    ("k", "-"),
    ("Z", "-"),
    ("2", "-"),
    ("-", "T"),
]
#: The V4 census is the first 23 pairs (`--pairs` with a 23-pair spec reproduces it).


def _pts(chains: Sequence[Sequence[complex]], step: float = 0.0005) -> List[complex]:
    """Flatten polyline chains to samples no more than ``step`` apart."""
    out: List[complex] = []
    for ch in chains:
        for p, q in zip(ch, ch[1:]):
            n = max(1, int(abs(q - p) / step) + 1)
            out.extend(p + (q - p) * (k / n) for k in range(n))
        out.append(ch[-1])
    return out


def _min_d(a: List[complex], b: List[complex]) -> float:
    """Minimum Euclidean distance between two point clouds (inches)."""
    best = float("inf")
    for p in a:
        for q in b:
            d = abs(p - q)
            if d < best:
                best = d
    return best


def _flat_pen_design(args: Sequence[Any], kwargs: Dict[str, Any]) -> float:
    """Rectilinear penetration (design units) of the pair a kernel call measured.

    Re-implements the windowed scan the shipped model charges -- facing envelopes
    dilated by ``dilate_envelope`` (x by the tool radius, y by radius + half the
    band pitch), then ``max_y [ L(y) - max{R(y') : |y'-y| <= W} ]`` over the
    overlapping heights extended by the window, clamped to the union bbox -- so
    ``--metric flat`` reports the air THAT model believes it left. The scan is
    ``O(n^2)`` in the band count on purpose: at 64-128 bands a windowed max is not
    worth a data structure in a probe.
    """
    dilate = getattr(P, "dilate_envelope", None)
    if dilate is None:
        raise SystemExit(
            "--metric flat needs plt_font_renderer.dilate_envelope (the rectilinear "
            "dilation). It is no longer in the module, so the flat model no longer "
            "exists to compare against: use --metric distance."
        )
    left, right = args[0], args[1]
    window = float(args[3]) if len(args) > 3 else float(kwargs.get("window_design", 0.0))
    r_left = float(kwargs.get("tool_radius", 0.0) or 0.0)
    raw_right = kwargs.get("right_tool_radius")
    r_right = r_left if raw_right is None else float(raw_right)
    left_env = dilate(left.right_envelope, "right", r_left)
    right_env = dilate(right.left_envelope, "left", r_right)
    left_box = left.bounding_box
    right_box = right.bounding_box
    y_low = max(left_box[1], right_box[1])
    y_high = min(left_box[3], right_box[3])
    if y_high < y_low or not left_env or not right_env:
        return 0.0
    lo_all = min(left_box[1], right_box[1])
    hi_all = max(left_box[3], right_box[3])
    s_low = max(y_low - window, lo_all)
    s_high = min(y_high + window, hi_all)
    r_samples: List[Tuple[float, float]] = []
    for y in P._kerning_sample_heights(right_env, right_env, s_low, s_high):
        x = P.interpolate_envelope(right_env, y)
        if x is not None:
            r_samples.append((y, x))
    pen = float("-inf")
    for y in P._kerning_sample_heights(left_env, right_env, s_low, s_high):
        l_x = P.interpolate_envelope(left_env, y)
        if l_x is None:
            continue
        best = float("-inf")
        for y_r, x_r in r_samples:
            if abs(y_r - y) <= window and x_r > best:
                best = x_r
        if best == float("-inf"):
            continue
        pen = max(pen, l_x - best)
    return 0.0 if pen == float("-inf") else pen


def measure_pair(
    font: str,
    a: str,
    b: str,
    *,
    height: float,
    engraved: float,
    spacing: float,
    min_gap: float,
    window: float,
    catalog: Path,
    kernel: Any,
    metric: str,
) -> Tuple[float, float]:
    """Lay ``a`` + ``b`` out under ``kernel`` and return (air delta in, advance design).

    The air delta is in inches and signed (positive = over-separated, see the
    module docstring): the minimum ink-to-ink distance of the emitted geometry
    minus the engraved diameter minus the mandated air, under ``--metric
    distance``; the rectilinear model's own air minus the mandated air under
    ``--metric flat``.
    """
    captured: List[Tuple[float, float]] = []

    def _capture(*args: Any, **kwargs: Any) -> float:
        offset = kernel(*args, **kwargs)
        pen = _flat_pen_design(args, kwargs) if metric == "flat" else float("nan")
        captured.append((offset, pen))
        return offset

    target_air = spacing + min_gap * height
    P.kerning_offset = _capture
    try:
        block, _width, glyphs = P._walk_line(
            a + b,
            height,
            font,
            cutter_diameter=engraved,
            character_spacing=spacing,
            space_width_fraction=0.7,
            kerning_window_fraction=window,
            kerning_min_gap_fraction=min_gap,
            library_dir=catalog,
            fonts_dir=None,
        )
    finally:
        P.kerning_offset = _ORIG
    if not captured:  # a pair the renderer did not kern (single glyph, marker path)
        return float("nan"), 0.0
    advance, pen = captured[0]
    if metric == "flat":
        # The cursor places the right glyph's origin at
        # ``advance * height + character_spacing + min_gap * height`` and ``pen``
        # is the silhouette penetration at zero offset, so the silhouette air the
        # rectilinear model believes it left is ``(advance - pen) * height +
        # target_air``: the mandated separation is charged by the cursor, not by
        # the kernel, so the delta vs the target is the first term alone.
        return (advance - pen) * height, advance
    pa: List[complex] = []
    pb: List[complex] = []
    for i in glyphs[0][1]:
        pa.extend(_pts(block.strokes[i].polyline_chains()))
    for i in glyphs[1][1]:
        pb.extend(_pts(block.strokes[i].polyline_chains()))
    return _min_d(pa, pb) - engraved - target_air, advance


def _parse_pairs(spec: str) -> List[Tuple[str, str]]:
    """Parse ``--pairs``: space- or ``;``-separated, each pair ``L-`` or ``L,-``."""
    out: List[Tuple[str, str]] = []
    for token in spec.replace(";", " ").split():
        if "," in token:
            left, right = token.split(",", 1)
        elif len(token) == 2:
            left, right = token[0], token[1]
        else:
            raise SystemExit(
                f"--pairs: cannot read {token!r}; write 'L-', 'L,-', or 'L- OX' (2 chars each)"
            )
        out.append((left, right))
    return out


def _catalog_fonts(catalog: Path) -> List[str]:
    """Every font the catalog directory ships (``--all-fonts``), sorted."""
    if not catalog.is_dir():
        raise SystemExit(f"--catalog: {catalog} is not a directory")
    fonts = sorted(path.stem for path in catalog.glob("*.json"))
    if not fonts:
        raise SystemExit(f"--catalog: no font JSON files in {catalog}")
    return fonts


def main() -> None:
    """Run the census: per-pair rows, per-font summary, per-window TOTAL + GATE."""
    global G_DESIGN, FLOOR_WINDOW_AT_TARGET, USE_EXT, SUBDIV

    ap = argparse.ArgumentParser(
        prog="kerning_2d_distance.py",
        description=(
            "Measure the TRUE engraved ink-to-ink air of every kerned pair against "
            "the mandated target air, under the module's current kerning kernel and "
            "under the disc-sweep (2D) kernel."
        ),
        epilog=(
            "air delta: positive = over-separated (wasted advance), negative = "
            "under-separated (ink closer than the job asked for). See the module "
            "docstring for the ink model and the band-quantisation ceiling."
        ),
    )
    ap.add_argument("--fonts", default="Dino,Helv1", help="comma-separated font names")
    ap.add_argument("--all-fonts", action="store_true", help="every font in --catalog")
    ap.add_argument("--h", type=float, default=0.5, help="text height (inches)")
    ap.add_argument(
        "--cutter",
        type=float,
        default=0.06,
        help="PHYSICAL cutter diameter (inches); cutter_buffer_text is added on top",
    )
    ap.add_argument("--windows", default="0.9", help="comma-separated kerning_window_fraction")
    ap.add_argument(
        "--catalog",
        default=str(REPO / "fonts/VP-EL-fonts/catalog"),
        help="catalog dir; a denser extraction (more bands) tightens the ceiling",
    )
    ap.add_argument(
        "--no-floor",
        action="store_true",
        help="do not floor the disc kernel's window at D = G + rL + rR (knob sweep)",
    )
    ap.add_argument(
        "--no-ext", action="store_true", help="do not extend envelopes by half a band (band slack)"
    )
    ap.add_argument(
        "--pairs",
        default="",
        help="pairs to measure, 'L- OX' or 'L,-;O,X'; empty = the full built-in census",
    )
    ap.add_argument("--timing", action="store_true", help="time the two kernels (2000 calls)")
    ap.add_argument("--subdiv", type=int, default=1, help="disc-sweep sub-samples per stored band")
    ap.add_argument(
        "--metric",
        choices=("flat", "distance"),
        default="distance",
        help="'distance' = true ink-to-ink; 'flat' = the rectilinear model's own air",
    )
    ap.add_argument(
        "--floor-clearance",
        action="store_true",
        help="pass the production structural pair floor min(character_spacing, "
        "KERN_PAIR_FLOOR_CAP_FRACTION * pair diameter) to the kernels (default: 0)",
    )
    ap.add_argument(
        "--out",
        default="",
        help="write pair_metrics.csv + run.log here (empty = stdout only, writes nothing)",
    )
    args = ap.parse_args()

    FLOOR_WINDOW_AT_TARGET = not args.no_floor
    USE_EXT = not args.no_ext
    SUBDIV = args.subdiv

    catalog = Path(args.catalog)
    fonts = _catalog_fonts(catalog) if args.all_fonts else args.fonts.split(",")
    windows = [float(w) for w in args.windows.split(",")]
    pairs = _parse_pairs(args.pairs) if args.pairs else PAIRS

    height = args.h
    engraved = args.cutter + float(CFG["cutter_buffer_text"])
    spacing = 1.5 * engraved
    min_gap = float(CFG["kerning_min_gap_fraction"])
    scale = height
    G_DESIGN = (spacing + min_gap * height) / scale
    r = engraved / scale / 2.0
    pair_floor = (
        min(spacing, P.KERN_PAIR_FLOOR_CAP_FRACTION * engraved) / scale
        if args.floor_clearance
        else 0.0
    )

    log: List[str] = []

    def emit(line: str = "") -> None:
        print(line)
        log.append(line)

    emit(
        f"h={height} engraved={engraved:.4f}in target air g={G_DESIGN * scale:.4f}in "
        f"({G_DESIGN:.4f} design) tool={2 * r:.4f} design window-floor@target="
        f"{FLOOR_WINDOW_AT_TARGET} band-slack-extension={USE_EXT} subdiv={SUBDIV} "
        f"metric={args.metric} pair-floor-design={pair_floor:.4f}"
    )

    csv_rows: List[Dict[str, Any]] = []
    for w in windows:
        win = 0.5 * w
        emit(f"\n=== kerning_window_fraction={w} (kernel window={win:.4f} design) ===")
        per_font: Dict[str, List[Tuple[float, float]]] = {}
        for font in fonts:
            load_plt_fonts(catalog)
            rows: List[Tuple[float, float]] = []
            emit(f"\n--- {font}   (advance old->new | {args.metric} air delta old->new, inches)")
            for a, b in pairs:
                glyph_left = P._glyph_entry(str(catalog), font, a)
                glyph_right = P._glyph_entry(str(catalog), font, b)
                kw: Dict[str, Any] = {
                    "tool_radius": r,
                    "right_tool_radius": r,
                    "pair_floor_design": pair_floor,
                }
                old_adv = _ORIG(glyph_left, glyph_right, 0.0, win, 1.0, 1.0, 1.0, **kw)
                d_old, adv_old = measure_pair(
                    font,
                    a,
                    b,
                    height=height,
                    engraved=engraved,
                    spacing=spacing,
                    min_gap=min_gap,
                    window=w,
                    catalog=catalog,
                    kernel=_ORIG,
                    metric=args.metric,
                )
                new_adv = kerning_offset_disc(
                    glyph_left, glyph_right, 0.0, win, 1.0, 1.0, 1.0, **kw
                )
                d_new, adv_new = measure_pair(
                    font,
                    a,
                    b,
                    height=height,
                    engraved=engraved,
                    spacing=spacing,
                    min_gap=min_gap,
                    window=w,
                    catalog=catalog,
                    kernel=kerning_offset_disc,
                    metric=args.metric,
                )
                rows.append((d_old, d_new))
                for kernel, delta, adv in (("shipped", d_old, adv_old), ("disc", d_new, adv_new)):
                    csv_rows.append(
                        {
                            "font": font,
                            "pair": a + b,
                            "window": w,
                            "metric": args.metric,
                            "kernel": kernel,
                            "advance_design": round(adv, 6),
                            "direct_kernel_advance_design": round(
                                old_adv if kernel == "shipped" else new_adv, 6
                            ),
                            "air_delta_in": round(delta, 6),
                            "air_delta_em": round(delta / height, 6),
                        }
                    )
                emit(f"{a + b:>4} {old_adv:.3f}->{new_adv:.3f} {d_old:+.3f}/{d_new:+.3f}")
            per_font[font] = rows

        emit(
            f"\n{'font':<12}{'pairs':>6}  {'over-sep sum em':>20}  "
            f"{'under-sep sum em':>20}  {'worst over':>11}  {'worst under':>12}"
        )
        tot_pairs = 0
        tot_over_old = tot_over_new = tot_under_old = tot_under_new = 0.0
        tot_worst_over = 0.0
        tot_worst_under = 0.0
        for font, rows in per_font.items():
            over_old = sum(max(0.0, d) for d, _ in rows) / height
            over_new = sum(max(0.0, d) for _, d in rows) / height
            under_old = sum(max(0.0, -d) for d, _ in rows) / height
            under_new = sum(max(0.0, -d) for _, d in rows) / height
            worst_over = max(max(0.0, d) for _, d in rows) / height
            worst_under = min(min(0.0, d) for _, d in rows) / height
            tot_pairs += len(rows)
            tot_over_old += over_old
            tot_over_new += over_new
            tot_under_old += under_old
            tot_under_new += under_new
            tot_worst_over = max(tot_worst_over, worst_over)
            tot_worst_under = min(tot_worst_under, worst_under)
            emit(
                f"{font:<12}{len(rows):>6}  {over_old:>9.3f} -> {over_new:<9.3f}  "
                f"{under_old:>9.3f} -> {under_new:<9.3f}  {worst_over:>11.3f}  "
                f"{worst_under:>12.3f}"
            )
        emit(
            f"{'TOTAL':<12}{tot_pairs:>6}  {tot_over_old:>9.3f} -> {tot_over_new:<9.3f}  "
            f"{tot_under_old:>9.3f} -> {tot_under_new:<9.3f}  {tot_worst_over:>11.3f}  "
            f"{tot_worst_under:>12.3f}"
        )
        emit(
            f"GATE over_sep_sum={tot_over_new:.3f}em worst_under={tot_worst_under:.3f}em "
            f"pairs={tot_pairs} window={w} metric={args.metric}"
        )

    if args.timing:
        load_plt_fonts(catalog)
        glyph_left = P._glyph_entry(str(catalog), fonts[0], "W")
        glyph_right = P._glyph_entry(str(catalog), fonts[0], "A")
        kw: Dict[str, Any] = {
            "tool_radius": r,
            "right_tool_radius": r,
            "pair_floor_design": pair_floor,
        }
        emit("")
        for label, fn in (("shipped", _ORIG), ("disc", kerning_offset_disc)):
            t0 = time.perf_counter()
            for _ in range(2000):
                fn(glyph_left, glyph_right, 0.0, 0.45, 1.0, 1.0, 1.0, **kw)
            emit(f"{label:>8}: {(time.perf_counter() - t0) / 2000 * 1e6:.1f} us/pair")

    if args.out:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        csv_path = out_dir / "pair_metrics.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "font",
                    "pair",
                    "window",
                    "metric",
                    "kernel",
                    "advance_design",
                    "direct_kernel_advance_design",
                    "air_delta_in",
                    "air_delta_em",
                ],
            )
            writer.writeheader()
            writer.writerows(csv_rows)
        header = [
            "kerning_2d_distance.py run",
            f"argv: {' '.join(sys.argv[1:])}",
            f"fonts ({len(fonts)}): {','.join(fonts)}",
            f"h={height} cutter_physical={args.cutter} cutter_buffer_text="
            f"{CFG['cutter_buffer_text']} engraved_diameter={engraved:.6f}",
            f"character_spacing={spacing:.6f} kerning_min_gap_fraction={min_gap} "
            f"target_air_in={G_DESIGN * scale:.6f} target_air_design={G_DESIGN:.6f}",
            f"tool_radius_design={r:.6f} catalog={catalog} windows={windows} "
            f"kerning_window_floor_at_target={FLOOR_WINDOW_AT_TARGET} "
            f"band_slack_extension={USE_EXT} subdiv={SUBDIV} metric={args.metric} "
            f"pair_floor_design={pair_floor:.6f} "
            f"pair_floor_enabled={args.floor_clearance}",
            f"pairs ({len(pairs)}): {' '.join(a + b for a, b in pairs)}",
            "",
        ]
        (out_dir / "run.log").write_text("\n".join(header + log) + "\n", encoding="utf-8")
        print(f"\nwrote {csv_path} ({len(csv_rows)} rows) and {out_dir / 'run.log'}")


if __name__ == "__main__":
    main()
