"""Arc-native rendering of PLT-extracted fonts (``fonts/VP-EL-fonts/catalog/``).

PLT-extracted fonts store every glyph as baseline-normalized HPGL
(``PU``/``PD``/``AA``) in the **library design frame** (1000 units per design
inch -- see :data:`_DESIGN_UNITS_PER_INCH`), ``+y`` up,
baseline at ``y = 0`` and left edge at ``x = 0``, with the font's
reference character exactly 1000 design units tall. Each glyph also carries its
bounding box and left/right profile envelopes (silhouette samples). This
module lays a whole text line out by walking a cursor glyph-by-glyph and
returns a :class:`~plt_optimizer.generate.text_geometry.TextBlock`: arcs
stay arcs end-to-end (no flattening), so the finished cut file keeps the
native ``AA`` commands of the source font.

Layout contract:

- Glyphs are upright in the label-local render frame (``+y`` up), every
  glyph anchored on its baseline at ``y = 0`` (descenders -- ``g``, ``p``,
  ``_`` -- extend below it automatically), the first glyph's left edge at
  ``x = 0``, and the reference character's height equals
  ``target_height_inches`` exactly (uniform scale
  ``target_height_inches / normalized_ref_height``, so relative glyph
  sizes -- cap height vs. x-height -- are preserved).
- Adjacent glyphs inside a word are kerned with their profile envelopes
  through a *windowed* comparison controlled by
  ``kerning_window_fraction`` (``[0, 1]``, a fraction of the text height;
  module fallback ``0.05``, shipped shop default ``0.0``). Each glyph's
  facing envelope is first dilated to the disc the tool leaves -- x outward by
  its own radius ``0.5 * (cutter_diameter + cutter_buffer_text)``, y beyond the
  stored band extremes by that radius plus half the band pitch -- so the pair is
  spaced by the ENGRAVED silhouette, not the pen centreline the catalog stores.
  With ``w = 0.5 * kerning_window_fraction * height`` (floored at the pair's
  tool diameter, see below) and ``p(y)`` the horizontal penetration of the left
  glyph's dilated right silhouette into the right glyph's dilated left
  silhouette at height ``y``:

  1. each sample ``p(y)`` on the left glyph compares against the deepest
     right-glyph silhouette sample within ``|y' - y| <= w``, so staggered
     pokes (the glyphs approach each other at slightly different heights)
     are still detected; and
  2. the effective penetration is the maximum of those windowed
     penetrations -- the window can only widen the advance relative to
     same-height kerning, never narrow it.

  The origin-to-origin advance is the worst windowed penetration, with the
  first pair diameter of it charged structurally::

      tool        = radius_left + radius_right   (engraved radii)
      scaled      = max(p - tool, 0) * kerning_penetration_scale + min(p, tool)
                    (a recessed p < 0 uses kerning_recession_scale instead)
      advance     = max(scaled,
                        min(left_glyph_width, min_glyph_width_fraction * height),
                        min(character_spacing, 0.05 * tool))
      cursor_step = advance * glyph_scale + character_spacing
                                  + kerning_min_gap_fraction * height

  so the tool allowance is charged ONCE, inside the kernel, where the facing
  envelopes are dilated -- the cursor adds spacing only. Because the dilation
  is what carries the tool, the window is floored at ``tool``: a perpendicular
  contact (a hairline stroke against a vertical one) is seen at all, which no
  same-height silhouette comparison can model. ``kerning_penetration_scale``
  scales only the penetration BEYOND the tool, so it can never cancel the tool
  width out of a pair; it is still not free -- ``ps < 1.0`` engraves
  ``(1 - ps) * (penetration - tool)`` of real overlap, which is why the shop
  ships ``1.0`` (the physical minimum: the engraved silhouettes touch). A pair
  whose pen centrelines never touch cannot be closed by the tool at all: the
  penetration is negative there, recession is scaled by
  ``kerning_recession_scale`` (``>= 1.0`` widens the gap), and the window floor
  alone already separates it by a full pair diameter.
  sampled height. A *recessed* (negative) penetration -- the silhouettes
  never meet at any sampled height -- is multiplied by
  ``kerning_recession_scale`` (default ``1.0``) instead, so lowering
  ``kerning_penetration_scale`` tightens the overlapping pairs without
  pulling the gapped pairs closer. The ``min_glyph_width_fraction * height``
  floor clamps
  the advance from below, capped by the left glyph's own width, which also
  keeps the advance non-negative.
  Sampling spans the pair's overlapping height range
  *extended by* ``w`` on both sides (clamped to the union of the two
  bounding boxes), so a poke just outside the overlap is compared against
  the opposing silhouette's nearest material instead of being missed.
  ``kerning_penetration_scale`` (default ``1.0``) over- or under-weights
  detected closeness beyond the tool; ``kerning_min_gap_fraction`` (a cap-height
  fraction, default ``0.0``) adds uniform extra air to every kerned pair.
  ``kerning_window_fraction = 0.0`` is the tool-only window (the kernel floors
  it at the pair's tool diameter); a value above that widens the comparison
  further, which can only ever widen an advance.
  A global minimum glyph width (``min_glyph_width_fraction``, a
  cap-height fraction, default ``0.0``) floors the advance, capped by the
  left glyph's own bounding-box width, so a thin glyph's floor can never
  inflate a pair past its own silhouette; a zero-width glyph (``!``, ``|``)
  floors at ``0.0`` in the silhouette branch, where its stroke-to-stroke air
  comes from the engraved pair diameter the kernel charges.
  Glyph pairs without overlapping height (or lacking envelopes) fall back
  to the left glyph's bounding-box width, floored by
  ``min_glyph_width_fraction * height``
  and scaled by ``fallback_advance_fraction`` (default ``1.0``).
- A space character carries no glyph::

      space_advance = space_width_fraction * height + character_spacing

  measured from the previous glyph's right edge; no kerning crosses a
  space.
- A character the font does not define raises :class:`PltFontRenderError`
  at render time (never a silent skip or tofu box).
- **Small caps** (a ``font_name`` ending in `` SC``, e.g. ``"Dino SC"`` --
  a synthetic variant of the base font, see
  :mod:`plt_optimizer.generate.font_registry`): the base font's uppercase
  glyphs engrave verbatim at full size while ASCII lowercase ``a-z``
  renders as its **uppercase glyph uniformly downscaled** by
  ``lowercase_scale`` (the cascaded ``sc_scale``), **top-down**: the glyph's
  own bottom stays exactly in place (it sits on the baseline like a shrunken
  capital) and its top descends. The scale applies to the glyph geometry
  (block, bounding box and both envelopes) *before* kerning, so the small
  silhouette kerns against its neighbours exactly; the transform is a
  uniform scale plus a translation, so the native ``AA`` arcs stay native.
  Caseless characters (digits, punctuation, derived symbols) engrave at
  full size, and the map is strictly 1:1 per character, so the word/glyph
  stroke partitions stay exact.
- **Inline small caps** (the ``<sc>`` markup tag): the same transform,
  selected **per character** through ``lowercase_flags`` (the companion to
  ``lowercase_scale``, mirroring ``italic_tan`` + ``italic_flags``). Only the
  flagged ASCII lowercase shrink; the pipeline renders the tag inert on a
  `` SC`` font (the line is already small caps) and on a symbol font.

The module is matplotlib-free (core parser + text_geometry only).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from plt_optimizer.core.parser import PLTParser
from plt_optimizer.generate.font_registry import (
    FontNotFoundError,
    PltGlyphEntry,
    base_font_name,
    load_plt_fonts,
    resolve_font,
)
from plt_optimizer.generate.text_geometry import Stroke, TextBlock, block_from_parser_paths

logger = logging.getLogger(__name__)

# The characters a small-caps font transforms: ASCII lowercase only (the
# user-facing contract). Accented lowercase, eszett, digits, punctuation
# and the derived Unicode symbols engrave verbatim at full size, and the
# map is strictly 1:1 per character, keeping the word/glyph stroke
# partitions exact.
_ASCII_LOWER: frozenset[str] = frozenset("abcdefghijklmnopqrstuvwxyz")

# Fallback space advance as a fraction of the rendered text height (added
# to ``character_spacing``) when the caller does not cascade an explicit
# ``space_width_fraction``. A space carries no glyph and no kerning.
SPACE_HEIGHT_FRACTION: float = 0.3

# Fallback global minimum glyph width as a fraction of the rendered cap
# height, used when the caller does
# not cascade an explicit ``min_glyph_width_fraction``. ``0.0`` = pure profile
# envelope kerning.
MIN_GLYPH_WIDTH_FRACTION: float = 0.0

# Fallback kerning window as a fraction of the rendered text height,
# used when the caller does not cascade an explicit
# ``kerning_window_fraction``. Each envelope sample compares against the
# opposite silhouette within +/- (half of this fraction) of the text
# height and the effective penetration is the worst (maximum) windowed
# penetration, so staggered pokes can only widen the advance.
# ``0.0`` reproduces the historical same-height kerning exactly.
KERNING_WINDOW_FRACTION: float = 0.05

# Fallback multiplier on the detected windowed penetration, used when the
# caller does not cascade an explicit ``kerning_penetration_scale``.
# ``1.0`` = the geometric penetration; larger values over-kern tight pairs
# proportionally (a detected 0.2" poke costs 0.3" of advance at 1.5).
KERNING_PENETRATION_SCALE: float = 1.0

# Fallback multiplier on a *recessed* (negative) detected penetration, used
# when the caller does not cascade an explicit ``kerning_recession_scale``.
# ``1.0`` = the geometric recession (the historical linear behavior, where
# lowering ``kerning_penetration_scale`` also pulled gapped pairs closer);
# ``0.0`` makes a recessed pair advance by nothing beyond the floor, so the
# penetration dial only ever tightens pairs whose silhouettes overlap.
KERNING_RECESSION_SCALE: float = 1.0

# Fallback extra air added to every kerned pair advance (on top of the
# ``character_spacing`` the cursor adds -- the tool allowance itself is charged
# inside :func:`kerning_offset`, not here), as a fraction of the rendered cap
# height, used when the caller does not cascade an explicit
# ``kerning_min_gap_fraction``. ``0.0`` = no extra gap.
KERNING_MIN_GAP_FRACTION: float = 0.0

# Fallback multiplier on the bounding-box-width fallback advance (pairs
# without overlapping height, or lacking envelopes), used when the caller
# does not cascade an explicit ``fallback_advance_fraction``.
# ``1.0`` = the left glyph's own width.
FALLBACK_ADVANCE_FRACTION: float = 1.0

# Structural pair floor in design units: ``min(character_spacing,
# KERN_PAIR_FLOOR_CAP_FRACTION * pair_diameter)``, where the pair diameter is
# the engraved ``(cutter_diameter + cutter_buffer_text)`` averaged over the
# pair. The silhouette term alone lets a pair approach to the silhouette
# minimum, which is not enough when the facing ink is hairline-thin: the
# engraved discs, not the centrelines, are what must stay apart (the ``L-`` /
# ``C-3`` failures). Small by design -- at the shop's engraved 0.0775 in tool
# it is 0.0039 in -- because it is a floor for recessions the dilated band
# profile cannot see, not the main separation (that is the dilation plus the
# window floor). ``character_spacing`` caps it, so the mandated separation owns
# the gap beyond the tool, and ``KERN_PAIR_FLOOR_CAP_FRACTION = 0.0`` disables
# it. Module-level: no cascading spec field exists for it.
KERN_PAIR_FLOOR_CAP_FRACTION: float = 0.05

# How :func:`kerning_offset` measures a pair.
#
# ``"flat"`` is the historical windowed scan: at each sample height of the left
# silhouette it charges the *deepest* right silhouette found within
# ``kerning_window_fraction`` of that height, as if both bands sat at the same
# height. The vertical dimension is flattened, so widening the window buys
# overlap coverage by inflating every pair -- at the shop's
# ``kerning_window_fraction = 0.9`` the ``L-`` pair engraves +0.062 in of air
# over its target and ``OX``/``Y4`` are inflated too (the measured census in
# ``docs/probes/kerning-2d-distance.md``).
#
# ``"distance"`` charges the straight-line distance instead: a disc of radius
# ``target_gap + r_left + r_right`` is swept along the facing centreline
# silhouettes and the pair pays how far the disc reaches past the opposing one.
# ``character_spacing`` plus ``kerning_min_gap_fraction`` then means the target
# *straight-line* air between the engraved inks, which is what the
# ``docs/TODO.md:145-148`` item asks for. Same-height contacts reduce to the
# ``"flat"`` arithmetic exactly (``dy = 0``), so the dominant case is unchanged.
#
# ``"flat"`` is the module default and the config-only rollback for the
# Windows 7 plotter PC; the cascading ``kerning_metric`` field
# (``schema.py`` / ``job_config.py``) is what selects ``"distance"`` in
# production.
KerningMetric = Literal["flat", "distance"]
KERNING_METRIC_FLAT: KerningMetric = "flat"
KERNING_METRIC_DISTANCE: KerningMetric = "distance"

# Glyphs are stored in the library design frame: 1000 units per *design* inch.
#
# This is deliberately NOT the device plotter scale
# (``plt_optimizer.core.units.HPGL_UNITS_PER_INCH`` = 1016). The library is
# self-normalizing: ``extract_plt_fonts`` stores ``raw * (1000 / H_ref_raw)``
# and the renderer divides back out here before scaling to the requested text
# height, so the two constants cancel and the emitted geometry lands on the
# device scale via ``TextBlock.to_hpgl()``. Keep it at 1000 to match
# ``LIBRARY_UNITS_PER_INCH`` in ``fonts/extract_plt_fonts.py`` and the stored
# catalog files -- changing only one of them rescales every glyph.
_DESIGN_UNITS_PER_INCH: float = 1000.0


class PltFontRenderError(ValueError):
    """Raised when a PLT-extracted font cannot render a requested string.

    Subclasses :class:`ValueError` so callers guarding the pipeline with
    ``except ValueError`` keep working. The label renderer maps this onto
    a :class:`~plt_optimizer.generate.label_renderer.LabelRenderError`.
    """


@dataclass(frozen=True)
class _GlyphGeometry:
    """One glyph parsed into design-inch geometry (cached per font/char).

    Attributes:
        block: Parsed glyph strokes in design inches (1000 design units = 1.0),
            +y up, baseline at y=0, left edge at x=0 (the storage frame,
            unit-converted only; arc sweeps verbatim).
        bounding_box: ``(min_x, min_y, max_x, max_y)`` in design inches;
            the stored bbox when present, else the parsed block's bounds.
        left_envelope: Left-silhouette samples ``((x, y), ...)`` in design
            inches, sorted by ascending y.
        right_envelope: Right-silhouette samples in the same frame/order.
    """

    block: TextBlock
    bounding_box: Tuple[float, float, float, float]
    left_envelope: Tuple[Tuple[float, float], ...]
    right_envelope: Tuple[Tuple[float, float], ...]


def _entry_bounds(entry: PltGlyphEntry, block: TextBlock) -> Tuple[float, float, float, float]:
    """Return the glyph bbox in design inches (stored bbox preferred).

    Args:
        entry: The stored character entry.
        block: The parsed glyph block (design inches).

    Returns:
        ``(min_x, min_y, max_x, max_y)``; zeros for geometry-less glyphs.
    """
    if entry.bounding_box is not None:
        min_x, min_y, max_x, max_y = entry.bounding_box
        return (
            min_x / _DESIGN_UNITS_PER_INCH,
            min_y / _DESIGN_UNITS_PER_INCH,
            max_x / _DESIGN_UNITS_PER_INCH,
            max_y / _DESIGN_UNITS_PER_INCH,
        )
    bounds = block.bounds()
    if bounds is None:
        return (0.0, 0.0, 0.0, 0.0)
    return bounds


@lru_cache(maxsize=None)
def _glyph_entry(
    library_dir_key: str,
    font_name: str,
    character: str,
) -> _GlyphGeometry:
    """Parse one stored glyph into cached design-inch geometry.

    Args:
        library_dir_key: Cache key for the font catalog directory (``""``
            selects the default ``fonts/VP-EL-fonts/catalog/``).
        font_name: Canonical PLT font name.
        character: The single character to render.

    Returns:
        The glyph geometry in the design frame (+y up, baseline y=0, left
        edge x=0; arcs preserved with sweeps verbatim -- the v2 storage is
        already upright).

    Raises:
        PltFontRenderError: If the font or character is not in the library.
    """
    fonts = load_plt_fonts(Path(library_dir_key) if library_dir_key else None)
    font_data = fonts.get(font_name)
    if font_data is None or character not in font_data.characters:
        raise PltFontRenderError(
            f"Font {font_name!r} has no glyph for character {character!r} "
            f"(U+{ord(character):04X}); remove it or choose another font."
        )
    entry = font_data.characters[character]
    if not entry.glyph.strip():
        block = TextBlock.empty()
    else:
        document = PLTParser().parse_string(entry.glyph)
        block = block_from_parser_paths(document.stroke_paths, scale=1.0 / _DESIGN_UNITS_PER_INCH)
    return _GlyphGeometry(
        block=block,
        bounding_box=_entry_bounds(entry, block),
        left_envelope=tuple(
            (x / _DESIGN_UNITS_PER_INCH, y / _DESIGN_UNITS_PER_INCH) for x, y in entry.left_envelope
        ),
        right_envelope=tuple(
            (x / _DESIGN_UNITS_PER_INCH, y / _DESIGN_UNITS_PER_INCH)
            for x, y in entry.right_envelope
        ),
    )


def clear_glyph_cache() -> None:
    """Drop the cached glyph parses (used when the font library changes)."""
    _glyph_entry.cache_clear()


def interpolate_envelope(envelope: Sequence[Tuple[float, float]], y: float) -> Optional[float]:
    """Interpolate an envelope's x position at height ``y`` (linear, clamped).

    Args:
        envelope: Sample points ``((x, y), ...)`` sorted by ascending y.
        y: Height at which to evaluate the silhouette.

    Returns:
        The interpolated x, clamped to the first/last sample outside the
        envelope's sampled range; ``None`` when the envelope is empty.
    """
    if not envelope:
        return None
    if y <= envelope[0][1]:
        return envelope[0][0]
    if y >= envelope[-1][1]:
        return envelope[-1][0]
    for (x0, y0), (x1, y1) in zip(envelope, envelope[1:]):
        if y0 <= y <= y1:
            if y1 == y0:
                return x0
            t = (y - y0) / (y1 - y0)
            return x0 + t * (x1 - x0)
    return envelope[-1][0]  # pragma: no cover - unreachable for sorted input


def envelope_band_step(envelope: Sequence[Tuple[float, float]]) -> float:
    """Return the vertical band spacing of a stored profile envelope.

    The catalog emits one point per uniform band centre, from the glyph's
    ``min_y`` to its ``max_y`` (``fonts/glyph_transforms.py``
    ``band_envelopes``: ``step = (max_y - min_y) / (bands - 1)``), so the grid
    pitch is recoverable from the stored points alone -- no catalog metadata is
    needed and any band count works. Callers need the pitch because a band is
    not a point: it stands for the ink within ``step / 2`` above and below its
    centre, which is the vertical slack a tool-dilated silhouette must cover.

    ``font_registry._parse_envelope`` skips malformed/``None`` bands, so a
    hand-edited catalog can be shorter than the extraction band count; the
    derived pitch then *over*-estimates the grid, which only ever widens the
    dilated silhouette -- the safe direction for kerning.

    Args:
        envelope: Envelope samples ``((x, y), ...)``.

    Returns:
        Band pitch in the envelope's own units; ``0.0`` for envelopes with
        fewer than two distinct heights (a degenerate/flat envelope, whose
        dilated form is the tool radius alone).
    """
    if len(envelope) < 2:
        return 0.0
    ys = [point[1] for point in envelope]
    span = max(ys) - min(ys)
    return span / (len(envelope) - 1) if span > 0.0 else 0.0


def dilate_envelope(
    envelope: Sequence[Tuple[float, float]],
    side: str,
    radius: float,
) -> Tuple[Tuple[float, float], ...]:
    """Grow a profile envelope to the silhouette the tool actually engraves.

    The catalog stores the glyph **centrelines** (the pen path), while the
    finished label is a disc of diameter ``cutter_diameter + cutter_buffer_text``
    rolling along them. Kerning measures the stored envelopes directly, so a
    hairline stroke is spaced as if it had zero thickness: an ``L`` foot that is
    one horizontal stroke can be kerned until the *engraved* material under it
    touches what sits above it. Dilation restores the missing term in the only
    representation the kernel has -- the envelope's own ``(x, y)`` pairs -- so
    the fix is geometry, not a new tuning knob.

    Two moves, each with an exactness argument:

    * **Horizontal**: every x moves outward by ``radius`` (``side="left"``
      subtracts, ``side="right"`` adds). In the rectilinear contact model used
      by the windowed scan, disc-for-disc contact between two silhouettes is
      exact, because two radius-``r`` discs touch iff their centres are ``2r``
      apart, and the pair rule adds the two glyphs' radii.
    * **Vertical**: the silhouette grows by ``radius + step / 2`` beyond its
      stored ``y`` extremes, where ``step`` is :func:`envelope_band_step`. The
      ``radius`` is the disc overhanging the top and bottom ink; the
      ``step / 2`` is the band a stored point stands for -- a band centre is
      already the farthest ink within half a step of it, so the true ink may sit
      that far above the last stored centre, and without the term the dilated
      silhouette would be short of the real engraving by exactly that much (17
      design units on the shipped 30-band catalog, 8 at 64 -- see
      ``docs/probes/kerning-tool-width.md`` section 4, where the measured
      residual that this term closes is attributed to the radius part of the
      grow). Two columns close the silhouette at the new extreme heights, each
      keeping the x of the edge band it grows out of -- that band, not the
      glyph-wide extreme, is the only ink whose swept extent reaches the new
      height.

    The result is a conservative (never under-separating) silhouette. It is
    rectilinear, not a true Minkowski sum: a 45-degree oblique pair separates
    by up to ``(1 - 1 / sqrt(2)) * (rL + rR)`` more than a disc sweep needs
    (0.011 in on a 0.0775 in cutter at h = 0.5) -- invisible at sign scale.

    Args:
        envelope: Envelope samples ``((x, y), ...)`` in design inches; order
            independent (the result is y-sorted, as the kernel's interpolation
            and the stored contract both require).
        side: ``"left"`` for a left envelope (grows toward ``-x``), ``"right"``
            for a right envelope (grows toward ``+x``). Anything else raises.
        radius: Tool radius in the envelope's units, i.e.
            ``(cutter_diameter + cutter_buffer_text) / 2`` in design inches.
            ``<= 0`` returns the envelope unchanged, so a caller can pass the
            radius unconditionally and keep today's arithmetic when no cutter
            is known.

    Returns:
        New sample tuples -- the input is never mutated, because these lists
        come from the cached :class:`_GlyphGeometry` that relief, hole
        placement, packing and export all share.

    Raises:
        ValueError: If ``side`` is neither ``"left"`` nor ``"right"``.
    """
    if side not in ("left", "right"):
        raise ValueError(f"side must be 'left' or 'right', not {side!r}")
    if not envelope:
        return ()
    if radius <= 0.0:
        return tuple(envelope)

    shift = -radius if side == "left" else radius
    grown = [(x + shift, y) for x, y in envelope]
    pad = radius + envelope_band_step(envelope) / 2.0
    grown.sort(key=lambda point: point[1])
    low_x, low_y = grown[0]
    high_x, high_y = grown[-1]
    corners: List[Tuple[float, float]] = []
    if pad > 0.0:
        corners = [(low_x, low_y - pad), (high_x, high_y + pad)]
    dilated = sorted(grown + corners, key=lambda point: (point[1], point[0]))
    return tuple(dilated)


def _kerning_sample_heights(
    left: Sequence[Tuple[float, float]],
    right: Sequence[Tuple[float, float]],
    y_low: float,
    y_high: float,
) -> List[float]:
    """Return the sorted sample heights used to evaluate a kerning pair.

    The union of both envelopes' sample heights inside the sampling
    range, plus the range endpoints themselves (so a silhouette extremum
    that falls between samples is still measured). The caller passes the
    overlapping height range extended by the kerning window (clamped to
    the union of the two bounding boxes), so a poke just outside the
    overlap is still compared.

    Args:
        left: Left glyph's right-envelope samples (design inches).
        right: Right glyph's left-envelope samples (design inches).
        y_low: Lower bound of the sampling range.
        y_high: Upper bound of the sampling range.

    Returns:
        Sorted list of heights within ``[y_low, y_high]``.
    """
    heights = {y_low, y_high}
    heights.update(y for _x, y in left if y_low <= y <= y_high)
    heights.update(y for _x, y in right if y_low <= y <= y_high)
    return sorted(heights)


def _kerning_curve_samples(
    envelope: Sequence[Tuple[float, float]],
    y_low: float,
    y_high: float,
) -> Tuple[List[float], List[float]]:
    """Sample one facing silhouette strictly inside its own height extent.

    :func:`_kerning_sample_heights` adds the sampling range's two endpoints and
    :func:`interpolate_envelope` clamps to the first/last stored sample, so a
    height outside a glyph's extent returns that glyph's extreme x at a height
    where it has no ink. The flattened scan reads that as extra material, which
    is conservative; the disc sweep of :func:`_kerning_distance_penetration`
    would turn it into phantom ink -- a hyphen, period and comma envelope is a
    single height, so sampling ``T`` against a clamped hyphen up at the capline
    charges the T bar's full reach (measured: ``T-`` over-separated by +0.109 in
    at h = 0.5 in before this rule, +0.000 in after).

    The extent is widened by half a band at each end with x held at the
    outermost stored sample, because a stored point stands for the ink within
    ``step / 2`` of its centre (:func:`envelope_band_step`) -- the same term
    :func:`dilate_envelope`'s vertical growth charges in the flattened model.

    Args:
        envelope: One facing envelope, samples ``((x, y), ...)``.
        y_low: Lower bound of the sampling range.
        y_high: Upper bound of the sampling range.

    Returns:
        ``(ys, xs)``: heights inside the clipped range with their interpolated
        x, both ascending in y; both empty when the range misses the envelope.
    """
    if not envelope:
        return [], []
    points = sorted(envelope, key=lambda point: point[1])
    pad = envelope_band_step(points) / 2.0
    low = max(y_low, points[0][1] - pad)
    high = min(y_high, points[-1][1] + pad)
    if high < low:
        return [], []
    ys: List[float] = []
    xs: List[float] = []
    for y in _kerning_sample_heights(points, points, low, high):
        x = interpolate_envelope(points, y)
        if x is None:  # pragma: no cover - guards an empty envelope
            continue
        ys.append(y)
        xs.append(x)
    return ys, xs


def _kerning_distance_penetration(
    left: _GlyphGeometry,
    right: _GlyphGeometry,
    target_gap_design: float,
    tool: float,
    window: float,
) -> Optional[float]:
    """Straight-line (disc-sweep) penetration of a pair, in design units.

    Each glyph's ink is its centreline envelope swept by a disc of its own
    radius, so the pair needs ``target_gap_design`` of air between the inks,
    i.e. ``target = target_gap_design + tool`` between the two facing centreline
    silhouettes. Sliding a disc of that radius along the left silhouette, the
    height at which it touches the right silhouette at ``y`` is
    ``left_x(t) + sqrt(target**2 - (t - y)**2)``; the pair's penetration is the
    most that expression overshoots the right silhouette, measured past the
    target gap:

    ``penetration = max_y (max_{|t - y| <= reach} (left_x(t)
        + sqrt(target**2 - (t - y)**2)) - right_x(y)) - target_gap_design``

    At ``t == y`` this is ``(left_x - right_x) + tool``, exactly the quantity
    the flattened scan computes at equal heights, so same-height pairs advance
    identically under both metrics and the tool is charged once, inside the
    kernel (no envelope dilation on this path -- the disc radius *is* the tool
    allowance, and the rectilinear dilation additionally over-charges an oblique
    contact by up to ``(1 - 1/sqrt(2)) * (r_left + r_right)``, see
    :func:`dilate_envelope` and ``docs/probes/kerning-tool-width.md``).

    Both curves are sampled on their own envelopes -- never dilated -- through
    :func:`_kerning_curve_samples`, over the *overlap of the two envelopes' y
    supports* (the heights at which both glyphs have ink), widened by half a
    band step. No sample is taken where a glyph has no ink, which kills the
    phantom silhouette a bbox-domain scan gives a narrow glyph (a hyphen's
    full-height wall, measured at +0.109 em on ``T-``). It also makes the grid
    independent of the tool: sampling each curve over its own reach-extended
    domain re-aligns the sample heights as ``character_spacing``/tool grow, and
    the max over a re-aligned grid can dip -- which broke the shop-facing
    monotonicity property that a wider engraved diameter never narrows a
    rendered string (``L-4``, Dino). The support overlap is the complete set of
    contact heights: outside it one of the glyphs has no ink, so a disc there
    contacts nothing.

    Args:
        left: The earlier (left) glyph geometry.
        right: The following (right) glyph geometry.
        target_gap_design: Target straight-line air between the engraved inks,
            in design units (``character_spacing + kerning_min_gap_fraction *
            height`` converted through the glyph's scale).
        tool: ``r_left + r_right`` in design units.
        window: The requested comparison window in design units
            (``kerning_window_fraction * height / scale``).

    Returns:
        The penetration in design units -- positive when the pair must open up,
        negative when its closest points are farther apart than the target (a
        recession, scaled by the caller's ``recession_scale``); ``None`` when the
        pair has no overlapping height, lacks envelopes, or the sampling finds no
        facing pair, in which case the caller uses the bounding-box fallback.
    """
    left_env = left.right_envelope
    right_env = right.left_envelope
    if not (left_env and right_env):
        return None
    # The contact heights are exactly the overlap of the two envelopes' y
    # supports -- the heights where both glyphs have ink. This gate is the
    # envelope support, not the bounding boxes: two glyphs whose boxes overlap
    # while their inks occupy disjoint heights (a hyphen beside a full-height
    # stem whose ink sits elsewhere) have no facing points at all, and the
    # caller's bbox fallback is the honest answer for them.
    y_low = max(min(y for _, y in left_env), min(y for _, y in right_env))
    y_high = min(max(y for _, y in left_env), max(y for _, y in right_env))
    if y_high < y_low:
        return None
    gap = target_gap_design if target_gap_design > 0.0 else 0.0
    target = gap + tool
    # The knob floors the look at the target distance and saturates there: a
    # disc of radius ``target`` cannot touch a contact further away in y than
    # ``target``, so the ``min`` is geometric, and below it the window can only
    # blind the kernel (unfloored at ``kerning_window_fraction = 0.0`` the 42
    # pair Dino census under-separates by 1.914 em).
    reach = min(max(window, target), target)
    r_ys, r_xs = _kerning_curve_samples(right_env, y_low, y_high)
    l_ys, l_xs = _kerning_curve_samples(left_env, y_low, y_high)
    if not r_ys or not l_ys:
        return None
    sweep = float("-inf")
    lo = 0
    hi = 0
    n_left = len(l_ys)
    for y_k, r_x in zip(r_ys, r_xs):
        # Ascending heights on both curves, so the window is a sliding range.
        while lo < n_left and l_ys[lo] < y_k - reach:
            lo += 1
        if lo >= n_left:
            break
        hi = max(hi, lo)
        while hi + 1 < n_left and l_ys[hi + 1] <= y_k + reach:
            hi += 1
        if l_ys[lo] > y_k + reach:
            # No left sample lies inside ``[y_k - reach, y_k + reach]``: the disc
            # cannot touch the right silhouette at this height at all, so this
            # height contributes no contact. Charging it the bare
            # ``left_x - right_x`` (what a degenerate single-sample window does,
            # its ``sqrt`` term clamped to ``0``) would re-flatten the vertical
            # dimension for exactly the pairs the 2D metric exists to release --
            # a pair 850 apart in x and 797 in y is 1165 apart in a straight
            # line and needs nothing.
            continue
        best = float("-inf")
        for j in range(lo, hi + 1):
            dy = l_ys[j] - y_k
            value = l_xs[j] + math.sqrt(max(0.0, target * target - dy * dy))
            if value > best:
                best = value
        if best > float("-inf"):
            sweep = max(sweep, best - r_x)
    if sweep == float("-inf"):
        return None
    return sweep - gap


def _tool_radius_design(cutter_inches: float, scale: float) -> float:
    """Convert a cutter engraved width in inches to a design-unit tool radius.

    The kerning math runs in the glyph's design frame (output = design *
    ``scale``), so the tool radius that dilates a profile envelope converts by
    dividing through the same scale the glyph is placed with. A caller with no
    resolved cutter (``cutter_inches <= 0``) or a degenerate frame gets ``0.0``,
    which :func:`dilate_envelope` treats as "no dilation" -- the pair then keeps
    the historical centreline arithmetic.

    Args:
        cutter_inches: Cutter **engraved** width in inches (the physical tool
            plus the line's ``cutter_buffer_text`` kerf buffer).
        scale: The glyph's placement scale (inches per design unit).

    Returns:
        Tool radius in design units.
    """
    if cutter_inches <= 0.0 or scale <= 0.0:
        return 0.0
    return cutter_inches / scale / 2.0


def kerning_offset(
    left: _GlyphGeometry,
    right: _GlyphGeometry,
    min_glyph_width_design: float = 0.0,
    window_design: float = 0.0,
    penetration_scale: float = 1.0,
    recession_scale: float = 1.0,
    fallback_fraction: float = 1.0,
    tool_radius: float = 0.0,
    right_tool_radius: Optional[float] = None,
    pair_floor_design: float = 0.0,
    metric: KerningMetric = KERNING_METRIC_FLAT,
    target_gap_design: float = 0.0,
) -> float:
    """Design-unit origin-to-origin offset between two adjacent glyphs.

    Windowed profile-envelope kerning on the **engraved silhouette**. Over the
    pair's overlapping height range -- extended by ``window_design`` on both
    sides and clamped to the union of the two bounding boxes, so a poke just
    outside the overlap is compared against the opposing silhouette's nearest
    material -- each sample of the left glyph's right silhouette is compared
    against the *deepest* sample of the right glyph's left silhouette within
    ``window_design`` of its height, so staggered pokes -- the glyphs
    approaching each other at slightly different heights -- are detected too.
    The effective penetration is the maximum of those windowed penetrations (a
    max of maxes): the window can only widen the advance relative to same-height
    kerning, never narrow it.

    With a tool radius, both facing envelopes are dilated by their own radius
    (see :func:`dilate_envelope`) before that comparison, so the pair is spaced
    by the material the cutters displace rather than by the pen centrelines the
    catalog stores: a hairline stroke (an ``L`` foot, a hyphen) keeps the
    thickness it engraves, a perpendicular contact is seen at all (the window is
    floored at the tool diameter), and the tool allowance survives a look dial
    (only the penetration *beyond* the tool is scaled). With radius ``0.0`` every
    term below reduces to the historical centreline arithmetic exactly.

    Positive penetrations (the silhouettes overlap) are multiplied by
    ``penetration_scale``; negative ones (the silhouettes are recessed
    from each other) by ``recession_scale``, so tightening the tight
    pairs never pulls the gapped pairs closer. The clearance is NOT
    included -- the caller adds it in the output frame.

    ``metric="distance"`` replaces that flattening with the straight-line
    distance: the pair is measured by sliding a disc of radius
    ``target_gap_design + r_left + r_right`` along the facing centreline
    silhouettes (see :func:`_kerning_distance_penetration`), so a poke that is
    close in x but far in y costs only what it geometrically needs. The
    consequences are all measured (``docs/probes/kerning-2d-distance.md``): an
    equal-height contact is **identical** to the scan above (at ``dy = 0`` the
    disc term reduces to ``left_x - right_x + tool``); the envelopes are **not**
    dilated on that path, because the disc radius *is* the tool allowance and the
    rectilinear dilation over-charges an oblique contact by up to
    ``(1 - 1/sqrt(2)) * (r_left + r_right)``; the ``window_design`` look floors
    at -- and saturates at -- the target distance; and the accuracy ceiling is
    the catalog's own band quantisation, not the metric: the worst pair of the
    shipped census lands 0.009 em off target at 64 bands, 0.004 em at 128.

    ``min_glyph_width_design`` then floors the advance so a glyph reserves
    real air, capped by the left glyph's own bounding-box width: a thin
    glyph's floor can never inflate a pair past the left glyph's own
    silhouette (the historical per-sample silhouette clamp did exactly
    that, which made every thin-left-glyph pair insensitive to
    ``penetration_scale``). Because the floor is non-negative, the advance
    is always non-negative too.

    Args:
        left: The earlier (left) glyph geometry.
        right: The following (right) glyph geometry.
        min_glyph_width_design: Global minimum advance width in design
            units (``0.0`` = pure envelope kerning). Floors the advance,
            capped by the left glyph's own width.
        window_design: Half-width of the comparison window in design
            units (``0.0`` = historical same-height maximum
            penetration).
        penetration_scale: Multiplier on a positive (overlapping)
            detected penetration (``1.0`` = geometric).
        fallback_fraction: Multiplier on the bounding-box-width fallback
            used when the pair has no overlapping height (or lacks
            envelopes).
        tool_radius: Left glyph's tool radius in design units -- the radius of
            the disc that engraves it
            (``(cutter_diameter + cutter_buffer_text) / 2`` converted through
            the glyph's scale). Both facing silhouettes are dilated by their
            own radius before comparison (see :func:`dilate_envelope`), which
            is what puts a hairline stroke's true engraved thickness into the
            pair. ``0.0`` keeps the centreline comparison, and the tool term
            disappears with it.
        right_tool_radius: Right glyph's tool radius in design units; defaults
            to ``tool_radius`` (one cutter per line; per-character values are
            passed for ``<b>`` bold runs).
        pair_floor_design: Structural floor on the advance, in design units
            (``0.0`` disables it). The silhouette term can take a pair all the
            way to the silhouette minimum; the floor keeps the engraved discs
            apart when the facing ink is thinner than a tool.
        metric: How the pair is measured -- :data:`KERNING_METRIC_FLAT` (the
            windowed scan above; the module default and the config-only
            rollback) or :data:`KERNING_METRIC_DISTANCE` (the straight-line disc
            sweep, which is what the cascading ``kerning_metric`` field selects
            in production).
        target_gap_design: Target straight-line air between the engraved inks,
            in design units -- ``(character_spacing + kerning_min_gap_fraction *
            height) / scale``. Read only by ``metric="distance"``: it is the gap
            the disc sweep adds its radii to, which makes it the distance the
            pair keeps between its closest points instead of a horizontal-only
            offset. ``0.0`` with ``metric="distance"`` means "touching is the
            target" and is used only by tests.

    Returns:
        Offset in design units (multiply by the render scale, then add
        the inch clearance).
    """
    left_box = left.bounding_box
    right_box = right.bounding_box
    left_width = left_box[2] - left_box[0]
    left_radius = tool_radius if tool_radius > 0.0 else 0.0
    right_radius = (
        left_radius if right_tool_radius is None or right_tool_radius < 0.0 else right_tool_radius
    )
    # The pair's tool allowance: the discs of both glyphs, which must clear
    # each other whatever the look of the pair.
    tool = left_radius + right_radius
    # The comparison window must at least span the tool: the closest a
    # neighbour can sit to a hairline stroke is one disc on each side, and a
    # window narrower than that cannot see the stroke at all (this is the
    # effect ``kerning_window_fraction`` was approximating). max() keeps it
    # structural -- the knob adds coverage on top, it never removes the tool.
    window = max(window_design, tool)
    # A glyph reserves at most its own width of air: capping the floor by
    # the left glyph's width keeps a thin glyph from inflating the pair
    # past its real silhouette.
    advance_floor = min(left_width, min_glyph_width_design)
    pair_floor = pair_floor_design if pair_floor_design > 0.0 else 0.0
    use_distance = metric == KERNING_METRIC_DISTANCE
    penetration: Optional[float] = (
        _kerning_distance_penetration(left, right, target_gap_design, tool, window)
        if use_distance
        else None
    )
    y_low = max(left_box[1], right_box[1])
    y_high = min(left_box[3], right_box[3])
    if not use_distance and y_high >= y_low and left.right_envelope and right.left_envelope:
        # Kern on the engraved silhouette, not the pen centreline (the catalog
        # stores the pen path; the label is the disc swept along it).
        left_env = dilate_envelope(left.right_envelope, "right", left_radius)
        right_env = dilate_envelope(right.left_envelope, "left", right_radius)
        # Extend the sampling range by the window so edge pokes (just
        # outside the overlap) compare against the opposing silhouette's
        # nearest material; clamp to the union of the two bounding boxes.
        s_low = max(y_low - window, min(left_box[1], right_box[1]))
        s_high = min(y_high + window, max(left_box[3], right_box[3]))
        ys: List[float] = []
        right_xs: List[float] = []
        left_xs: List[float] = []
        for y in _kerning_sample_heights(left_env, right_env, s_low, s_high):
            right_x = interpolate_envelope(left_env, y)
            left_x = interpolate_envelope(right_env, y)
            if right_x is None or left_x is None:  # pragma: no cover - guards
                continue
            ys.append(y)
            right_xs.append(right_x)
            left_xs.append(left_x)
        if right_xs:
            # Stage 1: deepest opposing silhouette within +/- window of
            # each sample height (a two-pointer min filter over the
            # ascending ys). With window == 0 this is the same-y sample.
            penetrations: List[float] = []
            lo = 0
            for k, (y_k, right_x) in enumerate(zip(ys, right_xs)):
                while ys[lo] < y_k - window:
                    lo += 1
                hi = k
                while hi + 1 < len(ys) and ys[hi + 1] <= y_k + window:
                    hi += 1
                deepest = min(left_xs[lo : hi + 1])
                penetrations.append(right_x - deepest)
            # Stage 2: the worst windowed penetration. Each sample's
            # window contains itself, so the max of the per-sample maxes
            # is simply the global maximum of the stage-1 profile.
            penetration = max(penetrations)
    if penetration is not None:
        # The tool allowance is structural: the first ``tool`` units of
        # penetration are the discs that have to be cleared, and are never
        # scaled. Scaling the whole penetration is what made a look dial
        # cancel the tool width out of a pair (``penetration_scale`` 0.9
        # engraved hairline pairs that touch); this way it only tunes the
        # body of a glyph's silhouette. Both metrics hand this rule the same
        # quantity -- the penetration measured *past* the target gap, which at
        # equal heights is ``left_x - right_x + tool``.
        scaled = (
            max(penetration - tool, 0.0) * penetration_scale + min(penetration, tool)
            if penetration >= 0.0
            else penetration * recession_scale
        )
        return max(scaled, advance_floor, pair_floor)
    # No overlapping height (or missing envelopes): fall back to the left
    # glyph's bounding-box width, floored by the minimum width and scaled
    # by the fallback fraction. BOTH discs are added on top -- the silhouette
    # comparison that would have measured the pair's facing ink did not happen,
    # and a narrow glyph's ink reaches one radius past its own bbox edge, so
    # charging only the right disc under-separates a zero-width left glyph
    # (``!``, ``|``) by a full radius.
    return max(
        max(left_width, min_glyph_width_design) * fallback_fraction + tool,
        pair_floor,
    )


def _resolve_plt_font(
    font_name: str,
    library_dir: Optional[Path],
    fonts_dir: Optional[Path],
) -> str:
    """Resolve ``font_name`` and require the PLT-extracted family.

    Args:
        font_name: Requested font name (canonical or not). A ``"<base> SC"``
            small-caps variant resolves to the base font's PLT family (the
            variant is a render-time transform, never a stored library key).
        library_dir: Optional PLT font catalog directory override.
        fonts_dir: Optional Fonts root override (TTF discovery).

    Returns:
        The canonical PLT font name (``"Dino"`` for base requests, ``"Dino
        SC"`` for a small-caps variant -- the caller strips it via
        :func:`~plt_optimizer.generate.font_registry.base_font_name` before
        indexing the library, and renders lowercase glyphs downscaled).

    Raises:
        PltFontRenderError: If the name is unknown (registry error
            re-raised as a render error) or resolves to a TrueType font.
    """
    try:
        ref = resolve_font(font_name, library_dir=library_dir, fonts_dir=fonts_dir)
    except FontNotFoundError as exc:
        raise PltFontRenderError(str(exc)) from exc
    if ref.kind != "plt":
        raise PltFontRenderError(
            f"Font {ref.name!r} is a TrueType font; the PLT renderer only "
            "renders PLT-extracted fonts (the TTF path renders it instead)."
        )
    return ref.name


def _small_caps_source(char: str) -> str:
    """Return the glyph-source character for ``char`` under small caps.

    ASCII lowercase maps to its uppercase counterpart (the glyph the small
    glyph must be drawn from); every other character maps to itself, so the
    map is 1:1 and the per-character stroke partitions stay exact.

    Args:
        char: The text character being rendered.

    Returns:
        The character whose glyph to draw.
    """
    return char.upper() if char in _ASCII_LOWER else char


def _scale_geometry(geometry: _GlyphGeometry, factor: float) -> _GlyphGeometry:
    """Return ``geometry`` uniformly scaled **top-down** about its own bottom.

    The transform is ``y' = y_min + (y - y_min) * factor`` with
    ``x' = x * factor`` (``y_min`` the glyph's lowest ink), so the glyph's
    bottom stays exactly where it is and its top descends -- the small glyph
    sits on the baseline like a shrunken capital, and a round glyph's
    sub-baseline overshoot is preserved rather than lifted. The map is a
    uniform scale composed with a pure translation, so ``AA`` arcs stay
    native circular arcs (sweeps untouched).

    The block, bounding box and both profile envelopes transform together,
    so kerning measures the *scaled* silhouette in the shared baseline
    frame.

    Args:
        geometry: Cached glyph geometry in design units.
        factor: Uniform scale factor (``1.0`` returns ``geometry`` itself).

    Returns:
        The scaled geometry, or ``geometry`` unchanged at ``1.0``.
    """
    if factor == 1.0:
        return geometry
    min_x, min_y, max_x, max_y = geometry.bounding_box
    # Pure Y translation carrying the origin-scaled glyph down onto its own
    # bottom: y_min * factor + shift == y_min.
    shift_y = min_y * (1.0 - factor)

    def _point(x: float, y: float) -> Tuple[float, float]:
        return (x * factor, y * factor + shift_y)

    return _GlyphGeometry(
        block=geometry.block.scaled(factor).translate(0.0, shift_y),
        bounding_box=(*_point(min_x, min_y), *_point(max_x, max_y)),
        left_envelope=tuple(_point(x, y) for x, y in geometry.left_envelope),
        right_envelope=tuple(_point(x, y) for x, y in geometry.right_envelope),
    )


def _shear_geometry(
    geometry: _GlyphGeometry, tan: float, *, preserve_arcs: bool = True
) -> _GlyphGeometry:
    """Return ``geometry`` sheared about the baseline ``y = 0`` (italic).

    The transform is ``x' = x + y * tan``, ``y' = y`` -- the classic oblique:
    the baseline (and every point on it) stays exactly in place while the
    glyph leans right. Applied to the block, bounding box **and both profile
    envelopes** together, so kerning measures the *slanted* silhouette in the
    shared baseline frame: an italic glyph's overhang to the right of its
    neighbour widens the pair's advance automatically, with no fudge factor.

    Arcs are refit with circular arcs inside
    :meth:`~plt_optimizer.generate.text_geometry.TextBlock.sheared` (a sheared
    circular arc is a rotated ellipse) at the ellipse-fit tolerance, so the
    slanted glyph keeps its native ``AA`` commands; only arcs the refit cannot
    bound flatten (DEBUG log).

    Args:
        geometry: Cached glyph geometry in design units.
        tan: Shear factor ``tan(angle)``; ``0.0`` returns ``geometry`` itself.
        preserve_arcs: Refit the sheared ellipse arcs with circular arcs
            (``False`` polygonizes, the historical behavior).

    Returns:
        The sheared geometry, or ``geometry`` unchanged at ``0.0``.
    """
    if tan == 0.0:
        return geometry
    min_x, min_y, max_x, max_y = geometry.bounding_box

    def _point(x: float, y: float) -> Tuple[float, float]:
        return (x + y * tan, y)

    # The shear is monotone in x for fixed y, so the new x extremes come from
    # the bbox's two y-extremes.
    new_min_x = min(min_x + min_y * tan, min_x + max_y * tan)
    new_max_x = max(max_x + min_y * tan, max_x + max_y * tan)

    return _GlyphGeometry(
        block=geometry.block.sheared(tan, preserve_arcs=preserve_arcs),
        bounding_box=(new_min_x, min_y, new_max_x, max_y),
        left_envelope=tuple(_point(x, y) for x, y in geometry.left_envelope),
        right_envelope=tuple(_point(x, y) for x, y in geometry.right_envelope),
    )


def _shift_geometry(geometry: _GlyphGeometry, shift: float) -> _GlyphGeometry:
    """Return ``geometry`` translated straight up (positive) or down (negative).

    The transform is ``x' = x``, ``y' = y + shift`` -- the ``<sup>``/``<sub>``
    baseline shift (and the ``<b>``/``<scale:N>`` engraved-baseline alignment
    raise): a **pure translate** applied to the block, bounding box **and both
    profile envelopes** together, so kerning measures the *shifted* silhouette
    in the shared baseline frame. A vertical translate changes no envelope X,
    so the pair's penetration is measured at the glyph's true engraved height
    (the stagger between a shifted glyph and its neighbours is exact): a raise
    can narrow a pair (a superscript clears the neighbour's widest bulge) or
    widen it (a glyph that rides past its neighbour's top overlaps only a
    sliver), and a shift that fully separates the boxes falls to the fallback
    advance instead of sampling the wrong stagger.

    Because the transform is a pure translate, ``AA`` arcs stay native and the
    stroke/glyph partition is untouched (the same guarantee the placement
    translate gives).

    Args:
        geometry: Cached glyph geometry in design units.
        shift: Vertical translate in design units (``0.0`` returns ``geometry``
            itself).

    Returns:
        The shifted geometry, or ``geometry`` unchanged at ``0.0``.
    """
    if shift == 0.0:
        return geometry
    min_x, min_y, max_x, max_y = geometry.bounding_box

    def _point(x: float, y: float) -> Tuple[float, float]:
        return (x, y + shift)

    return _GlyphGeometry(
        block=geometry.block.translate(0.0, shift),
        bounding_box=(min_x, min_y + shift, max_x, max_y + shift),
        left_envelope=tuple(_point(x, y) for x, y in geometry.left_envelope),
        right_envelope=tuple(_point(x, y) for x, y in geometry.right_envelope),
    )


def _scale_baseline_geometry(geometry: _GlyphGeometry, factor: float) -> _GlyphGeometry:
    """Return ``geometry`` uniformly scaled about the **baseline** ``y = 0``.

    The transform is ``x' = x * factor``, ``y' = y * factor`` -- the bold
    markup's centerline contract: a thicker tool engraves a fatter stroke, so
    the glyph's centerlines shrink toward the baseline to keep the engraved
    silhouette inside the box the plain glyph occupies. The baseline (and
    every point on it) stays exactly in place, so a bold glyph sits on the
    same baseline as its plain neighbours and its sub-baseline overshoot
    shrinks with it. The map is a pure uniform scale, so ``AA`` arcs stay
    native circular arcs (sweeps untouched) -- the same guarantee
    :func:`_scale_geometry` gives for small caps.

    The block, bounding box and both profile envelopes transform together,
    so kerning measures the *scaled* silhouette in the shared baseline frame.

    Args:
        geometry: Cached glyph geometry in design units.
        factor: Uniform scale factor (``1.0`` returns ``geometry`` itself).

    Returns:
        The scaled geometry, or ``geometry`` unchanged at ``1.0``.
    """
    if factor == 1.0:
        return geometry
    min_x, min_y, max_x, max_y = geometry.bounding_box

    def _point(x: float, y: float) -> Tuple[float, float]:
        return (x * factor, y * factor)

    return _GlyphGeometry(
        block=geometry.block.scaled(factor),
        bounding_box=(*_point(min_x, min_y), *_point(max_x, max_y)),
        left_envelope=tuple(_point(x, y) for x, y in geometry.left_envelope),
        right_envelope=tuple(_point(x, y) for x, y in geometry.right_envelope),
    )


def _capline_geometry(
    geometry: _GlyphGeometry, cap: float, *, preserve_arcs: bool = True
) -> _GlyphGeometry:
    """Return ``geometry`` with its ink clamped down to the capline ``cap``.

    The cap-line enforcement's top-down vertical downscale: the transform is
    ``y' = min_y + (y - min_y) * factor`` with ``x' = x`` (``min_y`` the
    glyph's lowest ink, ``factor = (cap - min_y) / (max_y - min_y)``), so the
    glyph's bottom stays exactly where it is and its top descends onto the
    capline. The scale is **vertical only** -- the aspect ratio changes (X is
    untouched), the deliberate contract of ``enforce_cap_line``. A glyph
    whose top already sits at or below ``cap`` (and a degenerate zero-height
    glyph) is returned unchanged.

    Arcs are refit with circular arcs inside
    :meth:`~plt_optimizer.generate.text_geometry.TextBlock.scaled_y` (a
    non-uniform scale maps a circular arc to an ellipse) at the ellipse-fit
    tolerance, so the clamped glyph keeps its native ``AA`` commands; only arcs
    the refit cannot bound flatten at the chord tolerance -- the ``scale_y``
    policy (a routine render-time transform, DEBUG log), not the
    :meth:`compress_x` WARNING.

    The block, bounding box and both profile envelopes transform together,
    so kerning measures the *clamped* silhouette in the shared baseline
    frame.

    Args:
        geometry: Cached glyph geometry in design units.
        cap: Capline height in the same design frame (the font's
            ``normalized_ref_height``; the reference character is exactly
            this tall).
        preserve_arcs: Refit the clamped ellipse arcs with circular arcs
            (``False`` polygonizes, the historical behavior).

    Returns:
        The clamped geometry, or ``geometry`` unchanged when it does not
        overshoot.
    """
    min_x, min_y, max_x, max_y = geometry.bounding_box
    if max_y <= cap or max_y <= min_y:
        return geometry
    factor = max((cap - min_y) / (max_y - min_y), 0.0)

    def _point(x: float, y: float) -> Tuple[float, float]:
        return (x, min_y + (y - min_y) * factor)

    # Pure Y translation carrying the baseline-scaled glyph onto its own
    # bottom: (y - min_y) * factor + min_y keeps min_y exactly in place.
    return _GlyphGeometry(
        block=geometry.block.translate(0.0, -min_y)
        .scaled_y(factor, preserve_arcs=preserve_arcs)
        .translate(0.0, min_y),
        bounding_box=(min_x, min_y, max_x, min_y + (max_y - min_y) * factor),
        left_envelope=tuple(_point(x, y) for x, y in geometry.left_envelope),
        right_envelope=tuple(_point(x, y) for x, y in geometry.right_envelope),
    )


def _walk_line(
    text: str,
    target_height_inches: float,
    font_name: str,
    cutter_diameter: float = 0.0,
    character_spacing: float = 0.0,
    space_width_fraction: Optional[float] = None,
    min_glyph_width_fraction: Optional[float] = None,
    kerning_window_fraction: Optional[float] = None,
    kerning_penetration_scale: Optional[float] = None,
    kerning_recession_scale: Optional[float] = None,
    kerning_min_gap_fraction: Optional[float] = None,
    fallback_advance_fraction: Optional[float] = None,
    library_dir: Optional[Path] = None,
    fonts_dir: Optional[Path] = None,
    *,
    lowercase_scale: Optional[float] = None,
    lowercase_flags: Optional[Sequence[bool]] = None,
    italic_tan: Optional[float] = None,
    italic_flags: Optional[Sequence[bool]] = None,
    cutter_diameters: Optional[Sequence[float]] = None,
    glyph_scales: Optional[Sequence[float]] = None,
    baseline_shifts: Optional[Sequence[float]] = None,
    font_names: Optional[Sequence[Optional[str]]] = None,
    kern_shifts: Optional[Sequence[float]] = None,
    enforce_cap_line: bool = False,
    preserve_arcs: bool = True,
    kerning_metric: KerningMetric = KERNING_METRIC_DISTANCE,
) -> Tuple[
    TextBlock,
    List[Tuple[str, List[int]]],
    List[Tuple[str, List[int]]],
]:
    """Render a PLT-extracted font line, partitioned by word and by glyph.

    The cursor walk builds each word's strokes contiguously, so the word
    groups are exact by construction (no signature matching, no drift):
    word ``i`` owns a contiguous slice of the returned block's strokes.

    Args:
        text: The string to render.
        target_height_inches: Desired reference-character (cap) height in
            inches; the whole line scales uniformly from it.
        font_name: PLT-extracted font name (case-insensitive).
        cutter_diameter: Resolved text cutter **engraved width** in inches
            (the physical tool plus the line's ``cutter_buffer_text`` kerf
            buffer, see :attr:`ResolvedTextLine.effective_cutter_diameter`
            in ``resolution.py``); part of the kerning clearance so engraved
            strokes never bleed together.
        character_spacing: Extra user spacing between characters in inches.
        space_width_fraction: Space advance as a fraction of
            ``target_height_inches`` (``None`` falls back to
            :data:`SPACE_HEIGHT_FRACTION`).
        min_glyph_width_fraction: Global minimum glyph advance width as a
            fraction of ``target_height_inches``, flooring the kerning
            advance, capped by the left glyph's own
            width (``None`` falls back to :data:`MIN_GLYPH_WIDTH_FRACTION`;
            ``0.0`` = pure envelope kerning).
        kerning_window_fraction: Kerning window as a fraction of the
            rendered text height in ``[0, 1]`` (``None`` falls back to
            :data:`KERNING_WINDOW_FRACTION`; ``0.0`` = historical
            same-height maximum-penetration kerning).
        kerning_metric: How a pair is measured -- ``KERNING_METRIC_DISTANCE``
            (the default) charges the straight-line distance between the closest
            points of the facing silhouettes: a disc of radius
            ``target_gap + rL + rR`` swept along the left one, so an oblique
            pair pays the hypotenuse and lands at exactly the target air, while
            an equal-height contact reduces to the rectilinear charge bit for
            bit. ``KERNING_METRIC_FLAT`` keeps the historical dilate-and-compare
            scan as the config-only rollback. The cascading ``kerning_metric``
            field lands here; the module docstring carries the geometry and the
            measured census.
        kerning_metric: How a pair is measured -- ``KERNING_METRIC_DISTANCE``
            (the default) charges the straight-line distance between the
            closest points of the facing silhouettes; ``KERNING_METRIC_FLAT``
            keeps the historical rectilinear scan (see :func:`_walk_line`).
        kerning_penetration_scale: Multiplier on the detected windowed
            penetration (``None`` falls back to
            :data:`KERNING_PENETRATION_SCALE`; ``1.0`` = geometric).
        kerning_recession_scale: Multiplier on a *recessed* (negative)
            detected penetration (``None`` falls back to
            :data:`KERNING_RECESSION_SCALE`; ``1.0`` = geometric, ``0.0``
            = a recessed pair advances by nothing beyond the floor).
        kerning_min_gap_fraction: Extra air added to every kerned pair
            advance on top of the clearance, as a fraction of
            ``target_height_inches`` (``None`` falls back to
            :data:`KERNING_MIN_GAP_FRACTION`).
        fallback_advance_fraction: Multiplier on the bounding-box-width
            fallback for pairs without overlapping height (``None`` falls
            back to :data:`FALLBACK_ADVANCE_FRACTION`).
        library_dir: Optional PLT font catalog directory override (tests).
        fonts_dir: Optional Fonts root override (tests).
        lowercase_scale: Small-caps mode for ASCII lowercase ``a-z`` (the
            cascaded ``sc_scale``): each such character draws the base
            font's **uppercase** glyph, uniformly shrunk to this fraction
            **top-down** (the glyph's own bottom stays in place, its top
            descends) and kerned as the small silhouette. ``None`` (the
            default) disables the transform entirely, so every legacy call
            site renders bit-identically; ``1.0`` keeps the uppercase map and
            only skips the shrink (the line engraves as full-height capitals).
            The caller dispatches on
            ``font_registry.resolve_font(...).small_caps``.
        lowercase_flags: Per-character small-caps selection aligned with
            ``text`` (one flag per character, spaces included -- the ``<sc>``
            markup tag); only consulted when :attr:`lowercase_scale` is set,
            mirroring :attr:`italic_flags`. ``None`` (the default) applies the
            transform to every ASCII lowercase character of the line, so every
            legacy (font-level `` SC``) call site renders bit-identically.
            A flagged character maps through :func:`_small_caps_source` and
            shrinks exactly as the font-level variant does; an unflagged one
            engraves verbatim.
        italic_tan: Italic shear factor ``tan(italic_angle)`` for italic
            markup runs: each italic character's whole glyph geometry
            (block + bbox + envelopes) is sheared about the baseline
            ``x' = x + y * tan`` **before** kerning, so the slanted
            silhouette kerns exactly and the italic overhang widens the
            pair's advance automatically. ``None`` (the default) disables
            the transform entirely, so every legacy call site renders
            bit-identically. Combine with :attr:`italic_flags` for
            per-character selection; without flags the whole line shears.
        italic_flags: Per-character italic selection aligned with ``text``
            (one flag per character, spaces included); only consulted when
            :attr:`italic_tan` is set. ``None`` shears every character.
        cutter_diameters: Per-character resolved cutter ENGRAVED widths in
            inches (the physical tool plus the line's ``cutter_buffer_text``
            kerf buffer; ``<b>`` bold markup: bold characters carry the line's
            thicker bold cutter, every other character the plain one), aligned with
            ``text`` (spaces included -- a space carries no ink, so its
            entry only feeds the pair terms). Each kerned pair's radii dilate
            the facing envelopes inside :func:`kerning_offset` and its
            diameter floors the advance at
            ``min(character_spacing, 0.05 * 0.5 * (diameter_left + diameter_right))``
            -- the exact engraved-stroke floor of the two strokes, matching the
            ``0.5 * (a + b)`` collision floors elsewhere. The tool allowance is
            charged inside the kernel, NOT added to the cursor. ``None`` (the
            default) uses the line-level :attr:`cutter_diameter` for every pair,
            so every legacy call site renders bit-identically.
        glyph_scales: Per-character uniform glyph scale (``<b>`` bold: the
            ratio ``(nominal - bold_cutter) / (nominal - plain_cutter) <=
            1``; every other character ``1.0``), aligned with ``text``.
            Each scaled glyph shrinks **about its own baseline** (the
            baseline stays exactly in place, the top descends -- the
            centerline contract: a thicker tool engraves a fatter stroke,
            so the centerlines shrink to keep the engraved silhouette in its
            box) via :func:`_scale_baseline_geometry`, which keeps ``AA``
            arcs native. Applied after small caps, before italic, and the
            scaled silhouette kerns. ``None`` (the default) renders every
            glyph at ``1.0``.
        baseline_shifts: Per-character vertical baseline shift in inches
            (``<sup>``/``<sub>`` markup: the shift in cap-height units times
            the line's toolpath height, plus the ``<b>``/``<scale:N>``
            engraved-baseline alignment raise), aligned with ``text``. Each
            shifted glyph is placed ``shift`` inches above (positive) or
            below (negative) the baseline -- a **pure translate** applied to
            the geometry (block + bbox + both envelopes) as the LAST
            transform, so ``AA`` arcs stay native and the stroke/glyph
            partition is untouched. The shift is baked in **before** kerning,
            so a pair's penetration is measured at the glyph's true engraved
            height (a raised superscript kerns against its neighbour at the
            capline, not at the unshifted overlap, and a pair whose shifted
            boxes lose Y-overlap falls to the fallback advance instead of
            sampling the wrong stagger). A vertical translate changes no
            envelope X, so the shift can narrow a pair (a raise clears the
            neighbour's widest bulge) or widen it (a glyph riding past the
            neighbour's top overlaps only a sliver). ``None`` (the default)
            places every glyph on the baseline, so every legacy call site
            renders bit-identically.
        font_names: Per-character ``<f:...>`` font selection aligned with
            ``text`` (one entry per character, spaces included; ``None``
            entries engrave with the line's :attr:`font`). Each named
            character fetches its glyph geometry from the named PLT font's
            catalog entry -- every v2 library shares the design frame
            (baseline y=0, reference char exactly 1000 units), so the
            envelope kerning across a font switch is **exact**: the previous
            glyph's transformed geometry and the next glyph's transformed
            geometry kern like any same-font pair. The caller resolves the
            run cutter into :attr:`cutter_diameters` (the per-pair stroke
            floor widens the pair for a thicker run tool) and the
            centerline scale into :attr:`glyph_scales`. ``None`` (the
            default) renders every character in :attr:`font_name`, so every
            legacy call site renders bit-identically. TTF run fonts are
            handled by the caller's segment composition, never here.
        kern_shifts: Per-character **manual-kern cursor delta** in inches
            (the ``kern_pos_string`` / ``kern_neg_string`` markers, resolved
            through the cascaded ``kern_width_fraction`` and the line's cap
            height), aligned with ``text`` (spaces included -- a marker
            attaches to the next NON-SPACE character, so a space's entry is
            always ``0.0``; a marker before a space kerns the first glyph of
            the following word). The marker characters themselves never
            reach this function -- ``parse_markup`` strips them, so
            ``text``/``plain_text`` carries one entry per engraved
            character. A positive value pushes the character's placed origin
            right, a negative one pulls it left (**no clamp**: a large
            negative value lets glyphs overlap, the author's decision). The
            delta rides the cursor AFTER the pair's envelope kerning, so the
            pair kerns as if the glyphs were adjacent and the marker adds
            its exact width on top; the shifted glyph becomes the pair
            reference for the NEXT character (``previous_origin`` carries
            the shift forward), so consecutive markers accumulate.
            ``None`` (the default) applies no shift, so every legacy call
            site renders bit-identically.
        enforce_cap_line: Cap-line enforcement (``enforce_cap_line``): when
            ``True``, every ASCII alphanumeric ``[0-9a-zA-Z]`` glyph whose
            ink extends above the capline (the character's own font frame's
            ``normalized_ref_height``) is downscaled **top-down** about its
            own bottom via :func:`_capline_geometry` -- a vertical-only
            scale, so the aspect ratio changes -- so its top lands exactly
            on the capline. The clamp is strictly **pre-markup**: it applies
            to the raw glyph, before the small-caps, bold/scale and italic
            transforms below. Non-alphanumeric characters (punctuation,
            spaces, derived Unicode symbols) are never clamped; the
            reference character sits exactly at the capline and never moves.
            ``False`` (the default) disables the transform entirely, so
            every legacy call site renders bit-identically.

    Returns:
        ``(block, word_groups, glyph_groups)`` where ``block`` is the
        positioned :class:`TextBlock` (first glyph's left edge at x=0,
        every glyph anchored on its baseline at y=0 -- descenders reach
        below it -- and the reference character exactly
        ``target_height_inches`` tall for non-blank text), ``word_groups``
        lists one ``(word_text, stroke_indices)`` pair per
        whitespace-delimited segment in text order (blank segments yield
        empty index lists), and ``glyph_groups`` lists one
        ``(char, stroke_indices)`` pair per non-space character in text
        order. Both partitions are contiguous and exact by construction.
        Blank input yields an empty block and two empty lists.

    Raises:
        PltFontRenderError: If the font is unknown/not a PLT font, a
            ``font_names`` entry is unknown/not a PLT font, or a character
            has no glyph in its font.
        ValueError: If ``lowercase_flags``, ``italic_flags``,
            ``cutter_diameters``, ``glyph_scales``, ``baseline_shifts``,
            ``font_names`` or ``kern_shifts`` length differs from ``text``.
    """
    canonical = _resolve_plt_font(font_name, library_dir, fonts_dir)
    if not text:
        return TextBlock.empty(), [], []
    if lowercase_flags is not None and len(lowercase_flags) != len(text):
        raise ValueError(
            f"lowercase_flags length {len(lowercase_flags)} != text length {len(text)}"
        )
    if italic_flags is not None and len(italic_flags) != len(text):
        raise ValueError(f"italic_flags length {len(italic_flags)} != text length {len(text)}")
    if cutter_diameters is not None and len(cutter_diameters) != len(text):
        raise ValueError(
            f"cutter_diameters length {len(cutter_diameters)} != text length {len(text)}"
        )
    if glyph_scales is not None and len(glyph_scales) != len(text):
        raise ValueError(f"glyph_scales length {len(glyph_scales)} != text length {len(text)}")
    if baseline_shifts is not None and len(baseline_shifts) != len(text):
        raise ValueError(
            f"baseline_shifts length {len(baseline_shifts)} != text length {len(text)}"
        )
    if font_names is not None and len(font_names) != len(text):
        raise ValueError(f"font_names length {len(font_names)} != text length {len(text)}")
    if kern_shifts is not None and len(kern_shifts) != len(text):
        raise ValueError(f"kern_shifts length {len(kern_shifts)} != text length {len(text)}")

    library_dir_key = str(library_dir) if library_dir is not None else ""
    # The small-caps variant is a render-time transform: the glyph library
    # is keyed by the BASE font name only.
    library_name = base_font_name(canonical)
    fonts = load_plt_fonts(library_dir)
    font_data = fonts[library_name]  # resolved above; presence guaranteed
    scale = target_height_inches / font_data.normalized_ref_height
    min_gap_fraction = (
        KERNING_MIN_GAP_FRACTION if kerning_min_gap_fraction is None else kerning_min_gap_fraction
    )
    # The kerning gap is a fraction of the rendered cap height; it converts
    # to inches exactly like the space advance below.
    min_gap_inches = min_gap_fraction * target_height_inches
    space_fraction = SPACE_HEIGHT_FRACTION if space_width_fraction is None else space_width_fraction
    space_advance = space_fraction * target_height_inches + character_spacing
    min_width_fraction = (
        MIN_GLYPH_WIDTH_FRACTION if min_glyph_width_fraction is None else min_glyph_width_fraction
    )
    min_width_inches = min_width_fraction * target_height_inches
    # The kerning math runs in design units (output = design * scale), so
    # the inch floor converts by dividing through the scale.
    min_width_design = min_width_inches / scale if scale > 0 else 0.0
    window_fraction = (
        KERNING_WINDOW_FRACTION if kerning_window_fraction is None else kerning_window_fraction
    )
    # The window is a fraction of the rendered text height; in the design
    # frame the reference character is exactly ``normalized_ref_height``
    # tall (1.0 for v2 libraries), so the height fraction converts directly.
    window_design = 0.5 * window_fraction * font_data.normalized_ref_height
    penetration_scale = (
        KERNING_PENETRATION_SCALE
        if kerning_penetration_scale is None
        else kerning_penetration_scale
    )
    recession_scale = (
        KERNING_RECESSION_SCALE if kerning_recession_scale is None else kerning_recession_scale
    )
    fallback_fraction = (
        FALLBACK_ADVANCE_FRACTION
        if fallback_advance_fraction is None
        else fallback_advance_fraction
    )

    # Per-character font selection (<f:...> markup): resolve every distinct
    # run font ONCE into a render frame (library name + scale + design-unit
    # kerning window + inch->design floor). All v2 libraries share the design
    # frame (normalized_ref_height 1.0), so the frames coincide and the
    # envelope kerning across a font switch is exact; a legacy library with a
    # different ref height kerns in its own frame, scaled by the RIGHT glyph's
    # frame at placement (the pair's output scale -- documented precision
    # boundary for pre-v2 libraries, which the loader rejects today).
    frames: Dict[str, Tuple[str, float, float, float, float]] = {}
    if font_names is not None:
        for run_font in font_names:
            if run_font is None or run_font in frames:
                continue
            run_canonical = _resolve_plt_font(run_font, library_dir, fonts_dir)
            run_library = base_font_name(run_canonical)
            run_data = fonts[run_library]  # resolved above; presence guaranteed
            run_scale = target_height_inches / run_data.normalized_ref_height
            frames[run_font] = (
                run_library,
                run_scale,
                0.5 * window_fraction * run_data.normalized_ref_height,
                min_width_inches / run_scale if run_scale > 0 else 0.0,
                run_data.normalized_ref_height,
            )

    words = text.split(" ")

    # Cursor walk in the OUTPUT frame: every glyph anchors its baseline at
    # y = 0 (descenders hang below automatically) and its left edge at the
    # cursor. Adjacent glyphs inside a word advance origin-to-origin by the
    # envelope kerning offset (design units x scale) plus the clearance; a
    # space measures its own advance from the previous glyph's right edge
    # and breaks kerning. The first glyph's left edge lands at x = 0 by
    # construction (the stored left edge is x = 0).
    strokes: List[Stroke] = []
    word_groups: List[Tuple[str, List[int]]] = []
    glyph_groups: List[Tuple[str, List[int]]] = []
    cursor = 0.0
    previous: Optional[_GlyphGeometry] = None
    previous_origin = 0.0
    previous_cutter = cutter_diameter
    char_index = 0
    for word_index, word in enumerate(words):
        if word_index > 0:
            # Space: measures from the previous glyph's right edge; kerning
            # never crosses a word boundary.
            if previous is not None:
                previous_width = (previous.bounding_box[2] - previous.bounding_box[0]) * scale
                cursor = max(cursor, previous_origin + previous_width)
            cursor += space_advance
            previous = None
            char_index += 1  # the space character between words
            # Kerning breaks at the space (previous is None), so the pair
            # bookkeeping resets; the space's own cutter entry never feeds
            # a clearance (a space carries no ink).
            previous_cutter = cutter_diameter
        start_index = len(strokes)
        for char in word:
            # Small caps: ASCII lowercase draws the uppercase glyph, the
            # whole glyph geometry (block + bbox + envelopes) uniformly
            # downscaled top-down BEFORE kerning so the small silhouette
            # kerns exactly. The glyph group keeps the ORIGINAL character.
            # ``lowercase_flags`` (the inline ``<sc>`` tag) narrows the
            # selection to the flagged characters -- the same idiom the
            # italic shear uses below -- while ``None`` keeps the font-level
            # `` SC`` whole-line behavior bit-identically.
            small_caps_on = lowercase_scale is not None and (
                lowercase_flags is None or lowercase_flags[char_index]
            )
            source = _small_caps_source(char) if small_caps_on else char
            # <f:...> markup: the character's own font frame (None = the
            # line's). The glyph fetch, the kerning window/floor conversion
            # and the placement scale all follow the frame; every v2 frame
            # coincides, so a font switch kerns exactly like a same-font pair.
            run_font = font_names[char_index] if font_names is not None else None
            if run_font is None:
                char_library = library_name
                char_scale = scale
                char_window = window_design
                char_min_width = min_width_design
                char_ref_height = font_data.normalized_ref_height
            else:
                (
                    char_library,
                    char_scale,
                    char_window,
                    char_min_width,
                    char_ref_height,
                ) = frames[run_font]
            geometry = _glyph_entry(library_dir_key, char_library, source)
            # Cap-line enforcement (strictly pre-markup): an alphanumeric
            # glyph overshooting its frame's capline is clamped top-down
            # FIRST, so every markup transform below (small caps, bold/scale,
            # italic) composes on the clamped silhouette and kerning measures
            # it. Non-alphanumerics and glyphs at/below the capline are
            # returned unchanged.
            if enforce_cap_line and source.isascii() and source.isalnum():
                geometry = _capline_geometry(geometry, char_ref_height, preserve_arcs=preserve_arcs)
            if source != char and lowercase_scale is not None:
                geometry = _scale_geometry(geometry, lowercase_scale)
            # Bold markup: the thicker-cutter glyphs shrink uniformly about
            # their baseline BEFORE kerning, so the smaller silhouette kerns
            # exactly (the centerline contract; mirrors the small-caps
            # transform, anchored on the baseline instead of the bottom).
            char_cutter = (
                cutter_diameter if cutter_diameters is None else cutter_diameters[char_index]
            )
            if glyph_scales is not None:
                scale_factor = glyph_scales[char_index]
                if scale_factor != 1.0:
                    geometry = _scale_baseline_geometry(geometry, scale_factor)
            # Italic: shear the (already small-capped) geometry about the
            # baseline BEFORE kerning, so the slanted silhouette kerns
            # exactly (mirrors the small-caps transform contract).
            if italic_tan is not None and (italic_flags is None or italic_flags[char_index]):
                geometry = _shear_geometry(geometry, italic_tan, preserve_arcs=preserve_arcs)
            # <sup>/<sub> baseline shift + the engraved-baseline alignment
            # raise: bake the shift into the geometry (block + bbox + both
            # envelopes) as the LAST transform, so kerning measures the
            # glyph's TRUE engraved height -- a raised superscript kerns
            # against its neighbour at the capline, not at the unshifted
            # overlap, and a pair whose shifted boxes lose Y-overlap falls to
            # the fallback instead of sampling the wrong stagger. A pure
            # translate changes no envelope X, so the shift can never narrow
            # a pair's advance below the geometry the unshifted pair allows.
            char_shift = 0.0 if baseline_shifts is None else baseline_shifts[char_index]
            if char_shift != 0.0 and char_scale > 0:
                geometry = _shift_geometry(geometry, char_shift / char_scale)
            char_start = len(strokes)
            # Per-pair stroke floor: the two engraved strokes touch at half
            # each cutter, so a bold neighbour widens the pair. The diameters
            # are the resolved ENGRAVED widths (physical tool plus the line's
            # ``cutter_buffer_text`` kerf), and the same radii dilate the
            # facing envelopes inside :func:`kerning_offset` -- the silhouette
            # the kerning measures is the ink the tool leaves, not the pen
            # centreline the catalog stores.
            pair_clearance = 0.5 * (previous_cutter + char_cutter)
            tool_radius_design = _tool_radius_design(previous_cutter, char_scale)
            right_tool_radius_design = _tool_radius_design(char_cutter, char_scale)
            # Structural pair floor (design units of this pair's frame): the
            # tool may close a pair by a full pair diameter at most, and a
            # fraction of that diameter floors the advance, so a recession the
            # dilated silhouette cannot see -- a stroke the band profile misses
            # entirely -- cannot engrave an overlap. ``character_spacing``
            # bounds it: the mandated separation owns the gap beyond the tool.
            pair_floor_design = (
                min(character_spacing, KERN_PAIR_FLOOR_CAP_FRACTION * pair_clearance) / char_scale
                if char_scale > 0.0
                else 0.0
            )
            if previous is not None:
                # The 2D metric needs the pair's target air in this glyph's
                # design frame; the flat metric must keep the shipped call shape
                # exactly, so the kwargs stay empty on that path (the same
                # empty-kwargs discipline as ``preserve_arcs``).
                metric_kwargs: Dict[str, Any] = {}
                if kerning_metric == KERNING_METRIC_DISTANCE and char_scale > 0.0:
                    metric_kwargs = {
                        "metric": KERNING_METRIC_DISTANCE,
                        "target_gap_design": (character_spacing + min_gap_inches) / char_scale,
                    }
                offset = kerning_offset(
                    previous,
                    geometry,
                    char_min_width,
                    char_window,
                    penetration_scale,
                    recession_scale,
                    fallback_fraction,
                    tool_radius=tool_radius_design,
                    right_tool_radius=right_tool_radius_design,
                    pair_floor_design=pair_floor_design,
                    **metric_kwargs,
                )
                cursor = previous_origin + offset * char_scale + character_spacing + min_gap_inches
                # NOTE: no ``+ pair_clearance`` term here. The engraved tool
                # allowance is charged ONCE, inside :func:`kerning_offset`,
                # where the facing envelopes are dilated by these same radii:
                # the advance the kernel returns is measured between the ink
                # the tool leaves, so the silhouette minimum already reserves
                # ``(r_left + r_right)``. Adding the diameter a second time in
                # the cursor doubled the allowance -- measured at +0.158 em per
                # pair on the shop's demo spec, against +0.036 em (median
                # +0.001 em) with the single charge, and the double charge
                # tightened no pair at all. The fallback path is covered by
                # ``pair_floor_design``, which the kernel applies to it too.
            # Manual kerning (kern_pos_string/kern_neg_string markers): the
            # resolved cursor delta rides AFTER the pair's envelope kerning,
            # so the pair kerns as if the glyphs were adjacent and the
            # marker adds its exact width on top. No clamp (the author's
            # decision). previous_origin below carries the shift forward,
            # so consecutive markers accumulate.
            if kern_shifts is not None:
                cursor += kern_shifts[char_index]
            placed = geometry.block.scaled(char_scale).translate(cursor, 0.0)
            strokes.extend(placed.strokes)
            glyph_groups.append((char, list(range(char_start, len(strokes)))))
            previous_origin = cursor
            previous = geometry
            previous_cutter = char_cutter
            char_index += 1
        word_groups.append((word, list(range(start_index, len(strokes)))))

    return TextBlock(strokes=tuple(strokes)), word_groups, glyph_groups


def render_text_line_plt_font_with_words(
    text: str,
    target_height_inches: float,
    font_name: str,
    cutter_diameter: float = 0.0,
    character_spacing: float = 0.0,
    space_width_fraction: Optional[float] = None,
    min_glyph_width_fraction: Optional[float] = None,
    kerning_window_fraction: Optional[float] = None,
    kerning_penetration_scale: Optional[float] = None,
    kerning_recession_scale: Optional[float] = None,
    kerning_min_gap_fraction: Optional[float] = None,
    fallback_advance_fraction: Optional[float] = None,
    library_dir: Optional[Path] = None,
    fonts_dir: Optional[Path] = None,
    *,
    lowercase_scale: Optional[float] = None,
    lowercase_flags: Optional[Sequence[bool]] = None,
    italic_tan: Optional[float] = None,
    italic_flags: Optional[Sequence[bool]] = None,
    cutter_diameters: Optional[Sequence[float]] = None,
    glyph_scales: Optional[Sequence[float]] = None,
    baseline_shifts: Optional[Sequence[float]] = None,
    font_names: Optional[Sequence[Optional[str]]] = None,
    kern_shifts: Optional[Sequence[float]] = None,
    enforce_cap_line: bool = False,
    preserve_arcs: bool = True,
    kerning_metric: KerningMetric = KERNING_METRIC_DISTANCE,
) -> Tuple[TextBlock, List[Tuple[str, List[int]]]]:
    """Render a text line in a PLT-extracted font, partitioned by word.

    Thin wrapper over :func:`_walk_line` discarding glyph groups (word
    groups are exact by construction -- see there).

    Args:
        text: The string to render.
        target_height_inches: Desired reference-character (cap) height in
            inches; the whole line scales uniformly from it.
        font_name: PLT-extracted font name (case-insensitive).
        cutter_diameter: Resolved text cutter **engraved width** in inches
            (the physical tool plus the line's ``cutter_buffer_text`` kerf
            buffer, see :attr:`ResolvedTextLine.effective_cutter_diameter`
            in ``resolution.py``); part of the kerning clearance so engraved
            strokes never bleed together.
        character_spacing: Extra user spacing between characters in inches.
        space_width_fraction: Space advance as a fraction of
            ``target_height_inches`` (``None`` falls back to
            :data:`SPACE_HEIGHT_FRACTION`).
        min_glyph_width_fraction: Global minimum glyph advance width as a
            fraction of ``target_height_inches``, flooring the kerning
            advance, capped by the left glyph's own
            width (``None`` falls back to :data:`MIN_GLYPH_WIDTH_FRACTION`;
            ``0.0`` = pure envelope kerning).
        kerning_window_fraction: Kerning window as a fraction of the
            rendered text height in ``[0, 1]`` (``None`` falls back to
            :data:`KERNING_WINDOW_FRACTION`; ``0.0`` = historical
            same-height maximum-penetration kerning).
        kerning_metric: How a pair is measured -- ``KERNING_METRIC_DISTANCE``
            (the default) charges the straight-line distance between the
            closest points of the facing silhouettes; ``KERNING_METRIC_FLAT``
            keeps the historical rectilinear scan (see :func:`_walk_line`).
        kerning_penetration_scale: Multiplier on the detected windowed
            penetration (``None`` falls back to
            :data:`KERNING_PENETRATION_SCALE`; ``1.0`` = geometric).
        kerning_recession_scale: Multiplier on a *recessed* (negative)
            detected penetration (``None`` falls back to
            :data:`KERNING_RECESSION_SCALE`; ``1.0`` = geometric, ``0.0``
            = a recessed pair advances by nothing beyond the floor).
        kerning_min_gap_fraction: Extra air added to every kerned pair
            advance on top of the clearance, as a fraction of
            ``target_height_inches`` (``None`` falls back to
            :data:`KERNING_MIN_GAP_FRACTION`).
        fallback_advance_fraction: Multiplier on the bounding-box-width
            fallback for pairs without overlapping height (``None`` falls
            back to :data:`FALLBACK_ADVANCE_FRACTION`).
        library_dir: Optional PLT font catalog directory override (tests).
        fonts_dir: Optional Fonts root override (tests).
        lowercase_scale: Small-caps mode for ASCII lowercase ``a-z``
            (``None`` = off; see :func:`_walk_line`).
        lowercase_flags: Per-character small-caps selection for the inline
            ``<sc>`` tag (``None`` = whole line; see :func:`_walk_line`).
        italic_tan: Italic shear factor (``None`` = off; see
            :func:`_walk_line`).
        italic_flags: Per-character italic selection (``None`` = whole
            line; see :func:`_walk_line`).
        cutter_diameters: Per-character cutter diameters for ``<b>`` bold
            markup (``None`` = off; see :func:`_walk_line`).
        glyph_scales: Per-character glyph scales for ``<b>`` bold markup
            (``None`` = off; see :func:`_walk_line`).
        baseline_shifts: Per-character baseline shift in inches for
            ``<sup>``/``<sub>`` markup (``None`` = off; see
            :func:`_walk_line`).
        font_names: Per-character ``<f:...>`` font selection (``None`` =
            off; see :func:`_walk_line`).
        kern_shifts: Per-character manual-kern cursor delta in inches
            (``None`` = off; see :func:`_walk_line`).
        enforce_cap_line: Alphanumeric cap-line clamping (``False`` = off;
            see :func:`_walk_line`).

    Returns:
        ``(block, word_groups)`` with the semantics documented on
        :func:`_walk_line`.

    Raises:
        PltFontRenderError: If the font is unknown/not a PLT font, or a
            character has no glyph in the font.
    """
    block, word_groups, _glyph_groups = _walk_line(
        text,
        target_height_inches,
        font_name,
        cutter_diameter,
        character_spacing,
        space_width_fraction,
        min_glyph_width_fraction,
        kerning_window_fraction,
        kerning_penetration_scale,
        kerning_recession_scale,
        kerning_min_gap_fraction,
        fallback_advance_fraction,
        library_dir,
        fonts_dir,
        lowercase_scale=lowercase_scale,
        lowercase_flags=lowercase_flags,
        italic_tan=italic_tan,
        italic_flags=italic_flags,
        cutter_diameters=cutter_diameters,
        glyph_scales=glyph_scales,
        baseline_shifts=baseline_shifts,
        font_names=font_names,
        kern_shifts=kern_shifts,
        enforce_cap_line=enforce_cap_line,
        preserve_arcs=preserve_arcs,
        kerning_metric=kerning_metric,
    )
    return block, word_groups


def render_text_line_plt_font_with_glyphs(
    text: str,
    target_height_inches: float,
    font_name: str,
    cutter_diameter: float = 0.0,
    character_spacing: float = 0.0,
    space_width_fraction: Optional[float] = None,
    min_glyph_width_fraction: Optional[float] = None,
    kerning_window_fraction: Optional[float] = None,
    kerning_penetration_scale: Optional[float] = None,
    kerning_recession_scale: Optional[float] = None,
    kerning_min_gap_fraction: Optional[float] = None,
    fallback_advance_fraction: Optional[float] = None,
    library_dir: Optional[Path] = None,
    fonts_dir: Optional[Path] = None,
    *,
    lowercase_scale: Optional[float] = None,
    lowercase_flags: Optional[Sequence[bool]] = None,
    italic_tan: Optional[float] = None,
    italic_flags: Optional[Sequence[bool]] = None,
    cutter_diameters: Optional[Sequence[float]] = None,
    glyph_scales: Optional[Sequence[float]] = None,
    baseline_shifts: Optional[Sequence[float]] = None,
    font_names: Optional[Sequence[Optional[str]]] = None,
    kern_shifts: Optional[Sequence[float]] = None,
    enforce_cap_line: bool = False,
    preserve_arcs: bool = True,
    kerning_metric: KerningMetric = KERNING_METRIC_DISTANCE,
) -> Tuple[
    TextBlock,
    List[Tuple[str, List[int]]],
    List[Tuple[str, List[int]]],
]:
    """Render a text line in a PLT-extracted font, partitioned by glyph too.

    Public wrapper over :func:`_walk_line` exposing the per-glyph stroke
    partition alongside the word partition. Glyph groups are exact by
    construction: the cursor walk appends each character's strokes
    contiguously, so glyph ``k`` owns a contiguous slice of the returned
    block's strokes (spaces contribute no strokes and no group).

    Args:
        text: The string to render.
        target_height_inches: Desired reference-character (cap) height in
            inches; the whole line scales uniformly from it.
        font_name: PLT-extracted font name (case-insensitive).
        cutter_diameter: Resolved text cutter engraved width in inches (the
            physical tool plus the line's kerf buffer).
        character_spacing: Extra user spacing between characters in inches.
        space_width_fraction: Space advance fraction (``None`` = default).
        min_glyph_width_fraction: Minimum glyph advance width as a fraction
            of ``target_height_inches`` (``None`` = default).
        kerning_window_fraction: Kerning window fraction
            (``None`` = default).
        kerning_penetration_scale: Penetration multiplier
            (``None`` = default).
        kerning_recession_scale: Recession multiplier (``None`` = default).
        kerning_min_gap_fraction: Extra kerned-pair air as a fraction of
            ``target_height_inches`` (``None`` = default).
        fallback_advance_fraction: No-overlap fallback multiplier
            (``None`` = default).
        library_dir: Optional PLT font catalog directory override (tests).
        fonts_dir: Optional Fonts root override (tests).
        lowercase_scale: Small-caps mode for ASCII lowercase ``a-z``
            (``None`` = off; see :func:`_walk_line`).
        lowercase_flags: Per-character small-caps selection for the inline
            ``<sc>`` tag (``None`` = whole line; see :func:`_walk_line`).
        italic_tan: Italic shear factor (``None`` = off; see
            :func:`_walk_line`).
        italic_flags: Per-character italic selection (``None`` = whole
            line; see :func:`_walk_line`).
        cutter_diameters: Per-character cutter diameters for ``<b>`` bold
            markup (``None`` = off; see :func:`_walk_line`).
        glyph_scales: Per-character glyph scales for ``<b>`` bold markup
            (``None`` = off; see :func:`_walk_line`).
        baseline_shifts: Per-character baseline shift in inches for
            ``<sup>``/``<sub>`` markup (``None`` = off; see
            :func:`_walk_line`).
        font_names: Per-character ``<f:...>`` font selection (``None`` =
            off; see :func:`_walk_line`).
        kern_shifts: Per-character manual-kern cursor delta in inches
            (``None`` = off; see :func:`_walk_line`).
        enforce_cap_line: Alphanumeric cap-line clamping (``False`` = off;
            see :func:`_walk_line`).

    Returns:
        ``(block, word_groups, glyph_groups)`` with the semantics
        documented on :func:`_walk_line`.

    Raises:
        PltFontRenderError: If the font is unknown/not a PLT font, or a
            character has no glyph in the font.
    """
    return _walk_line(
        text,
        target_height_inches,
        font_name,
        cutter_diameter,
        character_spacing,
        space_width_fraction,
        min_glyph_width_fraction,
        kerning_window_fraction,
        kerning_penetration_scale,
        kerning_recession_scale,
        kerning_min_gap_fraction,
        fallback_advance_fraction,
        library_dir,
        fonts_dir,
        lowercase_scale=lowercase_scale,
        lowercase_flags=lowercase_flags,
        italic_tan=italic_tan,
        italic_flags=italic_flags,
        cutter_diameters=cutter_diameters,
        glyph_scales=glyph_scales,
        baseline_shifts=baseline_shifts,
        font_names=font_names,
        kern_shifts=kern_shifts,
        enforce_cap_line=enforce_cap_line,
        preserve_arcs=preserve_arcs,
        kerning_metric=kerning_metric,
    )


def render_text_line_plt_font(
    text: str,
    target_height_inches: float,
    font_name: str,
    cutter_diameter: float = 0.0,
    character_spacing: float = 0.0,
    space_width_fraction: Optional[float] = None,
    min_glyph_width_fraction: Optional[float] = None,
    kerning_window_fraction: Optional[float] = None,
    kerning_penetration_scale: Optional[float] = None,
    kerning_recession_scale: Optional[float] = None,
    kerning_min_gap_fraction: Optional[float] = None,
    fallback_advance_fraction: Optional[float] = None,
    library_dir: Optional[Path] = None,
    fonts_dir: Optional[Path] = None,
    *,
    lowercase_scale: Optional[float] = None,
    lowercase_flags: Optional[Sequence[bool]] = None,
    italic_tan: Optional[float] = None,
    italic_flags: Optional[Sequence[bool]] = None,
    cutter_diameters: Optional[Sequence[float]] = None,
    glyph_scales: Optional[Sequence[float]] = None,
    baseline_shifts: Optional[Sequence[float]] = None,
    font_names: Optional[Sequence[Optional[str]]] = None,
    kern_shifts: Optional[Sequence[float]] = None,
    enforce_cap_line: bool = False,
    preserve_arcs: bool = True,
    kerning_metric: KerningMetric = KERNING_METRIC_DISTANCE,
) -> TextBlock:
    """Render a text line in a PLT-extracted font (arcs preserved).

    Convenience wrapper around
    :func:`render_text_line_plt_font_with_words` discarding word groups.

    Args:
        text: The string to render.
        target_height_inches: Desired reference-character (cap) height in
            inches.
        font_name: PLT-extracted font name (case-insensitive).
        cutter_diameter: Resolved text cutter engraved width in inches (the
            physical tool plus the line's kerf buffer).
        character_spacing: Extra user spacing between characters in inches.
        space_width_fraction: Space advance as a fraction of
            ``target_height_inches`` (``None`` falls back to
            :data:`SPACE_HEIGHT_FRACTION`).
        min_glyph_width_fraction: Global minimum glyph advance width in inches
            flooring the kerning advance, capped by the left glyph's own
            width (``None`` falls back to :data:`MIN_GLYPH_WIDTH_FRACTION`).
        kerning_window_fraction: Kerning window as a fraction of the
            rendered text height in ``[0, 1]`` (``None`` falls back to
            :data:`KERNING_WINDOW_FRACTION`).
        kerning_penetration_scale: Multiplier on the detected windowed
            penetration (``None`` falls back to
            :data:`KERNING_PENETRATION_SCALE`).
        kerning_recession_scale: Multiplier on a *recessed* (negative)
            detected penetration (``None`` falls back to
            :data:`KERNING_RECESSION_SCALE`).
        kerning_min_gap_fraction: Extra air added to every kerned pair
            advance, as a fraction of ``target_height_inches``
            (``None`` falls back to :data:`KERNING_MIN_GAP_FRACTION`).
        fallback_advance_fraction: Multiplier on the bounding-box-width
            fallback (``None`` falls back to
            :data:`FALLBACK_ADVANCE_FRACTION`).
        library_dir: Optional PLT font catalog directory override (tests).
        fonts_dir: Optional Fonts root override (tests).
        lowercase_scale: Small-caps mode for ASCII lowercase ``a-z``
            (``None`` = off; see :func:`_walk_line`).
        lowercase_flags: Per-character small-caps selection for the inline
            ``<sc>`` tag (``None`` = whole line; see :func:`_walk_line`).
        italic_tan: Italic shear factor (``None`` = off; see
            :func:`_walk_line`).
        italic_flags: Per-character italic selection (``None`` = whole
            line; see :func:`_walk_line`).
        cutter_diameters: Per-character cutter diameters for ``<b>`` bold
            markup (``None`` = off; see :func:`_walk_line`).
        glyph_scales: Per-character glyph scales for ``<b>`` bold markup
            (``None`` = off; see :func:`_walk_line`).
        baseline_shifts: Per-character baseline shift in inches for
            ``<sup>``/``<sub>`` markup (``None`` = off; see
            :func:`_walk_line`).
        font_names: Per-character ``<f:...>`` font selection (``None`` =
            off; see :func:`_walk_line`).
        kern_shifts: Per-character manual-kern cursor delta in inches
            (``None`` = off; see :func:`_walk_line`).
        enforce_cap_line: Alphanumeric cap-line clamping (``False`` = off;
            see :func:`_walk_line`).

    Returns:
        The positioned :class:`TextBlock` (empty for blank input).

    Raises:
        PltFontRenderError: If the font or a character cannot render.
    """
    block, _groups = render_text_line_plt_font_with_words(
        text,
        target_height_inches,
        font_name,
        cutter_diameter=cutter_diameter,
        character_spacing=character_spacing,
        space_width_fraction=space_width_fraction,
        min_glyph_width_fraction=min_glyph_width_fraction,
        kerning_window_fraction=kerning_window_fraction,
        kerning_metric=kerning_metric,
        kerning_penetration_scale=kerning_penetration_scale,
        kerning_recession_scale=kerning_recession_scale,
        kerning_min_gap_fraction=kerning_min_gap_fraction,
        fallback_advance_fraction=fallback_advance_fraction,
        library_dir=library_dir,
        fonts_dir=fonts_dir,
        lowercase_scale=lowercase_scale,
        lowercase_flags=lowercase_flags,
        italic_tan=italic_tan,
        italic_flags=italic_flags,
        cutter_diameters=cutter_diameters,
        glyph_scales=glyph_scales,
        baseline_shifts=baseline_shifts,
        font_names=font_names,
        kern_shifts=kern_shifts,
        enforce_cap_line=enforce_cap_line,
        preserve_arcs=preserve_arcs,
    )
    return block
