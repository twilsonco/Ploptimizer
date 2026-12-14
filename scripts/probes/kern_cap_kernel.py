"""Pair-level effect of `kerning_max_recession_fraction`, measured through the kernel.

The line-width probe shows what a cap costs a whole line; this one shows what it buys a
pair. For every adjacent pair in a corpus of real strings, per catalogue font, it calls
the shipped `kerning_offset` twice -- once with the shipped default (cap = 1.0 cap height,
inert) and once at each swept cap -- passing the same radii, window floor, pair floor and
minimum gap the renderer passes, and reports:

* the advance at each cap, in inches;
* the **engraved silhouette gap** at each cap: how far apart the two dilated envelopes
  are at the height where they come closest. Negative means the two engraved tools' ink
  overlaps on the machine; that gap is the pair's air.

Radii are derived from the engraved tool (cutter diameter + `cutter_buffer_text`) and
converted to design units by the render scale, so em, cap height and cap-to-baseline are
one number -- the normalized catalogue frame. Anchoring the cap in inches divided by the
text height in inches is the frame that hid this knob's effect in an earlier probe.

Usage:
    MPLBACKEND=Agg .venv/bin/python -u scripts/probes/kern_cap_kernel.py \
        [--caps 1.0,0.2,0.1,0.0] [--heights 0.5,1.0] [--min-gap 0.06]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from plt_optimizer.generate.font_registry import PLT_FONT_CATALOG_DIR, load_plt_fonts  # noqa: E402
from plt_optimizer.generate.plt_font_renderer import dilate_envelope, kerning_offset  # noqa: E402

# Shop tool: 0.0625 in cutter + 0.015 in text buffer = 0.0775 in engraved diameter.
CUTTER_IN = 0.0625
BUFFER_IN = 0.015
TOOL_IN = CUTTER_IN + BUFFER_IN

# The reported stacked pairs first, then ordinary neighbours so the cost column measures
# "who pays" and not only "what is the worst case".
STRINGS = ("L4", "L-", "-3", "C-", "4.", "AV", "VA", "To", "WPM", "1834", "ATE", "Hello")
CAP_HEIGHT_UNITS = 1000.0  # normalized catalogue frame: cap height == 1000 units
MIN_GAP_FRACTION = 0.015  # the shipped kerning_min_gap_fraction, a cursor term
CHARACTER_SPACING_IN = 0.05  # the shipped character_spacing default
MIN_GLYPH_WIDTH_FRACTION = 0.025  # the shipped min_glyph_width_fraction

PairKey = Tuple[str, str, str]
Row = Tuple[float, PairKey, float, float]


def _glyph_entry(font: object, char: str) -> object:
    """The catalogue entry for one character, or None when the font lacks it."""
    return getattr(font, "characters", {}).get(char)


def _silhouette_gap(left: object, right: object, advance: float, r_design: float) -> float:
    """Closest engraved distance between two dilated silhouettes, in design units.

    The pair's air at the contact that matters: the leading glyph's dilated right
    edge minus the trailing glyph's dilated left edge, minimized over the heights the
    two glyphs share (the window the kernel's own scan floors at the pair diameter).
    """
    left_env = getattr(left, "right_envelope", None)
    right_env = getattr(right, "left_envelope", None)
    if not left_env or not right_env:
        return float("nan")
    left_dilated = dilate_envelope(left_env, "right", r_design)
    right_dilated = dilate_envelope(right_env, "left", r_design)
    # Air = how far the advance separates the two dilated silhouettes at the
    # height where they come closest: advance minus the penetration (the leading
    # glyph's dilated right edge reaching past the trailing glyph's dilated left
    # edge). Negative = the two engraved tools' ink overlaps.
    penetration = float("-inf")
    for x, y in left_dilated:
        for ox, oy in right_dilated:
            if abs(y - oy) > 2.0 * r_design:
                continue
            penetration = max(penetration, x - ox)
    return float("nan") if penetration == float("-inf") else advance - penetration


def _pair_advance(
    left: object,
    right: object,
    cap: float,
    r_design: float,
    pair_floor: float,
    height: float,
) -> float:  # noqa: ARG001 - height documents the renderer's min-gap term
    """One pair's advance at one cap, with the renderer's own floors.

    Args:
        left: the leading glyph entry.
        right: the trailing glyph entry.
        cap: the recession cap in cap heights (1.0 = no cap).
        r_design: the engraved tool radius in design units.
        pair_floor: the structural pair floor in design units.
        height: the text height in inches, for the min-gap conversion.
    """
    return kerning_offset(
        left,  # type: ignore[arg-type]
        right,  # type: ignore[arg-type]
        min_glyph_width_design=MIN_GLYPH_WIDTH_FRACTION * CAP_HEIGHT_UNITS,
        window_design=2.0 * r_design,
        tool_radius=r_design,
        right_tool_radius=r_design,
        pair_floor_design=pair_floor,
        max_recession_design=cap * CAP_HEIGHT_UNITS,
    )


def main(argv: List[str]) -> int:
    """Sweep caps over every adjacent pair of the corpus, per font."""
    caps = [1.0, 0.2, 0.1, 0.0]
    heights = [0.5, 1.0]
    report_gap = 0.06
    if "--caps" in argv:
        caps = [float(v) for v in argv[argv.index("--caps") + 1].split(",")]
    if "--heights" in argv:
        heights = [float(v) for v in argv[argv.index("--heights") + 1].split(",")]
    if "--min-gap" in argv:
        report_gap = float(argv[argv.index("--min-gap") + 1])
    fonts = dict(load_plt_fonts(PLT_FONT_CATALOG_DIR))
    print(
        f"fonts: {len(fonts)}  strings: {len(STRINGS)}  tool: {TOOL_IN:g} in diameter\n"
        f"caps: {caps}  heights: {heights}"
        f"  (advance/gap in INCHES; negative gap = the two tools' ink overlaps)"
    )
    for height in heights:
        print(f"\n=== text height {height:g} in ===")
        rows: List[Row] = []
        for name, font in fonts.items():
            scale = height / float(getattr(font, "font_size", CAP_HEIGHT_UNITS) or CAP_HEIGHT_UNITS)
            r_design = 0.5 * TOOL_IN / scale
            pair_floor = min(CHARACTER_SPACING_IN / scale, 0.05 * 2.0 * r_design)
            glyphs = getattr(font, "characters", {})
            for text in STRINGS:
                for i in range(len(text) - 1):
                    left, right = text[i], text[i + 1]
                    if left not in glyphs or right not in glyphs:
                        continue
                    gl, gr = glyphs[left], glyphs[right]
                    for cap in caps:
                        advance = _pair_advance(gl, gr, cap, r_design, pair_floor, height)
                        gap = _silhouette_gap(gl, gr, advance, r_design)
                        rows.append(
                            (cap, (f"{left}{right}", name, text), advance * scale, gap * scale)
                        )
        by_key: Dict[PairKey, Dict[float, Tuple[float, float]]] = {}
        for cap, key, advance, gap in rows:
            by_key.setdefault(key, {})[cap] = (advance, gap)
        print(
            f"  {'pair':6} {'font':9} " + " ".join(f"{'cap ' + format(c, '.2f'):>18}" for c in caps)
        )
        shown = 0
        for key, per_cap in sorted(by_key.items()):
            base_gap = per_cap[caps[0]][1]
            moved = any(
                abs(per_cap[c][0] - per_cap[caps[0]][0]) > 1e-5 for c in caps if c in per_cap
            )
            if not moved and not base_gap < report_gap:
                continue
            cells = " ".join(
                f"{per_cap[c][0]:7.4f}/{per_cap[c][1]:+.4f}" for c in caps if c in per_cap
            )
            print(f"  {key[0]:6} {key[1][:9]:9} {cells}")
            shown += 1
        print(f"  ({shown} rows shown: pairs that move, or a base gap under {report_gap:g} in)")
        for cap in caps:
            deltas = [
                per_cap[cap][0] - per_cap[caps[0]][0]
                for per_cap in by_key.values()
                if cap in per_cap and caps[0] in per_cap
            ]
            gaps = [per_cap[cap][1] for per_cap in by_key.values() if cap in per_cap]
            if deltas and gaps:
                print(
                    f"  cap {cap:.2f}: mean advance {sum(deltas) / len(deltas):+.4f} in/pair,"
                    f" moved {sum(1 for d in deltas if abs(d) > 1e-5)}/{len(deltas)},"
                    f" worst gap {min(gaps):+.4f} in,"
                    f" pairs under 0.04 in: {sum(1 for g in gaps if g < 0.04)}"
                )
    return 0


if __name__ == "__main__":
    os.environ.setdefault("MPLBACKEND", "Agg")
    raise SystemExit(main(sys.argv[1:]))
