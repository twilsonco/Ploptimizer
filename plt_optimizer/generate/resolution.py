"""Resolution engine for flattening JobSpec into strictly typed label objects.

This module bridges the gap between the flexible, highly optional Pydantic
`JobSpec` (which accepts many omitted fields) and the strictly typed
data structures required by downstream consumers such as the 2D bin
packer. Every dimension, margin, and spacing value is absolutely resolved
by the time a `ResolvedLabel` is instantiated.

Resolution order for any given parameter:
    1. `TextLine` (most specific)
    2. `LabelSpec`
    3. `JobSpec`
    4. Hardcoded fallback constant (prevents `NoneType` math errors)

Example:
    >>> from plt_optimizer.generate.schema import parse_yaml
    >>> from plt_optimizer.generate.resolution import resolve_job_spec
    >>> job = parse_yaml("tests_deps/sample_spec.yaml")
    >>> labels = resolve_job_spec(job)
    >>> print(labels[0].width)
    3.0
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

from plt_optimizer.core.expression import ExpressionError, evaluate_expression
from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.generate.font_registry import (
    DEFAULT_FONT_NAME,
    plt_font_stroke_count,
    resolve_font,
)
from plt_optimizer.generate.list_counter import format_counter
from plt_optimizer.generate.markup import (
    MarkupError,
    Run,
    SupSub,
    ToolpathRef,
    describe_marker_text,
    parse_markup,
    serialize_runs,
    split_brackets,
)
from plt_optimizer.generate.schema import (
    DEFAULT_BORDERS_HOLES_OUTPUT,
    PACKING_BAND_FIELDS,
    BalancedCenteringHoleTextMode,
    BordersHolesOutput,
    ContentEntry,
    CounterStyle,
    JobSpec,
    KerningMetric,
    LabelShape,
    LabelSpec,
    ListAttributes,
    TextAttributes,
    TextColor,
    TextLine,
    ToolpathOverflowPolicy,
)
from plt_optimizer.generate.tool_options import (
    TEXT_CLASS,
    ToolOptionBlock,
    ToolPenKey,
    ToolSignature,
    declared_class_values,
    normalize_tool_options,
    tool_delta_signature,
)
from plt_optimizer.generate.toolpath import (
    DEFAULT_TOOLPATH_OPTIMIZE,
    DEFAULT_TOOLPATH_ROTATION,
    DEFAULT_TOOLPATH_SCALE,
    DEFAULT_TOOLPATH_TRANSLATE,
    FIT_TOLERANCE_INCHES,
    ToolpathError,
    ToolpathFitError,
    ToolpathGeometry,
    ink_reach_ratio,
    load_toolpath_geometry,
    resolve_toolpath_path,
)
from plt_optimizer.generate.toolpath_optimize import ToolpathOptimizationStats

logger = logging.getLogger(__name__)

# Signature of the probe measuring one resolved text line's vertical ink
# extents relative to its baseline: `(ascender, descender)`, both in inches
# and both non-negative (the distance from the baseline to the top of the
# ink, and the depth of the ink hanging below it). Baseline spacing needs
# render-time knowledge -- how far a line's glyphs reach below their baseline
# depends on the characters it contains -- so the measurement is injected:
# :func:`plt_optimizer.generate.label_renderer.measure_line_vertical_extents`
# supplies it in production, and tests inject a table. `None` (the default
# everywhere) keeps the historical nominal-height spacing math and costs no
# renders.
LineExtentsProbe = Callable[["ResolvedTextLine"], tuple[float, float]]

#: A caller that measures the natural (uncompressed) width of one line, in
#: inches. The renderer supplies
#: :func:`plt_optimizer.generate.label_renderer.measure_line_natural_width`;
#: resolution imports no renderer (the renderer imports resolution), so a caller
#: that cannot measure passes ``None`` and the inline fit gate falls back to the
#: sum of the slot widths -- a wider band than any real placement, which is the
#: safe direction for a fit check.
InlineWidthMeasurer = Callable[["ResolvedTextLine"], float]

# Type var of the list-settings cascade: every tier of one setting shares its
# type, so the resolver returns the tier type (never `object`).
_T = TypeVar("_T")


def memoize_extents_probe(probe: LineExtentsProbe) -> LineExtentsProbe:
    """Wrap an extents probe so each distinct line is measured at most once.

    A job's labels frequently share identical content (replacement-file
    expansion, `count` repetition), and measuring a line means rendering
    it. The cache keys on the line object itself: :class:`ResolvedTextLine`
    is a frozen dataclass with value equality, so identical typography hits the
    same entry, and spacing fitters that measure the same label twice
    (auto-spacing, then margin fitting) pay nothing.

    Args:
        probe: The probe to wrap, e.g.
            :func:`plt_optimizer.generate.label_renderer.measure_line_vertical_extents`.

    Returns:
        A probe returning cached `(ascender, descender)` extents.
    """
    cache: dict[ResolvedTextLine, tuple[float, float]] = {}

    def memoized(line: ResolvedTextLine) -> tuple[float, float]:
        cached = cache.get(line)
        if cached is None:
            cached = probe(line)
            cache[line] = cached
        return cached

    return memoized


class CutterSizeError(ValueError):
    """Raised when an explicit `cutter_size` cannot be applied to a line.

    The text toolpath height is `text_height - cutter_size`; a cutter at
    or above the line's nominal text height leaves no material to engrave
    (a zero or negative toolpath height), so the job aborts instead of
    emitting degenerate glyphs.
    """


def _canonical_font_name(name: str) -> str:
    """Resolve a `<f:...>` tag argument to its canonical font name.

    The :func:`plt_optimizer.generate.markup.parse_markup` font resolver:
    case-insensitive registry lookup (PLT catalog key, TTF basename, or a
    `<base> SC` variant), identity on canonical names -- so the
    line-content reflow round-trip (serialize -> raw text -> re-parse) is
    exact. An unknown name raises :class:`FontNotFoundError` (a
    :class:`ValueError`), which `parse_markup` wraps into `MarkupError`
    with the tag position -- fail-loud like an unclosed tag (CLI non-zero).

    Args:
        name: The decoded tag argument (`+` already mapped to spaces).

    Returns:
        The canonical font name.
    """
    return resolve_font(name).name


def _canonical_text_color(name: str) -> str:
    """Resolve a `<tc:...>` tag argument to its canonical color name.

    The :func:`plt_optimizer.generate.markup.parse_markup` color resolver:
    case-insensitive full name or 1-letter abbreviation (exactly the input
    the `text_color` field accepts, via :meth:`TextColor._missing_`),
    identity on canonical names -- so the line-content reflow round-trip
    (serialize -> raw text -> re-parse) is exact. The implicit `none` /
    `n` color is rejected (the field validator's contract: it is the
    default, never a request, and specifying it explicitly is always a user
    mistake). An unknown or `none` value raises :class:`ValueError`, which
    `parse_markup` wraps into `MarkupError` with the tag position --
    fail-loud like an unclosed tag (CLI non-zero).

    Args:
        name: The raw tag argument (stripped).

    Returns:
        The canonical color value (the full lowercase name).
    """
    color = TextColor(name)
    if color is TextColor.NONE:
        raise ValueError(
            "text color 'none' is the implicit default and cannot be "
            "specified in <tc:...>; close the tag before the segment"
        )
    return str(color.value)


def _spec_toolpath_resolver(base_dir: Path) -> Callable[[str], str]:
    """Build the ``<toolpath>`` path resolver for one job specification.

    The :func:`plt_optimizer.generate.markup.parse_markup` toolpath resolver
    (the ``<f:...>``/``<tc:...>`` mirror): an authored path canonicalizes
    through :func:`plt_optimizer.generate.toolpath.resolve_toolpath_path` --
    absolute as-is, relative against the SPEC directory then the working
    directory, Windows separators accepted -- and must name an existing file.
    Canonical names resolve to identity, so the line-content reflow round-trip
    (serialize -> raw text -> re-parse) is exact. A missing file raises
    :class:`ValueError`, which `parse_markup` wraps into `MarkupError` with the
    tag position -- fail-loud like an unclosed tag (CLI non-zero), before any
    plate is cut.

    Args:
        base_dir: Directory of the job specification file.

    Returns:
        A ``(raw path -> canonical path string)`` callable bound to `base_dir`.
    """

    def resolve(raw: str) -> str:
        """Canonicalize one authored path, failing loud when it is absent."""
        candidate = resolve_toolpath_path(raw, base_dir)
        if not candidate.is_file():
            raise ValueError(f"toolpath file not found: {candidate}")
        return str(candidate)

    return resolve


class LineContentConfigError(ValueError):
    """Raised when `optimize_line_content_max_lines` is misconfigured.

    The reflow line cap only governs an `optimize_line_content` group, so
    two declarations are unresolvable and abort the job rather than being
    silently ignored: a cap resolved onto a label whose lines never enable
    reflow (nothing would ever be reflowed, so the cap is meaningless), and
    a single group whose lines declare *different* caps (the group must grow
    to one agreed ceiling). Both are authoring mistakes, not runtime
    conditions, so they surface as a non-zero CLI exit.
    """


# ---------------------------------------------------------------------------
# Global fallback constants
# ---------------------------------------------------------------------------
DEFAULT_TEXT_HEIGHT: float = 0.25
# Font selected when `font` is unset at line/label/job level. The value
# must be a valid registry name (PLT-extracted key or fonts/ TTF basename);
# see `plt_optimizer.generate.font_registry`.
DEFAULT_FONT: str = DEFAULT_FONT_NAME
DEFAULT_MARGIN: float = 0.125
# Horizontal and vertical margins fall back to margin, then the default.
# Both are None to indicate "unset"; resolution logic fills them in.
DEFAULT_H_MARGIN: Optional[float] = None
DEFAULT_V_MARGIN: Optional[float] = None
DEFAULT_LINE_SPACING: Union[str, float] = "auto"
DEFAULT_HOLE_MARGIN: float = 0.1875
# Lower bound for hole-margin shrinkage during text-hole collision
# avoidance. `None` (the default) means collision avoidance may reduce
# the hole margin all the way to `0.0` (hole tangent to the edge).
DEFAULT_MIN_HOLE_MARGIN: Optional[float] = None
# Lower bound (inches) on an inter-line gap during text-hole collision
# avoidance. `None` (the default) means the collision spacing sweep may
# close a gap all the way to `0.0` (adjacent lines' ink boxes touch), the
# same floor the render-time margin clamp uses.
DEFAULT_MIN_LINE_SPACING: Optional[float] = None
# Air gap (inches) kept between the engraved text stroke and the engraved
# drill-hole stroke on top of the stroke floor
# `0.5 * (hole_cutter + text_cutter)`. At 0.0 the two cut strokes just
# touch; the default keeps 0.15in of free air between them.
DEFAULT_HOLE_TEXT_COLLISION_DISTANCE: float = 0.15
# Default cutter diameter (inches) used to cut label boundaries and drill
# holes. Collision detection uses this to compute the stroke floor; the
# effective value is snapped to the shop inventory (next size down, else
# next size up).
DEFAULT_BOUNDARY_HOLE_CUTTER: float = 0.015
# Kerf buffer (inches) ADDED to a cutter diameter to get the width it
# actually engraves. A V-bit with roughly 45-degree flanks cuts a groove
# wider than its nominal diameter -- the deeper the cut, the wider the
# stroke -- so the nominal tool under-reports the engraved stroke. The
# CODE fallback is 0.0 (engraved = nominal, the historical behaviour: the
# no-config path stays bit-identical); `job-config.json` ships the shop's
# measured values. `cutter_buffer_text` covers the per-line text cutters,
# `cutter_buffer_routing` the single boundary/drill-hole cutter.
#
# The buffer produces the EFFECTIVE cutter diameter (see
# :func:`effective_cutter_diameter`), used wherever a *width of material
# removed* matters (kerning clearance, the character-spacing fallback, the
# collision stroke floor, hole compensation, compression margins, packing
# kerf, PDF proof stroke widths) and subtracted from the nominal text height
# so the engraved silhouette keeps its specified size. The TOOL stays
# physical: inventory snapping, the pen map, the per-cutter PLT file names,
# the `<b>` bold rung, the `<scale:N>` ladder and the compression-driven
# downsize walk all use the nominal diameter.
DEFAULT_CUTTER_BUFFER_TEXT: float = 0.0
DEFAULT_CUTTER_BUFFER_ROUTING: float = 0.0
# Cutter-compensated drill holes. `True` (the default) shrinks the EMITTED
# hole circle by the boundary/hole cutter diameter -- the cutter radius on
# each side of the hole's path -- so the engraved hole measures the specified
# diameter: a 0.1in hole cut by a 0.015in cutter emits a 0.085in circle. The
# hole centre is untouched (placed from the specified diameter), so hole
# positions stay bit-identical. See :func:`hole_engraved_radius`.
DEFAULT_HOLE_ADJUST_FOR_CUTTER: bool = True
# Gap-balanced centering for a label with a lone top (or bottom) drill hole.
# The hole-aware shift centres the block between the two hole margins, which on
# a one-sided label means between the lone hole and the OPPOSITE vertical margin
# -- so the block ends up ~0.25 of a hole diameter off true center. Turning this
# on replaces that with equal gaps: the block's gap to the lone hole equals its
# gap to the opposite label BORDER (the engraved outline), measured swept-edge
# to swept-edge, the same frame the collision rules use. See
# :mod:`plt_optimizer.generate.collision.balance`. Defaults OFF: every shipped
# job centres the legacy way until a job opts in.
DEFAULT_BALANCED_CENTERING: bool = False
# Which gap-balanced centering metric measures the hole-text distance (the
# hole-side gap `A`). `closest_ink` is the shipped stroke-to-circle minimum, where
# the glyph that reaches furthest toward the hole decides -- the code default, so
# a spec with no `job-config.json` centers exactly as it always has. `top_line`
# is the vertical face-to-face gap between the lone hole's engraved edge and the
# facing edge of the text box, the reading a designer reasons about; `job-config.json`
# supplies it as the shop default. Consumed by
# :mod:`plt_optimizer.generate.collision.balance`.
DEFAULT_BALANCED_CENTERING_HOLE_TEXT_MODE: str = BalancedCenteringHoleTextMode.CLOSEST_INK.value
# Border-side factor `f` of the balanced-centering solve `f * A = (1 - f) * B`,
# where `A` is the hole-text gap and `B` the text-border gap. 0.5 centres the
# block at equal gaps (the shipped rule); 0.0 pushes it against the border and
# 1.0 against the hole. Valid range [0.0, 1.0].
DEFAULT_BALANCED_CENTERING_HOLE_BORDER_FACTOR: float = 0.5
# Smallest emittable drill-hole radius, in inches: ONE plotter unit
# (`1 / HPGL_UNITS_PER_INCH`). Emitted coordinates are integer plotter
# units, and `inches_to_units` rounds half-to-even, so a half-unit radius
# (`_INK_EMISSION_FLOOR`) would round to 0 and emit a degenerate `AA`
# arc. A hole whose specified diameter is at or below the cutter diameter
# clamps to a circle of this radius (with a WARNING) -- the smallest circle
# the plotter can physically engrave.
MIN_HOLE_EMITTED_RADIUS_INCHES: float = 1.0 / HPGL_UNITS_PER_INCH
# Horizontal compression is opt-in: 0.0 disables it entirely.
DEFAULT_MAX_H_COMPRESS: float = 0.0
# Space advance (PLT-extracted fonts) as a fraction of the rendered text
# height: a space advances `DEFAULT_SPACE_WIDTH_FRACTION * text_height +
# character_spacing`.
DEFAULT_SPACE_WIDTH_FRACTION: float = 0.3
# Global minimum glyph advance width (as a fraction of the rendered cap
# height, capline - baseline) for PLT-extracted fonts.
# The profile-envelope kerning floors each pair's advance at this fraction
# of the cap height, capped by the left glyph's own width; 0.0 means pure
# envelope kerning.
DEFAULT_MIN_GLYPH_WIDTH_FRACTION: float = 0.0
# Kerning window (fraction of the rendered text height, in [0.0, 1.0])
# for PLT-extracted fonts. Each envelope sample compares against the
# opposite silhouette within +/- (half of this fraction) of the text
# height and the effective penetration is the worst windowed
# penetration, so staggered pokes widen the advance;
# 0.0 reproduces the historical same-height maximum-penetration kerning.
DEFAULT_KERNING_WINDOW_FRACTION: float = 0.05
# How a kerned pair is measured (PLT-extracted fonts). "distance" charges the
# straight-line distance between the closest points of the facing profile
# envelopes - a disc of radius (target air + both engraved radii) swept along
# the left silhouette - so an oblique pair pays the hypotenuse and lands at the
# target air; "flat" keeps the historical rectilinear scan (every band inside
# `kerning_window_fraction` charged as if it sat at the same height) as the
# config-only rollback. See plt_font_renderer's module docstring for the
# geometry and the measured 17-font census, and schema.KerningMetric for the
# field's own contract.
DEFAULT_KERNING_METRIC: KerningMetric = "distance"
# Multiplier on the detected windowed penetration (PLT-extracted fonts).
# 1.0 keeps the geometric penetration; >1.0 over-kerns tight pairs.
DEFAULT_KERNING_PENETRATION_SCALE: float = 1.0
# Multiplier on a *recessed* (negative) detected penetration (PLT-extracted
# fonts). 1.0 keeps the geometric recession (the historical linear
# behavior); 0.0 makes a recessed pair advance by nothing beyond the
# min_glyph_width_fraction floor, so the penetration dial only tightens
# pairs whose
# silhouettes overlap.
DEFAULT_KERNING_RECESSION_SCALE: float = 1.0
# Extra air added to every kerned pair advance on top of the
# cutter + character-spacing clearance, as a fraction of the rendered cap
# height (capline - baseline). 0.0 = no extra gap.
DEFAULT_KERNING_MIN_GAP_FRACTION: float = 0.0
# Multiplier on the bounding-box-width fallback advance (no y-overlap or
# missing envelopes). 1.0 = the left glyph's own width.
DEFAULT_FALLBACK_ADVANCE_FRACTION: float = 1.0
# Manual-kern marker strings: every occurrence of `kern_pos_string` in a
# text line is stripped (it never engraves) and replaced by a forward cursor
# shift, every `kern_neg_string` occurrence by a backward one, each of
# `kern_width_fraction` of the rendered cap height (capline - baseline).
# `None` (the code fallback for both strings) disables the marker --
# `job-config.json` supplies the shop default. The schema validates the
# bracket-agnostic invariants (non-empty, no newline, the two differ at one
# level); the markup-collision check against the EFFECTIVE `html_brackets`
# + the tag registry runs at resolution time (`_validate_kern_markers`).
DEFAULT_KERN_POS_STRING: Optional[str] = None
DEFAULT_KERN_NEG_STRING: Optional[str] = None
# Manual-kern width as a fraction of the rendered cap height (capline -
# baseline): one marker shifts the cursor by this fraction of the cap height
# (positive string forward, negative backward; adjacent markers accumulate).
DEFAULT_KERN_WIDTH_FRACTION: float = 0.1
# Downscale applied to ASCII lowercase a-z by a small-caps font variant
# (a `font` name ending in ` SC`): the lowercase character renders as
# the base font's uppercase glyph uniformly shrunk to this fraction of the
# cap height, top-down (the glyph's own bottom stays in place, its top
# descends). Bound to [0.2, 1.0] by the schema;
# 1.0 renders the variant identically to its base font. Inert on non-SC
# fonts. See `plt_optimizer.generate.font_registry`.
DEFAULT_SC_SCALE: float = 0.7
# Downscale applied to a bare `<sup>`/`<sub>` markup run: the run's glyphs
# engrave uniformly shrunk to this fraction of the line's size, and the
# baseline shift derives from it, **centering the shrunken glyph on the line
# it belongs to** -- a superscript rises `1 - d / 2` cap heights (its centre
# lands exactly on the capline) and a subscript drops `d / 2` cap heights
# (its centre lands on the baseline). The argumented forms `<sup:0.3>` /
# `<sub:-0.2>` set the shift explicitly (cap-height units) and apply no
# scaling, so this field is inert on them. The run engraves with the cutter
# for its downscaled height (the `<scale:N>` ladder). Bound to [0.2, 1.0]
# by the schema. See `plt_optimizer.generate.markup`.
DEFAULT_SUPERSUBSCRIPT_DOWNSCALE: float = 0.5
# Delimiter pair for the inline markup syntax (`<i>` italic and future
# tags): an even-length string whose first half is the left delimiter and
# second half the right (`"<>"` -> `<` / `>`). Text that legitimately
# contains chevrons opts out by declaring a pair absent from its data; a
# bracketed body that is not a registered tag engraves verbatim. The forward
# slash is only special inside the delimiters (`</i>`), never elsewhere.
# See `plt_optimizer.generate.markup`.
DEFAULT_HTML_BRACKETS: str = "<>"
# Slant angle (degrees) for italic markup: PLT-extracted glyphs (and TTF
# glyphs with no native italic face) are sheared about the baseline,
# `x' = x + y * tan(angle)`, so the baseline stays fixed and the glyph
# leans right. Bound to [0, 45] by the schema; 0 = upright (shear skipped).
DEFAULT_ITALIC_ANGLE: float = 12.0
# Extra air for underline markup (`<u>`) as a fraction of the rendered
# cap height (capline - baseline). The underline is a
# centerline stroke cut with the line's own text cutter, positioned
# `cutter diameter + fraction * cap height` below the baseline, so the
# engraved
# underline's top edge floats exactly `fraction * cap height` below the
# engraved
# baseline stroke. The break test is strictly horizontal: a glyph breaks the
# underline where its ink crosses the underline's centerline (dipping past
# `cutter diameter + fraction * cap height` below the baseline), so the
# offset alone decides which glyphs break.
# 0.0 = the underline's top edge touches the baseline stroke and gaps only
# where strokes truly cross.
# See `plt_optimizer.generate.underline`.
DEFAULT_UNDERLINE_OFFSET_FRACTION: float = 0.0
# Extra air at each underline break, as a fraction of the rendered cap
# height (capline - baseline). Each cut is padded horizontally
# by `0.5 * cutter + fraction * cap height` (the half cutter is the glyph
# stroke's own half-width -- the ink is a centerline), so the engraved air
# between a descending glyph's stroke and the underline's cut edge is exactly
# this clearance (0.0 = the cut sits at the ink). Independent of the offset
# (which decides which glyphs break); this adds air at the break itself. The
# code fallback is 0.0 (the historical cut); job-config.json supplies the shop
# default.
# See `plt_optimizer.generate.underline`.
DEFAULT_UNDERLINE_BREAK_CLEARANCE_FRACTION: float = 0.0
# Whether an underline (`<u>`) breaks at the spaces between words. `False`
# (the default) draws one continuous underline across the whole underlined run
# (spaces included, broken only by descending glyphs); `True` ends the
# underline at each space, so every word gets its own underline spanning its
# own ink and the inter-word space stays bare. The code fallback is `False`
# (the historical continuous underline); job-config.json supplies the shop
# default.
# See `plt_optimizer.generate.label_renderer._underline_render_gate`.
DEFAULT_UNDERLINE_BREAK_SPACES: bool = False
# Strikethrough (`<s>`) height ABOVE the baseline as a fraction of the
# rendered cap height (capline - baseline). The stroke is a
# centerline cut with the line's own text cutter, so `0.0` puts it on the
# baseline and `1.0` on the capline. `None` (the default) centres the
# stroke on the **cap-band
# midline** -- half the line's rendered cap height (`toolpath_text_height`),
# the classic mid-height strike. Unlike the underline the stroke is NEVER
# broken: a descender punches through it, so there is no clearance and no break
# test. Resolved by `ResolvedTextLine.strikethrough_cap`.
# See `plt_optimizer.generate.label_renderer._strikethrough_strokes`.
DEFAULT_STRIKETHROUGH_OFFSET_FRACTION: Optional[float] = None
# Whether a strikethrough (`<s>`) breaks at the spaces between words.
# `False` (the default) draws one continuous stroke across the whole struck
# run (spaces included); `True` ends the stroke at each space, so every word
# gets its own strike spanning its own ink and the inter-word space stays bare.
# The code fallback is `False`; job-config.json supplies the shop default.
# See `plt_optimizer.generate.label_renderer._strikethrough_render_gate`.
DEFAULT_STRIKETHROUGH_BREAK_SPACES: bool = False
# The character set that is **auto-centred** vertically between the baseline
# and the capline (raised or lowered so each glyph's own ink is centred on the
# cap-band midline) with no markup: every `plain_text` character occurring in
# this string rides the `<vc>` transform. The code fallback is `""` (the
# auto-apply OFF -- every pre-feature line renders bit-identically, the
# `strikethrough_break_spaces` precedent); job-config.json supplies the shop
# default (`"-:–—=<>"` -- the characters typographic fonts draw high).
# The `<vc>` tag keeps working on its own at any value. Cascades
# line -> label -> job. See `generate/markup/AGENTS.md`
# "Inline Vertical Centering (`v_center_chars`, `<vc>`)".
DEFAULT_V_CENTER_CHARS: str = ""
# Multiplier applied to `target_boldness_factor` by inline `<b>` markup on
# a **multi-stroke (bold)** PLT font: the bold run re-runs the boldness ladder
# at `target_boldness_factor * this` (clamped to
# `MAX_TARGET_BOLDNESS_FACTOR` with a WARNING), so the run's parallel passes
# engrave heavier than the line's plain text. On single-stroke PLT and TTF
# fonts `<b>` instead steps to the next larger inventory cutter and this
# multiplier is inert. Bound to [1.0, 4.0] by the schema; job-config.json
# supplies the shop default. See `generate/markup/AGENTS.md`
# "Inline Bold (`<b>`)".
DEFAULT_BOLD_BOLDNESS_MULTIPLIER: float = 1.5
# Horizontal text alignment defaults to centering (existing behavior).
DEFAULT_TEXT_H_ALIGNMENT: str = "center"
# Explicit cutter diameter (inches) override. `None` (the default) means
# unset: the cutter is auto-selected from the nominal text height via
# `IDEAL_CUTTER_MAP` (current behavior). When set, the requested diameter
# is snapped to the shop inventory (next size down, else next size up) and
# the toolpath height is recomputed as `text_height - cutter_size`.
# There is deliberately no job-config.json counterpart to this field.
DEFAULT_CUTTER_SIZE: Optional[float] = None
# Target engraved stroke width for multi-stroke (bold) PLT fonts, as a
# fraction of the nominal text height. A multi-stroke font's glyphs carry
# `stroke_count` parallel cutter passes (stored in the font's catalog file
# by the extractor's `_S<n>` file-name suffix); the automatic cutter is
# sized so the passes plus their overlaps engrave exactly
# `text_height * factor` of total width. Inert on single-stroke fonts,
# TTF fonts, and lines with an explicit `cutter_size`. Bound to
# `[0.05, 0.30]` by the schema; job-config.json supplies the shop default.
DEFAULT_TARGET_BOLDNESS_FACTOR: float = 0.14
# Upper bound of the schema's `target_boldness_factor` domain. A `<b>`
# run's boosted factor (`target_boldness_factor * bold_boldness_multiplier`)
# is clamped to this value with a WARNING, so the bold ladder never leaves its
# certified range.
MAX_TARGET_BOLDNESS_FACTOR: float = 0.30
# Floor for a degenerate `<scale:N>` geometry scale (a run whose engraved
# silhouette `N * nominal - cutter` is not positive -- only reachable on
# a line with an explicit `cutter_size`, which the cutter step never
# touches). The centerlines collapse to 2% of the toolpath height: the run
# engraves as a near-baseline blob of cutter width, the best the tool
# allows. A WARNING names the line.
MIN_SCALED_GLYPH_FACTOR: float = 0.02
# The narrower/wider snap tolerance :func:`get_cutter_diameter` applies when
# a `<scale:N>` run's effective height has no exact inventory rung (the
# resolution-time default; stored on the line so the ladder re-derives
# identically in every pre-pass).
DEFAULT_CUTTER_LADDER_TOLERANCE: float = 3.0
# Minimum overlap fraction between adjacent cutter passes of a multi-stroke
# font (the gap-free floor): the derived cutter is never smaller than
# `pass_spacing / (1 - ratio)`, so engraved strokes always overlap by at
# least this fraction and no unengraved stripe can appear between passes.
# The actual overlap is derived from the chosen cutter and logged. Bound to
# `[0.1, 0.5]` by the schema; job-config.json supplies the shop default.
DEFAULT_MULTISTROKE_OVERLAP_RATIO: float = 0.25
# The overlap ratio the multi-stroke sample sheets are assumed to have been
# engraved at, so the pass spacing baked into the stored glyph geometry is
# `design_stepover * design_cutter` with `design_stepover = 1 - this`.
# At the default boldness factor and overlap floor the cutter ladder
# reproduces the classic formula `W = text_height * 0.14 / (1 +
# (N - 1) * 0.75)` exactly (the design point sits on the floor).
DESIGN_MULTISTROKE_OVERLAP: float = 0.25
# Permission for the compression-driven cutter reduction (see
# `plt_optimizer.generate.cutter_downsize`). `True` (the default) lets the
# pipeline swap the *automatic* cutter for the next smaller inventory tool
# when a line is compressed past the midpoint toward it; an explicit
# `cutter_size` overrides the mechanism entirely.
DEFAULT_CUTTER_DOWNSIZE: bool = True
# How many successive downsizings one text line may apply (1 = at most one
# size down, 0 = disabled). Each step re-measures the line because a smaller
# cutter renders wider, which can justify a further step.
DEFAULT_MAX_CUTTER_DOWNSIZES: int = 1
# Per-label sharing of compression-driven cutter downsizes. `True` (the
# default) propagates a trigger line's final cutter to every other eligible
# line of the same nominal text height *within the same label* (sharing is
# always per-label; the job tier only enables the option for its labels).
DEFAULT_CUTTER_DOWNSIZE_GLOBAL: bool = True
# Job-wide scope of the shared cutter downsize. `False` (the default) keeps
# sharing per-label (the historical behavior, bit-identical output); `True`
# widens a trigger line's sharing group from its label to every eligible line
# of the same nominal text height across the whole job, so one text size
# engraves with one tool job-wide. Requires `cutter_downsize_global` true;
# a line with this flag `False` keeps exactly the per-label behavior.
DEFAULT_CUTTER_DOWNSIZE_GLOBAL_JOB_WIDE: bool = False
# Per-label sharing of horizontal compression. `False` (the default) keeps
# the historical per-line behavior; `True` propagates a trigger line's
# compression scale to every other eligible line of the same nominal text
# height *within the same label* (sharing is always per-label; the job tier
# only enables the option for its labels). The shared scale is the group's
# most-compressed (minimum) scale, clamped to each receiver's own
# `1 - max_h_compress` budget floor.
DEFAULT_H_COMPRESS_GLOBAL: bool = False
# Per-label sharing of the collision-avoidance edge-margin increase. `False`
# (the default) moves only the colliding `left`/`right`-aligned line away
# from the drill hole it collides with; `True` makes every other line of the
# label sharing that exact alignment match the increased edge margin, so the
# group's anchored edges stay flush. Consumed by the Phase-3 edge-margin
# sweep in `plt_optimizer.generate.collision.detection`.
DEFAULT_ALIGN_MARGIN_ADJUST_GLOBAL: bool = False
# Arc-preserving non-uniform text transforms. `True` (the default) refits
# each PLT glyph arc's ellipse image (horizontal compression, the cap-line
# clamp, the descender relief, the italic shear) with a short chain of
# circular `AA` arcs (see :mod:`plt_optimizer.generate.arc_fit`) instead of
# polygonizing, so compressed/italic/clamped lines engrave far faster. `False`
# restores the historical polygonized output. Consumed by
# :mod:`plt_optimizer.generate.text_geometry` through the renderers.
DEFAULT_ARC_PRESERVE_COMPRESSION: bool = True
# The grouping scope of the shared horizontal compression (see
# `plt_optimizer.generate.h_compress`). `True` (the default) shares the
# compression only between the lines of the SAME nominal text height within
# a label (one text size, one glyph density). `False` shares it across
# EVERY eligible line of the label, whatever their nominal height, so one
# label engraves at one glyph density throughout.
DEFAULT_H_COMPRESS_GLOBAL_SAME_HEIGHT_ONLY: bool = True
# Word-level line-content reflow (see `plt_optimizer.generate.line_content`).
# `False` (the default) keeps the historical per-line text: lines never
# exchange words. `True` lets consecutive enabled lines redistribute their
# words (word order preserved, only the line breaks move) to equalize the
# group's rendered widths, minimizing horizontal compression.
DEFAULT_OPTIMIZE_LINE_CONTENT: bool = False
# Ceiling on the consecutive lines one reflow group may use. `None` (the
# default) is *unset*: the group reflows across its existing lines and never
# gains one. The option is growth-only -- a numeric value may ADD lines to a
# label (the group starts at its existing line count and grows while its lines
# still need horizontal compression) and never removes any. Consumed by
# :mod:`plt_optimizer.generate.line_content`.
DEFAULT_OPTIMIZE_LINE_CONTENT_MAX_LINES: Optional[int] = None
# Alphanumeric cap-line clamping. `True` (the default) clamps every ASCII
# alphanumeric `[0-9a-zA-Z]` glyph whose ink extends above the per-font cap
# height: the glyph is downscaled top-down (a vertical scale about its own
# bottom, X untouched -- the aspect ratio changes) so its top lands exactly on
# the capline. The enforcement is strictly pre-markup -- it applies before the
# small-caps, bold, scale, italic and superscript/subscript transforms. Non-
# alphanumeric characters (punctuation, spaces, derived Unicode symbols) are
# never clamped. Consumed by both renderers (PLT `_walk_line`, TTF
# `render_text_line_ftext`).
DEFAULT_ENFORCE_CAP_LINE: bool = True
# Bullet-list marker used when `bullet_string` is unset at every tier. The
# derived bullet glyph (`fonts/glyph_transforms.py`), engraved by every PLT
# catalog font except the symbol fonts. Cascades item -> list block -> label
# -> job -> job-config.json; an explicit empty string engraves no marker.
DEFAULT_BULLET_STRING: str = "•"
# First counter value of an enumerate list when `counter_start_index` is
# unset at every tier.
DEFAULT_COUNTER_START_INDEX: int = 1
# Counter style of an enumerate list when `counter_style` is unset at every
# tier (the `decimal` value of `schema.CounterStyle`).
DEFAULT_COUNTER_STYLE: str = "decimal"
# String prepended to each enumerate counter when `counter_prefix` is unset
# at every tier (empty = no prefix).
DEFAULT_COUNTER_PREFIX: str = ""
# String appended to each enumerate counter when `counter_suffix` is unset
# at every tier (empty = no suffix).
DEFAULT_COUNTER_SUFFIX: str = ""
# Gap between a list marker and its text, as a fraction of the line's
# rendered cap height, when `list_marker_gap_fraction` is unset at every
# tier. The marker column is the widest marker of the list plus this gap.
DEFAULT_LIST_MARKER_GAP_FRACTION: float = 0.5
# Baseline-to-baseline line spacing. `True` (the default) stacks a label's
# text lines by baseline pitch (`nominal_text_height + line_spacing`) so a
# line's descenders hang *into* the gap below it and every gap on the label
# reads as one uniform visual spacing. `False` stacks by rendered ink box
# (the historical behavior): a line carrying descenders pushes the next line
# down by its full ink height, inflating that one visual gap. Label-level
# only -- spacing is a property of the stacked block, never of one line, so
# the field is deliberately absent from `TextLine`/`TextAttributes`.
DEFAULT_USE_BASELINE_SPACING: bool = True
# Vertical centering mode for a label's text block. `False` (the default)
# centers the block by its **baseline-to-capline band** -- the band spans the
# lowest baseline to the highest capline, so the visible text is optically
# centered and descenders hang into the bottom margin, where the descending-
# character relief handles them against the bottom border. `True` centers by
# the block's **rendered ink** (the historical behavior): the deepest
# descender is charged to the block, so a line carrying descenders rides high
# in the label. Band centering is active only when the descending-character
# relief is enabled (see `center_text_by_band`); with the relief off nothing
# would adjust the descenders, so ink centering is kept. Label-level only --
# centering is a property of the stacked block, never of one line, so the
# field is deliberately absent from `TextLine`/`TextAttributes`.
DEFAULT_V_CENTER_BY_CONTENT: bool = False
# Automatic descending-character relief. `True` (the default) lets the
# renderer vertically downscale and raise a glyph whose ink hangs below its
# baseline, but ONLY when a glyph on the following line comes within the
# required clearance (the engraved-stroke floor scaled by
# `DEFAULT_DESCENDING_CHARACTER_CLEARANCE`) of it.
# The relief is per triggering glyph -- a descender with no tall neighbour
# below it is left exactly as rendered. When the allowances
# (`DEFAULT_DESCENDING_CHARACTER_V_SCALE` / `DEFAULT_DESCENDING_CHARACTER_RAISE`)
# are exhausted, the gap below the line grows instead. Label-level only -- the
# mechanism compares a line's glyphs against the following line's, so it is a
# property of the stacked block, never of one line, and the field is
# deliberately absent from `TextLine`/`TextAttributes`.
DEFAULT_AUTO_DESCENDING_CHARACTER_ADJUSTMENT: bool = True
# Deepest vertical downscale permitted for a triggering descending glyph
# (`1.0` = downscaling forbidden, `0.5` = squeezed to half height). The
# glyph is scaled about its own baseline, so ascender and descender shrink
# together. Bound to `[0.2, 1.0]` by the schema.
DEFAULT_DESCENDING_CHARACTER_V_SCALE: float = 0.5
# Deepest raise permitted for a triggering descending glyph, as a fraction of
# its own descender depth (`0.0` = no raising, `1.0` = lift until the
# glyph's lowest point sits exactly at the baseline).
DEFAULT_DESCENDING_CHARACTER_RAISE: float = 0.7
# Extra air demanded between the engraved strokes of a descending glyph and
# the glyph below it, as a **unitless factor of the stroke floor**
# `0.5 * (cutter_upper + cutter_lower)`: the required gap is
# `floor * (1 + clearance)`, so the demand scales with the cutter width and
# reads the same at every text size. An explicit `0.0` is honored (only true
# touching triggers).
DEFAULT_DESCENDING_CHARACTER_CLEARANCE: float = 0.0
# Deepest top-down downscale permitted for the would-be-colliding glyphs on
# the FOLLOWING line (`1.0` = reciprocal downscaling forbidden, the
# historical behavior; `0.5` = squeezed to half height). The lower glyphs
# are scaled about their own lowest ink point, so their lowest point never
# moves; they share the relief with the descending glyph through the same
# ramp driving its downscale/raise. Bound to `[0.2, 1.0]` by the schema.
DEFAULT_DESCENDING_CHARACTER_RECIPROCAL_SCALE: float = 0.5
# Stroke-color layer tag default. `"none"` is the implicit color of
# every line that omits `text_color`; it never cascades (the field is
# label/line-local by design, see schema.TextColor) and the resolution
# engine never reads a job-level value (the schema rejects one).
DEFAULT_TEXT_COLOR: str = "none"

# Fallback label boundary shape when the `type` cascade resolves to unset
# (see :attr:`plt_optimizer.generate.schema.LabelAttributes.type`).
DEFAULT_LABEL_SHAPE: str = LabelShape.RECT.value

# Fallback rectangular-border corner rounding fraction when the
# `rounded_rectangle_fraction` cascade resolves to unset (see
# :attr:`plt_optimizer.generate.schema.LabelAttributes.rounded_rectangle_fraction`).
# `0.0` is the sharp rectangle, bit-identical to the historical border.
DEFAULT_ROUNDED_RECTANGLE_FRACTION: float = 0.0

# Fallback proportional-rounding flag when the
# `rounded_rectangle_proportional` cascade resolves to unset (see
# :attr:`plt_optimizer.generate.schema.LabelAttributes.rounded_rectangle_proportional`).
# `False` uses one identical rounding distance on every side (the shorter
# edge determines it).
DEFAULT_ROUNDED_RECTANGLE_PROPORTIONAL: bool = False

# Fallbacks for the relief engraving cascade (see
# :attr:`plt_optimizer.generate.schema.LabelAttributes.relief_engraving`).
# Relief is opt-in (``False``), the detail preset resolves to ``"medium"``
# (the shop's configured default), and the border is engraved edge-to-edge
# (``False`` -- the observed EngraveLab reference behavior).
DEFAULT_RELIEF_ENGRAVING: bool = False
DEFAULT_RELIEF_ENGRAVING_QUALITY: str = "medium"
RELIEF_ENGRAVING_QUALITIES: frozenset[str] = frozenset({"coarse", "medium", "fine"})
DEFAULT_RELIEF_ENGRAVING_PRESERVE_BORDER: bool = False
# Relief raster row overlap percent: 60.0 reproduces the EngraveLab
# reference grid (row pitch = cutter diameter * (1 - overlap/100) = 0.4d).
DEFAULT_RELIEF_ENGRAVING_STROKE_OVERLAP_PERCENT: float = 60.0

# The corner exponent of a superellipse |x/rx|^n + |y/ry|^n = 1 that produces
# a sharp rectangle in the limit (fraction -> 0 => n -> infinity). Used by the
# renderer when the fraction is 0 (the sharp path never samples a patch, so
# the value is a sentinel keeping the math total).
ROUNDED_RECT_SHARP_EXPONENT: float = math.inf

# Float tolerance guarding the downsize midpoint comparison: a scale exactly
# at the midpoint keeps the current cutter (the rule is "compressed to 89%
# takes the smaller tool, >= 90% keeps the original").
_DOWNSIZE_SCALE_TOLERANCE: float = 1e-12

# ---------------------------------------------------------------------------
# Cutter lookup table and inventory matching
# ---------------------------------------------------------------------------
# Maps nominal text height (inches) to the ideal cutter diameter (inches).
# Keys are stored as exact float representations of common fractions.
IDEAL_CUTTER_MAP: dict[float, float] = {
    0.0625: 0.005,  # 1/16
    0.09375: 0.01,  # 3/32
    0.125: 0.015,  # 1/8
    0.1875: 0.02,  # 3/16
    0.21875: 0.025,  # 7/32
    0.25: 0.03,  # 1/4
    0.3125: 0.04,  # 5/16
    0.375: 0.045,  # 3/8
    0.4375: 0.05,  # 7/16
    0.5: 0.06,  # 1/2
    0.625: 0.075,  # 5/8
    0.75: 0.09,  # 3/4
    1.0: 0.125,  # 1
    1.25: 0.15,  # 1-1/4
    1.375: 0.171,  # 1-3/8
    1.5: 0.187,  # 1-1/2
    1.75: 0.21,  # 1-3/4
    2.0: 0.25,  # 2
}


def get_cutter_diameter(
    nominal_height: float,
    available_inventory: Optional[list[float]] = None,
    tolerance_factor: float = 3.0,
) -> float:
    """Find the optimal cutter diameter, preferring a narrower tool.

    The logic defaults to a narrower cutter to prevent character bleeding,
    but switches to a wider cutter when the closest narrower tool exceeds
    the distance tolerance factor relative to the wider tool. This
    prevents using an impractically small tool that could result in
    illegible hairline text or unnecessary tool wear.

    The result is the **physical** tool (an inventory identity: the pen map
    and the per-cutter PLT file names key on it). The width it engraves --
    this value plus the line's `cutter_buffer_text` kerf buffer -- is
    :func:`effective_cutter_diameter`, and the toolpath height compensates
    for the engraved width, not the tool.

    Args:
        nominal_height: The nominal text height in inches.
        available_inventory: Optional list of cutter diameters available in
            the shop. If None or empty, the ideal cutter is returned.
        tolerance_factor: The multiplier used to decide between narrower and
            wider cutters. If the distance to the closest narrower cutter
            exceeds `tolerance_factor` times the distance to the closest
            wider cutter, the wider cutter is selected. Defaults to 3.0.

    Returns:
        The recommended cutter diameter in inches.
    """
    # 1. Find the ideal cutter from the lookup table
    closest_nominal = min(IDEAL_CUTTER_MAP.keys(), key=lambda k: abs(k - nominal_height))
    ideal_cutter = IDEAL_CUTTER_MAP[closest_nominal]

    # 2. If no inventory provided, return the ideal cutter
    if not available_inventory:
        return ideal_cutter

    # 3. Filter inventory into narrower (including exact match) and wider lists
    narrower_cutters = [c for c in available_inventory if c <= ideal_cutter]
    wider_cutters = [c for c in available_inventory if c > ideal_cutter]

    # 4. Handle edge cases where inventory is severely restricted
    if not narrower_cutters:
        return min(wider_cutters)  # Must use the smallest available wider cutter
    if not wider_cutters:
        return max(narrower_cutters)  # Must use the largest available narrower cutter

    # 5. Find the closest candidates
    closest_narrower = max(narrower_cutters)
    closest_wider = min(wider_cutters)

    # 6. Apply the threshold logic
    dist_narrower = ideal_cutter - closest_narrower
    dist_wider = closest_wider - ideal_cutter

    if dist_narrower > (tolerance_factor * dist_wider):
        return closest_wider
    else:
        return closest_narrower


def effective_cutter_diameter(physical: float, buffer: float) -> float:
    """Return the width a cutter of `physical` diameter actually engraves.

    The kerf model. A V-bit with roughly 45-degree flanks cuts a groove wider
    than its nominal diameter (the deeper the cut, the wider the stroke), so
    the engraved width is the nominal tool plus the cascaded
    ``cutter_buffer_text`` / ``cutter_buffer_routing`` value:

        effective = physical + buffer

    ``buffer == 0.0`` (the code default) makes this the identity, which is why
    an unconfigured job engraves -- and previews -- exactly as before.

    The result is a WIDTH OF MATERIAL REMOVED, never a tool: inventory
    snapping, the pen map, the per-cutter PLT file names, the ``<b>`` bold
    rung, the ``<scale:N>`` ladder and the compression-driven downsize walk all
    keep the physical diameter (a 0.030in cutter still writes ``30_txt_*.plt``).
    Everything that measures ink uses this value, and the toolpath height
    compensates for it (``nominal_text_height - effective``) so the engraved
    silhouette keeps its specified size.

    Args:
        physical: The matched tool diameter in inches.
        buffer: The cascaded kerf buffer in inches (``>= 0.0``).

    Returns:
        The effective engraved width in inches.
    """
    return physical + buffer


def _buffer_suffix(buffer: float) -> str:
    """Render the kerf buffer for a "leaves no material" message.

    The cutter errors quote the ENGRAVED width, so the message names the
    buffer that produced it; a `0.0` buffer (the code default) adds nothing,
    keeping the historical wording byte-identical.

    Args:
        buffer: The cascaded kerf buffer in inches.

    Returns:
        `" (+ Ng in kerf buffer)"` when `buffer > 0.0`, else `""`.
    """
    if buffer <= 0.0:
        return ""
    return f" (+{buffer:g} in kerf buffer)"


def _buffer_tail(buffer: float) -> str:
    """Qualify a "must be smaller than text_height" hint with the buffer.

    Args:
        buffer: The cascaded kerf buffer in inches.

    Returns:
        `" (plus the kerf buffer)"` when `buffer > 0.0`, else `""`.
    """
    if buffer <= 0.0:
        return ""
    return " (plus the kerf buffer)"


def snap_boundary_hole_cutter(
    requested: float,
    available_inventory: Optional[list[float]] = None,
) -> float:
    """Snap the boundary/hole cutter size to the available tool inventory.

    The boundary/hole cutter (used for label borders and drill holes) is a
    single fixed tool, so selection is a plain snap rather than the
    tolerance-based text-cutter choice in :func:`get_cutter_diameter`: an
    exact (or equal) match is kept; otherwise the next size *down* is
    preferred, and only when no smaller tool exists the next size *up*.

    Args:
        requested: The requested cutter diameter in inches (e.g. from
            `tools.json` `boundary_hole_cutter_size` or the default).
        available_inventory: Optional list of cutter diameters available
            in the shop. If None or empty, `requested` is returned
            unchanged (the ideal tool is assumed available).

    Returns:
        The snapped cutter diameter in inches.
    """
    if not available_inventory:
        return requested

    narrower = [c for c in available_inventory if c <= requested]
    if narrower:
        return max(narrower)  # Exact match or next size down
    return min(available_inventory)  # No smaller tool: next size up


def hole_engraved_radius(
    diameter: float,
    cutter_diameter: float,
    adjust: bool,
) -> float:
    """Compute the radius of a drill hole's emitted circle, in inches.

    The drill path is the circle the cutter *center* follows, so the cutter
    engraves a stroke half a cutter width on each side of it: a path of
    diameter `D` engraves a hole of `D + cutter_diameter`. With cutter
    compensation enabled (`adjust=True`), the emitted diameter therefore
    shrinks by the cutter diameter -- the cutter radius on each side of the
    path -- so the engraved hole measures the specified diameter: a 0.1in
    hole cut by a 0.015in cutter emits a 0.085in circle. The hole CENTRE is
    unaffected (it is placed from the specified diameter), so hole positions
    stay bit-identical with the mechanism off.

    `cutter_diameter` is the **engraved** width the caller resolves
    (`ResolvedLabel.effective_hole_cutter_diameter` -- the physical tool plus
    the `cutter_buffer_routing` kerf buffer), not the nominal tool, so the
    compensation accounts for the extra material a 45-degree-flank V-bit
    removes.

    A specified diameter at or below the cutter diameter leaves no path to
    draw (the cutter alone is at least the target hole); the radius clamps
    to :data:`MIN_HOLE_EMITTED_RADIUS_INCHES` -- the smallest circle the
    plotter can emit (one plotter unit; a literal point is not emittable as
    an `AA` arc). The caller logs the clamp.

    Args:
        diameter: The specified (nominal) hole diameter in inches.
        cutter_diameter: The width the boundary/hole cutter engraves, in
            inches (`ResolvedLabel.effective_hole_cutter_diameter` -- the
            physical tool plus the `cutter_buffer_routing` kerf buffer).
        adjust: Cutter compensation on/off (`hole_adjust_for_cutter`
            cascade). `False` returns the historical `diameter / 2`.

    Returns:
        The emitted circle's radius in inches (always positive).
    """
    if not adjust:
        return diameter / 2.0
    engraved_diameter = max(diameter - cutter_diameter, 2.0 * MIN_HOLE_EMITTED_RADIUS_INCHES)
    return engraved_diameter / 2.0


def next_smaller_cutter(
    current: float,
    available_inventory: Optional[list[float]] = None,
) -> Optional[float]:
    """Find the next smaller cutter in the shop inventory.

    The compression-driven cutter reduction walks the inventory one step at a
    time, so the ladder is the shop's real tool list: an empty inventory means
    there is nothing to snap to and the mechanism is a no-op (the ideal-cutter
    ladder is deliberately *not* used -- downsizing to a tool the shop does
    not own would produce output it cannot run).

    Args:
        current: The cutter diameter currently in use, in inches.
        available_inventory: Shop cutter diameters in inches (`None` or
            empty disables the mechanism).

    Returns:
        The largest inventory diameter strictly below `current`, or `None`
        when the inventory is empty or `current` is already the smallest (or
        smaller than every) tool.
    """
    if not available_inventory:
        return None
    strictly_smaller = [
        c for c in available_inventory if c < current and not math.isclose(c, current, abs_tol=1e-9)
    ]
    return max(strictly_smaller) if strictly_smaller else None


def next_larger_cutter(
    current: float,
    available_inventory: Optional[list[float]] = None,
) -> Optional[float]:
    """Find the next larger cutter in the shop inventory.

    The multi-stroke cutter ladder snaps down like `snap_boundary_hole_cutter`
    and then re-checks its gap-free floor: when the snapped tool falls below
    the floor, the ladder steps *up* to the smallest inventory diameter at or
    above the floor, so adjacent engraved passes always overlap.

    Args:
        current: The cutter diameter currently in use, in inches.
        available_inventory: Shop cutter diameters in inches (`None` or
            empty disables the mechanism).

    Returns:
        The smallest inventory diameter strictly above `current`, or `None`
        when the inventory is empty or `current` is already the largest (or
        larger than every) tool.
    """
    if not available_inventory:
        return None
    strictly_larger = [
        c for c in available_inventory if c > current and not math.isclose(c, current, abs_tol=1e-9)
    ]
    return min(strictly_larger) if strictly_larger else None


@lru_cache(maxsize=None)
def snapped_cutter(requested: float, inventory: Optional[Tuple[float, ...]]) -> float:
    """Snap a requested cutter diameter to the shop inventory (cached).

    The `<c:D>` markup's snap: the same rule the line-level
    `cutter_size` field uses (:func:`snap_boundary_hole_cutter` -- an exact
    match is kept, otherwise the next size *down* is preferred, and only when
    no smaller tool exists the next size *up*).

    Pure and cached so the resolution-time validation and the per-character
    derivation (:attr:`ResolvedTextLine.per_char_cutters`) always agree on
    the tool, and so the derivation never re-snaps. The inventory is the
    sorted, de-duplicated tuple the line stores
    (:attr:`ResolvedTextLine.scale_cutter_inventory`), so the cache key is
    stable across the pre-passes that clone a line.

    Args:
        requested: The requested cutter diameter in inches.
        inventory: The shop cutter inventory in inches (`None` or empty
            = no inventory, so the requested tool is used verbatim).

    Returns:
        The snapped cutter diameter in inches.
    """
    if not inventory:
        return requested
    return snap_boundary_hole_cutter(requested, list(inventory))


def should_downsize_cutter(
    effective_scale: float,
    current_cutter: float,
    next_cutter: float,
) -> bool:
    """Decide whether a compressed line should swap to a smaller cutter.

    The rule is the midpoint between the current cutter and the next smaller
    one: the smaller tool is used when the line's effective horizontal scale
    is *closer to* `next_cutter / current_cutter` than to `1.0`. With a
    0.1in cutter and a 0.08in next size (ratio 0.8) the midpoint is 0.9, so a
    line compressed to 89% takes the 0.08in tool while a line at 90% keeps the
    0.1in tool (a tie keeps the current cutter).

    Args:
        effective_scale: The line's effective horizontal scale in `(0, 1]`
            (collision-avoidance scale x margin-overflow scale).
        current_cutter: Cutter diameter currently in use, in inches.
        next_cutter: Candidate smaller cutter diameter, in inches.

    Returns:
        `True` when the smaller cutter should be adopted.
    """
    if current_cutter <= 0.0 or next_cutter <= 0.0:
        return False
    ratio = next_cutter / current_cutter
    midpoint = (1.0 + ratio) / 2.0
    return effective_scale < midpoint - _DOWNSIZE_SCALE_TOLERANCE


@dataclass(frozen=True)
class MultiStrokeCutter:
    """The cutter a multi-stroke (bold) font line resolves to.

    Attributes:
        cutter: Ideal (pre-snap) cutter diameter in inches - one engraved
            pass width. The N passes of the glyph sit at
            :func:`design_pass_spacing` apart, so the total engraved stroke
            width is `cutter + (N - 1) * spacing`.
        ideal: The boldness target's cutter before the gap-free floor is
            applied (`text_height * factor - (N - 1) * spacing`); equal to
            :attr:`cutter` unless :attr:`clamped`.
        floor: The gap-free minimum cutter in inches
            (`spacing / (1 - overlap_floor)`): any cutter below it would
            leave an unengraved stripe between adjacent passes.
        clamped: `True` when the boldness target asked for a thinner
            cutter than the floor allows and the floor won (the engraved
            width exceeds the requested boldness).
        implicit_overlap: The overlap fraction the resolved cutter produces
            at the baked pass spacing, `1 - spacing / cutter` (reported,
            never an input).
    """

    cutter: float
    ideal: float
    floor: float
    clamped: bool
    implicit_overlap: float


def design_pass_spacing(
    nominal_height: float,
    stroke_count: int,
    design_overlap: float = DESIGN_MULTISTROKE_OVERLAP,
    boldness_factor: float = DEFAULT_TARGET_BOLDNESS_FACTOR,
) -> float:
    """Return the pass spacing baked into a multi-stroke font's glyphs.

    The sample sheets are engraved at the *design* point: boldness factor
    `DEFAULT_TARGET_BOLDNESS_FACTOR` with adjacent passes overlapping by
    `design_overlap`, so the design cutter is
    `text_height * factor / (1 + (N - 1) * (1 - design_overlap))` and the
    passes sit `design_stepover * design_cutter` apart. The extractor
    stores those engraved passes verbatim, so this spacing is a pure
    function of the text height - the renderer scales the glyph geometry
    linearly, carrying the spacing with it.

    Args:
        nominal_height: The line's nominal text height in inches.
        stroke_count: Number of engraved passes per glyph (>= 1).
        design_overlap: The overlap ratio the sheets were engraved at.
        boldness_factor: The design boldness factor.

    Returns:
        The pass spacing in inches; 0.0 for a single-stroke font.
    """
    if stroke_count <= 1:
        return 0.0
    units = 1.0 + (stroke_count - 1) * (1.0 - design_overlap)
    design_cutter = nominal_height * boldness_factor / units
    return (1.0 - design_overlap) * design_cutter


def multi_stroke_cutter_diameter(
    nominal_height: float,
    stroke_count: int,
    overlap_floor: float = DEFAULT_MULTISTROKE_OVERLAP_RATIO,
    boldness_factor: float = DEFAULT_TARGET_BOLDNESS_FACTOR,
) -> MultiStrokeCutter:
    """Size the cutter for a multi-stroke (bold) font line.

    The engraved width of a glyph's N passes at spacing `d` with cutter
    `W` is `W + (N - 1) * d`, so the boldness target
    `W_total = text_height * boldness_factor` inverts to
    `W = W_total - (N - 1) * d`. The overlap floor
    `overlap_floor` (the `multistroke_overlap_ratio` field) guards the
    result from below: adjacent passes must overlap by at least that
    fraction, i.e. `W >= d / (1 - overlap_floor)`. At the defaults the
    result equals the classic `text_height * 0.14 / (1 + (N - 1) * 0.75)`
    (the design point sits exactly on the floor); a larger boldness factor
    grows the cutter and the *implicit* overlap with it, which is how the
    ladder escapes the floor toward heavier engraving without stripes.

    Args:
        nominal_height: The line's nominal text height in inches.
        stroke_count: Number of engraved passes per glyph (>= 2; a
            single-stroke font uses the height-based auto-selection).
        overlap_floor: Minimum pass overlap fraction in [0, 1).
        boldness_factor: Target engraved width as a fraction of height.

    Returns:
        The :class:`MultiStrokeCutter` recommendation (pre-snap).
    """
    spacing = design_pass_spacing(nominal_height, stroke_count)
    floor = spacing / (1.0 - overlap_floor) if overlap_floor < 1.0 else math.inf
    ideal = nominal_height * boldness_factor - (stroke_count - 1) * spacing
    # The design point (default factor + default floor) lands *exactly* on the
    # floor; the division in `floor` makes that a few ULPs apart in binary,
    # so the comparison needs the same tolerance the downsize midpoint uses.
    clamped = ideal < floor - _DOWNSIZE_SCALE_TOLERANCE
    cutter = max(ideal, floor)
    implicit_overlap = 1.0 - spacing / cutter if cutter > 0.0 else 1.0
    return MultiStrokeCutter(
        cutter=cutter,
        ideal=ideal,
        floor=floor,
        clamped=clamped,
        implicit_overlap=implicit_overlap,
    )


# ---------------------------------------------------------------------------
# Strictly typed target dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ResolvedHoleSpec:
    """A fully resolved hole specification.

    Attributes:
        diameter: The diameter of the hole in inches.
        location: The position of the hole on the label edge (string).
    """

    diameter: float
    location: str


@dataclass(frozen=True)
class ResolvedTextLine:
    """A fully resolved text line with cutter compensation applied.

    Attributes:
        text: The actual text string to render.
        nominal_text_height: The requested font height in inches (before
            cutter compensation).
        toolpath_text_height: The actual toolpath height in inches (after
            subtracting the **effective** cutter width,
            :attr:`effective_cutter_diameter`). This is what vpype renders.
        cutter_diameter: The matched **physical** tool diameter in inches --
            the tool that goes in the spindle. Inventory snapping, the pen
            map, the per-cutter PLT file names, the `<b>` bold rung, the
            `<scale:N>` ladder and the compression-driven downsize walk all
            key on this value. Widths of material removed use
            :attr:`effective_cutter_diameter` instead.
        cutter_buffer: The kerf buffer in inches cascaded line -> label -> job
            (`cutter_buffer_text`, `job-config.json` default; code fallback
            `DEFAULT_CUTTER_BUFFER_TEXT` = 0.0). Added to every cutter this
            line engraves with to get the width it actually engraves (see
            :attr:`effective_cutter_diameter`). A per-LINE value so the
            planned inline markup can grow it into a per-character array
            without touching any consumer.
        character_spacing: Extra spacing between characters in inches.
        line_spacing: Extra spacing between text lines in inches.
        max_h_compress: Maximum horizontal compression fraction in
            `[0.0, 1.0]` (cascaded line -> label -> job, default `0.0`).
            When the rendered line is wider than the label's inner content
            area, the renderer may uniformly compress it horizontally down
            to `(1 - max_h_compress)` of its natural width. `0.0`
            disables compression.
        text_h_alignment: Horizontal alignment of the rendered line within
            the label's inner content area (cascaded line -> label -> job,
            default `"center"`). One of `"left"`, `"center"` or
            `"right"`. `"left"` places the line's left-most point
            precisely at the left margin; `"right"` places the right-most
            point precisely at the right margin.
        text_color: Stroke-color layer tag (`"none"` default) splitting
            otherwise-identical text into separate toolpaths. Resolved
            line -> label -> default (deliberately NOT cascaded from the
            job; see :class:`~plt_optimizer.generate.schema.TextColor`).
            Consumed by the pen map so each `(cutter, color)` pair gets
            its own HPGL `SP` layer and PLT file. The inline
            `<tc:color>` markup overrides it per character (see
            :attr:`color_runs` / :attr:`per_char_colors`); the pen map keys
            on :attr:`used_layers`.
        font: Canonical font name selecting the glyph outlines (cascaded
            line -> label -> job, default `DEFAULT_FONT`). Either a
            PLT-extracted catalog `font_name` key (rendered arc-native) or a
            `fonts/` TTF basename (rendered through ftext); resolve the
            kind via `font_registry.resolve_font`. A trailing ` SC`
            selects the base font's synthetic small-caps variant (see
            :attr:`sc_scale`).
        space_width_fraction: Space advance as a fraction of the rendered
            text height (PLT-extracted fonts): a space advances
            `space_width_fraction * text_height + character_spacing`.
            Cascaded line -> label -> job, default
            `DEFAULT_SPACE_WIDTH_FRACTION` (0.3). Explicit `0.0` is
            honored; only `None` means unset.
        min_glyph_width_fraction: Global minimum glyph advance width as a
            fraction of the rendered cap height (capline - baseline)
            (PLT-extracted fonts): the profile-envelope kerning floors
            each pair's advance at this fraction of the cap height, capped
            by the left glyph's
            own width, so zero-width glyphs still reserve real air without
            thin-glyph pairs being inflated past their own silhouette.
            Cascaded line ->
            label -> job, default `DEFAULT_MIN_GLYPH_WIDTH_FRACTION`
            (0.0 = pure
            envelope kerning). Explicit `0.0` is honored; only `None`
            means unset.
        kerning_window_fraction: Kerning window as a fraction of the
            rendered text height in [0.0, 1.0] (PLT-extracted fonts):
            envelope samples compare against the opposite silhouette
            within +/- (half of this fraction) of the text height and the
            effective penetration is the worst windowed penetration, so
            staggered pokes widen the advance. Cascaded line -> label ->
            job, default `DEFAULT_KERNING_WINDOW_FRACTION` (0.05).
            Explicit `0.0` is honored (= historical same-height
            kerning); only `None` means unset.
        kerning_metric: How a kerned pair is measured (PLT-extracted
            fonts): `distance` charges the straight-line distance between
            the closest points of the facing profile envelopes (a disc of
            radius `target air + both engraved radii` swept along the left
            silhouette, so an oblique pair pays the hypotenuse and lands at
            the target air), `flat` keeps the historical rectilinear
            dilate-and-compare scan as the config-only rollback. Under
            `distance` the window is floored at the target distance, so it
            can only widen the look beyond it, never blind the kernel.
            Cascaded line -> label -> job, default
            `DEFAULT_KERNING_METRIC` ('distance'). Explicit `flat` is
            honored; only `None` means unset.
        kerning_penetration_scale: Multiplier on the detected windowed
            penetration (PLT-extracted fonts): 1.0 keeps the geometric
            penetration, >1.0 over-kerns tight pairs. Cascaded line ->
            label -> job, default `DEFAULT_KERNING_PENETRATION_SCALE`
            (1.0). Explicit `0.0` is honored; only `None` means unset.
        kerning_recession_scale: Multiplier on a *recessed* (negative)
            detected penetration (PLT-extracted fonts): 1.0 keeps the
            geometric recession, 0.0 makes a recessed pair advance by
            nothing beyond the `min_glyph_width_fraction` floor. Cascaded
            line ->
            label -> job, default `DEFAULT_KERNING_RECESSION_SCALE`
            (1.0). Explicit `0.0` is honored; only `None` means unset.
        kerning_min_gap_fraction: Extra air added to every kerned pair
            advance on top of the clearance, as a fraction of the rendered
            cap height (capline - baseline) (PLT-extracted fonts).
            Cascaded line -> label -> job,
            default `DEFAULT_KERNING_MIN_GAP_FRACTION` (0.0). Explicit
            `0.0` is honored;
            only `None` means unset.
        fallback_advance_fraction: Multiplier on the bounding-box-width
            fallback advance for pairs without overlapping height (or
            lacking envelopes). Cascaded line -> label -> job, default
            `DEFAULT_FALLBACK_ADVANCE_FRACTION` (1.0). Explicit `0.0`
            is honored; only `None` means unset.
        kern_pos_string: Manual-kern positive marker string: every
            occurrence in the line's raw text is stripped (it never
            engraves) and the following character carries a +1
            :attr:`kern_values` count (the cursor advances by
            :attr:`kern_width_fraction` of the cap height there). Cascaded
            line -> label -> job, default `DEFAULT_KERN_POS_STRING`
            (`None` = disabled; `job-config.json` supplies the shop
            default). Validated against the effective `html_brackets` at
            resolution (a marker that is markup raises `MarkupError`).
        kern_neg_string: Manual-kern negative marker string: every
            occurrence is stripped and the following character carries a -1
            :attr:`kern_values` count (the cursor retreats by
            :attr:`kern_width_fraction` of the cap height, unclamped).
            Cascaded line -> label -> job, default
            `DEFAULT_KERN_NEG_STRING` (`None` = disabled).
        kern_width_fraction: Manual-kern width as a fraction of the
            rendered cap height (capline - baseline): one marker shifts the
            cursor by this fraction of the cap height (positive string
            forward, negative backward; adjacent markers accumulate).
            Cascaded line -> label -> job, default
            `DEFAULT_KERN_WIDTH_FRACTION` (0.1). Explicit `0.0` is
            honored (markers consume their characters, shift nothing);
            only `None` means unset. Consumed by
            :attr:`kern_shifts_inches`.
        sc_scale: Downscale applied to ASCII lowercase `a-z` by a
            small-caps font variant (a `font` name ending in ` SC`):
            the lowercase character renders as the base font's uppercase
            glyph uniformly shrunk to this fraction of the cap height,
            **top-down** (the glyph's own bottom stays exactly in place and
            its top descends; uppercase and caseless characters
            engrave at full size; the nominal/toolpath text height is
            untouched, so the cutter is unaffected). Cascaded line ->
            label -> job, default `DEFAULT_SC_SCALE` (0.7). Explicit
            `1.0` (base-identical rendering) is honored; only `None`
            means unset. Inert when the resolved `font` is not an SC
            variant.
        supersubscript_downscale: Downscale applied to a **bare**
            `<sup>`/`<sub>` markup run: the run's glyphs engrave
            uniformly shrunk to this fraction of the line's size, and the
            baseline shift derives from it, centering the shrunken glyph on
            the line it belongs to (superscript rises `1 - d / 2` cap
            heights, its centre landing on the capline; subscript drops
            `d / 2` cap heights, its centre landing on the baseline). The
            argumented forms `<sup:0.3>` / `<sub:-0.2>` set the shift
            explicitly (in cap-height units) and apply **no** scaling, so
            this field is inert on them. The run engraves with the cutter
            for its downscaled height (the `<scale:N>` ladder). Cascaded
            line -> label -> job, default `DEFAULT_SUPERSUBSCRIPT_DOWNSCALE`
            (0.5). Explicit `0.2`/`1.0` are honored; only `None`
            means unset.
        cutter_size: The explicit cutter diameter in inches requested for
            this line (cascaded line -> label -> job), verbatim as declared,
            or `None` when unset. `None` means the cutter was
            auto-selected from `nominal_text_height` via
            :func:`get_cutter_diameter` (`cutter_size` is then `None`
            while :attr:`cutter_diameter` carries the auto-selected tool);
            when set, :attr:`cutter_diameter` carries the inventory-snapped
            value (equal to it when no inventory is in play) and
            :attr:`toolpath_text_height` is `nominal_text_height -
            cutter_diameter`. Default `DEFAULT_CUTTER_SIZE` (`None`).
        cutter_downsize: Whether the compression-driven cutter reduction may
            act on this line (cascaded line -> label -> job, default
            `DEFAULT_CUTTER_DOWNSIZE` (`True`)). Consumed by
            :mod:`plt_optimizer.generate.cutter_downsize` after rendering,
            where the effective horizontal scale is measurable; an explicit
            :attr:`cutter_size` disables the mechanism for the line.
            Explicit `False` is honored; only `None` means unset.
        max_cutter_downsizes: Ceiling on the number of successive cutter
            downsizings applied to this line (cascaded line -> label -> job,
            default `DEFAULT_MAX_CUTTER_DOWNSIZES` (1)). `0` disables the
            mechanism. Explicit `0` is honored; only `None` means unset.
        cutter_downsize_global: Whether a compression-driven cutter downsize
            is shared across the lines of the label (cascaded line -> label
            -> job, default `DEFAULT_CUTTER_DOWNSIZE_GLOBAL` (`True`)).
            When a trigger line swaps to a smaller tool, every other
            *eligible* line of the same `nominal_text_height` in the same
            label receives the same swap; a line with this flag `False`
            neither shares its own downsize nor receives a sibling's.
            Consumed by :mod:`plt_optimizer.generate.cutter_downsize`.
            Explicit `False` is honored; only `None` means unset.
        cutter_downsize_global_job_wide: Whether the shared cutter downsize
            is scoped to the whole job instead of the label (cascaded line ->
            label -> job, default `DEFAULT_CUTTER_DOWNSIZE_GLOBAL_JOB_WIDE`
            (`False`)). When true (and :attr:`cutter_downsize_global` is
            true), a trigger line's swap reaches every *eligible* line of the
            same `nominal_text_height` in ANY label of the job, so one text
            size engraves with one tool job-wide; a line with this flag
            `False` keeps exactly the per-label behavior (it neither shares
            to nor receives from the job-wide group). Consumed by
            :mod:`plt_optimizer.generate.cutter_downsize`. Explicit `False`
            is honored; only `None` means unset.
        h_compress_global: Whether horizontal compression is shared across
            the lines of the label (cascaded line -> label -> job, default
            `DEFAULT_H_COMPRESS_GLOBAL` (`False`)). When a trigger line
            is horizontally compressed, every other *eligible* line of the
            same `nominal_text_height` in the same label is compressed to
            the group's minimum (most-compressed) scale, clamped to each
            receiver's own `1 - max_h_compress` budget floor; a line with
            this flag `False` neither shares its own compression nor
            receives a sibling's, and a line with a zero `max_h_compress`
            budget is never touched. Consumed by
            :mod:`plt_optimizer.generate.h_compress`. Explicit `True` is
            honored; only `None` means unset.
        h_compress_global_same_height_only: The grouping scope of the shared
            horizontal compression (cascaded line -> label -> job, default
            `DEFAULT_H_COMPRESS_GLOBAL_SAME_HEIGHT_ONLY` (`True`)).
            `True` shares the compression only between the lines of the
            same `nominal_text_height` in the label (one text size, one
            glyph density); `False` shares it across EVERY eligible line
            of the label, whatever their nominal height, so one label
            engraves at one glyph density throughout. Consumed by
            :mod:`plt_optimizer.generate.h_compress`. Explicit `False` is
            honored; only `None` means unset.
        arc_preserve_compression: Whether the non-uniform text transforms
            (horizontal compression, the cap-line clamp, the descender relief,
            the italic shear) keep PLT glyph arcs native by refitting each
            arc's ellipse image with a short chain of circular `AA` arcs
            (cascaded line -> label -> job, default
            `DEFAULT_ARC_PRESERVE_COMPRESSION` (`True`); see
            :mod:`plt_optimizer.generate.arc_fit`). `False` restores the
            historical polygonized output. Explicit `False` is honored;
            only `None` means unset.
        optimize_line_content: Whether this line's words may be
            redistributed across the consecutive lines that also enable the
            option (cascaded line -> label -> job, default
            `DEFAULT_OPTIMIZE_LINE_CONTENT` (`False`)). Consecutive
            enabled lines form one independent reflow group; the export
            pre-pass :mod:`plt_optimizer.generate.line_content` moves whole
            words between the group's lines (word order preserved, only the
            line breaks change) so the group's rendered widths equalize,
            minimizing horizontal compression. Consumed before the
            cutter-reduction and shared-compression pre-passes. Explicit
            `True` is honored; only `None` means unset.
        optimize_line_content_max_lines: Ceiling `N` on the consecutive
            lines the reflow group this line belongs to may use (cascaded
            line -> label -> job, default `None` = unset). Growth-only: the
            group starts at its existing line count `G` and may gain lines
            (cloned from its own typography) while its lines still need
            horizontal compression, up to `N`; it never removes, blanks or
            collapses a line. `N <= G` leaves the cap inert. Setting it on
            any one line of a group applies it to the whole group (the
            resolution post-pass fans the value out onto every group line),
            two *different* values in one group raise
            :class:`LineContentConfigError`, and so does declaring it while
            no line of the label enables `optimize_line_content`.
        new_line: Whether this line begins on its own line in the label
            (default `False`). Line-level only -- it is never cascaded from
            the label or the job, and `job-config.json` has no counterpart.
            It modifies the word-level reflow: the line *starts* a new reflow
            group, so the lines that follow it (which do not carry the flag)
            reflow with it rather than with the lines above it, and the
            group's words fill the lines from this one downward. The flag is
            inert when the line does not enable `optimize_line_content`
            (every line already begins on its own line then). Consumed by
            :mod:`plt_optimizer.generate.line_content`.
        enforce_cap_line: Whether alphanumeric glyphs are clamped to the
            capline (cascaded line -> label -> job, default
            `DEFAULT_ENFORCE_CAP_LINE` (`True`)). When enabled, every
            ASCII alphanumeric `[0-9a-zA-Z]` glyph whose ink extends above
            the per-font cap height is downscaled top-down (a vertical scale
            about its own bottom, X untouched) so its top lands exactly on
            the capline. The enforcement is strictly pre-markup: it applies
            before the small-caps, bold, scale, italic and superscript/
            subscript transforms. Consumed by both renderers. Explicit
            `False` is honored; only `None` means unset.
        html_brackets: Delimiter pair for the inline markup syntax
            (cascaded line -> label -> job, default
            `DEFAULT_HTML_BRACKETS` (`"<>"`)): an even-length string
            whose first half is the left delimiter and second half the
            right. Split by :func:`plt_optimizer.generate.markup.split_brackets`
            at parse time; a bracketed body that is not a registered tag
            engraves verbatim.
        italic_angle: Italic slant angle in degrees for `<i>` markup
            (cascaded line -> label -> job, default `DEFAULT_ITALIC_ANGLE`
            (12)). PLT glyphs (and TTF glyphs with no native italic face)
            are sheared about the baseline, `x' = x + y * tan(angle)`;
            `0.0` is upright (the shear is skipped). Bound to [0, 45] by
            the schema.
        underline_offset_fraction: Extra air for `<u>` markup as a
            fraction of the rendered cap height (capline - baseline)
            (cascaded
            line -> label -> job, default
            `DEFAULT_UNDERLINE_OFFSET_FRACTION`
            (0.0)). The underline centerline (cut with the line's own text
            cutter) sits `cutter diameter + fraction * cap height` below
            the baseline; the break test is strictly horizontal, so a glyph
            breaks
            the underline where its ink crosses the underline's centerline
            (dipping past `cutter diameter + fraction * cap height` below
            the baseline). Raising it lifts the underline clear of a glyph and
            stops it breaking. Bound to
            `[0, inf)` by the schema; an explicit `0.0` is honored.
        underline_break_clearance_fraction: Extra air at each `<u>` break
            as a fraction of the rendered cap height (capline - baseline)
            (cascaded line -> label -> job, default
            `DEFAULT_UNDERLINE_BREAK_CLEARANCE_FRACTION` (0.0)). Each cut
            is padded
            horizontally by `0.5 * cutter + fraction * cap height` (the
            half cutter is the glyph stroke's own half-width), so the engraved
            air between a descending glyph's stroke and the underline's cut
            edge is exactly this clearance (0.0 = the cut sits at the ink).
            Independent of :attr:`underline_offset_fraction`
            (which decides which glyphs break); this adds air at the break
            itself.
            Bound to `[0, inf)` by the schema; an explicit `0.0` is
            honored.
        underline_break_spaces: Whether a `<u>` underline breaks at the
            spaces between words (cascaded line -> label -> job, default
            `DEFAULT_UNDERLINE_BREAK_SPACES` (False)). False draws one
            continuous underline across the whole underlined run (spaces
            included, broken only by descending glyphs); True ends the
            underline at each space, so every word gets its own underline
            spanning its own ink and the inter-word space stays bare. An
            explicit `False` is honored.
        strikethrough_offset_fraction: Strikethrough (`<s>`) height ABOVE
            the baseline as a fraction of the rendered cap height (capline
            - baseline) (cascaded line -> label -> job, default
            `DEFAULT_STRIKETHROUGH_OFFSET_FRACTION` (`None`)). `None`
            means
            unset -- the stroke centres on the cap-band midline (see
            :attr:`strikethrough_cap`); an explicit value (`0.0` included)
            places the centerline `fraction * cap height` above the
            baseline (`1.0` = on the capline). The stroke is never broken
            (no clearance, no break
            test -- the underline's minimal-break model deliberately does
            not apply).
        strikethrough_break_spaces: Whether a `<s>` strikethrough breaks at
            the spaces between words (cascaded line -> label -> job, default
            `DEFAULT_STRIKETHROUGH_BREAK_SPACES` (False)). False draws one
            continuous stroke across the whole struck run (spaces included);
            True ends the stroke at each space, so every word gets its own
            strike spanning its own ink and the inter-word space stays bare.
            An explicit `False` is honored.
        v_center_chars: The character set auto-centred vertically between the
            baseline and the capline (cascaded line -> label -> job, default
            `DEFAULT_V_CENTER_CHARS` (`""` = the auto-apply OFF; job-config
            ships the shop set `"-:–—=<>"`)): every `plain_text`
            character occurring in this string rides the `<vc>` transform
            (raised or lowered -- a pure vertical translate on the renderers'
            `baseline_shifts` array -- so its ink centre lands on the
            cap-band midline `toolpath_text_height / 2`). `""` disables
            the auto-apply; the `<vc>` tag keeps working on its own.
        bold_boldness_multiplier: Multiplier applied to
            :attr:`target_boldness_factor` by inline `<b>` markup on a
            multi-stroke (bold) PLT font (cascaded line -> label -> job,
            default `DEFAULT_BOLD_BOLDNESS_MULTIPLIER` (1.5), bound to
            [1.0, 4.0]); the product is clamped to
            `MAX_TARGET_BOLDNESS_FACTOR` (0.30) with a WARNING. Inert on
            single-stroke PLT fonts, TTF fonts, and lines with no bold run.
        bold_cutter_diameter: The thicker cutter the `<b>` runs of this
            line engrave with, in inches (`None` when the line has no
            bold run). Single-stroke PLT and TTF lines: the next larger
            inventory rung above :attr:`cutter_diameter` (`None` stays
            `None` at the top rung, with a WARNING -- the run engraves
            with the plain cutter). Multi-stroke PLT fonts: the boldness
            ladder at `target_boldness_factor * bold_boldness_multiplier`.
            The compression-driven cutter reduction steps this cutter down
            in lockstep with :attr:`cutter_diameter`, so the bold run stays
            one rung above the line's final plain cutter.
        bold_toolpath_text_height: `nominal_text_height -
            bold_cutter_diameter` (`None` with no bold run) -- the
            rendered cap height of the bold glyphs, mirroring
            :attr:`toolpath_text_height` for the plain run.
        scale_cutter_inventory: The shop cutter inventory (inches) the
            `<scale:N>` runs' cutters snap into -- the ladder inputs for
            :attr:`per_char_cutters` (`None` = no inventory, so the ideal
            ladder cutter is used unsnapped). Stored as the *inputs* to the
            ladder, never as a per-character result array: the per-character
            cutters are derived from each character's scale factor, so a
            pre-pass that rewrites the line's text (:meth:`with_markup`, the
            line-content reflow) keeps every run on its own tool. A positional
            array would go stale when words move, silently handing a downscaled
            run the neighbouring plain text's (larger) cutter.
        scale_cutter_tolerance: The narrower/wider snap tolerance passed to
            :func:`get_cutter_diameter` for the scaled runs' ladder.
        plain_text: :attr:`text` with all inline markup removed -- the text
            reports, chunk records, and layout findings display. Equal to
            :attr:`text` when the line contains no parsed tag.
        styled_runs: The parsed markup runs (empty tuple when the line has
            no markup -- the renderers' fast path, which keeps markup-free
            jobs bit-identical). When non-empty, `"".join(r.text for r in
            styled_runs)` equals :attr:`plain_text` and the renderers
            dispatch per run (italic runs shear; plain runs render as
            today). Populated by :func:`parse_markup` at resolution time.
        scale_values: Per-character `<scale:N>` factors aligned with
            :attr:`plain_text` (`()` with no markup, `1.0` = unscaled
            character) -- see :meth:`scale_values`.
        toolpath_base_dir: Directory an inline ``<toolpath>`` path resolves
            against -- the job spec's directory, so a spec's artwork paths are
            spec-relative (see
            :func:`plt_optimizer.generate.toolpath.resolve_toolpath_path`).
            Recorded on the line because the RENDER loads the slot geometry
            long after resolution, and it is ``compare=False``: it is file
            LOCATION context, not layout, so two identical lines with
            different bases still share one cached render (the
            ``_LineBlockCache`` key). ``None`` = resolve against the working
            directory. Inert on a line with no inline slot.
    """

    text: str
    nominal_text_height: float
    toolpath_text_height: float
    cutter_diameter: float
    character_spacing: float
    line_spacing: float
    max_h_compress: float = 0.0
    text_h_alignment: str = DEFAULT_TEXT_H_ALIGNMENT
    text_color: str = DEFAULT_TEXT_COLOR
    font: str = DEFAULT_FONT
    space_width_fraction: float = DEFAULT_SPACE_WIDTH_FRACTION
    min_glyph_width_fraction: float = DEFAULT_MIN_GLYPH_WIDTH_FRACTION
    kerning_window_fraction: float = DEFAULT_KERNING_WINDOW_FRACTION
    kerning_metric: KerningMetric = DEFAULT_KERNING_METRIC
    kerning_penetration_scale: float = DEFAULT_KERNING_PENETRATION_SCALE
    kerning_recession_scale: float = DEFAULT_KERNING_RECESSION_SCALE
    kerning_min_gap_fraction: float = DEFAULT_KERNING_MIN_GAP_FRACTION
    fallback_advance_fraction: float = DEFAULT_FALLBACK_ADVANCE_FRACTION
    kern_pos_string: Optional[str] = DEFAULT_KERN_POS_STRING
    kern_neg_string: Optional[str] = DEFAULT_KERN_NEG_STRING
    kern_width_fraction: float = DEFAULT_KERN_WIDTH_FRACTION
    sc_scale: float = DEFAULT_SC_SCALE
    supersubscript_downscale: float = DEFAULT_SUPERSUBSCRIPT_DOWNSCALE
    html_brackets: str = DEFAULT_HTML_BRACKETS
    italic_angle: float = DEFAULT_ITALIC_ANGLE
    underline_offset_fraction: float = DEFAULT_UNDERLINE_OFFSET_FRACTION
    underline_break_clearance_fraction: float = DEFAULT_UNDERLINE_BREAK_CLEARANCE_FRACTION
    underline_break_spaces: bool = DEFAULT_UNDERLINE_BREAK_SPACES
    strikethrough_offset_fraction: Optional[float] = DEFAULT_STRIKETHROUGH_OFFSET_FRACTION
    strikethrough_break_spaces: bool = DEFAULT_STRIKETHROUGH_BREAK_SPACES
    v_center_chars: str = DEFAULT_V_CENTER_CHARS
    bold_boldness_multiplier: float = DEFAULT_BOLD_BOLDNESS_MULTIPLIER
    bold_cutter_diameter: Optional[float] = None
    bold_toolpath_text_height: Optional[float] = None
    scale_cutter_inventory: Optional[Tuple[float, ...]] = None
    scale_cutter_tolerance: float = DEFAULT_CUTTER_LADDER_TOLERANCE
    plain_text: str = ""
    styled_runs: Tuple[Run, ...] = ()
    # compare=False: file-LOCATION context (see the attribute doc), and like
    # `tool_options` it must not split the collision-sequence render cache.
    toolpath_base_dir: Optional[str] = field(default=None, compare=False)
    cutter_size: Optional[float] = DEFAULT_CUTTER_SIZE
    cutter_buffer: float = DEFAULT_CUTTER_BUFFER_TEXT
    target_boldness_factor: float = DEFAULT_TARGET_BOLDNESS_FACTOR
    multistroke_overlap_ratio: float = DEFAULT_MULTISTROKE_OVERLAP_RATIO
    cutter_downsize: bool = DEFAULT_CUTTER_DOWNSIZE
    max_cutter_downsizes: int = DEFAULT_MAX_CUTTER_DOWNSIZES
    cutter_downsize_global: bool = DEFAULT_CUTTER_DOWNSIZE_GLOBAL
    cutter_downsize_global_job_wide: bool = DEFAULT_CUTTER_DOWNSIZE_GLOBAL_JOB_WIDE
    h_compress_global: bool = DEFAULT_H_COMPRESS_GLOBAL
    h_compress_global_same_height_only: bool = DEFAULT_H_COMPRESS_GLOBAL_SAME_HEIGHT_ONLY
    arc_preserve_compression: bool = DEFAULT_ARC_PRESERVE_COMPRESSION
    optimize_line_content: bool = DEFAULT_OPTIMIZE_LINE_CONTENT
    optimize_line_content_max_lines: Optional[int] = DEFAULT_OPTIMIZE_LINE_CONTENT_MAX_LINES
    new_line: bool = False
    enforce_cap_line: bool = DEFAULT_ENFORCE_CAP_LINE
    marker_text: str = ""
    align_group_id: int = -1
    list_item: bool = False
    indent_left: float = 0.0
    list_marker_gap_fraction: float = DEFAULT_LIST_MARKER_GAP_FRACTION
    # ``compare=False`` is load-bearing: this dataclass is the key of the
    # collision-sequence render cache (``_LineBlockCache``) and must stay
    # hashable, and a dict is not. The cache stores the RAW glyph geometry,
    # which the tool block cannot affect (the pen is chosen after the lookup),
    # so two lines that differ only in their header commands correctly share
    # one cached render -- they differ only in which pen draws it.
    tool_options: Mapping[str, Any] = field(default_factory=dict, compare=False)
    """This line's own declared ``tool_options``, for the text class only, in
    the declaration's raw spelling (no clamping, no cascade). A line's strokes
    engrave on a text pen, so this is the one class it can reach; the export
    step compares it against the values the run would use anyway and gives the
    line its own pen (and its own PLT file) when the two differ. Empty (the
    default) engraves with the label's commands."""

    toolpath: Optional[ToolpathGeometry] = None
    """Imported geometry of a `toolpath` item (see
    :mod:`plt_optimizer.generate.toolpath`).

    `None` (every historical line) renders glyphs from :attr:`text`. When set,
    the line carries no glyphs at all: the renderer draws
    :attr:`~ToolpathGeometry.block` in place of a font run, and its
    :attr:`~ToolpathGeometry.height_inches` -- not a text height -- is the
    line's height. Every text-shaping field on the line is inert by
    construction (the resolver builds those fields at their defaults, and an
    imported item may not declare them), and the cutter fields stay live
    because they select the pen the geometry engraves with.
    """

    def __post_init__(self) -> None:
        """Default :attr:`plain_text` to :attr:`text` (markup-free fast path).

        Direct API/test callers construct lines without going through
        :func:`parse_markup`; an unset `plain_text` then means "no markup",
        so the plain text is the raw text itself.
        """
        if not self.plain_text:
            object.__setattr__(self, "plain_text", self.text)

    def with_markup(self, text: str) -> ResolvedTextLine:
        """Return a copy whose `text` is re-parsed for inline markup.

        The pre-passes (line-content reflow, cutter reduction, shared
        compression) rebuild lines with `dataclasses.replace`; a raw text
        swap would leave :attr:`plain_text` / :attr:`styled_runs` stale (the
        renderers would engrave the old plain text). This helper is the only
        supported way to change a resolved line's text: it re-parses with the
        line's own resolved delimiters, so a markup-free line lands on the
        historical fast path (empty runs, `plain_text == text`).

        Args:
            text: The new raw text (may contain markup).

        Returns:
            The updated line (`self` when the text is unchanged).

        Raises:
            MarkupError: If the new text carries malformed markup (a
                :class:`ValueError`, so pre-pass callers abort the job).
        """
        if text == self.text:
            return self
        left, right = split_brackets(self.html_brackets)
        styled = parse_markup(
            text,
            left,
            right,
            font_resolver=_canonical_font_name,
            kern_pos=self.kern_pos_string,
            kern_neg=self.kern_neg_string,
            color_resolver=_canonical_text_color,
            toolpath_resolver=self.inline_toolpath_resolver,
        )
        return replace(self, text=text, plain_text=styled.plain_text, styled_runs=styled.runs)

    @property
    def inline_toolpath_resolver(self) -> Optional[Callable[[str], str]]:
        """THE ONE resolver handed to every parse of this line's text.

        A ``<toolpath>`` payload's path is canonicalized at PARSE time (the
        ``<f:...>``/``<tc:...>`` mirror): the ref carries the path the pipeline
        will actually open, a missing file aborts the job at parse time with
        the tag position, and :func:`serialize_runs` re-emits the canonical
        form -- so the line-content reflow, which serializes a line to raw text
        and re-parses it, re-resolves a canonical path to identity (idempotent)
        instead of drifting. Existence is checked HERE (at resolve time, the
        earliest point the job's own directory is known), not by the renderer:
        a slot's file must be present before a plate is cut, and a
        ``MarkupError`` names the label and the tag position, where the
        renderer's ``ToolpathError`` would only name the path.

        Returns:
            ``(raw path -> canonical path string)`` built from
            :attr:`toolpath_base_dir`, or ``None`` when the line records no
            base (a hand-rolled line: keep the authored path verbatim, exactly
            as a direct API call to :func:`parse_markup` does).
        """
        if self.toolpath_base_dir is None:
            return None
        return _spec_toolpath_resolver(Path(self.toolpath_base_dir))

    @property
    def per_char_toolpaths(self) -> Tuple[Optional[ToolpathRef], ...]:
        """Per-character ``<toolpath>`` refs aligned with :attr:`plain_text`.

        Empty tuple when the line carries no parsed markup (the renderers'
        fast path); ``None`` at every ordinary character, the slot's
        :class:`~plt_optimizer.generate.markup.ToolpathRef` at the marker
        character (:data:`~plt_optimizer.generate.markup.TOOLPATH_MARKER`) the
        tag emitted in its place. DERIVED from :attr:`styled_runs` (never a
        stored positional array), so a pre-pass that rewrites the line's text
        (:meth:`with_markup`, the line-content reflow) keeps every slot on its
        own pose -- a positional array would go stale when words move.
        """
        return tuple(
            style.toolpath for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_inline_toolpath(self) -> bool:
        """True when this line embeds at least one inline ``<toolpath>`` slot.

        The renderer's dispatch: a line with inline slots must render through
        the composed (per-run) walker, which is the only path that places
        segments at a running text cursor. Distinct from :attr:`toolpath`, the
        WHOLE-LINE imported item (a content item with no glyphs at all).
        """
        return any(run.style.toolpath is not None for run in self.styled_runs)

    @property
    def inline_toolpath_refs(self) -> Tuple[ToolpathRef, ...]:
        """The line's inline slots in reading order, duplicates removed.

        Returns:
            Distinct refs, first-occurrence order (a line repeating one slot is
            one entry -- the entry the fit gate and the layout report name).
        """
        seen: Dict[ToolpathRef, None] = {}
        for run in self.styled_runs:
            if run.style.toolpath is not None:
                seen.setdefault(run.style.toolpath, None)
        return tuple(seen)

    @property
    def plain_text_display(self) -> str:
        """The line's text for REPORTS: slots named, no control characters.

        :attr:`plain_text` carries an inline slot as
        :data:`~plt_optimizer.generate.markup.TOOLPATH_MARKER`, which is right
        for the pipeline (the slot needs a position in the text flow) and
        unreadable in a report. Every human-facing surface - the layout report,
        the JSON generation report, log and error messages - renders THIS;
        geometry and the index-aligned per-character arrays keep using
        :attr:`plain_text` (the display form has a different length).
        """
        return describe_marker_text(self.plain_text, self.per_char_toolpaths)

    @property
    def bold_flags(self) -> Tuple[bool, ...]:
        """Per-character bold flags aligned with :attr:`plain_text`.

        Empty tuple when the line carries no parsed markup (the renderers'
        fast path). Mirrors :meth:`markup.StyledText.bold_flags` so the
        renderers never need to re-expand the runs.
        """
        return tuple(
            style.bold for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_bold(self) -> bool:
        """True when any markup run of this line is bold."""
        return any(run.style.bold for run in self.styled_runs)

    @property
    def scale_values(self) -> Tuple[float, ...]:
        """Per-character `<scale:N>` factors aligned with :attr:`plain_text`.

        Empty tuple when the line carries no parsed markup (the renderers'
        fast path); `1.0` marks an unscaled character. Mirrors
        :meth:`markup.StyledText.scale_values` so the renderers never need
        to re-expand the runs.
        """
        return tuple(
            style.scale for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_scale(self) -> bool:
        """True when any markup run of this line carries a `<scale:N>` tag."""
        return any(run.style.scale != 1.0 for run in self.styled_runs)

    @property
    def sup_sub_values(self) -> Tuple[Optional[SupSub], ...]:
        """Per-character `<sup>`/`<sub>` shifts aligned with :attr:`plain_text`.

        Empty tuple when the line carries no parsed markup (the renderers'
        fast path); `None` marks an unmarked character. Mirrors
        :meth:`markup.StyledText.sup_sub_values`.
        """
        return tuple(
            style.sup_sub for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_sup_sub(self) -> bool:
        """True when any markup run of this line carries a `<sup>`/`<sub>` tag."""
        return any(run.style.sup_sub is not None for run in self.styled_runs)

    @property
    def has_strikethrough(self) -> bool:
        """True when any markup run of this line carries a `<s>` strikethrough tag."""
        return any(run.style.strikethrough for run in self.styled_runs)

    @property
    def strikethrough_flags(self) -> Tuple[bool, ...]:
        """Per-character `<s>` flags aligned with :attr:`plain_text`.

        Mirrors :attr:`bold_flags`: `()` with no markup, one flag per
        character otherwise (the renderer's gate expands the runs itself).
        """
        return tuple(
            style.strikethrough
            for run in self.styled_runs
            for style in (run.style,) * len(run.text)
        )

    @property
    def has_small_caps(self) -> bool:
        """True when any markup run of this line carries a `<sc>` small-caps tag."""
        return any(run.style.small_caps for run in self.styled_runs)

    @property
    def small_caps_flags(self) -> Tuple[bool, ...]:
        """Per-character `<sc>` flags aligned with :attr:`plain_text`.

        Mirrors :attr:`strikethrough_flags`: `()` with no markup, one flag
        per character otherwise. DERIVED from :attr:`styled_runs` (never a
        stored positional array), so a pre-pass that rewrites the line's text
        (:meth:`with_markup`, the line-content reflow) keeps every run on its
        own style -- the same rule the `<scale:N>` cutters follow.
        """
        return tuple(
            style.small_caps for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def font_runs(self) -> Tuple[Optional[str], ...]:
        """Per-character `<f:...>` font names aligned with :attr:`plain_text`.

        `None` marks a character the line's own :attr:`font` engraves; the
        canonical font name inside an `<f:...>` span. Mirrors
        :attr:`small_caps_flags`: `()` with no markup, DERIVED from
        :attr:`styled_runs` (never a stored positional array), so a pre-pass
        that rewrites the line's text (:meth:`with_markup`, the line-content
        reflow) keeps every run on its own font.
        """
        return tuple(
            style.font for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_font_runs(self) -> bool:
        """True when any markup run of this line carries a `<f:...>` font tag."""
        return any(run.style.font is not None for run in self.styled_runs)

    @property
    def color_runs(self) -> Tuple[Optional[str], ...]:
        """Per-character `<tc:...>` stroke-color names aligned with :attr:`plain_text`.

        `None` marks a character the line's own :attr:`text_color` engraves;
        the canonical color name inside a `<tc:...>` span (the resolver
        stores full names). Mirrors :attr:`font_runs`: `()` with no markup,
        DERIVED from :attr:`styled_runs` (never a stored positional array), so
        a pre-pass that rewrites the line's text (:meth:`with_markup`, the
        line-content reflow) keeps every run on its own layer.
        """
        return tuple(
            style.text_color for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_color_runs(self) -> bool:
        """True when any markup run of this line carries a `<tc:...>` color tag."""
        return any(run.style.text_color is not None for run in self.styled_runs)

    @property
    def per_char_colors(self) -> Tuple[str, ...]:
        """Per-character resolved stroke-color layers aligned with :attr:`plain_text`.

        Each character's toolpath layer color: the canonical `<tc:...>` name
        inside a color span (the tag WINS over the line's own
        :attr:`text_color`, the `<c:D>`-over-the-line precedent), the
        line's :attr:`text_color` outside one. `()` when the line carries no
        `<tc:...>` run -- the renderers' and pen map's fast path (a
        uniform-color line keeps the historical single-color routing,
        bit-identical). DERIVED from the runs (never a stored positional
        array), so the line-content reflow keeps every run on its own layer.
        """
        if not self.has_color_runs:
            return ()
        return tuple(color if color is not None else self.text_color for color in self.color_runs)

    @property
    def cutter_overrides(self) -> Tuple[Optional[float], ...]:
        """Per-character `<c:...>` cutter diameters, aligned with :attr:`plain_text`.

        `None` at every position the line's own :attr:`cutter_diameter`
        engraves; the **requested** cutter diameter in inches inside a
        `<c:...>` span. Mirrors :attr:`font_runs`: DERIVED from
        :attr:`styled_runs` (never a stored positional array), so a pre-pass
        that rewrites the line's text (:meth:`with_markup`, the line-content
        reflow) keeps every run on its own tool.

        The values are the **requested** diameters; the inventory snap is
        applied on demand by :func:`snapped_cutter` (the same pure function
        the resolution-time validation uses), so the value set survives the
        reflow unchanged.
        """
        if not self.styled_runs:
            return ()
        return tuple(
            style.cutter for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_cutter_runs(self) -> bool:
        """True when any markup run of this line carries a `<c:...>` cutter tag."""
        return any(run.style.cutter is not None for run in self.styled_runs)

    @property
    def cutter_buffer_overrides(self) -> Tuple[Optional[float], ...]:
        """Per-character `<cb:...>` kerf buffer overrides aligned with :attr:`plain_text`.

        `None` at every position the line's own :attr:`cutter_buffer` applies;
        the override value in inches inside a `<cb:...>` span. Mirrors
        :attr:`cutter_overrides`: DERIVED from :attr:`styled_runs` (never a
        stored positional array), so a pre-pass that rewrites the line's text
        (:meth:`with_markup`, the line-content reflow) keeps every run on its
        own buffer.
        """
        if not self.styled_runs:
            return ()
        return tuple(
            style.cutter_buffer
            for run in self.styled_runs
            for style in (run.style,) * len(run.text)
        )

    @property
    def has_cutter_buffer_overrides(self) -> bool:
        """True when any markup run of this line carries a `<cb:...>` buffer tag."""
        return any(run.style.cutter_buffer is not None for run in self.styled_runs)

    @property
    def per_char_buffers(self) -> Tuple[float, ...]:
        """Per-character kerf buffers aligned with :attr:`plain_text`.

        Each character's effective kerf buffer: the `<cb:D>` override inside a
        buffer span, falling back to the line's own :attr:`cutter_buffer`
        outside one. `()` when the line carries no `<cb:...>` run -- the
        fast path that keeps the scalar :attr:`cutter_buffer` path unchanged
        (every consumer of the effective-width properties degrades to the
        historical expression, bit-identical). DERIVED from the runs (never a
        stored positional array), so the line-content reflow keeps every run
        on its own buffer.
        """
        if not self.has_cutter_buffer_overrides:
            return ()
        overrides = self.cutter_buffer_overrides
        line_buf = self.cutter_buffer
        return tuple(override if override is not None else line_buf for override in overrides)

    @property
    def original_cutter_flags(self) -> Tuple[bool, ...]:
        """Per-character `<oc>` flags aligned with :attr:`plain_text`.

        `True` at every position wrapped in an `<oc>...</oc>` span (and
        therefore engraving with the line's own plain cutter, immune to the
        markup-induced cutter changes). Mirrors :attr:`cutter_overrides`:
        DERIVED from :attr:`styled_runs` (never a stored positional array),
        so a pre-pass that rewrites the line's text (:meth:`with_markup`, the
        line-content reflow) keeps every run pinned to the line's tool.
        """
        if not self.styled_runs:
            return ()
        return tuple(
            style.original_cutter
            for run in self.styled_runs
            for style in (run.style,) * len(run.text)
        )

    @property
    def has_original_cutter(self) -> bool:
        """True when any markup run of this line carries an `<oc>` tag."""
        return any(run.style.original_cutter for run in self.styled_runs)

    @property
    def v_center_flags(self) -> Tuple[bool, ...]:
        """Per-character vertical-centering selection aligned with :attr:`plain_text`.

        `True` where the character is wrapped in a `<vc>` span **or**
        occurs in :attr:`v_center_chars` (the auto-centred set -- the hyphen,
        colon, dashes, `=` ...). The transform centres the glyph's own ink
        between the baseline and the capline (a pure vertical translate
        riding the renderers' `baseline_shifts` array). The set membership
        is scanned over :attr:`plain_text` (so a markup-free line auto-centres
        too), with the `<vc>` runs layered on top; DERIVED from
        :attr:`styled_runs` and the character set (never a stored positional
        array), so a pre-pass that rewrites the line's text
        (:meth:`with_markup`, the line-content reflow) keeps every run
        centred. A space is never selected (it owns no ink). `()` when the
        line carries neither (the renderers' fast path).
        """
        chars = self.v_center_chars
        flags = [char in chars and char != " " for char in self.plain_text]
        if self.styled_runs:
            index = 0
            for run in self.styled_runs:
                if run.style.v_center:
                    # A space owns no ink, so it is never centred (the
                    # reflow's styled-separator rule keeps the flag arrays
                    # space-free).
                    for offset, char in enumerate(run.text):
                        if char != " ":
                            flags[index + offset] = True
                index += len(run.text)
        if not any(flags):
            return ()
        return tuple(flags)

    @property
    def has_v_center(self) -> bool:
        """True when any character of this line is vertically centred."""
        return bool(self.v_center_flags)

    @property
    def strikethrough_cap(self) -> float:
        """The `<s>` strikethrough centerline height in inches above the baseline.

        The single Y rule the renderer draws with (and the per-cutter pen
        split compares against when identifying a strike stroke): the
        cascaded :attr:`strikethrough_offset_fraction` times
        :attr:`toolpath_text_height` (the per-font cap height) when set
        (`0.0` = the stroke sits on the baseline, `1.0` = on the
        capline), else the **cap-band midline** -- half of
        :attr:`toolpath_text_height` (the per-font cap height, the same cap
        basis the `<sup>`/`<sub>` shift conversion uses) -- the classic
        mid-height strike. The multiplication happens here (not at
        resolution time) so the height always tracks the line's CURRENT cap
        height, including after a compression-driven cutter downsize grows
        :attr:`toolpath_text_height`.
        """
        if self.strikethrough_offset_fraction is not None:
            return self.strikethrough_offset_fraction * self.toolpath_text_height
        return 0.5 * self.toolpath_text_height

    @property
    def underline_offset_inches(self) -> float:
        """The `<u>` underline offset in inches (fraction x cap height).

        :attr:`underline_offset_fraction` resolved against this line's
        :attr:`toolpath_text_height` (the capline - baseline distance). The
        underline centerline sits `cutter + this` inches below the
        baseline; the offset term is a **line-level** constant (uniform for
        every run of the line, never word to word) -- only the cutter term
        varies per run. Resolved at consumption (not at resolution time) so
        it tracks the CURRENT cap height across a cutter downsize.
        """
        return self.underline_offset_fraction * self.toolpath_text_height

    @property
    def underline_break_clearance_inches(self) -> float:
        """The `<u>` break clearance in inches (fraction x cap height).

        :attr:`underline_break_clearance_fraction` resolved against this
        line's :attr:`toolpath_text_height`; each break cut is padded
        horizontally by `0.5 * cutter + this`. See
        :attr:`underline_offset_inches` for why the conversion happens here.
        """
        return self.underline_break_clearance_fraction * self.toolpath_text_height

    @property
    def kerning_min_gap_inches(self) -> float:
        """The per-pair kerning air in inches (fraction x cap height).

        :attr:`kerning_min_gap_fraction` resolved against this line's
        :attr:`toolpath_text_height`; added to every kerned pair advance on
        top of the stroke-floor clearance. The same multiplication the
        space advance already does
        (`space_width_fraction * toolpath_text_height`). See
        :attr:`underline_offset_inches` for why the conversion happens here.
        """
        return self.kerning_min_gap_fraction * self.toolpath_text_height

    @property
    def kern_values(self) -> Tuple[int, ...]:
        """Per-character signed manual-kern marker counts aligned with :attr:`plain_text`.

        `()` when the line carries no parsed markup (the renderers' fast
        path); `0` at every position no `kern_pos_string` /
        :attr:`kern_neg_string` marker precedes, `+1` per positive marker
        and `-1` per negative one (adjacent markers accumulate). Mirrors
        :attr:`scale_values`: DERIVED from :attr:`styled_runs` (never a
        stored positional array), so a pre-pass that rewrites the line's
        text (:meth:`with_markup`, the line-content reflow) keeps every
        marker on its own character.
        """
        return tuple(
            style.kern for run in self.styled_runs for style in (run.style,) * len(run.text)
        )

    @property
    def has_kern(self) -> bool:
        """True when any character of this line carries a manual-kern marker."""
        return any(run.style.kern for run in self.styled_runs)

    @property
    def kern_shifts_inches(self) -> Tuple[float, ...]:
        """Per-character manual-kern cursor deltas in inches.

        :attr:`kern_values` resolved against this line's
        :attr:`toolpath_text_height` (the capline - baseline distance) times
        :attr:`kern_width_fraction`: a positive marker advances the cursor
        by `+fraction * cap height`, a negative one retreats it by the
        same amount (no clamp -- a large negative value lets glyphs
        overlap). `()` when the line carries no marker (the renderers'
        fast path, bit-identical). The multiplication happens here (not at
        resolution time) so the width always tracks the CURRENT cap height,
        including after a compression-driven cutter downsize grows
        :attr:`toolpath_text_height` (the :attr:`underline_offset_inches`
        contract).
        """
        values = self.kern_values
        if not any(values):
            return ()
        width = self.kern_width_fraction * self.toolpath_text_height
        shifts = tuple(value * width for value in values)
        # A zero width (or an all-zero count) yields no shift: return () so
        # the renderers keep the historical call shape (bit-identical).
        if not any(shifts):
            return ()
        return shifts

    @property
    def sup_sub_scales(self) -> Tuple[float, ...]:
        """Per-character `<sup>`/`<sub>` geometry scales, aligned with plain text.

        The **bare** tag downscales to :attr:`supersubscript_downscale`;
        the argumented form (`<sup:0.3>`) scales by `1.0` (it shifts
        only), and unmarked characters are `1.0`. Derived from the style
        (never a stored positional array), so it stays correct when a
        pre-pass rewrites the line's text.
        """
        downscale = self.supersubscript_downscale
        return tuple(
            (1.0 if style.sup_sub is None else (downscale if style.sup_sub.shift is None else 1.0))
            for run in self.styled_runs
            for style in (run.style,) * len(run.text)
        )

    @property
    def sup_sub_shifts(self) -> Tuple[float, ...]:
        """Per-character `<sup>`/`<sub>` baseline shifts in cap-height units.

        The bare tag derives the shift from :attr:`supersubscript_downscale`
        `d`, **centering the shrunken glyph on the line it belongs to**
        (superscript `1 - d / 2` so its centre lands on the capline,
        subscript `-d / 2` so its centre lands on the baseline -- parking
        a top on the capline left the glyph visually below the cap-height
        text, resting a bottom on the baseline left a subscript barely
        lowered); the argumented form uses its explicit shift; unmarked
        characters are `0.0`. A bare tag therefore grows the line's ink
        box by `d / 2` cap heights (the glyph straddles the line it is
        centered on). The renderer converts to inches by multiplying with
        the line's `toolpath_text_height` (the per-font cap height).
        """
        downscale = self.supersubscript_downscale
        shifts: List[float] = []
        for run in self.styled_runs:
            for style in (run.style,) * len(run.text):
                sup_sub = style.sup_sub
                if sup_sub is None:
                    shifts.append(0.0)
                elif sup_sub.shift is not None:
                    shifts.append(sup_sub.shift)
                else:
                    shifts.append(
                        1.0 - downscale / 2.0 if sup_sub.direction > 0 else -downscale / 2.0
                    )
        return tuple(shifts)

    @property
    def used_cutters(self) -> Tuple[float, ...]:
        """Every distinct cutter diameter this line engraves with, ascending.

        The line's own cutter, its `<b>` bold rung (when one resolved), and
        each `<scale:N>` run's effective-height cutter. This is the layer
        set :func:`build_cutter_pen_map` keys, so a scaled run's strokes land
        on their own tool's pen (and per-cutter PLT file) exactly like the
        bold rung does.

        The bold rung is only a layer when some character actually engraves
        with it: a line whose every bold character is pinned by an `<oc>`
        (or overridden by a `<c:D>`) never takes the rung, so the rung
        would add a phantom pen -- and an empty per-cutter PLT file -- that
        no stroke lands on.
        """
        cutters = {self.cutter_diameter}
        if self.bold_cutter_diameter is not None:
            cutters.add(self.bold_cutter_diameter)
        cutters.update(self.per_char_cutters)
        if self.bold_cutter_diameter is not None and not any(
            math.isclose(cutter, self.bold_cutter_diameter, rel_tol=1e-9, abs_tol=1e-9)
            for cutter in self.per_char_cutters
        ):
            # No character engraves with the bold rung: it is not a layer.
            cutters.discard(self.bold_cutter_diameter)
        return tuple(sorted(cutters))

    @property
    def used_layers(self) -> Tuple[Tuple[float, str], ...]:
        """Every distinct `(cutter, color)` layer this line engraves, ascending.

        The layer set :func:`build_cutter_pen_map` keys. Without `<tc:...>`
        markup this is exactly `{(cutter, text_color) for cutter in
        used_cutters}` -- the historical (cutter-only, line-color) layers,
        bit-identical. A `<tc:...>` run adds its own
        `(per-character cutter, run color)` pairs, so a colored run's
        strokes land on their own color's pen (and per-color PLT file)
        exactly like the `<b>` bold rung and the `<scale:N>` ladder
        cutters do; the line's own `(cutter_diameter, text_color)` layer
        always stays (the fallback the renderer's stroke map uses for
        decoration and list-marker strokes). Derived (like
        :attr:`per_char_cutters` / :attr:`per_char_colors`), so the
        line-content reflow keeps every run on its own layer.
        """
        colors = self.per_char_colors
        if not colors:
            return tuple(sorted((cutter, self.text_color) for cutter in self.used_cutters))
        cutters = self.per_char_cutters
        layers = {(self.cutter_diameter, self.text_color)}
        for index, color in enumerate(colors):
            cutter = cutters[index] if index < len(cutters) else self.cutter_diameter
            layers.add((cutter, color))
        return tuple(sorted(layers))

    # -- Effective (engraved) widths --------------------------------------
    #
    # The physical cutters above are TOOLS (the pen map, the per-cutter PLT
    # file names and the inventory ladder all key on them). The properties
    # below are the same cutters widened by :attr:`cutter_buffer` -- the
    # width of material the tool actually removes. Every geometry that
    # measures INK consumes these; every mechanism that selects a TOOL
    # consumes the physical ones. All DERIVED (never stored positionally),
    # so the pre-passes that clone a line and the reflow that rewrites its
    # text keep every run on its own width.

    @property
    def effective_cutter_diameter(self) -> float:
        """The width the line's own tool actually engraves, inches.

        :attr:`cutter_diameter` plus :attr:`cutter_buffer` (see
        :func:`effective_cutter_diameter`). The kerning clearance, the glyph
        advance, the underline/strikethrough geometry, the compression margin
        and the collision stroke floor all measure ink with this, not with the
        nominal tool. `0.0` buffer makes it the identity (legacy output).
        """
        return effective_cutter_diameter(self.cutter_diameter, self.cutter_buffer)

    @property
    def effective_bold_cutter_diameter(self) -> Optional[float]:
        """The width the line's `<b>` bold rung engraves (`None` = no rung)."""
        if self.bold_cutter_diameter is None:
            return None
        return effective_cutter_diameter(self.bold_cutter_diameter, self.cutter_buffer)

    @property
    def effective_per_char_cutters(self) -> Tuple[float, ...]:
        """Per-character engraved widths aligned with :attr:`plain_text`.

        :attr:`per_char_cutters` widened by the per-character kerf buffer
        (:attr:`per_char_buffers` when any `<cb:D>` span is active, else the
        scalar :attr:`cutter_buffer`) -- the array handed to the renderers as
        `cutter_diameters` (the glyph advance and per-pair kerning clearance)
        and to the decoration geometry. The pen split keeps using the physical
        :attr:`per_char_cutters`.
        """
        buffers = self.per_char_buffers
        if buffers:
            return tuple(
                effective_cutter_diameter(diameter, buffer)
                for diameter, buffer in zip(self.per_char_cutters, buffers)
            )
        return tuple(
            effective_cutter_diameter(diameter, self.cutter_buffer)
            for diameter in self.per_char_cutters
        )

    @property
    def effective_used_cutters(self) -> Tuple[float, ...]:
        """Every distinct engraved width this line produces, ascending.

        :attr:`used_cutters` widened by the kerf buffer. When any `<cb:D>`
        span is active, each physical tool uses the **maximum** buffer among
        all characters that engrave with it (the widest stroke the tool
        produces, which is what ``vectorize.cutter_widths`` and the collision
        floor need). Without a per-character override the scalar
        :attr:`cutter_buffer` applies uniformly, identical to the historical
        expression. The collision stroke floor and the descender relief use
        the line's **widest** engraved stroke, so they consume
        ``max(effective_used_cutters)``.
        """
        buffers = self.per_char_buffers
        if buffers:
            # Map each physical tool to the max buffer among its characters.
            tool_max_buf: dict[float, float] = {}
            for diameter, buf in zip(self.per_char_cutters, buffers):
                if diameter not in tool_max_buf or buf > tool_max_buf[diameter]:
                    tool_max_buf[diameter] = buf
            return tuple(
                effective_cutter_diameter(diameter, tool_max_buf.get(diameter, self.cutter_buffer))
                for diameter in self.used_cutters
            )
        return tuple(
            effective_cutter_diameter(diameter, self.cutter_buffer)
            for diameter in self.used_cutters
        )

    @property
    def effective_max_cutter_diameter(self) -> float:
        """The widest width this line engraves, inches.

        ``max(effective_used_cutters)`` -- the value the stroke-aware clearance
        floors need. `0.0` is impossible for a rendered line (its own cutter is
        always a member), so no guard is required.
        """
        return max(self.effective_used_cutters)

    @property
    def per_char_cutters(self) -> Tuple[float, ...]:
        """Per-character cutter diameters aligned with :attr:`plain_text`.

        Each character's engraving tool: a `<c:D>` character takes the
        **explicit** diameter `D` it declares (snapped to the shop
        inventory) -- overriding every other cutter setting for the segment
        (the line's own tool, the `<b>` bold rung, the `<scale:N>` height
        ladder) -- an `<oc>` character takes the **line's own** tool,
        immune to every markup-induced cutter change (the `<scale:N>`
        ladder, the `<b>` bold rung, the bare `<sup>`/`<sub>` downscale
        ladder, the `<f:...>` run ladder), while still following the line
        through a compression-driven downsize (the pin is derived from
        :attr:`cutter_diameter`, never a captured literal) -- a `<scale:N>`
        character takes the ladder cutter for its
        effective height (`N * nominal_text_height`) -- the tool that size
        of text gets authored on its own, so a downscaled run engraves
        *lighter*, not heavier -- a bare `<sup>`/`<sub>` character takes
        the same ladder at its downscaled height
        (`supersubscript_downscale * nominal_text_height`, the composition
        `scale_values * sup_sub_scales`), a `<b>` character takes
        :attr:`bold_cutter_diameter` (when one resolved), and every other
        character takes the line's :attr:`cutter_diameter`. A bold+scaled
        character takes the bold rung at the effective height.

        This is the array the kerning per-pair floor, the underline's per-run
        cutter, the per-cutter pen split and the layout report all read; the
        underline gate splits a run wherever this array changes (one underline
        cannot span two tools). Derived from each character's *style* (never a
        stored positional array), so it stays correct when a pre-pass
        rewrites the line's text. Empty tuple on a markup-free line (no
        per-character variation -- the renderers' fast path).
        """
        if not self.styled_runs:
            return ()
        scales = self.scale_values
        # The <sup>/<sub> downscale composes multiplicatively with <scale:N>
        # into one effective silhouette factor per character (the same
        # composition glyph_render_plan uses for the geometry scale).
        sup_scales = self.sup_sub_scales
        if sup_scales:
            scales = tuple(
                scale * (sup_scales[index] if index < len(sup_scales) else 1.0)
                for index, scale in enumerate(scales)
            )
        bolds = self.bold_flags
        bold_cutter = self.bold_cutter_diameter
        font_runs = self.font_runs
        # The <c:D> explicit cutters (snapped to the shop inventory). A
        # character covered by one takes THAT tool, overriding the bold rung
        # and the scale ladder (the tag's contract: it overrides any other
        # cutter setting for the segment).
        overrides = self.cutter_overrides
        inventory = self.scale_cutter_inventory
        # The <oc> original-cutter flags. A character covered by one keeps
        # the LINE's own plain tool, so it is immune to every markup-induced
        # cutter change (the <scale:N> height ladder, the <b> bold rung, the
        # bare <sup>/<sub> downscale ladder, the <f:...> run ladder). The pin
        # is a DERIVED reference to the line's own cutter (never a captured
        # literal), so the compression-driven downsize -- which replaces
        # `cutter_diameter` on the line -- moves the pinned segment with
        # it (the <oc> contract: markup-induced changes are blocked, the
        # line's own compression-driven downsize is not).
        originals = self.original_cutter_flags
        # A bold rung at the effective height is only needed when some
        # character is BOTH bold and scaled/font-selected; asking for it
        # otherwise would log a meaningless "no larger rung" warning on a
        # line with no such run. A <c:D> character never takes the ladder
        # (its explicit tool wins), so it is excluded here too -- otherwise
        # a bold <c:D> run would request a rung it never uses. An <oc>
        # character is excluded for the same reason: it never takes the
        # ladder either (it keeps the line's own tool).
        scaled_bold = bold_cutter is not None and any(
            index < len(bolds)
            and bolds[index]
            and not (index < len(overrides) and overrides[index] is not None)
            and not (index < len(originals) and originals[index])
            and (
                (scale := (scales[index] if index < len(scales) else 1.0)) != 1.0
                or (font_runs[index] if index < len(font_runs) else None) is not None
            )
            for index in range(len(self.plain_text))
        )
        ladder: dict[Tuple[float, Optional[str]], Tuple[float, float]] = {}
        cutters: list[float] = []
        for index in range(len(self.plain_text)):
            scale = scales[index] if index < len(scales) else 1.0
            is_bold = bold_cutter is not None and index < len(bolds) and bolds[index]
            run_font = font_runs[index] if index < len(font_runs) else None
            override = overrides[index] if index < len(overrides) else None
            original = originals[index] if index < len(originals) else False
            if override is not None:
                # The <c:D> explicit tool wins over every other cutter
                # setting for this character (the line's own tool, the bold
                # rung, the scale ladder). It is snapped to the shop
                # inventory exactly like the line-level cutter_size.
                cutters.append(snapped_cutter(override, inventory))
            elif original:
                # The <oc> original-cutter tag: the character keeps the
                # LINE's own plain tool, so the <scale:N> ladder, the <b>
                # bold rung and the <f:...> run ladder never move it. The
                # explicit <c:D> tool still wins (an explicit tool is a
                # human decision, never overridden automatically). The
                # pinned value is the line's own cutter, so the
                # compression-driven downsize moves it with the line.
                cutters.append(self.cutter_diameter)
            elif scale != 1.0 or run_font is not None:
                # A <f:...> run engraves with the ladder for its OWN font at
                # its effective height (the <scale:N> contract): the tool
                # that size of text in that font gets authored on its own,
                # including the multi-stroke boldness ladder for a bold run
                # font. Keyed on (scale, font) so each distinct pair pays one
                # ladder lookup; the ladder is derived from the style, never
                # stored positionally (the reflow staleness rule).
                #
                # An UNSCALED font run keeps the line's nominal height, so it
                # is clamped to the line's own tool (the ladder's ceiling):
                # a run that only changes the font never engraves wider than
                # the text around it, and it follows the line through a
                # compression-driven downsize. A scaled run has a height of
                # its own and keeps its own ladder tool.
                key = (scale, run_font)
                if key not in ladder:
                    ladder[key] = scale_cutter_ladder(
                        self,
                        scale,
                        need_bold=scaled_bold,
                        font=run_font,
                        run_ladder=run_font is not None,
                        line_cutter=self.cutter_diameter if run_font is not None else None,
                    )
                plain_cutter, scaled_bold_cutter = ladder[key]
                cutters.append(scaled_bold_cutter if is_bold else plain_cutter)
            elif is_bold and bold_cutter is not None:
                cutters.append(bold_cutter)
            else:
                cutters.append(self.cutter_diameter)
        return tuple(cutters)

    @property
    def baseline_raises(self) -> Tuple[float, ...]:
        """Per-character baseline raises in inches, aligned with :attr:`plain_text`.

        The engraved-baseline alignment rule. A glyph's stored geometry is
        the *design* cutter's path, so the plain run's engraved silhouette
        spans `[-c/2, nominal - c/2]` (centerline baseline at `y = 0`,
        capline at `nominal - c` centerline). A run that engraves with a
        different cutter `d` at the centerline scale `g` spans
        `[r - d/2, r + g * plain + d/2]` when raised by `r`. Raising it
        by `(d - c) / 2` aligns the **engraved baseline** bottoms with the
        plain run's; for a bold run (`d` = the bold rung, `g` =
        :meth:`_bold_glyph_scale`) the same value aligns the **engraved
        capline** too -- bottom- and top-alignment both reduce to this
        identical half-decrease, so the bold text's engraved baseline and
        capline are exactly the normal text's.

        A plain character (`d == c`) and a shift-only run raise `0.0`;
        a downscaled run (its ladder cutter below the line's) drops (a
        negative raise) so its thinner stroke's floor meets the plain
        stroke's floor. Derived from :attr:`per_char_cutters` (itself
        derived from each character's style), never stored positionally, so
        it stays correct when a pre-pass rewrites the line's text
        (:meth:`with_markup`, the line-content reflow). Empty tuple on a
        markup-free line (the renderers' fast path).
        """
        return tuple((diameter - self.cutter_diameter) / 2.0 for diameter in self.per_char_cutters)

    def _bold_glyph_scale(self) -> float:
        """Return the uniform scale a bold glyph renders at, relative to plain.

        The centerline contract: a glyph's stored geometry is the path the
        *design* cutter follows, so the line's plain run scales it to
        `nominal - effective_cutter` and the bold run scales the same geometry
        to `nominal - effective_bold_cutter` (the ENGRAVED widths -- the tool
        widened by :attr:`cutter_buffer`, matching the compensated
        :attr:`toolpath_text_height`). The ratio `<= 1` (a thicker tool
        engraves a fatter stroke, so the centerlines shrink to keep the
        engraved silhouette inside its box). `1.0` when the line has no
        bold run, the bold cutter equals the plain one (top-of-inventory
        fallback), or the geometry would leave no material.
        """
        if self.bold_cutter_diameter is None:
            return 1.0
        plain = self.nominal_text_height - self.effective_cutter_diameter
        bold = self.nominal_text_height - effective_cutter_diameter(
            self.bold_cutter_diameter, self.cutter_buffer
        )
        if plain <= 0.0 or bold <= 0.0:
            return 1.0
        return min(1.0, bold / plain)


@dataclass(frozen=True)
class ResolvedLabel:
    """A fully resolved label specification.

    Attributes:
        id: Unique identifier for this label.
        count: Number of instances to produce.
        width: Label width in inches (never None).
        height: Label height in inches (never None).
        margin: Universal margin in inches (fallback for h_margin, v_margin).
        h_margin: Horizontal margin in inches (left and right edges).
            Falls back to margin when unset in the schema.
        v_margin: Vertical margin in inches (top and bottom edges).
            Falls back to margin when unset in the schema.
        hole_margin: Hole margin in inches. The closest point of a hole
            circle to the label edge sits this far from the edge. Defaults
            to 0.0 (circle tangent to the edge) for manually constructed
            labels; the resolution engine always populates the cascaded
            value.
        holes: List of resolved hole specifications.
        content: List of resolved text lines.
        min_hole_margin: Lower bound (in inches) applied to `hole_margin`
            during text-hole collision avoidance. `None` (the default)
            allows shrinking the hole margin all the way to `0.0`; the
            resolution engine always populates the cascaded value.
        min_line_spacing: Lower bound (in inches) applied to an inter-line
            `line_spacing` gap during text-hole collision avoidance, when the
            block is packed vertically to clear a top/bottom hole. `None` (the
            default) allows a gap to close all the way to `0.0`; the
            resolution engine always populates the cascaded value.
        collision_compress_by_line: Mapping of line index to per-line
            horizontal scale in `(0.0, 1.0]` when text-hole collision
            avoidance had to compress specific lines away from drill holes.
            An empty dict (the default) means no collision-driven compression
            was applied. Each line can have its own compression scale;
            lines not in the dict use scale `1.0` (uncompressed). Set by
            the renderer via `dataclasses.replace`; never sourced from the
            YAML schema.
        collision_edge_margin_by_line: Mapping of line index to extra margin
            in inches on the line's *anchored* edge when text-hole collision
            avoidance had to slide a `left`/`right`-aligned line away from a
            drill hole on that side (Phase 3). `left`-aligned lines gain the
            margin on their left edge, `right`-aligned lines on their right;
            center-aligned lines ignore it. An empty dict (the default) means
            no line was slid. Set by the renderer via `dataclasses.replace`;
            never sourced from the YAML schema.
        collision_center_by_line: Line indices whose `text_h_alignment`
            collision avoidance switched to `"center"` because sliding the
            anchored edge could not clear the holes (the line collides with
            holes on both sides, or has no slack left). A switched line
            centers within the (possibly increased) edge margins, which makes
            the Phase-4 horizontal compression act symmetrically on it. Empty
            (the default) means no line was switched. Set by the renderer via
            `dataclasses.replace`; never sourced from the YAML schema.
        collision_vertical_shift_inches: Extra inches the text block was slid
            vertically by text-hole collision avoidance (Phase 2b), on top of
            :attr:`hole_aware_vertical_shift_inches`. Positive = downward (the
            block moved off a TOP hole), negative = upward (off a BOTTOM hole).
            Kept SEPARATE from :attr:`hole_aware_vertical_shift_inches` because
            resolution recomputes that field from the hole diameters: a
            downstream pass that re-renders the render's `source_label` would
            compound a collision shift folded into it. `0.0` (the default)
            means no collision slide. Set by the renderer via
            `dataclasses.replace`; never sourced from the YAML schema.
        collision_spacing_scale: Multiplier applied to every inter-line gap
            when text-hole collision avoidance had to move the text block
            vertically: `(0.0, 1.0)` packs the block (Phase 2c -- the gaps
            shrink toward the :attr:`min_line_spacing` floor, which is what
            clears a top/bottom/corner hole), `(1.0, ∞)` spreads it (Phase 1b --
            the gaps grow into the room inside the content band, which is what
            clears a side-hole label whose line count is even). The floor applies
            in both directions: it is a lower bound on a gap, never a cap on a
            spread. `1.0` (the default) means no collision-driven spacing
            change. Set by the renderer via `dataclasses.replace`; never sourced
            from the YAML schema.
        align_margin_adjust_global: Whether the collision-avoidance edge-margin
            increase (see :attr:`collision_edge_margin_by_line`) is matched by
            every other line of the label sharing the colliding line's exact
            `text_h_alignment` (so the group's anchored edges stay flush).
            Receivers take the full shared shift: a line that no longer fits
            the content box is margin-fit compressed by the renderer, and a
            line whose `max_h_compress` budget cannot absorb the overflow
            fails the job. Also enables the Phase-4 sibling flush: when a line
            is switched to `center` (see :attr:`collision_center_by_line`),
            the unswitched same-alignment lines slide onto the switched lines'
            final anchored edge. `False` (the default, from the
            `align_margin_adjust_global` cascade, label -> job ->
            `job-config.json`) moves only the colliding line. Set by the
            resolution engine.
        relief_engraving: Engrave this label in relief (from the
            `relief_engraving` cascade, job -> plate -> label): the material
            around the engraved stroke silhouette is rastered away so the
            text survives as a raised island; the label's normal text strokes
            are not emitted and drill holes are filled over. The relief
            cutter ladder is selected at export time from
            :attr:`relief_engraving_cutters` (explicit, bypasses the shop
            inventory) or from :attr:`relief_engraving_quality` against the
            label's engrave-region geometry. See
            :mod:`plt_optimizer.generate.relief`.
        relief_engraving_quality: Detail preset (`"coarse"` / `"medium"` /
            `"fine"`, from the `relief_engraving_quality` cascade, default
            `"medium"`) -- the maximum number of cutters the relief ladder
            may use. Inert when :attr:`relief_engraving_cutters` is set.
        relief_engraving_cutters: Explicit relief cutter ladder in inches,
            largest first (from the `relief_engraving_cutters` cascade;
            empty = unset). Each value is used as the EXACT engraved width of
            one relief pass: no inventory snap and no `cutter_buffer_text`
            apply, so a job reproduces a reference toolpath regardless of the
            shop inventory.
        relief_engraving_preserve_border: Keep the label border as a raised
            ridge excluded from the relief engrave region (from the
            `relief_engraving_preserve_border` cascade, default `False` =
            the relief fills edge-to-edge and the coarsest relief cutter
            engraves the border outline inset by its radius).
        relief_engraving_stroke_overlap_percent: Relief raster row overlap
            percent (from the `relief_engraving_stroke_overlap_percent`
            cascade, default 60.0). Row pitch = cutter diameter *
            (1 - overlap/100); 60.0 is the EngraveLab reference grid (0.4d).
        cutter_downsize_by_line: Mapping of line index to the `(original,
            final)` cutter diameters in inches for lines whose *automatic*
            cutter was reduced by the compression-driven cutter reduction
            (see :mod:`plt_optimizer.generate.cutter_downsize`). An empty
            dict (the default) means no line was downsized. Each entry's
            `final` cutter is strictly below its `original` (the swap is
            one-way: a downsized cutter is never enlarged again within the
            same line), and the line's :attr:`ResolvedTextLine.toolpath_text_height`
            already reflects the final cutter. Set by the export pre-pass via
            `dataclasses.replace`; never sourced from the YAML schema.
        global_compress_by_line: Mapping of line index to a shared horizontal
            scale in `(0.0, 1.0)` applied by the per-label compression
            sharing pre-pass (see
            :mod:`plt_optimizer.generate.h_compress`). When
            `ResolvedTextLine.h_compress_global` is enabled and one line of
            a `nominal_text_height` group is horizontally compressed, every
            eligible line of that group receives the group's minimum scale
            (clamped to its own `1 - max_h_compress` budget floor). An empty
            dict (the default) means no shared compression was applied; lines
            not in the dict use scale `1.0`. Applied by the renderer on top
            of :attr:`collision_compress_by_line`. Set by the export pre-pass
            via `dataclasses.replace`; never sourced from the YAML schema.
        hole_text_collision_distance: Minimum air gap in inches kept
            between the engraved text stroke and the engraved drill-hole
            stroke (cascaded label -> job, default `0.15`). Combined
            with the stroke floor `0.5 * (hole_cutter_diameter +
            line.cutter_diameter)` this forms the effective collision
            threshold used by the renderer.
        hole_cutter_diameter: **Physical** cutter diameter in inches used to
            cut label boundaries and drill holes (from `tools.json`
            `boundary_hole_cutter_size`, snapped to the inventory;
            default `0.015`). The tool identity -- the `*_bh_*.plt` file name
            token -- keys on this. Widths of material removed use
            :attr:`effective_hole_cutter_diameter`.
        hole_cutter_buffer: Kerf buffer in inches added to
            :attr:`hole_cutter_diameter` to get the width the boundary/hole
            tool actually engraves (from the `cutter_buffer_routing` cascade,
            label -> job, default `DEFAULT_CUTTER_BUFFER_ROUTING` = 0.0). The
            structural sibling of :attr:`ResolvedTextLine.cutter_buffer`.
        hole_adjust_for_cutter: Shrink the emitted drill-hole circle by
            :attr:`effective_hole_cutter_diameter` so the engraved hole measures
            the specified diameter (from the `hole_adjust_for_cutter` cascade,
            label -> job, default `True`; see
            :func:`hole_engraved_radius`). The hole centres are placed from
            the specified diameter and never move. Applied by
            :func:`plt_optimizer.generate.collision.holes.hole_circles_local`,
            which is the single source of hole geometry for both emission and
            text-hole collision detection.
        text_chunk_mode: Plate-space text optimization granularity
            (`"line"` or `"word"`, cascaded from the job; default
            `"line"`). Consumed by the renderer (chunk-record
            granularity) and the plate-space optimizer.
        plate_id: Optional id of the plate this label is pinned to (from
            `LabelSpec.plate_id`; set by plate-level replacement
            expansion). Pinned labels pack exclusively onto that plate,
            which then accepts no other labels. `None` (the default)
            packs normally across all plates.
        material: Stock material name this label must be cut from (from
            the `material` cascade, label -> job). Labels sharing a
            material pack together and a plate never mixes materials (see
            :func:`plt_optimizer.generate.packing.layout.generate_layout`).
            `None` (the default) means unset: the label groups with the
            job-level material, and a job without materials packs exactly
            like a single material group.
        tool_options: Tool options (HPGL header commands) this label declares,
            normalized to per-cutter-class form: `{option: {class: value}}`
            with class in `text` / `borders_holes` (from the label's own
            `tool_options`; unlike `material` the job tier is deliberately NOT
            merged in, because the job block is a header default the resolver
            already applies to every plate, while this block is the *deviation*
            from that baseline). Labels whose declared blocks differ pack onto
            separate plates for the same reason materials do: a plate engraves
            with exactly one set of header commands. `None` / `{}` (the
            default) declares nothing and packs with the job baseline. Values
            are not range-clamped here (resolution runs without the job-config
            registry); the header resolver clamps, so an out-of-range
            declaration only ever splits a plate by its raw spelling.
        tool_options_job: The **job's** own normalized `tool_options` block, kept
            beside the label's for the same reason it is not merged in: a jobset
            exports the batch spec, so this is the only place a member's
            job-level block survives to export time. The line-level tool split
            reads it, because a line must be compared against the value its pen
            actually engraves at. `None` when the job declares none.
        use_baseline_spacing: Stack this label's text lines by
            baseline-to-baseline pitch (`nominal_text_height +
            line_spacing`) instead of by rendered ink box (from the
            `use_baseline_spacing` cascade, label -> job, default
            `True`). Under baseline spacing a line's descenders hang into
            the gap below it, so every gap on the label reads as one uniform
            visual spacing; the render-time clamp
            (:func:`fit_baseline_spacing_to_margins`) shrinks the spacings
            only when the descender-extended block no longer fits the inner
            area. `False` reproduces the historical ink-box stacking.
        v_center_by_content: Center the text block by its rendered ink
            (`True`, historical -- the deepest descender is charged to the
            block, so lines with descenders ride high) or by its
            baseline-to-capline band (`False`, the default -- the visible
            text is optically centered and descenders hang into the bottom
            margin for the relief to handle) (from the
            `v_center_by_content` cascade, label -> job, default `False`).
            Band centering is active only together with an enabled
            :attr:`auto_descending_character_adjustment`; see
            :attr:`center_text_by_band`.
        auto_descending_character_adjustment: Permit automatic vertical
            downscaling + raising of descending glyphs that come close to
            colliding with glyphs on the following line (from the
            `auto_descending_character_adjustment` cascade, label -> job,
            default `True`). Applied per triggering glyph by the renderer.
        descending_character_v_scale: Smallest vertical scale a triggering
            descending glyph may be squeezed to, about its own baseline (from
            the `descending_character_v_scale` cascade, default `0.5`).
        descending_character_raise: Largest raise a triggering descending
            glyph may receive, as a fraction of its own descender depth (from
            the `descending_character_raise` cascade, default `0.7`).
        descending_character_clearance: Extra engraved-stroke air gap demanded
            between a descending glyph and the glyph below it, as a unitless
            factor of the stroke floor -- the required gap is
            `floor * (1 + clearance)` (from the
            `descending_character_clearance` cascade, default `0.0`).
        descending_character_reciprocal_scale: Smallest top-down scale the
            colliding glyphs on the following line may be squeezed to, about
            their own lowest ink point (from the
            `descending_character_reciprocal_scale` cascade, default
            `0.5`; `1.0` = reciprocal downscaling forbidden).
        shape_type: Label boundary shape (`"rect"` / `"round"`, from the
            `type` cascade, label -> job, default `"rect"`). `"round"`
            makes the boundary an ellipse with semi-axes `width / 2` and
            `height / 2` (a circle when equal): the label packs through the
            adjacent ellipse-packing pipeline and the collision checks measure
            the ellipse boundary. `"rect"` keeps the rectangular pipeline
            bit-identical.
        rounded_rectangle_fraction: Rectangular-border corner rounding
            fraction in `[0.0, 1.0]` (from the
            `rounded_rectangle_fraction` cascade, label -> job, default
            `0.0`). Each corner is a superellipse-quadrant patch with
            exponent `2 / fraction` so the curvature varies continuously
            along the boundary; `0.0` is the sharp rectangle. The rounding
            spans `fraction` of the shorter edge (see
            :attr:`rounded_rectangle_proportional`). Inert on `"round"`
            labels (the ellipse owns the boundary).
        rounded_rectangle_proportional: Whether
            :attr:`rounded_rectangle_fraction` applies proportionately to
            width and height (true) or as one identical rounding distance on
            every side (false, the default -- the shorter edge determines it).
        hole_aware_vertical_shift_inches: Automatic vertical shift (in inches)
            applied to center the text block in the available space between
            top and bottom axis holes, accounting for their diameter
            difference. Computed automatically as `(top_hole_dia -
            bottom_hole_dia) / 2`; positive = downward shift. `0.0` when
            no axis holes or when top and bottom holes have equal diameters.
            Set by the resolution engine; never sourced from the YAML schema.
        hole_aware_horizontal_shift_inches: Automatic horizontal shift (in
            inches) applied to center horizontally-centered text in the
            available space between left and right axis holes, accounting for
            their diameter difference. Computed automatically as
            `(left_hole_dia - right_hole_dia) / 2`; positive = rightward
            shift. Applied only when `text_h_alignment` is `"center"`;
            fixed-edge alignment (`"left"` / `"right"`) ignores this shift.
            `0.0` when no axis holes, when holes have equal diameters, or
            when text is edge-aligned. Set by the resolution engine; never
            sourced from the YAML schema.
    """

    id: str
    count: int
    width: float
    height: float
    margin: float
    h_margin: float
    v_margin: float
    hole_margin: float = 0.0
    holes: list[ResolvedHoleSpec] = field(default_factory=list)
    content: list[ResolvedTextLine] = field(default_factory=list)
    min_hole_margin: Optional[float] = None
    min_line_spacing: Optional[float] = None
    collision_compress_by_line: dict[int, float] = field(default_factory=dict)
    collision_edge_margin_by_line: dict[int, float] = field(default_factory=dict)
    collision_center_by_line: frozenset[int] = frozenset()
    collision_vertical_shift_inches: float = 0.0
    collision_spacing_scale: float = 1.0
    cutter_downsize_by_line: dict[int, tuple[float, float]] = field(default_factory=dict)
    global_compress_by_line: dict[int, float] = field(default_factory=dict)
    hole_text_collision_distance: float = DEFAULT_HOLE_TEXT_COLLISION_DISTANCE
    hole_cutter_diameter: float = DEFAULT_BOUNDARY_HOLE_CUTTER
    hole_cutter_buffer: float = DEFAULT_CUTTER_BUFFER_ROUTING
    text_chunk_mode: str = "line"
    plate_id: Optional[str] = None
    order: Optional[int] = None
    material: Optional[str] = None
    tool_options: Optional[ToolOptionBlock] = None
    tool_options_job: Optional[ToolOptionBlock] = None
    use_baseline_spacing: bool = DEFAULT_USE_BASELINE_SPACING
    v_center_by_content: bool = DEFAULT_V_CENTER_BY_CONTENT
    auto_descending_character_adjustment: bool = DEFAULT_AUTO_DESCENDING_CHARACTER_ADJUSTMENT
    descending_character_v_scale: float = DEFAULT_DESCENDING_CHARACTER_V_SCALE
    descending_character_raise: float = DEFAULT_DESCENDING_CHARACTER_RAISE
    descending_character_clearance: float = DEFAULT_DESCENDING_CHARACTER_CLEARANCE
    descending_character_reciprocal_scale: float = DEFAULT_DESCENDING_CHARACTER_RECIPROCAL_SCALE
    shape_type: str = DEFAULT_LABEL_SHAPE
    rounded_rectangle_fraction: float = DEFAULT_ROUNDED_RECTANGLE_FRACTION
    rounded_rectangle_proportional: bool = DEFAULT_ROUNDED_RECTANGLE_PROPORTIONAL
    hole_aware_vertical_shift_inches: float = 0.0
    hole_aware_horizontal_shift_inches: float = 0.0
    adjust_h_center_for_single_side_hole: bool = False
    hole_adjust_for_cutter: bool = DEFAULT_HOLE_ADJUST_FOR_CUTTER
    balanced_centering: bool = DEFAULT_BALANCED_CENTERING
    balanced_centering_hole_text_mode: str = DEFAULT_BALANCED_CENTERING_HOLE_TEXT_MODE
    balanced_centering_hole_border_factor: float = DEFAULT_BALANCED_CENTERING_HOLE_BORDER_FACTOR
    align_margin_adjust_global: bool = DEFAULT_ALIGN_MARGIN_ADJUST_GLOBAL
    relief_engraving: bool = DEFAULT_RELIEF_ENGRAVING
    relief_engraving_quality: str = DEFAULT_RELIEF_ENGRAVING_QUALITY
    relief_engraving_cutters: tuple[float, ...] = ()
    relief_engraving_preserve_border: bool = DEFAULT_RELIEF_ENGRAVING_PRESERVE_BORDER
    relief_engraving_stroke_overlap_percent: float = DEFAULT_RELIEF_ENGRAVING_STROKE_OVERLAP_PERCENT
    has_toolpath_item: bool = False
    """`True` when any content item is an imported `toolpath` (see
    :mod:`plt_optimizer.generate.toolpath`) OR any line embeds an inline
    ``<toolpath>`` slot (see :attr:`ResolvedTextLine.has_inline_toolpath`).

    Relief engraving rejects these labels (its raised-island fill owns the
    whole plate region and has no defined interaction with imported artwork),
    and reporting uses the flag to account for a line that engraves authored
    geometry instead of glyphs.
    """
    borders_holes_output: BordersHolesOutput = DEFAULT_BORDERS_HOLES_OUTPUT
    """How this label's border and drill-hole strokes are written to PLT files.

    The resolved cascade of the `borders_holes_output` field (label -> job ->
    `job-config.json` -> combined). It changes the FILES the structural tool
    writes -- one borders-and-holes run, a borders file and a holes file, or one
    layer alone -- and never the layout, the packing, the collision geometry or
    the plate's proof, which always account for both layers. Read at export time
    by :func:`plt_optimizer.generate.vectorize.export_per_cutter_plts`.
    """
    toolpath_optimizations: tuple[ToolpathOptimizationStats, ...] = ()
    """What the `toolpath` pre-pass did to this label's imported items.

    One entry per `toolpath` content item, in content order (see
    :func:`plt_optimizer.generate.toolpath_optimize.optimize_toolpath_block`),
    empty for a label with no imported geometry. Reporting-only: the geometry
    itself is already optimized when the label resolves, and
    :meth:`plt_optimizer.generate.toolpath.ToolpathGeometry.optimization` is the
    per-line view of the same record. The generate CLI flattens these into
    `generation_report/report.json`'s `toolpath_optimization` block.
    """
    key_source: str = "content_hash"
    """Where :attr:`id` came from: `"declared"` (the spec's own `id`, the shop's
    own naming) or `"content_hash"` (minted by :func:`generate_label_id` from a
    digest of the label's content). Diagnostics only -- the `usage` report keys
    are the same shape either way, and
    `docs/skills/engraving-jobs/running-and-troubleshooting/references/semantics.md`
    documents both.
    """

    @property
    def effective_hole_cutter_diameter(self) -> float:
        """The width the boundary/hole tool actually engraves, inches.

        :attr:`hole_cutter_diameter` plus :attr:`hole_cutter_buffer` (see
        :func:`effective_cutter_diameter`). The structural sibling of
        :attr:`ResolvedTextLine.effective_cutter_diameter`: the
        cutter-compensated emitted hole radius, the hole-margin edge offset,
        the text/hole collision stroke floor, the round-label packing kerf,
        the descender relief against the border and the PDF proof stroke
        widths of the structural pens all measure ink with this. The tool
        identity (the `*_bh_*.plt` file name) keeps the physical
        :attr:`hole_cutter_diameter`. A `0.0` buffer makes it the identity.
        """
        return effective_cutter_diameter(self.hole_cutter_diameter, self.hole_cutter_buffer)

    @property
    def center_text_by_band(self) -> bool:
        """Whether the renderer centers the text block by its cap band.

        Band centering exists so descenders can hang into the bottom margin
        and be adjusted by the descending-character relief; with the relief
        disabled nothing would move them, so the historical ink centering is
        kept and :attr:`v_center_by_content` is inert.
        """
        return self.auto_descending_character_adjustment and not self.v_center_by_content


# ---------------------------------------------------------------------------
# Hole-aware adaptive text centering
# ---------------------------------------------------------------------------
def _compute_hole_aware_shifts(resolved_label: ResolvedLabel) -> tuple[float, float]:
    """Compute text centering shifts based on asymmetric axis holes.

    When a label has top/bottom or left/right axis holes with different
    diameters, the text should center in the "effective available space" away
    from the larger hole. This function computes the shift as half the
    difference in hole diameters.

    Vertical shift: (top_diameter - bottom_diameter) / 2
      - Positive value → shift downward (top hole is larger)
      - Negative value → shift upward (bottom hole is larger)
      - Zero → holes are equal or both absent
      - **Always applied** (not gated by any flag)

    Horizontal shift: (left_diameter - right_diameter) / 2
      - Positive value → shift rightward (left hole is larger)
      - Negative value → shift leftward (right hole is larger)
      - Zero → holes are equal or both absent
      - Applied only when `adjust_h_center_for_single_side_hole` is enabled
      - Applied only to center-aligned text; fixed-edge alignment ignores it

    Args:
        resolved_label: A resolved label with populated holes list and
            `adjust_h_center_for_single_side_hole` flag.

    Returns:
        Tuple of (vertical_shift_inches, horizontal_shift_inches).
    """
    # Map axis hole locations to their diameters (default 0.0 if absent)
    hole_diameters = {
        "top": 0.0,
        "bottom": 0.0,
        "left": 0.0,
        "right": 0.0,
    }

    for hole in resolved_label.holes:
        if hole.location in hole_diameters:
            hole_diameters[hole.location] = hole.diameter

    # Compute vertical shift: always apply this
    v_shift = (hole_diameters["top"] - hole_diameters["bottom"]) / 2.0

    # Compute horizontal shift: only apply if the flag is enabled
    h_shift = 0.0
    if resolved_label.adjust_h_center_for_single_side_hole:
        h_shift = (hole_diameters["left"] - hole_diameters["right"]) / 2.0

    return v_shift, h_shift


# ---------------------------------------------------------------------------
# Margin precedence helper
# ---------------------------------------------------------------------------
def fit_line_spacing_to_margins(
    line_heights: Sequence[float],
    line_spacings: Sequence[float],
    available_height: float,
) -> list[float]:
    """Shrink inter-line spacing so a stacked text block fits the margin box.

    Margins take precedence over requested line spacing: when the stacked
    block (sum of line heights plus inter-line spacing) exceeds the
    available inner height, the spacings are scaled down proportionally
    (down to a floor of `0.0`) until the block fits exactly.

    Args:
        line_heights: Rendered (or nominal) height of each text line in
            inches. Length `n`.
        line_spacings: Extra spacing applied *after* each line except the
            last, in inches. Length `n - 1`.
        available_height: Inner content height in inches
            (label height minus both margins).

    Returns:
        A new list of inter-line spacings. Equal to the input when the
        block already fits; proportionally reduced otherwise. Spacing is
        never increased and never negative. Note that if the line heights
        alone exceed `available_height`, all spacings collapse to `0.0`
        and the block still overflows (text height is never reduced).
    """
    spacings = [max(0.0, float(s)) for s in line_spacings]
    total_height = sum(float(h) for h in line_heights) + sum(spacings)
    excess = total_height - available_height
    if excess <= 0.0 or not spacings:
        return spacings

    total_spacing = sum(spacings)
    if total_spacing <= 0.0:
        return spacings

    # Proportional scale-down so the total reduction equals the excess
    # (capped at the total spacing available, i.e. a floor of zero).
    factor = max(0.0, (total_spacing - excess) / total_spacing)
    return [s * factor for s in spacings]


# ---------------------------------------------------------------------------
# Baseline-spacing geometry (`use_baseline_spacing`)
#
# Baseline spacing stacks lines by the distance between their baselines
# (`pitch_i = nominal_text_height_i + line_spacing_i`) instead of by their
# rendered ink boxes. Each line's ink spans `[b_i - D_i, b_i + A_i]` where
# `b_i` is its baseline, `A_i` the ascender extent (ink above the
# baseline) and `D_i` the descender depth (ink hanging below it), all in
# inches. Because the baselines descend monotonically, the block's ink height
# is `max_i(b_i + A_i) - min_i(b_i - D_i)`: a maximum and a minimum of
# affine functions of the spacings, hence convex, continuous and
# non-decreasing in every spacing. That monotonicity is what lets the fit
# helpers below solve the block height by bisection -- the closed-form
# proportional scale-down of :func:`fit_line_spacing_to_margins` is only
# valid for the linear ink-box model.
# ---------------------------------------------------------------------------
_BISECTION_TOLERANCE: float = 1e-9
_BISECTION_MAX_ITERATIONS: int = 100


def baseline_pitch(
    line_heights: Sequence[float],
    line_spacings: Sequence[float],
    *,
    toolpath_lines: Sequence[bool] = (),
    toolpath_offsets: Sequence[float] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> list[float]:
    """Return the baseline-to-baseline pitch of each inter-line gap.

    The pitch of the gap below line `i` is `line_heights[i] +
    line_spacings[i]`: the nominal (cap) height carries the baseline down to
    the next line's cap line, and `line_spacing` is the engraved-stroke air
    gap measured from that baseline to the next line's ink top. Lines without
    descenders therefore produce exactly the ink-box geometry, and a descender
    of depth `d` shortens the visual gap by exactly `d`.

    An imported ``toolpath`` line breaks the cap-height proxy (see
    :func:`toolpath_pitch_charges`): its ink is a block that rises its full
    height above its baseline and hangs nothing below, so it must be charged to
    the gap ABOVE it, not the gap below. Pass `toolpath_lines` to get that
    geometry; the default (no flags) is exactly the historical cap-height model.

    Args:
        line_heights: Nominal text height of each line in inches. Length `n`.
        line_spacings: Spacing applied *after* each line except the last, in
            inches. Length `n - 1` (longer input is truncated).
        toolpath_lines: Per line, whether it is an imported toolpath item
            (length `n`; empty = the historical cap-height model).
        toolpath_offsets: Per line, the item's `translate_y` in inches
            (`+` = down the label); length `n`, ignored on text lines.
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            :func:`toolpath_pitch_charges`); empty = no slot on the label.

    Returns:
        One pitch per gap (length `min(n - 1, len(line_spacings))`), in
        inches. Negative spacings are clamped to `0.0`.
    """
    charges = toolpath_pitch_charges(
        line_heights,
        toolpath_lines,
        toolpath_offsets,
        inline_above=inline_above,
        inline_below=inline_below,
    )
    return [
        float(charge) + max(0.0, float(spacing)) for charge, spacing in zip(charges, line_spacings)
    ]


def toolpath_pitch_charges(
    pitch_basis: Sequence[float],
    toolpath_lines: Sequence[bool],
    toolpath_offsets: Sequence[float] = (),
    *,
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> List[float]:
    """Return the pitch basis with imported toolpath ink charged to its own side.

    :func:`baseline_pitch` charges the gap below line `i` with that line's nominal
    (cap) height: the cap band carries the baseline down to the next line's ink
    top, and `line_spacing` is the air gap from a baseline to that ink top. That
    proxy is exact for text. It is NOT true of an imported ``toolpath`` item,
    whose ink is a block that rises its full height ABOVE its baseline and hangs
    NOTHING below it. Under the legacy charge its height is spent on the gap
    BELOW (the following line is pushed away by the whole artwork height) while
    the gap ABOVE stays short by that same amount -- an engraved overlap under
    the line above and a gap twice the requested spacing above the next one.

    This re-charges each gap from the band that actually borders it: a gap that
    touches an imported item is carried by the item's FULL height (its ink rises
    that high above its baseline), the same way a text gap is carried by the cap
    band -- so the air gap on both sides of the item is the requested spacing
    (minus the intruding descender of a text line above it, exactly as the
    historical model documents). Text-only labels are untouched -- the identity
    map -- so every existing job renders bit-identically.

    Args:
        pitch_basis: The per-line pitch basis (the cap height for text, the
            geometry height for an imported item). Length `n`.
        toolpath_lines: Per line, whether it is an imported toolpath item.
            Length `n` (a shorter sequence pads with ``False``).
        toolpath_offsets: Per line, the item's authored ``translate_y`` in
            inches (``+`` = down the label). Length `n` (a shorter sequence
            pads with ``0.0``); ignored on a text line. A nudged item must be
            charged where its ink lands: shifting it ``0.3`` in down moves its
            top ``0.3`` in closer to the line above and hangs its ink ``0.3``
            in below the baseline, so the gap below has to carry that too.
        inline_above: Per line, the tallest inline ``<toolpath>`` slot's ink
            ABOVE that line's baseline, inches (see
            :func:`inline_ink_deltas`). Length `n` (a shorter sequence pads
            with ``0.0``). It joins the charge of the gap ABOVE the line, the
            way the cap band does.
        inline_below: Per line, the deepest inline slot's ink BELOW that line's
            baseline, inches. Length `n` (a shorter sequence pads with
            ``0.0``). It joins the charge of the gap BELOW the line, the way a
            descender does (the pitch model's cap-band charge carries no
            descender, so a slot's hang is the ink this model can see).

    Returns:
        The per-line charge list (length `n`) to pass on as the pitch basis: the
        gap below line `i` becomes `charge[i] + line_spacings[i]`.
    """
    heights = [float(value) for value in pitch_basis]
    flags = [bool(flag) for flag in toolpath_lines]
    flags += [False] * (len(heights) - len(flags))
    offsets = [float(value) for value in toolpath_offsets]
    offsets += [0.0] * (len(heights) - len(offsets))
    inline_rise = [max(0.0, float(value)) for value in inline_above]
    inline_rise += [0.0] * (len(heights) - len(inline_rise))
    inline_hang = [max(0.0, float(value)) for value in inline_below]
    inline_hang += [0.0] * (len(heights) - len(inline_hang))
    if not any(flags) and not any(inline_rise) and not any(inline_hang):
        return heights
    # Each gap is charged from the band that borders it, exactly as the
    # cap-height model charges a text gap with the cap band. Measured from a
    # line's own baseline: an item's ink spans `[-below, +above]` (unshifted it
    # rises its whole height and hangs nothing), and a text line's spans
    # `[-0, +cap]` (the historical model charges no descender).
    above = [
        max(0.0, height - offset) if flag else height
        for height, offset, flag in zip(heights, offsets, flags)
    ]
    below = [max(0.0, offset) if flag else 0.0 for offset, flag in zip(offsets, flags)]
    charges: List[float] = []
    for index, height in enumerate(heights):
        if index + 1 >= len(heights):
            charges.append(height)  # no gap below the last line
            continue
        upper_item, lower_item = flags[index], flags[index + 1]
        # An inline <toolpath> slot is ink AT its own line's baseline, so it
        # intrudes into the gap ABOVE that line (its ink top rises there) and
        # into the gap below it only by the ink it hangs below the baseline.
        # The rise is a maximum against the band already carrying the gap (an
        # ink top is one height, and an item's block contains its slot); the
        # hang is additive, because the cap-band model charges no descender at
        # all, so a slot's hang is ink this model can otherwise not see. Every
        # inline term is `0.0` on a slot-free line, so a label with no slot --
        # every existing job -- is the identity map.
        rise = inline_rise[index + 1]
        hang_prev = inline_hang[index]
        if not upper_item and not lower_item:
            # Text closing a text gap: the historical cap-band charge, plus the
            # slot ink that borders this gap.
            charges.append(max(height, rise) + hang_prev)
        elif upper_item and not lower_item:
            # The gap below an item is carried by the LOWER text line's own
            # band, plus any ink the item hangs below its baseline (a downward
            # nudge eats the air gap, so the next line has to move down).
            charges.append(max(heights[index + 1], rise) + below[index])
        elif upper_item and lower_item:
            # Item to item: the item above hangs `below[i]`, the item below
            # rises `above[i+1]` from its own baseline (its own slot ink is
            # inside its band, so it is a maximum, not a sum).
            charges.append(max(above[index + 1], rise) + below[index])
        else:
            # Text above an item: the item's nudged height carries the gap
            # (the historical charge for the unshifted case), plus a slot on the
            # item line that towers over the item's own block.
            charges.append(max(above[index + 1], rise) + hang_prev)
    return charges


def baseline_offsets(
    line_heights: Sequence[float],
    line_spacings: Sequence[float],
    *,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> list[float]:
    """Return each line's baseline Y in a baseline-stacked block.

    Coordinates are `+y` up with the **first** baseline at `0.0`, so the
    offsets are non-increasing (each line sits one pitch below the previous
    one). Callers translate the block as a whole; only the relative offsets
    matter.

    Args:
        line_heights: Nominal text height of each line in inches. Length `n`.
        line_spacings: Spacing below each line except the last, in inches.
        toolpath_lines: Per line, whether it is an imported toolpath item (see
            :func:`baseline_pitch`; empty = the historical cap-height model).
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            :func:`toolpath_pitch_charges`); empty = no slot on the label.

    Returns:
        One baseline Y per line (length `len(line_heights)`), in inches.
    """
    offsets = [0.0]
    for pitch in baseline_pitch(
        line_heights,
        line_spacings,
        toolpath_lines=toolpath_lines,
        inline_above=inline_above,
        inline_below=inline_below,
    ):
        offsets.append(offsets[-1] - pitch)
    return offsets


def baseline_block_height(
    line_heights: Sequence[float],
    ascenders: Sequence[float],
    descenders: Sequence[float],
    line_spacings: Sequence[float],
    *,
    charge_descenders: bool = True,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> float:
    """Return the ink height of a baseline-stacked text block.

    Args:
        line_heights: Nominal text height of each line in inches. Length `n`.
        ascenders: Ink extent above each line's baseline, in inches (`A_i`,
            non-negative). Length `n`.
        descenders: Ink depth below each line's baseline, in inches (`D_i`,
            non-negative). Length `n`.
        line_spacings: Spacing below each line except the last, in inches.
        charge_descenders: When `True` (the default) the block's bottom is
            its deepest descender, so descenders claim a share of the inner
            content height. When `False` the bottom is the **lowest
            baseline** -- the block is measured as its baseline-to-capline
            band, which is what a band-centered label fits to the margins
            (descenders hang into the bottom margin, where the
            descending-character relief handles them).
        toolpath_lines: Per line, whether it is an imported toolpath item (see
            :func:`baseline_pitch`; empty = the historical cap-height model).
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            :func:`toolpath_pitch_charges`); empty = no slot on the label.

    Returns:
        The distance from the block's highest ink point to its lowest, in
        inches. Equal to the ink-box height when every descender is `0.0`
        and every ascender equals its line's nominal height.
    """
    offsets = baseline_offsets(
        line_heights,
        line_spacings,
        toolpath_lines=toolpath_lines,
        inline_above=inline_above,
        inline_below=inline_below,
    )
    top = max(offset + ascender for offset, ascender in zip(offsets, ascenders))
    if charge_descenders:
        bottom = min(offset - descender for offset, descender in zip(offsets, descenders))
    else:
        bottom = min(offsets)
    return top - bottom


def _solve_monotone_root(
    function: Callable[[float], float],
    lower: float,
    upper: float,
) -> float:
    """Bisect a non-decreasing function's root inside `[lower, upper]`.

    Args:
        function: Non-decreasing objective; the root is where it reaches
            `0.0`.
        lower: Lower bracket; `function(lower) <= 0` is expected (the
            largest admissible value).
        upper: Upper bracket; `function(upper) >= 0` is expected.

    Returns:
        The largest admissible value (`function(value) <= 0`) found, within
        :data:`_BISECTION_TOLERANCE`.
    """
    if function(lower) >= 0.0:
        return lower
    for _ in range(_BISECTION_MAX_ITERATIONS):
        middle = (lower + upper) / 2.0
        if upper - lower <= _BISECTION_TOLERANCE:
            break
        if function(middle) <= 0.0:
            lower = middle
        else:
            upper = middle
    return lower


def fit_baseline_spacing_to_margins(
    line_heights: Sequence[float],
    ascenders: Sequence[float],
    descenders: Sequence[float],
    line_spacings: Sequence[float],
    available_height: float,
    *,
    charge_descenders: bool = True,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> list[float]:
    """Shrink baseline-stacked spacing so the descender-extended block fits.

    The baseline-spacing counterpart of :func:`fit_line_spacing_to_margins`:
    margins take precedence over requested spacing, and the spacings are
    scaled down by one common factor (never increased, floor `0.0`) until
    the block's **ink** height -- which includes the descenders hanging into
    the gaps -- fits `available_height`. Because that height is convex and
    non-decreasing in the scale factor, the factor is found by bisection
    rather than the linear closed form.

    Args:
        line_heights: Nominal text height of each line in inches. Length `n`.
        ascenders: Ink extent above each line's baseline, in inches.
        descenders: Ink depth below each line's baseline, in inches.
        line_spacings: Spacing below each line except the last, in inches.
        available_height: Inner content height in inches (label height minus
            both vertical margins).
        toolpath_lines: Per line, whether it is an imported toolpath item (see
            :func:`baseline_pitch`; empty = the historical cap-height model).
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            :func:`toolpath_pitch_charges`); empty = no slot on the label.

    Returns:
        A new list of spacings. Equal to the (clamped) input when the block
        already fits; proportionally reduced otherwise. When the block
        overflows even with zero spacing, every spacing collapses to `0.0`
        and the block still overflows (text height is never reduced).
    """
    spacings = [max(0.0, float(s)) for s in line_spacings]
    if not spacings:
        return spacings

    def height_at(factor: float) -> float:
        return baseline_block_height(
            line_heights,
            ascenders,
            descenders,
            [s * factor for s in spacings],
            charge_descenders=charge_descenders,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )

    if height_at(1.0) <= available_height:
        return spacings
    total_spacing = sum(spacings)
    if total_spacing <= 0.0:
        return spacings

    factor = _solve_monotone_root(lambda t: height_at(t) - available_height, 0.0, 1.0)
    return [s * factor for s in spacings]


def solve_baseline_spacing_to_fill(
    line_heights: Sequence[float],
    ascenders: Sequence[float],
    descenders: Sequence[float],
    available_height: float,
    *,
    charge_descenders: bool = True,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> float:
    """Return the uniform spacing that fills `available_height` exactly.

    Auto line spacing under baseline stacking (explicit `v_margin`): every
    gap gets the same spacing, chosen so the block's ink height -- descenders
    included -- equals the inner content height. This is the render-accurate
    counterpart of the ink-box arithmetic in
    :func:`_resolve_auto_line_spacing`, which divides the space freed by the
    *nominal* heights and therefore ignores how far a line's descenders reach
    below its baseline.

    Args:
        line_heights: Nominal text height of each line in inches. Length `n`.
        ascenders: Ink extent above each line's baseline, in inches.
        descenders: Ink depth below each line's baseline, in inches.
        available_height: Inner content height in inches.
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            :func:`toolpath_pitch_charges`); empty = no slot on the label.


    Returns:
        The uniform spacing in inches (`0.0` when the block overflows even
        with no spacing, mirroring the ink-box path's `max(0.0, ...)`).
    """
    if len(line_heights) < 2:
        return 0.0

    def height_at(spacing: float) -> float:
        gaps = [spacing] * (len(line_heights) - 1)
        return baseline_block_height(
            line_heights,
            ascenders,
            descenders,
            gaps,
            charge_descenders=charge_descenders,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )

    if height_at(0.0) >= available_height:
        return 0.0
    return _solve_monotone_root(lambda s: height_at(s) - available_height, 0.0, available_height)


def solve_baseline_spacing_to_ratio(
    label_height: float,
    line_heights: Sequence[float],
    ascenders: Sequence[float],
    descenders: Sequence[float],
    interline_to_top_bottom_ratio: float,
    *,
    charge_descenders: bool = True,
    toolpath_lines: Sequence[bool] = (),
    inline_above: Sequence[float] = (),
    inline_below: Sequence[float] = (),
) -> tuple[float, float]:
    """Return `(interline_spacing, v_margin)` for ratio-balanced gaps.

    Auto line spacing **and** auto `v_margin` under baseline stacking: the
    top and bottom gaps are equal, every inter-line gap is that gap scaled by
    `interline_to_top_bottom_ratio`, and the three together fill the label.
    The equation solved is `label_height = 2 * gap + block_height(pitch_i =
    line_heights[i] + ratio * gap)` -- the render-accurate form of the
    nominal-height division used by :func:`_resolve_auto_line_spacing`.

    Args:
        label_height: Final label height in inches (outer boundary).
        line_heights: Nominal text height of each line in inches. Length `n`.
        ascenders: Ink extent above each line's baseline, in inches.
        descenders: Ink depth below each line's baseline, in inches.
        interline_to_top_bottom_ratio: Inter-line gap as a multiple of the
            top/bottom gap. `1.0` makes every gap equal.
        inline_above: Per line, an inline <toolpath> slot's ink above its
            baseline, `inline_below` its ink below (see
            :func:`toolpath_pitch_charges`); empty = no slot on the label.

    Returns:
        `(interline_spacing, v_margin)` in inches. Single-line content
        returns `(0.0, label_height / 2.0)` (no gaps; the ink centers).
    """
    if len(line_heights) < 2:
        return 0.0, label_height / 2.0

    ratio = max(0.0, float(interline_to_top_bottom_ratio))

    def total_at(gap: float) -> float:
        gaps = [gap * ratio] * (len(line_heights) - 1)
        return 2.0 * gap + baseline_block_height(
            line_heights,
            ascenders,
            descenders,
            gaps,
            charge_descenders=charge_descenders,
            toolpath_lines=toolpath_lines,
            inline_above=inline_above,
            inline_below=inline_below,
        )

    gap = _solve_monotone_root(lambda g: total_at(g) - label_height, 0.0, label_height)
    return gap * ratio, gap


def compute_horizontal_scale(
    rendered_width: float,
    available_width: float,
    max_h_compress: float,
    *,
    natural_width: Optional[float] = None,
) -> float:
    """Compute the uniform horizontal scale factor for one rendered line.

    Margin precedence for width: when a rendered line is wider than the
    label's inner content area, the line is compressed horizontally (never
    stretched, never taller) down to the available width. Compression is
    bounded by the resolved `max_h_compress` fraction, so a line is never
    squeezed below `(1 - max_h_compress)` of its natural width. When the
    limit cannot fully resolve the overflow, the returned factor still
    compresses as far as allowed and the caller is responsible for logging
    the residual overflow.

    Args:
        rendered_width: Measured rendered line width in inches (must be
            positive for any scaling to apply).
        available_width: Inner content width in inches (label width minus
            both margins).
        max_h_compress: Maximum compression fraction in `[0.0, 1.0]`.
            `0.0` disables compression; `0.5` allows squeezing to 50%
            of natural width.
        natural_width: Width the fit is MEASURED AGAINST, in inches; defaults
            to `rendered_width`. A `<space>` line whose minima collapse is
            naturally narrower than the width it renders at, and the collapsed
            gaps are width the TEXT may keep -- so the ratio is
            `available_width / natural_width`, not `/ rendered_width`. The
            floor is expressed against `rendered_width`, which is the ink
            actually being scaled.

    Returns:
        A scale factor in `[1 - max_h_compress, 1.0]`. `1.0` means no
        compression (the line fits or compression is disabled).
    """
    limit = min(max(0.0, max_h_compress), 1.0)
    if limit <= 0.0 or rendered_width <= 0.0:
        return 1.0
    basis = rendered_width if natural_width is None else natural_width
    if basis <= available_width:
        return 1.0
    needed = available_width / basis
    floor = 1.0 - limit
    return max(needed, floor)


def ellipse_content_inset(
    width: float,
    height: float,
    h_margin: float,
    v_margin: float,
) -> tuple[float, float]:
    """Inner content extents of a `round` (elliptical) label, in inches.

    The margin on a round label applies **radially**: content must stay
    `margin` away from the engraved boundary stroke, not sit inside a box
    inset from the enclosing rectangle. The boundary is the ellipse with
    semi-axes `a = width / 2` and `b = height / 2`; keeping `m` of air
    from that curve gives the concentric **inset ellipse** with semi-axes
    `a - h_margin` and `b - v_margin` (exact for a circle, the standard
    inset for a general ellipse).

    Text stacks as a centered, axis-aligned block, so the radial rule
    constrains the block's **corners**: they must lie on or inside the inset
    ellipse. The returned extents are the largest centered block of the
    label's own aspect ratio whose corners sit exactly on the inset ellipse
    -- at parametric angle `theta` the inscribed block is
    `2 a' cos(theta)` by `2 b' sin(theta)`, and fixing the aspect picks
    `theta` in closed form. The result is strictly smaller than the
    rectangular inset `width - 2 h_margin` by `height - 2 v_margin`,
    which is exactly the point of the radial rule: near the ellipse's
    shoulders there is far less room than a box inset assumes.

    **Not applied while rendering.** `type: round` labels trust the
    user-specified margins directly (fix 4757694): recomputing the local
    margins from this inset double-applies the margin and spuriously
    compresses text that already fits. This function ships as the tested
    geometry primitive for the inset rule (and the reference contract for
    :func:`rounded_rect_content_inset`, which IS applied for
    `0 < fraction < 1`); do not wire it back into
    `label_renderer._render_positioned_lines`.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).
        h_margin: Horizontal (X-direction) margin in inches (>= 0).
        v_margin: Vertical (Y-direction) margin in inches (>= 0).

    Returns:
        `(inner_width, inner_height)` in inches. `(0.0, 0.0)` when a
        margin reaches past the centre (the inset ellipse vanishes).
    """
    semi_a = width / 2.0 - h_margin
    semi_b = height / 2.0 - v_margin
    if semi_a <= 0.0 or semi_b <= 0.0:
        return 0.0, 0.0

    # Largest centered block of the label's aspect ratio inscribed in the
    # inset ellipse: W / H == width / height with (W / 2a')^2 + (H / 2b')^2
    # == 1. Substituting W = 2 a' cos(t), H = 2 b' sin(t) gives the closed
    # form below (no degenerate case: both semi-axes are positive here).
    aspect = width / height
    # tan(t) = a' / (aspect * b')
    theta = math.atan2(semi_a, aspect * semi_b)
    inner_width = 2.0 * semi_a * math.cos(theta)
    inner_height = 2.0 * semi_b * math.sin(theta)
    return inner_width, inner_height


# ---------------------------------------------------------------------------
# Rounded-rectangle border geometry (`rounded_rectangle_fraction`)
# ---------------------------------------------------------------------------

# Corner exponent of the smoothed-stadium limit (`rounded_rectangle_fraction
# == 1.0`, `rounded_rectangle_proportional == False`, non-square label).
# The corner patches fully round the short edges and meet at their midpoints;
# a quarter-circle (n = 2) would join the long-edge straights with a
# curvature jump, so the exponent is clamped above 2, where the patch
# curvature at its axis vertices is exactly zero and the whole boundary
# stays G2.
STADIUM_G2_EXPONENT: float = 4.0


@dataclass(frozen=True)
class RoundedRectCorner:
    """Corner-patch geometry of a rounded-rectangle border.

    Attributes:
        rx: Corner patch semi-axis along X (the rounding distance measured
            along the label's width), inches.
        ry: Corner patch semi-axis along Y (the rounding distance measured
            along the label's height), inches.
        exponent: Superellipse exponent `n` of the corner patch
            `|X / rx| ^ n + |Y / ry| ^ n = 1`. `2 / fraction` for
            `0 < fraction <= 1` (so `fraction -> 0` is the sharp
            rectangle and `fraction == 1` is the exact ellipse), and
            :data:`STADIUM_G2_EXPONENT` in the smoothed-stadium limit.
    """

    rx: float
    ry: float
    exponent: float


def rounded_rect_corner_params(
    width: float,
    height: float,
    fraction: float,
    proportional: bool,
) -> Optional[RoundedRectCorner]:
    """Corner-patch parameters of a rounded-rectangle border, in inches.

    The boundary is four straight edges joined by four **superellipse
    quadrants** `|X / rx| ^ n + |Y / ry| ^ n = 1`. For `n > 2` the curve's
    curvature at its axis vertices is exactly zero (near a vertex
    `x = rx - c * y ^ n`, so `kappa` scales as `y ^ (n - 2) -> 0`) and
    its tangent there is exactly axis-aligned, so the straight edges (zero
    curvature) join the patches with **continuously varying curvature** --
    the G2 continuity a circular fillet cannot provide.

    The exponent `n = 2 / fraction` pins the endpoints of the family:

    * `fraction == 0` -- `n -> infinity`: the sharp rectangle (this
      function returns `None`; the renderer keeps the historical
      unsampled border).
    * `fraction == 0.5` -- `n == 4`: the classic squircle corner.
    * `fraction == 1` -- `n == 2`: the exact ellipse (a circle on a
      square), identical to `type: round`.

    The rounding distance follows the two cascade modes:

    * `proportional == False` (the default) -- one **identical** rounding
      distance on every side, set by the shorter edge:
      `rx = ry = fraction * min(width, height) / 2`. A 4x8 label at
      `0.5` rounds 2in (50%) of the 4in sides, starting 1in from each
      corner.
    * `proportional == True` -- the fraction applies to each dimension:
      `rx = fraction * width / 2`, `ry = fraction * height / 2`, so the
      same 4x8 label rounds 50% of the 8in side too.

    The one degenerate endpoint is `fraction == 1` with
    `proportional == False` on a non-square: the short edges are fully
    rounded and the long edges keep straight sections (a stadium). A
    quarter-circle there would break G2 at the four junctions, so the
    exponent is clamped to :data:`STADIUM_G2_EXPONENT` -- a smoothed
    stadium.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).
        fraction: Corner rounding fraction in `[0.0, 1.0]`.
        proportional: Proportional (true) or equal-distance (false) rounding.

    Returns:
        The corner parameters, or `None` when the border is the sharp
        rectangle (`fraction <= 0`, a non-finite fraction, or a
        degenerate size).
    """
    if not (width > 0.0) or not (height > 0.0):
        return None
    if not math.isfinite(fraction) or fraction <= 0.0:
        return None

    shorter = min(width, height)
    if proportional:
        rx = fraction * width / 2.0
        ry = fraction * height / 2.0
    else:
        rx = fraction * shorter / 2.0
        ry = fraction * shorter / 2.0

    # Guard the degenerate float endpoints: a patch can never exceed its own
    # semi-axis, and a zero semi-axis is the sharp rectangle.
    rx = min(rx, width / 2.0)
    ry = min(ry, height / 2.0)
    if rx <= 0.0 or ry <= 0.0:
        return None

    exponent = 2.0 / fraction
    # The stadium limit: the patches meet at the short edges' midpoints and
    # join the long-edge straights. A quarter-circle (n == 2) has curvature
    # 1 / r at its vertices -- a jump against the straights -- so clamp
    # above 2.
    stadium_limit = (
        math.isclose(fraction, 1.0) and not proportional and not math.isclose(width, height)
    )
    if stadium_limit:
        exponent = STADIUM_G2_EXPONENT
    return RoundedRectCorner(rx=rx, ry=ry, exponent=max(exponent, 2.0))


def rounded_rect_content_inset(
    width: float,
    height: float,
    h_margin: float,
    v_margin: float,
    corner: RoundedRectCorner,
) -> Tuple[float, float]:
    """Inner content extents of a rounded-rectangle label, in inches.

    The margin on a rounded label applies to the **engraved boundary**, not
    to the enclosing rectangle: content must stay `margin` away from the
    rounded stroke, so the rectangular inset overstates the room near the
    corners (the rounding cuts that material away). The rule mirrors
    :func:`ellipse_content_inset`: text stacks as a centered, axis-aligned
    block, so the constraint lands on the block's **corners**, which must
    lie on or inside the inset boundary. The returned extents are the
    largest centered block of the label's own aspect ratio satisfying that.

    The inset boundary is the centered rounded rectangle with half-extents
    `width / 2 - h_margin` by `height / 2 - v_margin` and corner radii
    shrunk by `min(h_margin, v_margin)` -- the standard superellipse
    erosion, exact for a circle and for the straight-edge parts, and the
    same standard inset :func:`ellipse_content_inset` applies to an ellipse.

    Args:
        width: Label width in inches (> 0).
        height: Label height in inches (> 0).
        h_margin: Horizontal (X-direction) margin in inches (>= 0).
        v_margin: Vertical (Y-direction) margin in inches (>= 0).
        corner: The label's corner parameters (never `None` here -- the
            sharp rectangle keeps the plain rectangular inset).

    Returns:
        `(inner_width, inner_height)` in inches. `(0.0, 0.0)` when a
        margin reaches past the centre.
    """
    semi_x = width / 2.0 - h_margin
    semi_y = height / 2.0 - v_margin
    if semi_x <= 0.0 or semi_y <= 0.0:
        return 0.0, 0.0

    shrink = min(h_margin, v_margin)
    rx = corner.rx - shrink
    ry = corner.ry - shrink
    # A fully-spent inset radius means the inset boundary is the plain inset
    # rectangle: the rectangular rule is exact.
    if rx <= 0.0 or ry <= 0.0:
        return 2.0 * semi_x, 2.0 * semi_y

    exponent = corner.exponent
    aspect = width / height
    # The block's corner is `(aspect * v, v)` about the centre (the label's
    # own aspect, the ellipse-inset rule). Both corner-patch coordinates grow
    # monotonically with v, so the fit test is monotone -- bisect.
    v_max = min(semi_y, semi_x / aspect)

    def fits(v: float) -> bool:
        u = aspect * v
        dx = max(u - (semi_x - rx), 0.0) / rx
        dy = max(v - (semi_y - ry), 0.0) / ry
        inside: bool = dx**exponent + dy**exponent <= 1.0
        return inside

    if fits(v_max):
        return 2.0 * min(semi_x, aspect * v_max), 2.0 * v_max
    low, high = 0.0, v_max
    for _ in range(100):
        mid = (low + high) / 2.0
        if fits(mid):
            low = mid
        else:
            high = mid
        if high - low < 1e-12:
            break
    inner_height = 2.0 * low
    inner_width = min(2.0 * semi_x, inner_height * aspect)
    return inner_width, inner_height


def compute_horizontal_offset(
    rendered_width: float,
    available_width: float,
    margin: float,
    alignment: str,
    hole_aware_h_shift: float = 0.0,
    edge_margin: float = 0.0,
) -> float:
    """Compute the target left-edge X for a rendered line inside the margin box.

    The label's inner content area spans `[margin, margin +
    available_width]`. The alignment anchors the rendered line within
    that span:

    - `"left"`: the line's left-most point sits precisely at the left
      margin (`margin`), plus any collision-avoidance `edge_margin`.
    - `"right"`: the line's right-most point sits precisely at the right
      margin (`margin + available_width`), minus any `edge_margin`.
    - `"center"` (default): the line is centered within the span, plus any
      hole-aware horizontal shift. `edge_margin` is inert (a centered line
      has no anchored edge to slide).

    When the line is wider than the available width (e.g. compression is
    disabled), `"center"` overflows symmetrically and `"left"` /
    `"right"` keep their respective margin edges anchored, spilling out
    the opposite side. The hole-aware shift applies only to center-aligned
    text; fixed-edge alignment (`"left"` / `"right"`) ignores the shift.

    Args:
        rendered_width: Measured rendered line width in inches.
        available_width: Inner content width in inches (label width minus
            both margins).
        margin: Resolved label margin in inches (left inner edge position).
        alignment: One of `"left"`, `"center"` or `"right"`. Unknown
            values fall back to `"center"`.
        hole_aware_h_shift: Optional horizontal shift in inches to account for
            asymmetric left/right holes (positive = rightward). Applied only
            when `alignment` is `"center"`; fixed-edge alignment ignores it.
            `0.0` (the default) applies no shift.
        edge_margin: Extra margin in inches on the line's anchored edge (the
            text-hole collision-avoidance slide: `left` slides the line
            rightward, `right` slides it leftward). Applied only to fixed-edge
            alignment, and clamped so a line that fits the content area is
            never pushed out of it. `0.0` (the default) applies no slide.

    Returns:
        The X coordinate where the line's left-most point (its `min_x`)
        should be translated to.
    """
    if alignment == "left":
        target = margin + edge_margin
        if edge_margin > 0.0 and rendered_width <= available_width:
            # Never slide a fitting line past the right inner margin.
            target = min(target, margin + available_width - rendered_width)
        return target
    if alignment == "right":
        target = margin + available_width - edge_margin - rendered_width
        if edge_margin > 0.0 and rendered_width <= available_width:
            # Never slide a fitting line past the left inner margin.
            target = max(target, margin)
        return target
    # Center alignment: apply hole-aware shift
    center_x = (available_width - rendered_width) / 2.0 + hole_aware_h_shift
    return margin + center_x


def _shape_inscribed_height(
    width: float,
    height: float,
    h_margin: float,
    v_margin: float,
    shape_type: str,
    rounded_fraction: float,
    rounded_proportional: bool,
) -> float:
    """Vertical extent a text stack may fill at a given vertical margin.

    A plain rectangle gives the familiar ``height - 2 * v_margin``. A rounded
    rectangle loses its corners and an ellipse erodes radially, so the inner box
    shrinks **faster** than the margin charges: a fully rounded 6in square is a
    circle, and its inscribed box measures 4.243in before any margin is taken.
    Filling the flat box instead parks the outermost lines inside the boundary
    curve, where the descending-character relief shrinks their edge glyphs to
    clear the border -- the visible symptom on a round tag.

    Args:
        width: The label's final width in inches.
        height: The label's final height in inches.
        h_margin: Horizontal margin in inches (it costs width, not height, and
            the shape's corner geometry reads both).
        v_margin: Vertical margin in inches.
        shape_type: The resolved boundary shape (`LabelShape` value).
        rounded_fraction: Resolved rectangular-border corner rounding.
        rounded_proportional: Whether that rounding is per-dimension.

    Returns:
        The inscribed box's height in inches (never negative).
    """
    if shape_type == LabelShape.ROUND.value:
        _inner_w, inner_h = ellipse_content_inset(width, height, h_margin, v_margin)
    else:
        corner = rounded_rect_corner_params(width, height, rounded_fraction, rounded_proportional)
        if corner is None:
            inner_h = height - 2.0 * v_margin
        else:
            _inner_w, inner_h = rounded_rect_content_inset(
                width, height, h_margin, v_margin, corner
            )
    return max(0.0, inner_h)


# Fixed-point bounds for the shape-aware vertical fill. The inscribed box is
# monotone in the margin and shrinks no faster than the fill equation grows it,
# so the iteration contracts; the tolerance is far below a plotter unit, so a
# converged label emits identically to one solved exactly.
_SHAPE_FILL_MAX_PASSES: int = 12
_SHAPE_FILL_TOLERANCE_INCHES: float = 1e-9


def _resolve_auto_line_spacing(
    content: list[ResolvedTextLine],
    label_height: float,
    v_margin_explicit: Optional[float],
    boundary_hole_cutter: float,
    label_id: str,
    interline_to_top_bottom_ratio: float = 1.0,
    use_baseline_spacing: bool = False,
    extents_probe: Optional[LineExtentsProbe] = None,
    charge_descenders: bool = True,
    label_width: float = 0.0,
    h_margin: float = 0.0,
    shape_type: str = LabelShape.RECT.value,
    rounded_fraction: float = 0.0,
    rounded_proportional: bool = False,
) -> tuple[list[ResolvedTextLine], Optional[float]]:
    """Resolve any auto line spacing values in content.

    When `line_spacing="auto"`, spacing is calculated such that all lines
    have equal functional spacing (or proportional spacing if a ratio > 1.0
    is provided). If `v_margin` is explicitly specified, it is honored and
    `line_spacing` is calculated to fill the remaining space. If `v_margin`
    is not explicitly specified, the functional `v_margin` is set equal to
    the inter-line spacing (or scaled by the ratio).

    Cutter width is a horizontal measure (stroke width) and does not affect
    vertical line spacing. The calculation divides available vertical space
    among inter-line gaps and top/bottom margins, with the ratio controlling
    their relative sizes.

    **The boundary shape is part of the available space.** A rounded rectangle
    loses its corners and an ellipse erodes radially, so the box a stack can
    occupy shrinks faster than the vertical margin does; the fill equation is
    solved against that inscribed box (see :func:`_shape_inscribed_height`),
    not the flat ``height - 2 * v_margin``. Filling the flat box parks the
    outer lines inside the boundary curve, where the descending-character
    relief shrinks their edge glyphs to clear the border. A plain rectangle
    (`shape_type="rect"`, `rounded_fraction=0.0`) takes the original flat-box
    path, so rectangular labels resolve bit-identically.

    Baseline spacing (`use_baseline_spacing` with an `extents_probe`)
    fills the same space against the block's **ink** height instead of the sum
    of nominal heights: each line's real ascender/descender extents are
    measured through the probe, so a line whose glyphs hang below the baseline
    claims its share of the space up front. The auto spacing is then the value
    that makes the descender-extended block fill the inner area exactly, which
    keeps the render-time clamp (:func:`fit_baseline_spacing_to_margins`)
    silent. Without a probe the nominal-height arithmetic below runs unchanged
    (no renders are paid for).

    Args:
        content: Fully resolved text lines (with line_spacing=-1.0 for auto).
        label_height: Final label height in inches (outer boundary).
        v_margin_explicit: The explicitly specified v_margin, or None if
            v_margin was determined by cascading through margins/defaults.
        boundary_hole_cutter: Cutter diameter used for hole/boundary cutting.
        label_id: Identifier used in log messages.
        interline_to_top_bottom_ratio: Ratio controlling inter-line spacing
            relative to top/bottom margins. Default 1.0 makes all gaps equal.
            Values > 1.0 increase inter-line spacing at the expense of
            top/bottom margins.
        use_baseline_spacing: Resolve auto spacing against the baseline-stacked
            ink height (see above). Takes effect only with `extents_probe`.
        extents_probe: Optional probe measuring a line's
            `(ascender, descender)` ink extents in inches.
        charge_descenders: When `False` (band-centered labels) the fill
            equation sizes the space against the baseline-to-capline band, so
            descenders are NOT charged to the inner area -- they hang into the
            bottom margin for the descending-character relief to handle.
        label_width: Final label width in inches, with `h_margin`, `shape_type`,
            `rounded_fraction` and `rounded_proportional` used for the
            boundary-aware fill (see below). `0.0` with a plain rectangle keeps
            the historic flat-box arithmetic untouched.
        h_margin: Resolved horizontal margin in inches (the shape's corner
            geometry reads both axes).
        shape_type: The resolved boundary shape (`LabelShape` value).
        rounded_fraction: Resolved rectangular-border corner rounding; `0.0`
            (a plain rectangle) means the fill uses the full label height.
        rounded_proportional: Whether that rounding is per-dimension.

    Returns:
        A tuple of (updated_content, calculated_v_margin). calculated_v_margin
        is non-None only when v_margin was not explicitly specified (auto mode),
        in which case it should replace the default v_margin.
    """
    if len(content) < 1:
        return content, None

    # Check if any lines have auto spacing (sentinel value -1.0)
    auto_indices = [i for i, line in enumerate(content) if line.line_spacing < 0.0]
    if not auto_indices:
        return content, None

    # Single-line content with auto spacing: zero spacing, no lines after it
    if len(content) == 1:
        if auto_indices:
            updated_content = [replace(content[0], line_spacing=0.0)]
            return updated_content, None
        else:
            return content, None

    # If only some lines have auto spacing (mixed), convert all to auto for consistency
    if len(auto_indices) != len(content):
        logger.warning(
            "Label %s: mixed auto and explicit line_spacing detected; treating all lines as auto.",
            label_id,
        )
        auto_indices = list(range(len(content)))

    line_heights = [line.nominal_text_height for line in content]
    total_line_height = sum(line_heights)
    num_lines = len(content)

    # Baseline spacing measures the real ink extents once (callers memoize the
    # probe, so a label's lines render at most once) and solves the fill
    # equation against the descender-extended block height. Its pitch basis is
    # the line's cap height (`toolpath_text_height`) -- a per-font constant
    # independent of the line's own characters -- which is exactly what the
    # renderer stacks by.
    baseline_extents: Optional[tuple[list[float], list[float]]] = None
    baseline_heights: Optional[list[float]] = None
    baseline_toolpaths: list[bool] = []
    if use_baseline_spacing and extents_probe is not None and num_lines > 1:
        measured = [extents_probe(line) for line in content]
        baseline_extents = ([a for a, _d in measured], [d for _a, d in measured])
        baseline_heights = [line.toolpath_text_height for line in content]
        baseline_toolpaths = [line.toolpath is not None for line in content]
    inline_above: list[float] = []
    inline_below: list[float] = []
    if any(line.has_inline_toolpath for line in content):
        # An inline slot is ink at its own baseline: its ink is charged to
        # the gaps it borders (see `inline_pitch_charges`). A slot-free
        # label keeps the empty sequences, which the pitch model reads as
        # 'nothing to charge' -- the identity, so every existing label
        # resolves bit-identically.
        inline_above, inline_below = inline_pitch_charges(content)

    calculated_v_margin: Optional[float] = None

    def inscribed_height(v_margin: float) -> float:
        """Vertical box the stack may fill at `v_margin`, boundary aware."""
        return _shape_inscribed_height(
            label_width,
            label_height,
            h_margin,
            v_margin,
            shape_type,
            rounded_fraction,
            rounded_proportional,
        )

    # A plain rectangle's inscribed box IS `height - 2 * v_margin`, which is what
    # the historic flat-box arithmetic already computes, so only a rounded
    # rectangle or an ellipse takes the boundary-aware path below.
    shape_shrinks = shape_type == LabelShape.ROUND.value or rounded_fraction > 0.0

    if v_margin_explicit is not None:
        # Explicit v_margin: calculate line_spacing to fill the remaining space
        available_height = (
            inscribed_height(v_margin_explicit)
            if shape_shrinks
            else label_height - 2.0 * v_margin_explicit
        )
        if baseline_extents is not None and baseline_heights is not None:
            ascenders, descenders = baseline_extents
            calculated_spacing = solve_baseline_spacing_to_fill(
                baseline_heights,
                ascenders,
                descenders,
                available_height,
                toolpath_lines=baseline_toolpaths,
                charge_descenders=charge_descenders,
                inline_above=inline_above,
                inline_below=inline_below,
            )
        elif num_lines > 1:
            calculated_spacing = max(0.0, (available_height - total_line_height) / (num_lines - 1))
        else:
            calculated_spacing = 0.0

        logger.info(
            "Label %s: auto line_spacing calculated as %.4fin "
            "(explicit v_margin=%.4fin, available_height=%.4fin, line_height=%.4fin).",
            label_id,
            calculated_spacing,
            v_margin_explicit,
            available_height,
            total_line_height,
        )
    else:
        # Auto v_margin: calculate gaps with optional ratio adjustment
        # When ratio = 1.0, all gaps are equal (top margin = inter-line = bottom margin).
        # When ratio > 1.0, inter-line gaps are larger at the expense of top/bottom margins.
        #
        # Formula:
        #   top_bottom_gap = (height - line_total) / (2 + (num_lines - 1) * ratio)
        #   interline_gap = ratio * top_bottom_gap
        #
        def solve_gaps(effective_height: float) -> tuple[float, float]:
            """Solve the fill equation for a flat box of `effective_height`.

            Returns:
                The ``(inter-line gap, top/bottom gap)`` pair, inches.
            """
            space = effective_height - total_line_height
            if baseline_extents is not None and baseline_heights is not None:
                ascenders, descenders = baseline_extents
                return solve_baseline_spacing_to_ratio(
                    effective_height,
                    baseline_heights,
                    ascenders,
                    descenders,
                    interline_to_top_bottom_ratio,
                    charge_descenders=charge_descenders,
                    toolpath_lines=baseline_toolpaths,
                    inline_above=inline_above,
                    inline_below=inline_below,
                )
            if num_lines > 1:
                # Multiple lines: account for (num_lines - 1) inter-line gaps
                gap = max(0.0, space / (2.0 + (num_lines - 1) * interline_to_top_bottom_ratio))
                return interline_to_top_bottom_ratio * gap, gap
            # Single line: top and bottom gaps only
            return 0.0, space / 2.0

        effective_height = label_height
        calculated_spacing, top_bottom_gap = solve_gaps(effective_height)
        if shape_shrinks:
            # The inscribed box shrinks as the gap grows, so the flat-box answer
            # overfills a rounded boundary. Re-solve against the flat height whose
            # box IS the inscribed box at the resulting gap: the fixed point of
            # `effective = inscribed(gap) + 2 * gap` fills the shape exactly.
            for _ in range(_SHAPE_FILL_MAX_PASSES):
                shaped = inscribed_height(top_bottom_gap) + 2.0 * top_bottom_gap
                if abs(shaped - effective_height) <= _SHAPE_FILL_TOLERANCE_INCHES:
                    break
                effective_height = shaped
                calculated_spacing, top_bottom_gap = solve_gaps(effective_height)

        # Set calculated_v_margin to the top/bottom gap value
        calculated_v_margin = top_bottom_gap

        logger.info(
            "Label %s: auto line_spacing and v_margin calculated as "
            "line_spacing=%.4fin, v_margin=%.4fin "
            "(auto v_margin mode, ratio=%.2f, label_height=%.4fin, "
            "fill_height=%.4fin, line_height=%.4fin).",
            label_id,
            calculated_spacing,
            top_bottom_gap,
            interline_to_top_bottom_ratio,
            label_height,
            effective_height,
            total_line_height,
        )

    # Replace sentinel values with calculated spacing
    updated_content = [
        replace(line, line_spacing=calculated_spacing) if i in auto_indices else line
        for i, line in enumerate(content)
    ]

    return updated_content, calculated_v_margin


def _fit_content_to_margins(
    content: list[ResolvedTextLine],
    label_height: float,
    margin: float,
    label_id: str,
    use_baseline_spacing: bool = False,
    extents_probe: Optional[LineExtentsProbe] = None,
    charge_descenders: bool = True,
    label_width: float = 0.0,
    shape_type: str = LabelShape.RECT.value,
    rounded_fraction: float = 0.0,
    rounded_proportional: bool = False,
) -> list[ResolvedTextLine]:
    """Clamp resolved line spacing so text respects the label margins.

    Uses nominal text heights for the fit estimate; the renderer applies a
    final safety check against measured glyph heights.

    Under baseline spacing (`use_baseline_spacing` with an
    `extents_probe`) the estimate uses the baseline-stacked **ink** height
    (:func:`fit_baseline_spacing_to_margins`) instead of the sum of nominal
    heights, so a line's descenders claim their space in the resolved
    `line_spacing` values. That keeps the resolved spacing equal to what the
    renderer will actually engrave (the layout report compares the two) and
    keeps the renderer's own clamp silent.

    Args:
        content: Fully resolved text lines for the label.
        label_height: Final label height in inches (outer boundary).
        margin: Resolved label margin in inches.
        label_id: Identifier used in log messages.
        use_baseline_spacing: Fit against the baseline-stacked ink height.
            Takes effect only with `extents_probe`.
        extents_probe: Optional probe measuring a line's
            `(ascender, descender)` ink extents in inches.
        charge_descenders: When `False` (band-centered labels) the fit
            measures the block as its baseline-to-capline band, so descenders
            are not charged to the inner area and the spacing is not shrunk to
            make them fit -- they hang into the bottom margin for the relief.

    Returns:
        The original content list when no adjustment is needed, otherwise
        a new list with reduced `line_spacing` values.
    """
    if len(content) < 2:
        return content

    available_height = (
        _shape_inscribed_height(
            label_width,
            label_height,
            margin,
            margin,
            shape_type,
            rounded_fraction,
            rounded_proportional,
        )
        if (shape_type == LabelShape.ROUND.value or rounded_fraction > 0.0)
        else label_height - (2 * margin)
    )
    heights = [line.nominal_text_height for line in content]
    spacings = [line.line_spacing for line in content[:-1]]

    extents = _measure_extents(content, use_baseline_spacing, extents_probe)
    inline_above: list[float] = []
    inline_below: list[float] = []
    if any(line.has_inline_toolpath for line in content):
        # An inline slot is ink at its own baseline: its ink is charged to
        # the gaps it borders (see `inline_pitch_charges`). A slot-free
        # label keeps the empty sequences, which the pitch model reads as
        # 'nothing to charge' -- the identity, so every existing label
        # resolves bit-identically.
        inline_above, inline_below = inline_pitch_charges(content)
    if extents is not None:
        ascenders, descenders = extents
        # The pitch basis is the cap height, matching the renderer's stacking
        # (see `_render_positioned_lines`); the nominal heights above stay
        # the ink-box basis for the historical path and the overflow warning.
        adjusted = fit_baseline_spacing_to_margins(
            [line.toolpath_text_height for line in content],
            ascenders,
            descenders,
            spacings,
            available_height,
            charge_descenders=charge_descenders,
            toolpath_lines=[line.toolpath is not None for line in content],
            inline_above=inline_above,
            inline_below=inline_below,
        )
    else:
        adjusted = fit_line_spacing_to_margins(heights, spacings, available_height)
    if all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(adjusted, spacings)):
        return content

    logger.debug(
        "Label %s: line_spacing reduced from %s to %s to preserve margin "
        "%.3fin (available inner height %.3fin).",
        label_id,
        [round(s, 4) for s in spacings],
        [round(s, 4) for s in adjusted],
        margin,
        available_height,
    )
    if sum(heights) > available_height:
        logger.warning(
            "Label %s: text lines alone (%.3fin) exceed the available inner "
            "height (%.3fin); margins cannot be fully preserved without "
            "reducing text height.",
            label_id,
            sum(heights),
            available_height,
        )

    return [
        replace(line, line_spacing=adjusted[i]) if i < len(adjusted) else line
        for i, line in enumerate(content)
    ]


def _measure_extents(
    content: Sequence[ResolvedTextLine],
    use_baseline_spacing: bool,
    extents_probe: Optional[LineExtentsProbe],
) -> Optional[tuple[list[float], list[float]]]:
    """Measure every line's `(ascender, descender)` ink extents, if enabled.

    Shared by the two spacing fitters so a label's lines are measured through
    one probe call per line (the production probe memoizes per line, so labels
    sharing content cost nothing).

    Args:
        content: Fully resolved text lines for one label.
        use_baseline_spacing: When False the probe is never called.
        extents_probe: Optional probe measuring a line's ink extents.

    Returns:
        `(ascenders, descenders)` in inches, or `None` when baseline
        spacing is disabled, no probe is wired, or the label has a single line
        (no gaps to fit).
    """
    if not use_baseline_spacing or extents_probe is None or len(content) < 2:
        return None
    measured = [extents_probe(line) for line in content]
    return ([a for a, _d in measured], [d for _a, d in measured])


# ---------------------------------------------------------------------------
# Resolution engine
# ---------------------------------------------------------------------------
def _resolve_margins(
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
) -> tuple[float, float]:
    """Resolve h_margin and v_margin with fallback to margin then defaults.

    Cascade order for h_margin:
        label.h_margin → job.h_margin → label.margin → job.margin → DEFAULT_MARGIN

    Cascade order for v_margin:
        label.v_margin → job.v_margin → label.margin → job.margin → DEFAULT_MARGIN

    Args:
        label_input: The label (or root-level job) being processed.
        job: The outer JobSpec providing fallback values.

    Returns:
        A tuple of (h_margin, v_margin) in inches, both guaranteed to be
        non-None and positive.
    """
    # Resolve h_margin
    h_margin = label_input.h_margin
    if h_margin is None:
        h_margin = job.h_margin
    if h_margin is None:
        h_margin = label_input.margin
    if h_margin is None:
        h_margin = job.margin
    if h_margin is None:
        h_margin = DEFAULT_MARGIN
    h_margin = float(h_margin)

    # Resolve v_margin
    v_margin = label_input.v_margin
    if v_margin is None:
        v_margin = job.v_margin
    if v_margin is None:
        v_margin = label_input.margin
    if v_margin is None:
        v_margin = job.margin
    if v_margin is None:
        v_margin = DEFAULT_MARGIN
    v_margin = float(v_margin)

    return h_margin, v_margin


def _resolve_holes(
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
) -> list[ResolvedHoleSpec]:
    """Resolve holes with label-level precedence over job-level.

    Args:
        label_input: The label (or root-level job) being processed.
        job: The outer JobSpec providing fallback values.

    Returns:
        A list of fully resolved hole specifications.
    """
    raw_holes = label_input.holes if label_input.holes is not None else job.holes
    if not raw_holes:
        return []
    return [ResolvedHoleSpec(diameter=h.diameter, location=h.location.value) for h in raw_holes]


def reflow_groups(content: Sequence[ResolvedTextLine]) -> list[list[int]]:
    """Split a label's lines into the reflow groups of the word-level reflow.

    A group is a maximal run of consecutive lines that enable
    `optimize_line_content`; a disabled line breaks the run. A line that
    carries `new_line` additionally breaks the run **before** it, so the
    line starts a fresh group: the lines that follow it (which do not carry
    the flag) then reflow with it instead of with the lines above it.

    A list item (`list_item`) is its **own** group: the run breaks both
    before and after it, so an item's words never cross into the neighbouring
    item or into a plain line -- each item reflows (and grows) as its own
    paragraph. An item that does not enable reflow forms no group at all.

    This is the single source of truth for group membership: the resolution
    post-pass (the `optimize_line_content_max_lines` fan-out) and the export
    pre-pass (:mod:`plt_optimizer.generate.line_content`) must agree on the
    groups, or a cap would be fanned out onto lines the pre-pass never
    reflows together.

    Args:
        content: The label's resolved text lines, in content order.

    Returns:
        One list of line indices per group, in content order. A group of one
        line is included; the callers skip it (a lone line has no sibling to
        exchange words with).
    """
    groups: list[list[int]] = []
    current: list[int] = []
    for index, line in enumerate(content):
        if line.list_item:
            # An item closes the run above it and never joins the run below.
            if current:
                groups.append(current)
                current = []
            if line.optimize_line_content:
                groups.append([index])
            continue
        if line.optimize_line_content:
            if line.new_line and current:
                # A new_line line starts a fresh group: close the run above.
                groups.append(current)
                current = []
            current.append(index)
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def _apply_reflow_line_caps(
    resolved_content: list[ResolvedTextLine],
    label_id: str,
) -> list[ResolvedTextLine]:
    """Validate and fan out `optimize_line_content_max_lines` per group.

    Runs over the *resolved* lines (so config injection and the full
    line -> label -> job cascade are already visible) and enforces the two
    authoring rules of the reflow line cap, then fans the agreed value out:

    1. a cap resolved onto some line while *no* line of the label has
       `optimize_line_content` enabled raises :class:`LineContentConfigError`
       (the cap governs a reflow group and this label forms none, so the
       declaration is meaningless). A cap cascading onto lines that are
       individually disabled is fine as long as the label has an enabled line
       somewhere -- the pre-pass reads the cap from the group's own lines;
    2. within one maximal run of consecutive enabled lines, two *different*
       non-`None` caps raise (the group grows to one agreed ceiling);
    3. the group's single cap (else `None`) is written onto every line of
       the group, so the reflow pre-pass reads it from the group's first line
       without re-scanning.

    Group membership comes from :func:`reflow_groups` (the single source of
    truth shared with the export pre-pass), so a `new_line` line also ends
    the group above it: the caps of two groups separated by a `new_line`
    line never conflict.

    Labels whose groups need no fan-out are returned unchanged (same line
    objects), keeping the pass free for the overwhelmingly common
    cap-less case.

    Args:
        resolved_content: The label's resolved text lines, in content order.
        label_id: Identifier used in the error messages.

    Returns:
        The resolved lines, with fan-out clones where a group's cap was set
        on only some of its lines.

    Raises:
        LineContentConfigError: On rule 1 or rule 2 violations.
    """
    groups = reflow_groups(resolved_content)

    caps_declared = any(
        line.optimize_line_content_max_lines is not None for line in resolved_content
    )
    if caps_declared and not groups:
        raise LineContentConfigError(
            f"label '{label_id}': 'optimize_line_content_max_lines' is set but "
            "'optimize_line_content' is not enabled on any line; the line cap "
            "only governs a reflow group, so enable the option (at the line, "
            "label or job level) or drop the cap"
        )

    updated: Optional[list[ResolvedTextLine]] = None
    for group in groups:
        caps: set[int] = set()
        for index in group:
            declared = resolved_content[index].optimize_line_content_max_lines
            if declared is not None:
                caps.add(declared)
        if len(caps) > 1:
            listed = ", ".join(str(value) for value in sorted(caps))
            raise LineContentConfigError(
                f"label '{label_id}': lines {group[0]}-{group[-1]} form one "
                "reflow group but declare conflicting "
                f"'optimize_line_content_max_lines' values ({listed}); "
                "one line's cap applies to the whole group, so "
                "declare a single value"
            )
        if not caps:
            continue
        cap = caps.pop()
        for index in group:
            line = resolved_content[index]
            if line.optimize_line_content_max_lines == cap:
                continue
            if updated is None:
                updated = list(resolved_content)
            updated[index] = replace(line, optimize_line_content_max_lines=cap)
    return updated if updated is not None else resolved_content


def glyph_render_plan(
    line: ResolvedTextLine,
) -> Optional[Tuple[Tuple[float, ...], Tuple[float, ...]]]:
    """Return the per-character (cutter diameter, geometry scale) plan for a line.

    The unified centerline contract for the `<b>` and `<scale:N>` markup
    (see `generate/markup/AGENTS.md` "Inline Bold" / "Inline Text Scaling").
    A glyph's
    stored geometry is the path the *design* cutter follows; the line's
    plain run scales it to `nominal - cutter` so the engraved silhouette
    is exactly `nominal` tall with the plain tool. A run that engraves
    its silhouette `s` times the plain run's through cutter `d` needs
    the geometry scale

    `g = (s * nominal - d) / (nominal - cutter)`

    (uniform, about the baseline -- `AA` arcs stay native). At `s = 1`
    and `d = bold_cutter` this is exactly
    :meth:`ResolvedTextLine._bold_glyph_scale`, so `<b>` is the plan's
    special case; at `s = N` and `d = cutter` it is the pure markup
    scale; at `s = 1` and `d = D` (the `<c:D>` explicit tool) it is
    the explicit-tool scale, so a `<c:D>` run's engraved silhouette is
    exactly `nominal - D` tall -- the same invariant the plain and bold
    runs uphold. The resolution-time cutter step guarantees a positive
    numerator for every run, except on an explicit-`cutter_size` line,
    where a degenerate factor clamps to :data:`MIN_SCALED_GLYPH_FACTOR`
    (WARNING).

    Args:
        line: The resolved text line (flags, cutters, nominal height).

    Returns:
        `(cutter_diameters, glyph_scales)` tuples aligned with
        :attr:`ResolvedTextLine.plain_text` (spaces included; the diameter
        is what kerning's per-pair stroke floor uses, the scale is the
        geometry transform), or `None` when the line carries neither a
        bold run with a bold cutter nor a scaled run (the renderers' fast
        path -- the historical call shape, bit-identical output).
    """
    bold_cutter = line.bold_cutter_diameter
    has_bold = line.has_bold and bold_cutter is not None
    if (
        not has_bold
        and not line.has_scale
        and not line.has_sup_sub
        and not line.has_font_runs
        and not line.has_cutter_runs
        and not line.has_original_cutter
    ):
        return None
    scale_flags = line.scale_values
    # The <sup>/<sub> downscale composes multiplicatively with <scale:N>:
    # the effective silhouette factor drives the centerline scale below, so
    # a bare <sup> on plain text is exactly a <scale:d> run (the argumented
    # form contributes 1.0 here and rides the renderer's baseline shift).
    sup_flags = line.sup_sub_scales
    # The per-character engraving WIDTHS (the tool widened by the line's kerf
    # buffer -- the renderer's per-pair kerning floor measures ink): a scaled
    # run's effective-height ladder cutter, the bold rung, or the line's own
    # tool.
    diameters = list(line.effective_per_char_cutters)
    plain = line.nominal_text_height - line.effective_cutter_diameter
    scales: List[float] = []
    clamped = False
    for index, diameter in enumerate(diameters):
        scale = scale_flags[index] if index < len(scale_flags) else 1.0
        scale *= sup_flags[index] if index < len(sup_flags) else 1.0
        factor = (scale * line.nominal_text_height - diameter) / plain
        if factor <= 0.0:
            factor = MIN_SCALED_GLYPH_FACTOR
            clamped = True
        scales.append(factor)
    if clamped:
        logger.warning(
            "Label line %r: a <scale:N>/<sup>/<sub> run leaves no material with "
            "cutter %.4fin (effective height * text_height <= cutter); the "
            "affected glyphs clamp to a minimal geometry (engraving heavier "
            "than the requested scale).",
            line.plain_text,
            line.effective_cutter_diameter,
        )
    return tuple(diameters), tuple(scales)


@lru_cache(maxsize=None)
def _scale_cutter_ladder_cached(
    nominal_height: float,
    scale: float,
    inventory: Optional[Tuple[float, ...]],
    tolerance: float,
    font: str,
    target_boldness_factor: float,
    multistroke_overlap_ratio: float,
    bold_boldness_multiplier: float,
    need_bold: bool,
    run_ladder: bool = False,
    line_cutter: Optional[float] = None,
) -> Tuple[float, float]:
    """Cached ladder body -- see :func:`scale_cutter_ladder`.

    Keyed on scalars only (the line text is a logging detail, never part of
    the key), so the per-character derivation in
    :attr:`ResolvedTextLine.per_char_cutters` is a dict hit after the first
    character of each distinct scale, and the ladder's INFO/WARNING lines fire
    once per distinct (font, effective height, factors) -- not once per access.

    `need_bold` skips the bold-rung lookup entirely for a run that is not
    bold: `_bold_cutter_diameter` warns when no larger rung exists, and that
    warning is meaningless for a line with no bold run at all.

    `run_ladder` selects the RUN font's own plain-cutter ladder (the
    `<f:...>` contract): a multi-stroke (bold) run font re-runs the
    boldness ladder at the effective height (snap + gap-free step-up, exactly
    like the line-level cutter block), a single-stroke/TTF run font takes the
    height ladder. Without it the plain cutter is the plain height ladder
    (the shipped `<scale:N>` behavior on the line's own font).

    `line_cutter` is the line's OWN resolved cutter, and it clamps the
    plain rung of an **unscaled** run (see :func:`scale_cutter_ladder`): a
    run that changes only the FONT never engraves with a wider tool than the
    line it sits in, so the compression-driven downsize (which moves the
    line's cutter) moves the run's cutter with it. The clamp is floor-guarded
    (a multi-stroke run font keeps its gap-free floor), so it can never
    reopen an unengraved stripe between the run's passes.
    """
    effective = scale * nominal_height
    cutters = list(inventory) if inventory else None
    stroke_count = plt_font_stroke_count(font) if run_ladder else 1
    if stroke_count > 1:
        ladder = multi_stroke_cutter_diameter(
            effective,
            stroke_count,
            overlap_floor=multistroke_overlap_ratio,
            boldness_factor=target_boldness_factor,
        )
        plain = snap_boundary_hole_cutter(ladder.cutter, cutters)
        if cutters and plain < ladder.floor - 1e-12:
            bumped = next_larger_cutter(plain, cutters)
            if bumped is not None:
                plain = bumped
        if line_cutter is not None and plain > line_cutter + 1e-12:
            # The line's own tool is narrower than the run font's ladder:
            # step down to the widest inventory rung that still fits under
            # the line's tool, then re-apply the gap-free floor (the run's
            # passes must keep overlapping, so the floor may pull the cutter
            # back up -- never below the floor, never above the line's tool
            # unless the floor demands it).
            clamped = max((c for c in (cutters or ()) if c <= line_cutter + 1e-12), default=None)
            if clamped is not None:
                plain = clamped
                if cutters and plain < ladder.floor - 1e-12:
                    # The floor needs a rung AT OR ABOVE it (a single step-up
                    # is not enough: the clamp can land many rungs below the
                    # floor), so take the smallest such rung.
                    floor_rung = min(
                        (c for c in cutters if c >= ladder.floor - 1e-12),
                        default=None,
                    )
                    if floor_rung is not None:
                        plain = floor_rung
    else:
        plain = get_cutter_diameter(effective, cutters, tolerance)
        if line_cutter is not None and plain > line_cutter + 1e-12:
            # A single-stroke run font has no gap-free floor, so the clamp is
            # a plain snap-down to the widest rung that fits under the line's
            # tool (the line's own tool itself when the inventory has no
            # smaller rung).
            clamped = max((c for c in (cutters or ()) if c <= line_cutter + 1e-12), default=None)
            if clamped is not None:
                plain = clamped
    if not need_bold:
        return plain, plain
    rung = _bold_cutter_diameter(
        label_id="",
        line_index=0,
        line_text="",
        font=font,
        nominal_height=effective,
        cutter_dia=plain,
        explicit_cutter=False,
        target_boldness_factor=target_boldness_factor,
        multistroke_overlap_ratio=multistroke_overlap_ratio,
        bold_boldness_multiplier=bold_boldness_multiplier,
        available_cutters=cutters,
    )
    return plain, rung if rung is not None else plain


def scale_cutter_ladder(
    line: ResolvedTextLine,
    scale: float,
    *,
    need_bold: bool = True,
    font: Optional[str] = None,
    run_ladder: bool = False,
    line_cutter: Optional[float] = None,
) -> Tuple[float, float]:
    """Return the `(plain, bold)` cutters a `<scale:N>`/`<f:...>` run uses.

    A scaled run is a smaller (or larger) glyph, so it engraves with the
    cutter that `scale * nominal_text_height` of text would get on its own
    -- the same height-based ladder the automatic cutter uses, snapped to the
    shop inventory. The run's engraved stroke weight therefore matches text
    authored at that height: a 0.5x run on 1in text takes the 0.5in text's
    tool, not the 1in tool (which fills a half-size glyph into a blob).

    A **`<f:...>` font run** passes `font` (the run's canonical font name)
    and `run_ladder=True`: the plain cutter comes from the RUN font's own
    ladder at the effective height -- the tool that size of text in that font
    gets authored on its own, multi-stroke boldness ladder included -- so a
    symbol run on large text drops to its own tool instead of engraving a
    blob with the line's fat cutter (the `<scale:N>` symptom). The bold
    rung then resolves against the run font too.

    A **bold + scaled** run takes the bold rung at the effective height (the
    next larger rung, or the boosted multi-stroke ladder re-run at that
    height), mirroring `<b>` at the run's own size.

    **The line-cutter clamp (an unscaled font run).** A `<f:...>` run that
    changes only the FONT keeps the line's nominal height, so it must not
    engrave with a *wider* tool than the line it sits in: the clamp caps the
    run's plain rung at `line_cutter` (the line's own resolved tool, which
    the compression-driven downsize may have moved). The clamp is applied
    only to a run at `scale == 1.0` -- a `<scale:N>`/`<sup>`/`<sub>`
    run has a height of its own and keeps its own ladder. A multi-stroke run
    font keeps its gap-free floor through the clamp (the floor may pull the
    cutter back above the line's tool, never below it). The clamp makes the
    run follow the line's tool through a compression-driven downsize, so one
    nominal height engraves one label with one tool.

    Derived from the line's *scale factor* and its stored ladder inputs, never
    from a positional array, so a pre-pass that rewrites the line's text
    (:meth:`ResolvedTextLine.with_markup`, the line-content reflow) keeps every
    run on its own tool. Cached on those scalar inputs.

    Args:
        line: The resolved text line carrying the ladder inputs.
        scale: The effective silhouette factor (`1.0` for a bare font run).
        need_bold: Look up the bold rung at the effective height. Pass False
            for a run that is not bold (the common case) to skip the lookup
            and its "no larger rung" warning.
        font: The font the ladder resolves against (`None` = the line's).
        run_ladder: Use the run font's own plain-cutter ladder (multi-stroke
            aware) instead of the plain height ladder.
        line_cutter: The line's own resolved cutter diameter, used as the
            clamp ceiling for an unscaled (`scale == 1.0`) run. `None`
            disables the clamp (the run keeps its own ladder tool).

    Returns:
        `(plain_cutter, bold_cutter)` at `scale * nominal_text_height`;
        `bold_cutter` equals `plain_cutter` when no rung sits above it (or
        `need_bold` is False).
    """
    return _scale_cutter_ladder_cached(
        line.nominal_text_height,
        scale,
        tuple(sorted(set(line.scale_cutter_inventory))) if line.scale_cutter_inventory else None,
        line.scale_cutter_tolerance,
        font if font is not None else line.font,
        line.target_boldness_factor,
        line.multistroke_overlap_ratio,
        line.bold_boldness_multiplier,
        need_bold,
        run_ladder,
        line_cutter if scale == 1.0 else None,
    )


def _bold_cutter_diameter(
    *,
    label_id: str,
    line_index: int,
    line_text: str,
    font: str,
    nominal_height: float,
    cutter_dia: float,
    explicit_cutter: bool,
    target_boldness_factor: float,
    multistroke_overlap_ratio: float,
    bold_boldness_multiplier: float,
    available_cutters: Optional[list[float]] = None,
) -> Optional[float]:
    """Size the thicker cutter a `<b>` run of a text line engraves with.

    Single-stroke PLT fonts and TTF fonts: the smallest inventory diameter
    strictly above the line's resolved `cutter_diameter` (the TODO's "next
    size up in inventory"). Multi-stroke (bold) PLT fonts
    (`stroke_count > 1`): the boldness ladder re-run at
    `target_boldness_factor * bold_boldness_multiplier` (clamped to
    :data:`MAX_TARGET_BOLDNESS_FACTOR` with a WARNING), snapped and stepped
    up exactly like the plain rung, so the run's parallel passes engrave
    heavier.

    `None` (the bold runs engrave with the plain cutter) when:

    - the line carries an explicit `cutter_size`: an explicit tool is a
      human decision, never overridden automatically (the same contract the
      compression-driven downsize honours), with a WARNING naming the line;
    - a single-stroke/TTF line sits at the top of the inventory (no larger
      rung exists), with a WARNING.

    Args:
        label_id: Identifier used in WARNING/INFO messages.
        line_index: Index of the line (for messages).
        line_text: The line's raw text (for messages).
        font: The line's resolved font name.
        nominal_height: The line's nominal text height in inches.
        cutter_dia: The line's resolved (plain) cutter diameter in inches.
        explicit_cutter: True when the line resolved an explicit
            `cutter_size` (bold is inert then).
        target_boldness_factor: The line's resolved boldness factor.
        multistroke_overlap_ratio: The line's resolved overlap floor.
        bold_boldness_multiplier: The line's resolved `<b>` multiplier.
        available_cutters: Optional shop inventory in inches.

    Returns:
        The bold cutter diameter in inches, or `None` when the bold runs
        keep the plain cutter.
    """
    if explicit_cutter:
        logger.warning(
            "Label %s line %d (%r): <b> markup is inert on a line with an "
            "explicit cutter_size (%.4fin); the bold runs engrave with the "
            "same tool.",
            label_id,
            line_index,
            line_text,
            cutter_dia,
        )
        return None
    stroke_count = plt_font_stroke_count(font)
    if stroke_count > 1:
        boosted = target_boldness_factor * bold_boldness_multiplier
        if boosted > MAX_TARGET_BOLDNESS_FACTOR + 1e-12:
            logger.warning(
                "Label %s line %d (%r): <b> boldness factor %g x %g = %g "
                "exceeds the schema ceiling %g; clamped (the bold runs engrave "
                "at the ceiling boldness).",
                label_id,
                line_index,
                line_text,
                target_boldness_factor,
                bold_boldness_multiplier,
                boosted,
                MAX_TARGET_BOLDNESS_FACTOR,
            )
            boosted = MAX_TARGET_BOLDNESS_FACTOR
        ladder = multi_stroke_cutter_diameter(
            nominal_height,
            stroke_count,
            overlap_floor=multistroke_overlap_ratio,
            boldness_factor=boosted,
        )
        ladder_bold: float = snap_boundary_hole_cutter(ladder.cutter, available_cutters)
        if available_cutters and ladder_bold < ladder.floor - 1e-12:
            bumped = next_larger_cutter(ladder_bold, available_cutters)
            if bumped is not None:
                ladder_bold = bumped
        if ladder_bold <= cutter_dia + 1e-12:
            # The boosted ladder snapped back to (or below) the plain rung --
            # the inventory has no tool strictly between them. Nothing
            # thicker exists to engrave with; keep the plain cutter.
            logger.warning(
                "Label %s line %d (%r): <b> boldness ladder resolved to "
                "%.4fin, not above the line cutter %.4fin (no inventory rung "
                "between); the bold runs engrave with the plain cutter.",
                label_id,
                line_index,
                line_text,
                ladder_bold,
                cutter_dia,
            )
            return None
        logger.info(
            "Label %s line %d: <b> on multi-stroke font %r (S%d) boosts the "
            "boldness factor %g -> %g, cutter %.4fin -> %.4fin.",
            label_id,
            line_index,
            font,
            stroke_count,
            target_boldness_factor,
            boosted,
            cutter_dia,
            ladder_bold,
        )
        return ladder_bold
    bold: Optional[float] = next_larger_cutter(cutter_dia, available_cutters)
    if bold is None:
        logger.warning(
            "Label %s line %d (%r): <b> markup wants the next larger cutter "
            "above %.4fin, but the shop inventory has none; the bold runs "
            "engrave with the plain cutter.",
            label_id,
            line_index,
            line_text,
            cutter_dia,
        )
        return None
    logger.info(
        "Label %s line %d: <b> markup steps the cutter %.4fin -> %.4fin.",
        label_id,
        line_index,
        cutter_dia,
        bold,
    )
    return bold


def _validate_cutter_markup(
    *,
    label_id: str,
    line_index: int,
    line_text: str,
    nominal_height: float,
    styled_runs: Sequence[Run],
    available_cutters: Optional[list[float]],
    cutter_buffer: float = DEFAULT_CUTTER_BUFFER_TEXT,
) -> None:
    """Validate the `<c:D>` cutter markup of one text line.

    Every distinct diameter the line declares is checked once:

    - **Snap**: the requested diameter is snapped to the shop inventory with
      the same rule the line-level `cutter_size` uses
      (:func:`snap_boundary_hole_cutter` -- an exact match is kept, else the
      next size down, else the next size up), with a WARNING naming the line
      when the snap moves it (a tool the shop does not own cannot be
      engraved).
    - **Material**: a tool at or above the line's nominal text height leaves
      no material to engrave, so the job aborts with a
      :class:`CutterSizeError` (the same fail-loud contract an out-of-range
      line-level `cutter_size` obeys).

    The snapped value is NOT stored here: the per-character derivation
    (:attr:`ResolvedTextLine.per_char_cutters`) re-derives it from the same
    cached helper (:func:`snapped_cutter`), so the validation and the
    renderers can never disagree, and the value survives the line-content
    reflow (which rewrites the text and re-parses the markup).

    Args:
        label_id: Identifier used in the WARNING/ERROR messages.
        line_index: Index of the line (for messages).
        line_text: The line's raw text (for messages).
        nominal_height: The line's nominal text height in inches.
        styled_runs: The line's parsed markup runs.
        available_cutters: Optional shop inventory in inches.
        cutter_buffer: The line's cascaded kerf buffer in inches. The
            material check is against the ENGRAVED width (declared tool +
            buffer), exactly like the line-level `cutter_size` contract.

    Raises:
        CutterSizeError: If a declared diameter leaves no material to
            engrave at the line's nominal text height.
    """
    inventory = tuple(sorted(set(available_cutters))) if available_cutters else None
    seen: List[float] = []
    for run in styled_runs:
        requested = run.style.cutter
        if requested is None:
            continue
        if any(math.isclose(requested, known, rel_tol=1e-9, abs_tol=1e-9) for known in seen):
            continue
        seen.append(requested)
        snapped = snapped_cutter(requested, inventory)
        if not math.isclose(snapped, requested, rel_tol=1e-9, abs_tol=1e-9):
            logger.warning(
                "Label %s line %d (%r): <c:%.4f> is not in the shop inventory; snapped to %.4fin.",
                label_id,
                line_index,
                line_text,
                requested,
                snapped,
            )
        if nominal_height - effective_cutter_diameter(snapped, cutter_buffer) <= 0.0:
            raise CutterSizeError(
                f"label {label_id!r} line {line_index} ({line_text!r}): "
                f"<c:> cutter {snapped:g}in{_buffer_suffix(cutter_buffer)} leaves "
                f"no material to engrave (text_height {nominal_height:g}in); the "
                f"cutter{_buffer_tail(cutter_buffer)} must be smaller than "
                f"text_height"
            )


def _validate_kern_markers(
    *,
    label_id: str,
    line_index: int,
    line_text: str,
    kern_pos: Optional[str],
    kern_neg: Optional[str],
    left: str,
    right: str,
) -> None:
    """Reject a manual-kern marker string that is (or contains) markup.

    The schema's field validator rejects a marker with the shape of a
    DEFAULT-bracket tag (the `<s>` footgun); this is the authoritative
    check against the line's EFFECTIVE `html_brackets` and the live tag
    registry. The test is the real scanner: parsing the marker on its own
    must find no tag. A marker the scan consumes as markup can never act as
    a marker -- the kern strip runs after the scan and would never see it --
    so the job aborts loudly (the fail-loud contract of an unknown font /
    malformed markup) rather than silently engraving the marker.

    `<->` passes with the default brackets (the body `-` is not a
    registered tag, so the scan leaves it literal); a custom-bracket job
    using `«k»` passes too, and a marker that is markup-shaped under
    `<>` is legal there.

    Args:
        label_id: Identifier used in the error message.
        line_index: Index of the line (for the message).
        line_text: The line's raw text (for the message).
        kern_pos: The resolved positive marker string, or `None`.
        kern_neg: The resolved negative marker string, or `None`.
        left: The line's resolved left delimiter.
        right: The line's resolved right delimiter.

    Raises:
        MarkupError: If a marker parses as (or contains) a registered tag.
    """
    for marker, name in ((kern_pos, "kern_pos_string"), (kern_neg, "kern_neg_string")):
        if marker is None:
            continue
        try:
            probe = parse_markup(marker, left, right)
            is_markup = probe.has_markup
        except MarkupError:
            # An unbalanced marker ('<s>' opens a tag it never closes) is
            # markup-shaped by definition; report it as the marker error.
            is_markup = True
        if is_markup:
            raise MarkupError(
                f"label {label_id!r} line {line_index} ({line_text!r}): "
                f"{name} {marker!r} is inline markup under this line's "
                f"html_brackets ({left!r}/{right!r}), so it can never act as "
                f"a kern marker (markers are stripped from literal text only). "
                f"Choose a marker the tag scan leaves as literal text, e.g. "
                f"'<->' style with a non-letter body."
            )


def _cascade_list_setting(*tiers: Optional[_T], fallback: _T) -> _T:
    """Return the first set (non-`None`) value in a list-settings cascade.

    The list-level marker settings cascade item -> list block -> label -> job
    -> code fallback, using the repo's explicit-`None` precedence (an
    intentional `0`/`""`/`False` is honored, only `None` means unset).

    Args:
        *tiers: The cascade values, most specific first.
        fallback: The code fallback used when every tier is `None`.

    Returns:
        The first non-`None` tier, else `fallback`.
    """
    for tier in tiers:
        if tier is not None:
            return tier
    return fallback


def _list_marker_text(
    block: ListAttributes,
    item: TextLine,
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
    position: int,
    is_enumerate: bool,
) -> str:
    """Resolve one list item's marker text (bullet string or counter).

    A bullet item engraves the resolved `bullet_string` (an explicit empty
    string yields no marker -- an indent-only list). An enumerated item
    engraves `prefix + format_counter(start_index + position, style) +
    suffix`, every setting cascading item -> block -> label -> job ->
    fallback. The counter is always computed, so an enumerated item's own
    `bullet_string` is inert.

    Args:
        block: The list block owning the item (carries its own settings).
        item: The item whose marker to resolve.
        label_input: The label (or root job) providing the label tier.
        job: The outer job providing the job tier.
        position: The item's zero-based index in the block.
        is_enumerate: True for an enumerate block (computed counter), False
            for an itemize block (bullet string).

    Returns:
        The marker text (empty for an indent-only bullet list).
    """
    if not is_enumerate:
        bullet = _cascade_list_setting(
            item.bullet_string,
            block.bullet_string,
            label_input.bullet_string,
            job.bullet_string,
            fallback=DEFAULT_BULLET_STRING,
        )
        return str(bullet)
    start = int(
        _cascade_list_setting(
            item.counter_start_index,
            block.counter_start_index,
            label_input.counter_start_index,
            job.counter_start_index,
            fallback=DEFAULT_COUNTER_START_INDEX,
        )
    )
    style_value = _cascade_list_setting(
        item.counter_style,
        block.counter_style,
        label_input.counter_style,
        job.counter_style,
        fallback=DEFAULT_COUNTER_STYLE,
    )
    style = style_value if isinstance(style_value, CounterStyle) else CounterStyle(str(style_value))
    prefix = str(
        _cascade_list_setting(
            item.counter_prefix,
            block.counter_prefix,
            label_input.counter_prefix,
            job.counter_prefix,
            fallback=DEFAULT_COUNTER_PREFIX,
        )
    )
    suffix = str(
        _cascade_list_setting(
            item.counter_suffix,
            block.counter_suffix,
            label_input.counter_suffix,
            job.counter_suffix,
            fallback=DEFAULT_COUNTER_SUFFIX,
        )
    )
    return prefix + format_counter(start + position, style) + suffix


def _merge_item_with_block(item: TextLine, block: ListAttributes) -> TextLine:
    """Merge a list item's model with its block's cascading attributes.

    Every :class:`~plt_optimizer.generate.schema.TextAttributes` field the
    item leaves unset (`None`) is filled from the block, so the ordinary
    line -> label -> job cascade downstream transparently sees the full
    item -> block -> label -> job chain for every typographic field (height,
    font, alignment, reflow permission, line cap, ...). The item's own
    `text` is never touched; a block value fills only what the item omits
    (an explicit item value always wins).

    Args:
        item: The item's model (most specific tier).
        block: The list block owning the item.

    Returns:
        The item (same object when the block fills nothing).
    """
    updates: dict[str, object] = {}
    for name in TextAttributes.model_fields:
        if getattr(item, name) is None:
            block_value = getattr(block, name)
            if block_value is not None:
                updates[name] = block_value
    if not updates:
        return item
    return item.model_copy(update=updates)


def _flatten_content(
    content: Sequence[ContentEntry],
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
    spec_dir: Optional[Path] = None,
    label_id: str = "",
) -> list[tuple[TextLine, str, int, bool, float, Optional[ToolpathGeometry]]]:
    """Expand a label's content entries into one record per rendered line.

    A plain entry yields its own model with no marker. A list block yields one
    record per item, each carrying its resolved marker text, a fresh
    `align_group_id` shared by every line of the block (so the renderer
    aligns the whole list as one block with one flush marker column), and the
    `list_item` flag (which makes the reflow group per item). The item
    model is merged with the block first (see :func:`_merge_item_with_block`),
    so the ordinary line -> label -> job cascade inside `_resolve_content`
    transparently sees item -> block -> label -> job for every cascading
    typographic field.

    A `toolpath` entry is read here (see
    :func:`plt_optimizer.generate.toolpath.load_toolpath_geometry`), so the
    geometry is loaded once per job and the resolver never touches the
    filesystem for a text line. A missing or unparseable file raises
    :class:`~plt_optimizer.generate.toolpath.ToolpathError`, which aborts the
    job like any other specification error.

    Args:
        content: The label's content entries (plain lines, list blocks and
            imported toolpaths).
        label_input: The label (or root job) providing the list cascade tiers.
        job: The outer job providing the job cascade tier.
        spec_dir: Directory of the job specification, the base for a relative
            `toolpath` path (`None` resolves relative paths against the current
            working directory).
        label_id: Identifier used in toolpath error messages.

    Returns:
        `(line_model, marker_text, align_group_id, list_item,
        marker_gap_fraction, toolpath_geometry)` per line, in content order.
        Plain lines get `(-1, False)` group/flag values, the default gap
        fraction and `None` geometry; a list block yields the same for its
        items (a list has no toolpath items).
    """
    flattened: list[tuple[TextLine, str, int, bool, float, Optional[ToolpathGeometry]]] = []
    group_id = 0
    for entry_index, entry in enumerate(content):
        if entry.itemize is None and entry.enumerate is None:
            assert entry.text is not None or entry.toolpath is not None, (
                "plain content entry must carry text or a toolpath"
            )
            geometry: Optional[ToolpathGeometry] = None
            if entry.toolpath is not None:
                geometry = load_toolpath_geometry(
                    entry.toolpath,
                    scale=DEFAULT_TOOLPATH_SCALE if entry.scale is None else entry.scale,
                    rotation_degrees=(
                        DEFAULT_TOOLPATH_ROTATION if entry.rotation is None else entry.rotation
                    ),
                    translate_x=DEFAULT_TOOLPATH_TRANSLATE
                    if entry.translate_x is None
                    else entry.translate_x,
                    translate_y=DEFAULT_TOOLPATH_TRANSLATE
                    if entry.translate_y is None
                    else entry.translate_y,
                    base_dir=spec_dir,
                    label_id=label_id,
                    index=entry_index,
                    optimize=(
                        DEFAULT_TOOLPATH_OPTIMIZE
                        if entry.optimize_toolpath is None
                        else entry.optimize_toolpath
                    ),
                )
            flattened.append((entry, "", -1, False, DEFAULT_LIST_MARKER_GAP_FRACTION, geometry))
            continue
        block = entry.itemize if entry.itemize is not None else entry.enumerate
        assert block is not None, "a list entry carries exactly one block"
        is_enumerate = entry.enumerate is not None
        gap = float(
            _cascade_list_setting(
                block.list_marker_gap_fraction,
                label_input.list_marker_gap_fraction,
                job.list_marker_gap_fraction,
                fallback=DEFAULT_LIST_MARKER_GAP_FRACTION,
            )
        )
        for position, item in enumerate(block.items):
            marker = _list_marker_text(block, item, label_input, job, position, is_enumerate)
            flattened.append(
                (
                    _merge_item_with_block(item, block),
                    marker,
                    group_id,
                    True,
                    gap,
                    None,
                )
            )
        group_id += 1
    return flattened


def _resolve_toolpath_line(
    *,
    geometry: ToolpathGeometry,
    line: TextLine,
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
    line_index: int,
    label_id: str,
    available_cutters: Optional[list[float]],
    tolerance_factor: float,
) -> ResolvedTextLine:
    """Build the resolved line of an imported `toolpath` item.

    The item is geometry, not glyphs, so the whole typography cascade is
    skipped and every text-shaping field lands on its default (the schema
    already rejects an item that declares one). What stays live is exactly what
    acts on ink: the cutter the geometry engraves with, its colour, its
    horizontal alignment, and the line spacing used to stack it.

    Cutter selection mirrors a text line's: an explicit `cutter_size` cascades
    line -> label -> job and snaps to the shop inventory, and an unset one
    selects from the cascaded `text_height` -- so a toolpath joins the same
    cutter group as the label's text and lands in the same per-cutter PLT
    (see :func:`plt_optimizer.generate.vectorize.export_per_cutter_plts`).
    Cutter *compensation* is deliberately not applied: an imported path is
    engraved as authored, so its engraved height is its geometry height, not
    `text_height - cutter_diameter`.

    Args:
        geometry: The imported geometry, at its final engraved size.
        line: The content entry's model (source of the cascaded overrides).
        label_input: The label (or root job) providing the label tier.
        job: The outer job providing the job tier.
        line_index: Content index, for messages.
        label_id: Identifier used in messages.
        available_cutters: The shop inventory (`None` selects ideal cutters).
        tolerance_factor: The cutter-matching tolerance factor.

    Returns:
        The resolved line, carrying `toolpath=geometry` and no glyph runs.
    """
    # Cutter: explicit override (cascaded, snapped) else the height-based
    # selection from the cascaded text height -- the same ladder a text line
    # walks, so the item shares the label's text cutter by default.
    if line.cutter_size is not None:
        line_cutter_size: Optional[float] = line.cutter_size
    elif label_input.cutter_size is not None:
        line_cutter_size = label_input.cutter_size
    elif job.cutter_size is not None:
        line_cutter_size = job.cutter_size
    else:
        line_cutter_size = DEFAULT_CUTTER_SIZE
    nominal_height = (
        line.text_height or label_input.text_height or job.text_height or DEFAULT_TEXT_HEIGHT
    )
    if line_cutter_size is not None:
        cutter_dia = snap_boundary_hole_cutter(line_cutter_size, available_cutters)
        if not math.isclose(cutter_dia, line_cutter_size, abs_tol=1e-9):
            logger.warning(
                "Label %s line %d: requested cutter_size %.4fin is not in "
                "the shop inventory; snapped to %.4fin.",
                label_id,
                line_index,
                line_cutter_size,
                cutter_dia,
            )
    else:
        cutter_dia = get_cutter_diameter(nominal_height, available_cutters, tolerance_factor)

    # Line spacing, alignment and colour cascade exactly as a text line's do
    # (they position and classify the item's ink). `"auto"` keeps the same
    # -1.0 sentinel the text path uses, so the label's auto-spacing fitter
    # treats the item's height like any other line's.
    line_spacing_raw: Union[float, str] = (
        line.line_spacing or label_input.line_spacing or job.line_spacing or DEFAULT_LINE_SPACING
    )
    if line_spacing_raw == "auto":
        line_spacing: float = -1.0
    else:
        line_spacing = float(line_spacing_raw)
    if line.text_h_alignment is not None:
        text_h_alignment: str = line.text_h_alignment.value
    elif label_input.text_h_alignment is not None:
        text_h_alignment = label_input.text_h_alignment.value
    elif job.text_h_alignment is not None:
        text_h_alignment = job.text_h_alignment.value
    else:
        text_h_alignment = DEFAULT_TEXT_H_ALIGNMENT
    if line.text_color is not None:
        text_color: str = line.text_color.value
    elif label_input.text_color is not None:
        text_color = label_input.text_color.value
    else:
        text_color = DEFAULT_TEXT_COLOR

    return ResolvedTextLine(
        # No glyphs: the renderer draws `toolpath` in place of a font run, and
        # reporting accounts for the item separately.
        text="",
        plain_text="",
        nominal_text_height=geometry.height_inches,
        toolpath_text_height=geometry.height_inches,
        cutter_diameter=cutter_dia,
        # An imported path is engraved as authored: no kerf compensation, no
        # reflow, no compression, no downsize, no cap-line clamp.
        cutter_size=line_cutter_size,
        cutter_buffer=0.0,
        character_spacing=0.0,
        line_spacing=line_spacing,
        max_h_compress=0.0,
        h_compress_global=DEFAULT_H_COMPRESS_GLOBAL,
        h_compress_global_same_height_only=DEFAULT_H_COMPRESS_GLOBAL_SAME_HEIGHT_ONLY,
        arc_preserve_compression=DEFAULT_ARC_PRESERVE_COMPRESSION,
        optimize_line_content=False,
        cutter_downsize=False,
        cutter_downsize_global=False,
        cutter_downsize_global_job_wide=False,
        enforce_cap_line=False,
        text_h_alignment=text_h_alignment,
        text_color=text_color,
        marker_text="",
        align_group_id=-1,
        list_item=False,
        toolpath=geometry,
        # The geometry is already loaded (its path canonicalized by the caller),
        # and a whole-line item carries no inline slots, so this line needs no
        # file-location context of its own.
        tool_options=declared_class_values(line.tool_options, TEXT_CLASS),
    )


def _resolve_content(
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
    available_cutters: Optional[list[float]] = None,
    tolerance_factor: float = 3.0,
    label_id: str = "",
    spec_dir: Optional[Path] = None,
) -> list[ResolvedTextLine]:
    """Resolve text lines with cutter compensation applied.

    Cascades values from line -> label -> job -> default, then determines
    the appropriate cutter diameter and subtracts the width it ENGRAVES
    (the tool plus the cascaded `cutter_buffer_text` kerf buffer, see
    :func:`effective_cutter_diameter`) from the nominal height to produce
    the toolpath height. The physical tool is what the pen map, the PLT file
    names and the inventory ladder key on; the effective width is what every
    ink measurement (kerning clearance, collision floors, the compression
    margin, the PDF proof stroke) consumes.

    An explicit `cutter_size` (cascaded line -> label -> job) overrides
    the automatic height-based selection: the requested diameter is snapped
    to `available_cutters` (next size down, else next size up) and the
    nominal height is kept as the user's intent, so only the toolpath
    height (`nominal_height - (cutter_size + buffer)`) changes. When the
    explicit cutter's engraved width leaves no material to engrave (toolpath
    height <= 0), :class:`CutterSizeError` is raised.

    When no explicit cutter is set and the line's font is a multi-stroke
    (bold) PLT font (`stroke_count > 1` in its catalog file), the
    automatic selection is replaced by the boldness ladder
    (:func:`multi_stroke_cutter_diameter`): the cutter is sized so the
    engraved passes total `text_height * target_boldness_factor`, with
    `multistroke_overlap_ratio` guarding the gap-free floor, then snapped
    to the shop inventory (stepping up when the snap breaks the floor).

    Args:
        label_input: The label (or root-level job) being processed.
        job: The outer JobSpec providing fallback values.
        available_cutters: Optional list of cutter diameters available in
            the shop. If provided, the cutter is snapped to the closest
            available tool.
        tolerance_factor: The multiplier used to decide between narrower and
            wider cutters. See `get_cutter_diameter` for details.
        label_id: Identifier used in WARNING/ERROR messages (the label
            owning the lines being resolved).
        spec_dir: Directory of the job specification, the base for a relative
            `toolpath` path (`None` resolves relative paths against the current
            working directory).

    Returns:
        A list of fully resolved text lines with cutter compensation.

    Raises:
        CutterSizeError: If an explicit `cutter_size` (or a multi-stroke
            ladder cutter) is greater than or equal to the line's nominal
            text height (no material left to engrave).
        LineContentConfigError: If a line declares
            `optimize_line_content_max_lines` while its reflow permission
            resolves `False`, or one reflow group declares two different
            caps (see :func:`_apply_reflow_line_caps`).
        ToolpathError: If a `toolpath` item's file is missing, unparseable,
            empty, or larger than the label's content area (see
            :mod:`plt_optimizer.generate.toolpath`).
    """
    resolved_content: list[ResolvedTextLine] = []
    content = label_input.content
    assert content is not None, "label_input.content must not be None"
    flat_content = _flatten_content(content, label_input, job, spec_dir, label_id)
    for line_index, (
        line,
        marker_text,
        align_group_id,
        list_item,
        marker_gap,
        toolpath_geometry,
    ) in enumerate(flat_content):
        if toolpath_geometry is not None:
            # An imported item is geometry, not glyphs: it skips the typography
            # cascade entirely (see _resolve_toolpath_line).
            resolved_content.append(
                _resolve_toolpath_line(
                    geometry=toolpath_geometry,
                    line=line,
                    label_input=label_input,
                    job=job,
                    line_index=line_index,
                    label_id=label_id,
                    available_cutters=available_cutters,
                    tolerance_factor=tolerance_factor,
                )
            )
            continue

        # Resolve nominal height through the inheritance cascade
        nominal_height = (
            line.text_height or label_input.text_height or job.text_height or DEFAULT_TEXT_HEIGHT
        )

        # Resolve the explicit cutter override with the same explicit-None
        # precedence (line -> label -> job -> unset). Deliberately no
        # job-config.json tier: the field has no shop-level default.
        if line.cutter_size is not None:
            line_cutter_size: Optional[float] = line.cutter_size
        elif label_input.cutter_size is not None:
            line_cutter_size = label_input.cutter_size
        elif job.cutter_size is not None:
            line_cutter_size = job.cutter_size
        else:
            line_cutter_size = DEFAULT_CUTTER_SIZE

        # Resolve the kerf buffer with the same explicit-None precedence
        # (line -> label -> job -> default). The job tier carries the
        # `job-config.json` value injected by apply_job_config_defaults. An
        # intentional 0.0 (legacy engraved = nominal) is honored, and only
        # `None` means unset. The buffer widens the tool into the width it
        # engraves (see :func:`effective_cutter_diameter`); the tool itself
        # stays physical. Relief engraving neglects `cutter_buffer_text`
        # under all circumstances (the raised islands are the ink swept by
        # the PHYSICAL tool, and the reference toolpaths render with
        # toolpath = nominal - physical), so a relief label resolves every
        # line's buffer to 0.0 before anything measures it.
        if label_input.relief_engraving:
            line_cutter_buffer = 0.0
        elif line.cutter_buffer_text is not None:
            line_cutter_buffer = line.cutter_buffer_text
        elif label_input.cutter_buffer_text is not None:
            line_cutter_buffer = label_input.cutter_buffer_text
        elif job.cutter_buffer_text is not None:
            line_cutter_buffer = job.cutter_buffer_text
        else:
            line_cutter_buffer = DEFAULT_CUTTER_BUFFER_TEXT

        # Resolve the font name (line -> label -> job -> default). Schema
        # validation already canonicalized every explicit value, so the
        # cascade only picks the first tier that is set. Resolved *before*
        # the cutter block: a multi-stroke (bold) PLT font needs its
        # stroke_count to size the cutter.
        if line.font is not None:
            line_font: str = line.font
        elif label_input.font is not None:
            line_font = label_input.font
        elif job.font is not None:
            line_font = job.font
        else:
            line_font = DEFAULT_FONT

        # Resolve the multi-stroke boldness target with the same
        # explicit-None precedence (line -> label -> job -> default).
        if line.target_boldness_factor is not None:
            line_target_boldness_factor: float = line.target_boldness_factor
        elif label_input.target_boldness_factor is not None:
            line_target_boldness_factor = label_input.target_boldness_factor
        elif job.target_boldness_factor is not None:
            line_target_boldness_factor = job.target_boldness_factor
        else:
            line_target_boldness_factor = DEFAULT_TARGET_BOLDNESS_FACTOR

        # Resolve the multi-stroke minimum pass overlap with the same
        # precedence; an intentional 0.1 (thinnest permitted cutter) is honored.
        if line.multistroke_overlap_ratio is not None:
            line_multistroke_overlap_ratio: float = line.multistroke_overlap_ratio
        elif label_input.multistroke_overlap_ratio is not None:
            line_multistroke_overlap_ratio = label_input.multistroke_overlap_ratio
        elif job.multistroke_overlap_ratio is not None:
            line_multistroke_overlap_ratio = job.multistroke_overlap_ratio
        else:
            line_multistroke_overlap_ratio = DEFAULT_MULTISTROKE_OVERLAP_RATIO

        # Determine cutter and compensate for toolpath. An explicit cutter
        # replaces the height-based lookup, snapped to the shop inventory
        # (next size down, else next size up); an unset value keeps the
        # automatic selection from the nominal height (current behavior),
        # except for a multi-stroke (bold) PLT font, whose stroke_count
        # drives the boldness ladder below.
        if line_cutter_size is not None:
            cutter_dia = snap_boundary_hole_cutter(line_cutter_size, available_cutters)
            if not math.isclose(cutter_dia, line_cutter_size, abs_tol=1e-9):
                logger.warning(
                    "Label %s line %d: requested cutter_size %.4fin is not in "
                    "the shop inventory; snapped to %.4fin.",
                    label_id,
                    line_index,
                    line_cutter_size,
                    cutter_dia,
                )
            toolpath_height = nominal_height - effective_cutter_diameter(
                cutter_dia, line_cutter_buffer
            )
            if toolpath_height <= 0.0:
                raise CutterSizeError(
                    f"label {label_id!r} line {line_index} ({line.text!r}): "
                    f"cutter_size {cutter_dia:g}in"
                    f"{_buffer_suffix(line_cutter_buffer)} leaves no material to "
                    f"engrave (text_height {nominal_height:g}in); cutter_size"
                    f"{_buffer_tail(line_cutter_buffer)} must be smaller than "
                    f"text_height"
                )
        else:
            stroke_count = plt_font_stroke_count(line_font)
            if stroke_count > 1:
                ladder = multi_stroke_cutter_diameter(
                    nominal_height,
                    stroke_count,
                    overlap_floor=line_multistroke_overlap_ratio,
                    boldness_factor=line_target_boldness_factor,
                )
                cutter_dia = snap_boundary_hole_cutter(ladder.cutter, available_cutters)
                if ladder.clamped:
                    logger.warning(
                        "Label %s line %d (%r): multi-stroke font %r (S%d) "
                        "boldness factor %g wants a %.4fin cutter, below the "
                        "gap-free floor %.4fin at overlap >= %g; using the floor "
                        "(engraved stroke width exceeds the target).",
                        label_id,
                        line_index,
                        line.text,
                        line_font,
                        stroke_count,
                        line_target_boldness_factor,
                        max(ladder.ideal, 0.0),
                        ladder.floor,
                        line_multistroke_overlap_ratio,
                    )
                if available_cutters and cutter_dia < ladder.floor - 1e-12:
                    bumped = next_larger_cutter(cutter_dia, available_cutters)
                    if bumped is not None:
                        logger.warning(
                            "Label %s line %d (%r): multi-stroke font %r (S%d) "
                            "snapped to %.4fin, below the gap-free floor "
                            "%.4fin; stepped up to %.4fin to keep the passes "
                            "overlapping.",
                            label_id,
                            line_index,
                            line.text,
                            line_font,
                            stroke_count,
                            cutter_dia,
                            ladder.floor,
                            bumped,
                        )
                        cutter_dia = bumped
                logger.info(
                    "Label %s line %d: multi-stroke font %r (S%d), boldness "
                    "factor %g, overlap floor %g -> cutter %.4fin (implicit "
                    "pass overlap %.3f).",
                    label_id,
                    line_index,
                    line_font,
                    stroke_count,
                    line_target_boldness_factor,
                    line_multistroke_overlap_ratio,
                    cutter_dia,
                    ladder.implicit_overlap,
                )
            else:
                cutter_dia = get_cutter_diameter(
                    nominal_height, available_cutters, tolerance_factor
                )
            toolpath_height = nominal_height - effective_cutter_diameter(
                cutter_dia, line_cutter_buffer
            )
            if stroke_count > 1 and toolpath_height <= 0.0:
                raise CutterSizeError(
                    f"label {label_id!r} line {line_index} ({line.text!r}): "
                    f"multi-stroke cutter {cutter_dia:g}in"
                    f"{_buffer_suffix(line_cutter_buffer)} leaves no material "
                    f"to engrave (text_height {nominal_height:g}in); lower the "
                    f"boldness factor or increase text_height"
                )

        # The width this line's tool engraves (tool + kerf buffer). Every
        # geometry that measures INK consumes it; `cutter_dia` above stays the
        # physical tool (pen map, PLT file names, the downsize ladder).
        effective_cutter = effective_cutter_diameter(cutter_dia, line_cutter_buffer)

        # Resolve spacing (kerning measures the engraved stroke, so the
        # fallback clearance scales with the EFFECTIVE width, not the tool)
        char_spacing = (
            line.character_spacing
            or label_input.character_spacing
            or job.character_spacing
            or (effective_cutter * 1.5)
        )

        # Resolve line_spacing, checking for "auto" at each cascade level
        # (the cascade's last term is the ``auto`` sentinel itself, so the
        # resolved value is never ``None``).
        line_spacing_raw: Union[float, str] = (
            line.line_spacing
            or label_input.line_spacing
            or job.line_spacing
            or DEFAULT_LINE_SPACING
        )

        # ``auto`` (the sentinel, measured later) becomes -1.0; a number, or a
        # numeric string (``line_spacing: "1.5"``), becomes that float.
        if line_spacing_raw == "auto":
            line_spacing: float = -1.0
        else:
            line_spacing = float(line_spacing_raw)

        # Resolve horizontal compression limit explicitly so an intentional
        # `0.0` (compression disabled) is honored instead of falling
        # through to a parent value.
        if line.max_h_compress is not None:
            line_max_h_compress: float = line.max_h_compress
        elif label_input.max_h_compress is not None:
            line_max_h_compress = label_input.max_h_compress
        elif job.max_h_compress is not None:
            line_max_h_compress = job.max_h_compress
        else:
            line_max_h_compress = DEFAULT_MAX_H_COMPRESS

        # Resolve horizontal text alignment (line -> label -> job -> default).
        if line.text_h_alignment is not None:
            line_text_h_alignment: str = line.text_h_alignment.value
        elif label_input.text_h_alignment is not None:
            line_text_h_alignment = label_input.text_h_alignment.value
        elif job.text_h_alignment is not None:
            line_text_h_alignment = job.text_h_alignment.value
        else:
            line_text_h_alignment = DEFAULT_TEXT_H_ALIGNMENT

        # Resolve the stroke-color layer tag (line -> label -> default).
        # Deliberately no job tier: text_color distinguishes otherwise-
        # equivalent text within/between labels and never cascades from
        # the job (the schema rejects a job-level value outright).
        if line.text_color is not None:
            line_text_color: str = line.text_color.value
        elif label_input.text_color is not None:
            line_text_color = label_input.text_color.value
        else:
            line_text_color = DEFAULT_TEXT_COLOR

        # Resolve the PLT-font space advance fraction explicitly so an
        # intentional `0.0` is honored instead of falling through to a
        # parent value (line -> label -> job -> default).
        if line.space_width_fraction is not None:
            line_space_width_fraction: float = line.space_width_fraction
        elif label_input.space_width_fraction is not None:
            line_space_width_fraction = label_input.space_width_fraction
        elif job.space_width_fraction is not None:
            line_space_width_fraction = job.space_width_fraction
        else:
            line_space_width_fraction = DEFAULT_SPACE_WIDTH_FRACTION

        # Resolve the PLT-font global minimum glyph width fraction with the
        # same explicit-None precedence (line -> label -> job -> default).
        if line.min_glyph_width_fraction is not None:
            line_min_glyph_width_fraction: float = line.min_glyph_width_fraction
        elif label_input.min_glyph_width_fraction is not None:
            line_min_glyph_width_fraction = label_input.min_glyph_width_fraction
        elif job.min_glyph_width_fraction is not None:
            line_min_glyph_width_fraction = job.min_glyph_width_fraction
        else:
            line_min_glyph_width_fraction = DEFAULT_MIN_GLYPH_WIDTH_FRACTION

        # Resolve the PLT-font kerning window fraction with the same
        # explicit-None precedence (line -> label -> job -> default).
        if line.kerning_window_fraction is not None:
            line_kerning_window_fraction: float = line.kerning_window_fraction
        elif label_input.kerning_window_fraction is not None:
            line_kerning_window_fraction = label_input.kerning_window_fraction
        elif job.kerning_window_fraction is not None:
            line_kerning_window_fraction = job.kerning_window_fraction
        else:
            line_kerning_window_fraction = DEFAULT_KERNING_WINDOW_FRACTION

        # Resolve the PLT-font kerning metric with the same explicit-None
        # precedence (line -> label -> job -> default).
        if line.kerning_metric is not None:
            line_kerning_metric: KerningMetric = line.kerning_metric
        elif label_input.kerning_metric is not None:
            line_kerning_metric = label_input.kerning_metric
        elif job.kerning_metric is not None:
            line_kerning_metric = job.kerning_metric
        else:
            line_kerning_metric = DEFAULT_KERNING_METRIC

        # Resolve the PLT-font kerning spacing knobs with the same
        # explicit-None precedence (line -> label -> job -> default).
        if line.kerning_penetration_scale is not None:
            line_kerning_penetration_scale: float = line.kerning_penetration_scale
        elif label_input.kerning_penetration_scale is not None:
            line_kerning_penetration_scale = label_input.kerning_penetration_scale
        elif job.kerning_penetration_scale is not None:
            line_kerning_penetration_scale = job.kerning_penetration_scale
        else:
            line_kerning_penetration_scale = DEFAULT_KERNING_PENETRATION_SCALE

        if line.kerning_recession_scale is not None:
            line_kerning_recession_scale: float = line.kerning_recession_scale
        elif label_input.kerning_recession_scale is not None:
            line_kerning_recession_scale = label_input.kerning_recession_scale
        elif job.kerning_recession_scale is not None:
            line_kerning_recession_scale = job.kerning_recession_scale
        else:
            line_kerning_recession_scale = DEFAULT_KERNING_RECESSION_SCALE

        if line.kerning_min_gap_fraction is not None:
            line_kerning_min_gap_fraction: float = line.kerning_min_gap_fraction
        elif label_input.kerning_min_gap_fraction is not None:
            line_kerning_min_gap_fraction = label_input.kerning_min_gap_fraction
        elif job.kerning_min_gap_fraction is not None:
            line_kerning_min_gap_fraction = job.kerning_min_gap_fraction
        else:
            line_kerning_min_gap_fraction = DEFAULT_KERNING_MIN_GAP_FRACTION

        if line.fallback_advance_fraction is not None:
            line_fallback_advance_fraction: float = line.fallback_advance_fraction
        elif label_input.fallback_advance_fraction is not None:
            line_fallback_advance_fraction = label_input.fallback_advance_fraction
        elif job.fallback_advance_fraction is not None:
            line_fallback_advance_fraction = job.fallback_advance_fraction
        else:
            line_fallback_advance_fraction = DEFAULT_FALLBACK_ADVANCE_FRACTION

        # Resolve the manual-kern marker strings with the same explicit-None
        # precedence (line -> label -> job -> unset). `None` disables the
        # marker, so a job that configures nothing keeps every line on the
        # historical bit-identical render path.
        if line.kern_pos_string is not None:
            line_kern_pos_string: Optional[str] = line.kern_pos_string
        elif label_input.kern_pos_string is not None:
            line_kern_pos_string = label_input.kern_pos_string
        elif job.kern_pos_string is not None:
            line_kern_pos_string = job.kern_pos_string
        else:
            line_kern_pos_string = DEFAULT_KERN_POS_STRING

        if line.kern_neg_string is not None:
            line_kern_neg_string: Optional[str] = line.kern_neg_string
        elif label_input.kern_neg_string is not None:
            line_kern_neg_string = label_input.kern_neg_string
        elif job.kern_neg_string is not None:
            line_kern_neg_string = job.kern_neg_string
        else:
            line_kern_neg_string = DEFAULT_KERN_NEG_STRING

        # Resolve the manual-kern width fraction with the same precedence; an
        # intentional 0.0 (markers consume their characters, shift nothing)
        # is honored.
        if line.kern_width_fraction is not None:
            line_kern_width_fraction: float = line.kern_width_fraction
        elif label_input.kern_width_fraction is not None:
            line_kern_width_fraction = label_input.kern_width_fraction
        elif job.kern_width_fraction is not None:
            line_kern_width_fraction = job.kern_width_fraction
        else:
            line_kern_width_fraction = DEFAULT_KERN_WIDTH_FRACTION

        # Resolve the small-caps downscale with the same explicit-None
        # precedence (line -> label -> job -> default); an explicit 1.0
        # (base-identical rendering) is honored.
        if line.sc_scale is not None:
            line_sc_scale: float = line.sc_scale
        elif label_input.sc_scale is not None:
            line_sc_scale = label_input.sc_scale
        elif job.sc_scale is not None:
            line_sc_scale = job.sc_scale
        else:
            line_sc_scale = DEFAULT_SC_SCALE

        # Resolve the bare <sup>/<sub> run downscale with the same
        # explicit-None precedence (line -> label -> job -> default); an
        # explicit 1.0 (full-size shift) is honored.
        if line.supersubscript_downscale is not None:
            line_supersubscript_downscale: float = line.supersubscript_downscale
        elif label_input.supersubscript_downscale is not None:
            line_supersubscript_downscale = label_input.supersubscript_downscale
        elif job.supersubscript_downscale is not None:
            line_supersubscript_downscale = job.supersubscript_downscale
        else:
            line_supersubscript_downscale = DEFAULT_SUPERSUBSCRIPT_DOWNSCALE

        # Resolve the inline-markup delimiter pair with the same
        # explicit-None precedence (line -> label -> job -> default).
        if line.html_brackets is not None:
            line_html_brackets: str = line.html_brackets
        elif label_input.html_brackets is not None:
            line_html_brackets = label_input.html_brackets
        elif job.html_brackets is not None:
            line_html_brackets = job.html_brackets
        else:
            line_html_brackets = DEFAULT_HTML_BRACKETS

        # Resolve the italic slant angle with the same precedence; an
        # intentional 0.0 (upright) is honored.
        if line.italic_angle is not None:
            line_italic_angle: float = line.italic_angle
        elif label_input.italic_angle is not None:
            line_italic_angle = label_input.italic_angle
        elif job.italic_angle is not None:
            line_italic_angle = job.italic_angle
        else:
            line_italic_angle = DEFAULT_ITALIC_ANGLE

        # Resolve the underline extra-air fraction with the same precedence;
        # an intentional 0.0 (strokes may touch, gaps only on true overlap)
        # is honored.
        if line.underline_offset_fraction is not None:
            line_underline_offset_fraction: float = line.underline_offset_fraction
        elif label_input.underline_offset_fraction is not None:
            line_underline_offset_fraction = label_input.underline_offset_fraction
        elif job.underline_offset_fraction is not None:
            line_underline_offset_fraction = job.underline_offset_fraction
        else:
            line_underline_offset_fraction = DEFAULT_UNDERLINE_OFFSET_FRACTION

        # Resolve the underline break-clearance fraction with the same
        # precedence; an intentional 0.0 (the cut sits at stroke tangency) is
        # honored.
        if line.underline_break_clearance_fraction is not None:
            line_underline_break_clearance_fraction: float = line.underline_break_clearance_fraction
        elif label_input.underline_break_clearance_fraction is not None:
            line_underline_break_clearance_fraction = label_input.underline_break_clearance_fraction
        elif job.underline_break_clearance_fraction is not None:
            line_underline_break_clearance_fraction = job.underline_break_clearance_fraction
        else:
            line_underline_break_clearance_fraction = DEFAULT_UNDERLINE_BREAK_CLEARANCE_FRACTION

        # Resolve the underline break-at-spaces permission with the same
        # explicit-None precedence (line -> label -> job -> default) so an
        # intentional `False` (continuous underline) is honored.
        if line.underline_break_spaces is not None:
            line_underline_break_spaces: bool = line.underline_break_spaces
        elif label_input.underline_break_spaces is not None:
            line_underline_break_spaces = label_input.underline_break_spaces
        elif job.underline_break_spaces is not None:
            line_underline_break_spaces = job.underline_break_spaces
        else:
            line_underline_break_spaces = DEFAULT_UNDERLINE_BREAK_SPACES

        # Resolve the strikethrough height fraction with the same
        # explicit-None precedence (line -> label -> job -> default); an
        # intentional 0.0 (the stroke sits on the baseline) is honored, and
        # the default `None` keeps the cap-band-midline centering (the
        # value stays `None` all the way to ResolvedTextLine, whose
        # `strikethrough_cap` property resolves the midline).
        if line.strikethrough_offset_fraction is not None:
            line_strikethrough_offset_fraction: Optional[float] = line.strikethrough_offset_fraction
        elif label_input.strikethrough_offset_fraction is not None:
            line_strikethrough_offset_fraction = label_input.strikethrough_offset_fraction
        elif job.strikethrough_offset_fraction is not None:
            line_strikethrough_offset_fraction = job.strikethrough_offset_fraction
        else:
            line_strikethrough_offset_fraction = DEFAULT_STRIKETHROUGH_OFFSET_FRACTION

        # Resolve the strikethrough break-at-spaces permission with the same
        # explicit-None precedence (line -> label -> job -> default) so an
        # intentional `False` (continuous stroke) is honored.
        if line.strikethrough_break_spaces is not None:
            line_strikethrough_break_spaces: bool = line.strikethrough_break_spaces
        elif label_input.strikethrough_break_spaces is not None:
            line_strikethrough_break_spaces = label_input.strikethrough_break_spaces
        elif job.strikethrough_break_spaces is not None:
            line_strikethrough_break_spaces = job.strikethrough_break_spaces
        else:
            line_strikethrough_break_spaces = DEFAULT_STRIKETHROUGH_BREAK_SPACES

        # Resolve the auto-centred character set with the same explicit-None
        # precedence (line -> label -> job -> default); an intentional ""
        # (auto-apply disabled, the <vc> tag alone) is honored.
        if line.v_center_chars is not None:
            line_v_center_chars: str = line.v_center_chars
        elif label_input.v_center_chars is not None:
            line_v_center_chars = label_input.v_center_chars
        elif job.v_center_chars is not None:
            line_v_center_chars = job.v_center_chars
        else:
            line_v_center_chars = DEFAULT_V_CENTER_CHARS

        # Resolve the bold markup's boldness multiplier with the same
        # explicit-None precedence (line -> label -> job -> default); an
        # intentional 1.0 (no boost on multi-stroke fonts) is honored.
        if line.bold_boldness_multiplier is not None:
            line_bold_boldness_multiplier: float = line.bold_boldness_multiplier
        elif label_input.bold_boldness_multiplier is not None:
            line_bold_boldness_multiplier = label_input.bold_boldness_multiplier
        elif job.bold_boldness_multiplier is not None:
            line_bold_boldness_multiplier = job.bold_boldness_multiplier
        else:
            line_bold_boldness_multiplier = DEFAULT_BOLD_BOLDNESS_MULTIPLIER

        # Parse the line's inline markup with its own resolved delimiters
        # (validation-time loud failure, like an unknown font: a
        # MarkupError propagates as a ValueError and aborts the job). The
        # font resolver canonicalizes every <f:...> argument at open time, so
        # an unknown run font aborts here with the tag position (MarkupError)
        # and the reflow round-trip re-resolves canonical names to identity.
        # An inline <toolpath> payload's path is canonicalized against the
        # SPEC directory here (the <f:...> mirror) and checked for existence,
        # so a spec-relative artwork path resolves exactly like a content
        # item's `path`, a missing file aborts the job with the tag position,
        # and the raw text carries the canonical path (the reflow round-trip).
        # spec_dir=None (a library caller) keeps the authored path and the
        # resolve_toolpath_path cwd fallback.
        markup_left, markup_right = split_brackets(line_html_brackets)
        _validate_kern_markers(
            label_id=label_id,
            line_index=line_index,
            line_text=line.text,
            kern_pos=line_kern_pos_string,
            kern_neg=line_kern_neg_string,
            left=markup_left,
            right=markup_right,
        )
        styled = parse_markup(
            line.text,
            markup_left,
            markup_right,
            font_resolver=_canonical_font_name,
            kern_pos=line_kern_pos_string,
            kern_neg=line_kern_neg_string,
            color_resolver=_canonical_text_color,
            toolpath_resolver=(None if spec_dir is None else _spec_toolpath_resolver(spec_dir)),
        )

        # Scale markup: a `<scale:N>` run engraves with the cutter that its
        # effective height (`N * nominal_height`) of text would get on its
        # own, so the run's stroke weight matches text authored at that size.
        # The ladder runs on demand from each character's scale factor (see
        # :func:`scale_cutter_ladder`), so nothing is resolved here -- the line
        # only stores the ladder's inputs (the inventory + tolerance) below.

        # Cutter markup: a `<c:D>` run engraves with the EXPLICIT diameter
        # it declares, overriding every other cutter setting for the segment
        # (the line's own tool, the `<b>` bold rung, the `<scale:N>`
        # ladder). The diameter is snapped to the shop inventory here (the
        # same rule the line-level `cutter_size` uses) and validated
        # against the line's nominal height: a tool at or above the text
        # height leaves no material to engrave, so the job aborts (the
        # `CutterSizeError` contract, fail-loud). The per-character
        # derivation (:attr:`ResolvedTextLine.per_char_cutters`) re-derives
        # the same snapped value from the same cached helper, so the two can
        # never disagree.
        if any(run.style.cutter is not None for run in styled.runs):
            _validate_cutter_markup(
                label_id=label_id,
                line_index=line_index,
                line_text=line.text,
                nominal_height=nominal_height,
                styled_runs=styled.runs,
                available_cutters=available_cutters,
                cutter_buffer=line_cutter_buffer,
            )

        # Bold markup: the `<b>` runs engrave with a thicker cutter (see
        # `generate/markup/AGENTS.md` "Inline Bold (`<b>`)"). Single-stroke
        # PLT and TTF
        # lines step to the next larger inventory rung; a multi-stroke (bold)
        # PLT font re-runs the boldness ladder at the boosted factor. `None`
        # (no rung above, e.g. the top of the inventory) leaves the bold runs
        # on the plain cutter (WARNING logged there).
        bold_cutter: Optional[float] = None
        bold_toolpath: Optional[float] = None
        if any(run.style.bold for run in styled.runs):
            bold_cutter = _bold_cutter_diameter(
                label_id=label_id,
                line_index=line_index,
                line_text=line.text,
                font=line_font,
                nominal_height=nominal_height,
                cutter_dia=cutter_dia,
                explicit_cutter=line_cutter_size is not None,
                target_boldness_factor=line_target_boldness_factor,
                multistroke_overlap_ratio=line_multistroke_overlap_ratio,
                bold_boldness_multiplier=line_bold_boldness_multiplier,
                available_cutters=available_cutters,
            )
            if bold_cutter is not None:
                # The rung is a physical tool; the toolpath compensates for
                # the width it engraves (tool + kerf buffer), matching the
                # plain run above.
                bold_toolpath = nominal_height - effective_cutter_diameter(
                    bold_cutter, line_cutter_buffer
                )

        # Per-run scale cutters: each `<scale:N>` run engraves with the
        # cutter for `N * nominal_height` of text (the same ladder the
        # automatic cutter uses), so a 0.5x run on 1in text engraves with the
        # 0.5in text's tool instead of the 1in tool. The line stores the
        # ladder's *inputs* (the inventory + snap tolerance) and derives each
        # character's cutter from its scale factor on demand -- never a stored
        # positional array, which a text-rewriting pre-pass (the line-content
        # reflow) would leave misaligned, silently handing a downscaled run the
        # neighbouring plain text's (larger) cutter.
        scale_cutter_inventory = (
            tuple(sorted(set(available_cutters))) if available_cutters else None
        )

        # Resolve the compression-driven cutter reduction permission with the
        # same explicit-None precedence (line -> label -> job -> default) so an
        # intentional `False` (opt-out) is honored instead of falling through
        # to a parent value.
        if line.cutter_downsize is not None:
            line_cutter_downsize: bool = line.cutter_downsize
        elif label_input.cutter_downsize is not None:
            line_cutter_downsize = label_input.cutter_downsize
        elif job.cutter_downsize is not None:
            line_cutter_downsize = job.cutter_downsize
        else:
            line_cutter_downsize = DEFAULT_CUTTER_DOWNSIZE

        # Resolve the downsizing step budget with the same precedence; an
        # intentional `0` (mechanism disabled) is honored.
        if line.max_cutter_downsizes is not None:
            line_max_cutter_downsizes: int = line.max_cutter_downsizes
        elif label_input.max_cutter_downsizes is not None:
            line_max_cutter_downsizes = label_input.max_cutter_downsizes
        elif job.max_cutter_downsizes is not None:
            line_max_cutter_downsizes = job.max_cutter_downsizes
        else:
            line_max_cutter_downsizes = DEFAULT_MAX_CUTTER_DOWNSIZES

        # Resolve the per-label downsize-sharing flag with the same
        # precedence; an intentional `False` (per-line behavior) is honored.
        if line.cutter_downsize_global is not None:
            line_cutter_downsize_global: bool = line.cutter_downsize_global
        elif label_input.cutter_downsize_global is not None:
            line_cutter_downsize_global = label_input.cutter_downsize_global
        elif job.cutter_downsize_global is not None:
            line_cutter_downsize_global = job.cutter_downsize_global
        else:
            line_cutter_downsize_global = DEFAULT_CUTTER_DOWNSIZE_GLOBAL

        # Resolve the job-wide sharing scope with the same precedence; an
        # intentional `False` (per-label sharing) is honored.
        if line.cutter_downsize_global_job_wide is not None:
            line_cutter_downsize_global_job_wide: bool = line.cutter_downsize_global_job_wide
        elif label_input.cutter_downsize_global_job_wide is not None:
            line_cutter_downsize_global_job_wide = label_input.cutter_downsize_global_job_wide
        elif job.cutter_downsize_global_job_wide is not None:
            line_cutter_downsize_global_job_wide = job.cutter_downsize_global_job_wide
        else:
            line_cutter_downsize_global_job_wide = DEFAULT_CUTTER_DOWNSIZE_GLOBAL_JOB_WIDE

        # Resolve the per-label horizontal-compression-sharing flag with the
        # same precedence; an intentional `True` (opt-in) is honored.
        if line.h_compress_global is not None:
            line_h_compress_global: bool = line.h_compress_global
        elif label_input.h_compress_global is not None:
            line_h_compress_global = label_input.h_compress_global
        elif job.h_compress_global is not None:
            line_h_compress_global = job.h_compress_global
        else:
            line_h_compress_global = DEFAULT_H_COMPRESS_GLOBAL

        # Resolve the grouping scope of the shared compression with the same
        # precedence; an intentional `False` (label-wide sharing) is
        # honored.
        if line.h_compress_global_same_height_only is not None:
            line_h_compress_global_same_height_only: bool = line.h_compress_global_same_height_only
        elif label_input.h_compress_global_same_height_only is not None:
            line_h_compress_global_same_height_only = label_input.h_compress_global_same_height_only
        elif job.h_compress_global_same_height_only is not None:
            line_h_compress_global_same_height_only = job.h_compress_global_same_height_only
        else:
            line_h_compress_global_same_height_only = DEFAULT_H_COMPRESS_GLOBAL_SAME_HEIGHT_ONLY

        # Resolve the arc-preserving-transforms flag with the same precedence;
        # an intentional `False` (polygonize) is honored.
        if line.arc_preserve_compression is not None:
            line_arc_preserve_compression: bool = line.arc_preserve_compression
        elif label_input.arc_preserve_compression is not None:
            line_arc_preserve_compression = label_input.arc_preserve_compression
        elif job.arc_preserve_compression is not None:
            line_arc_preserve_compression = job.arc_preserve_compression
        else:
            line_arc_preserve_compression = DEFAULT_ARC_PRESERVE_COMPRESSION

        # Resolve the word-level line-content reflow permission with the same
        # precedence; an intentional `True` (opt-in) is honored.
        if line.optimize_line_content is not None:
            line_optimize_line_content: bool = line.optimize_line_content
        elif label_input.optimize_line_content is not None:
            line_optimize_line_content = label_input.optimize_line_content
        elif job.optimize_line_content is not None:
            line_optimize_line_content = job.optimize_line_content
        else:
            line_optimize_line_content = DEFAULT_OPTIMIZE_LINE_CONTENT

        # Resolve the reflow line cap with the same precedence; only `None`
        # means unset (no growth), so no explicit value is ever shadowed.
        if line.optimize_line_content_max_lines is not None:
            line_max_lines: Optional[int] = line.optimize_line_content_max_lines
        elif label_input.optimize_line_content_max_lines is not None:
            line_max_lines = label_input.optimize_line_content_max_lines
        elif job.optimize_line_content_max_lines is not None:
            line_max_lines = job.optimize_line_content_max_lines
        else:
            line_max_lines = DEFAULT_OPTIMIZE_LINE_CONTENT_MAX_LINES

        # Resolve the alphanumeric cap-line clamping flag with the same
        # precedence; an intentional `False` (no clamping) is honored.
        if line.enforce_cap_line is not None:
            line_enforce_cap_line: bool = line.enforce_cap_line
        elif label_input.enforce_cap_line is not None:
            line_enforce_cap_line = label_input.enforce_cap_line
        elif job.enforce_cap_line is not None:
            line_enforce_cap_line = job.enforce_cap_line
        else:
            line_enforce_cap_line = DEFAULT_ENFORCE_CAP_LINE

        resolved_content.append(
            ResolvedTextLine(
                text=line.text,
                nominal_text_height=nominal_height,
                toolpath_text_height=toolpath_height,
                cutter_diameter=cutter_dia,
                character_spacing=char_spacing,
                line_spacing=line_spacing,
                max_h_compress=line_max_h_compress,
                text_h_alignment=line_text_h_alignment,
                text_color=line_text_color,
                tool_options=declared_class_values(line.tool_options, TEXT_CLASS),
                font=line_font,
                space_width_fraction=line_space_width_fraction,
                min_glyph_width_fraction=line_min_glyph_width_fraction,
                kerning_window_fraction=line_kerning_window_fraction,
                kerning_metric=line_kerning_metric,
                kerning_penetration_scale=line_kerning_penetration_scale,
                kerning_recession_scale=line_kerning_recession_scale,
                kerning_min_gap_fraction=line_kerning_min_gap_fraction,
                fallback_advance_fraction=line_fallback_advance_fraction,
                kern_pos_string=line_kern_pos_string,
                kern_neg_string=line_kern_neg_string,
                kern_width_fraction=line_kern_width_fraction,
                sc_scale=line_sc_scale,
                supersubscript_downscale=line_supersubscript_downscale,
                html_brackets=line_html_brackets,
                italic_angle=line_italic_angle,
                underline_offset_fraction=line_underline_offset_fraction,
                underline_break_clearance_fraction=line_underline_break_clearance_fraction,
                underline_break_spaces=line_underline_break_spaces,
                strikethrough_offset_fraction=line_strikethrough_offset_fraction,
                strikethrough_break_spaces=line_strikethrough_break_spaces,
                v_center_chars=line_v_center_chars,
                bold_boldness_multiplier=line_bold_boldness_multiplier,
                bold_cutter_diameter=bold_cutter,
                bold_toolpath_text_height=bold_toolpath,
                scale_cutter_inventory=scale_cutter_inventory,
                scale_cutter_tolerance=tolerance_factor,
                plain_text=styled.plain_text,
                styled_runs=styled.runs,
                # File-location context for an inline <toolpath>: the RENDER
                # loads the slot geometry (long after this parse), and the
                # reflow's serialize/re-parse round-trip needs the same base to
                # keep a canonical path idempotent.
                toolpath_base_dir=None if spec_dir is None else str(spec_dir),
                cutter_size=line_cutter_size,
                cutter_buffer=line_cutter_buffer,
                target_boldness_factor=line_target_boldness_factor,
                multistroke_overlap_ratio=line_multistroke_overlap_ratio,
                cutter_downsize=line_cutter_downsize,
                max_cutter_downsizes=line_max_cutter_downsizes,
                cutter_downsize_global=line_cutter_downsize_global,
                cutter_downsize_global_job_wide=line_cutter_downsize_global_job_wide,
                h_compress_global=line_h_compress_global,
                h_compress_global_same_height_only=line_h_compress_global_same_height_only,
                arc_preserve_compression=line_arc_preserve_compression,
                optimize_line_content=line_optimize_line_content,
                optimize_line_content_max_lines=line_max_lines,
                new_line=line.new_line,
                enforce_cap_line=line_enforce_cap_line,
                marker_text=marker_text,
                align_group_id=align_group_id,
                list_item=list_item,
                list_marker_gap_fraction=marker_gap,
            )
        )
    return _apply_reflow_line_caps(resolved_content, label_id)


def _toolpath_content_area(
    width: float,
    height: float,
    h_margin: float,
    v_margin: float,
    shape_type: str,
    rounded_fraction: float,
    rounded_proportional: bool,
) -> Tuple[float, float]:
    """Inner content box an imported item must fit inside, in inches.

    The box is the one the renderer stacks text lines in: the margin box, with
    the boundary-shape insets the label's own shape imposes (an ellipse erodes
    radially, a rounded rectangle loses its corners -- the same helpers
    :mod:`plt_optimizer.generate.label_renderer` uses to place text).

    Args:
        width: The label's final width in inches.
        height: The label's final height in inches.
        h_margin: Resolved horizontal margin in inches.
        v_margin: Resolved vertical margin in inches.
        shape_type: The resolved boundary shape (`LabelShape` value).
        rounded_fraction: Resolved rectangular-border corner rounding.
        rounded_proportional: Whether that rounding is per-dimension.

    Returns:
        The `(width, height)` of the content box, inches.
    """
    if shape_type == LabelShape.ROUND.value:
        return ellipse_content_inset(width, height, h_margin, v_margin)
    corner = rounded_rect_corner_params(width, height, rounded_fraction, rounded_proportional)
    if corner is not None:
        return rounded_rect_content_inset(width, height, h_margin, v_margin, corner)
    return width - 2.0 * h_margin, height - 2.0 * v_margin


#: How a caller measures the natural width of a line carrying an inline slot,
#: for the fit gate (see :data:`InlineWidthMeasurer`). Set once by the renderer
#: at import time -- resolution must not import it (the renderer imports
#: resolution), and a caller that never imports the renderer has no measurement
#: to offer. ``None`` (the default) makes the gate fall back to the sum of the
#: slot widths, which over-charges a line whose text is short: the safe
#: direction for a fit check, and never a silent pass.
inline_line_width_hook: Optional[InlineWidthMeasurer] = None


class InlineBand(NamedTuple):
    """One inline slot measured where the text line can place it.

    Attributes:
        source: The artwork path as the ref carries it (the resolver
            canonicalized it), used in messages.
        width_inches: Rotated slot width -- the advance it takes at the cursor.
        height_inches: Rotated slot height.
        rise_inches: Ink above the line's baseline (``height - translate_y``).
        hang_inches: Ink below the line's baseline (``height + translate_y``).
        translate_y: The authored vertical offset (``+`` = down the label).
    """

    source: str
    width_inches: float
    height_inches: float
    rise_inches: float
    hang_inches: float
    translate_y: float


def inline_slot_geometries(line: ResolvedTextLine, context: str = "") -> List[ToolpathGeometry]:
    """Return one :class:`ToolpathGeometry` per inline slot of a line, in text order.

    This is the loading entry point for an inline ``<toolpath>`` slot: geometry
    comes from the module cache with the slot's own pose, so a line (or a job)
    that repeats a file and a pose parses it once. A slot whose file vanished
    between resolve and render raises
    :class:`~plt_optimizer.generate.toolpath.ToolpathFitError` naming the slot
    position -- the same fail-loud contract a whole-line item has at the gate.

    Args:
        line: The resolved line (its :attr:`ResolvedTextLine.per_char_toolpaths`
            carries the slots; a line with none costs nothing here).
        context: Where the line sits, for the error message -- a renderer passes
            ``"{label.id} line {index}"``; a bare caller leaves it empty.

    Returns:
        One geometry per slot, in text order; empty for a line without slots.
        Each carries its file's rapid-travel ``optimization`` stats.

    Raises:
        ToolpathFitError: A slot's file cannot be loaded.
    """

    where = f"Label {context}: " if context else ""
    geometries: List[ToolpathGeometry] = []
    for index, ref in enumerate(line.per_char_toolpaths):
        if ref is None:
            continue
        try:
            # An inline slot's x is owned by the text cursor: translate_x=0.0,
            # and the ref carries no such key at all.
            geometries.append(
                load_toolpath_geometry(
                    ref.path,
                    scale=ref.scale,
                    rotation_degrees=ref.rotation_degrees,
                    translate_x=0.0,
                    translate_y=ref.translate_y,
                    base_dir=(
                        Path(line.toolpath_base_dir) if line.toolpath_base_dir is not None else None
                    ),
                    label_id=context,
                    index=index,
                )
            )
        except ToolpathError as exc:
            raise ToolpathFitError(
                f"{where}inline toolpath slot {index} ({ref.path!r}) cannot be loaded: {exc}"
            ) from exc
    return geometries


def inline_slot_bands(line: ResolvedTextLine, context: str = "") -> List[InlineBand]:
    """Return one :class:`InlineBand` per inline slot of a line, in text order.

    The bands come from :func:`inline_slot_geometries`, so a caller that wants a
    slot's optimization stats and a caller that wants its ink box load the same
    cached geometry.

    Args:
        line: The resolved line (its :attr:`ResolvedTextLine.per_char_toolpaths`
            carries the slots; a line with none costs nothing here).
        context: Where the line sits, for the error message -- a renderer passes
            ``"{label.id} line {index}"``; a bare caller leaves it empty.

    Returns:
        One band per slot, in text order; empty for a line without slots.

    Raises:
        ToolpathFitError: A slot's file cannot be loaded.
    """

    return [
        InlineBand(
            source=geometry.source,
            width_inches=geometry.width_inches,
            height_inches=geometry.height_inches,
            rise_inches=max(0.0, geometry.height_inches - geometry.translate_y),
            hang_inches=max(0.0, geometry.height_inches + geometry.translate_y),
            translate_y=geometry.translate_y,
        )
        for geometry in inline_slot_geometries(line, context)
    ]


def inline_ink_deltas(line: ResolvedTextLine, context: str = "") -> tuple[float, float]:
    """Return the inline slots' (ink above baseline, ink below baseline) inches.

    The baseline pitch model charges a gap from the band that borders it: a
    text line's band is its cap height above the baseline and (when descenders
    are charged) its descender below. An inline slot is ink at that same
    baseline, so a caller measures the line as::

        pitch_basis = max(pitch_basis, rise)   # the gap ABOVE the line
        descender   = max(descender, hang)     # the gap BELOW the line

    Both folds only ever GROW a text line's band, so a line without a slot --
    every line of every existing job -- is the identity.

    Args:
        line: The resolved line.
        context: Where the line sits, for a load error's message (see
            :func:`inline_slot_bands`).

    Returns:
        ``(rise, hang)`` in inches: the tallest slot ink above the baseline and
        the deepest below it (both ``0.0`` for a line with no slots).
    """

    bands = inline_slot_bands(line, context)
    if not bands:
        return 0.0, 0.0
    return (
        max(band.rise_inches for band in bands),
        max(band.hang_inches for band in bands),
    )


def inline_pitch_charges(content: Sequence[ResolvedTextLine]) -> tuple[List[float], List[float]]:
    """Return the label's ``(inline_above, inline_below)`` pitch charges, per line.

    The pitch-model entry point for inline ``<toolpath>`` slots: a caller that
    stacks lines by baseline passes the pair straight into the pitch chain
    (:func:`baseline_pitch` and the consumers built on it), where a slot's ink
    is charged to the two gaps it borders -- ink above a baseline joins the
    charge of the gap ABOVE that line (the way a cap band carries its gap) and
    ink below joins the gap BELOW (the way a descender does). A label without a
    slot returns two lists of zeros, which the pitch model reads as "nothing to
    charge", so every existing label is untouched.

    Args:
        content: The label's resolved lines, in layout order.

    Returns:
        ``(inline_above, inline_below)``, one entry per line, inches (see
        :func:`inline_ink_deltas`).
    """

    deltas = [inline_ink_deltas(line) for line in content]
    return [rise for rise, _hang in deltas], [hang for _rise, hang in deltas]


def _inline_content_reach(
    bands: Sequence[InlineBand],
    width: float,
    content_width: float,
    content_height: float,
    *,
    elliptical: bool,
    corner_radius: float,
) -> float:
    """Return the inline slots' farthest ink, in units of a boundary box.

    The band is the box the slots' ink can occupy, and it is deliberately the
    band a line's ink occupies rather than a guessed placement: horizontally it
    spans ``[0, width]`` -- ``width`` is the line's NATURAL width, the same
    measurement the text overflow/compression model uses, so a slot is charged
    for the width it adds to the line and never for a placement the alignment
    has not chosen -- and vertically it spans the line's baseline ink,
    ``[-max(hang), +max(rise)]`` (the content box is centered on the block's ink
    mid-height, which is where a text line's band is centered too).

    Args:
        bands: The line's slot bands (see :func:`inline_slot_bands`).
        width: The band's horizontal span in inches (the line's natural width,
            or the sum of slot widths when no measurer is available).
        content_width: Boundary width in inches.
        content_height: Boundary height in inches.
        elliptical: Measure against the inscribed ellipse (a ``round`` label).
        corner_radius: Rounded-rectangle corner radius of the boundary.

    Returns:
        The normalized reach (``1.0`` is exactly on the boundary), using the
        same shape metrics as :func:`ink_reach_ratio`.
    """

    if content_width <= 0.0 or content_height <= 0.0:
        return 0.0
    rise = max(band.rise_inches for band in bands)
    hang = max(band.hang_inches for band in bands)
    span = max(float(width), max((band.width_inches for band in bands), default=0.0))
    half_w = content_width / 2.0
    half_h = content_height / 2.0
    # Half-extents of the ink band measured from the boundary's centre: the
    # band's TOP sits `rise` below the content box's top edge, its BOTTOM
    # `hang` above the box's bottom edge (a slot inked past an edge is a
    # negative margin, which the reach below reports as > 1.0).
    x_extent = span / 2.0
    y_top = half_h - rise
    y_bottom = half_h - hang
    y_abs = max(abs(y_top), abs(y_bottom))
    radius = max(0.0, min(corner_radius, half_w, half_h))
    if elliptical:
        return math.hypot(x_extent / half_w, y_abs / half_h)
    straight_x = half_w - radius
    straight_y = half_h - radius
    if radius > 0.0 and x_extent > straight_x and y_abs > straight_y:
        return math.hypot((x_extent - straight_x) / radius, (y_abs - straight_y) / radius)
    return max(x_extent / half_w, y_abs / half_h)


def _verify_toolpath_items(
    resolved_content: Sequence[ResolvedTextLine],
    *,
    width: float,
    height: float,
    h_margin: float,
    v_margin: float,
    shape_type: str,
    rounded_fraction: float,
    rounded_proportional: bool,
    label_id: str,
    policy: str,
    inline_widths: Optional[Sequence[Optional[float]]] = None,
) -> None:
    """Gate every imported item against the label, by `toolpath_overflow_policy`.

    An inline ``<toolpath>`` slot is gated too (``inline_widths`` carries each
    line's natural width, the band the slot's ink sweeps across; see
    :func:`_inline_content_reach`): a slot is imported artwork exactly like a
    whole-line item -- never scaled to fit, never compressed by the text
    fitter -- so the same policy decides what an overflow means.

    An imported path is never scaled to fit (unlike text, which compresses), so
    the check happens at resolve time. It measures the item's ENGRAVED points
    against the label's shape (`ink_reach_ratio`), not its bounding box: art
    authored as a circle fills its box's edges and leaves its corners empty, and
    charging the box's corner against a round label rejects artwork that
    engraves well inside it.

    Two overflows are distinguished. Ink that crosses the label's own OUTLINE
    always fails the job -- that engraves off the label, which no proof review
    can rescue. Ink that only crosses the content area (the label inside its
    margins) engraves closer to the border than the margin asks: under `warn`
    (the default) that is logged as a WARNING and the item engraves as authored,
    because the check cannot know artwork it does not model and the shop has the
    proof image; under `error` it fails the job.

    Args:
        resolved_content: The label's resolved lines.
        width: The label's final width in inches.
        height: The label's final height in inches.
        h_margin: Resolved horizontal margin in inches.
        v_margin: Resolved vertical margin in inches.
        shape_type: The resolved boundary shape (`LabelShape` value).
        rounded_fraction: Resolved rectangular-border corner rounding.
        rounded_proportional: Whether that rounding is per-dimension.
        label_id: Identifier used in the message.
        policy: `ToolpathOverflowPolicy` value for a content-area overflow.

    Raises:
        ToolpathFitError: An item's ink crosses the label's outline, or it
            crosses the content area under the `error` policy.
    """
    has_inline = any(line.has_inline_toolpath for line in resolved_content)
    if not any(line.toolpath is not None for line in resolved_content) and not has_inline:
        return
    content_width, content_height = _toolpath_content_area(
        width, height, h_margin, v_margin, shape_type, rounded_fraction, rounded_proportional
    )
    elliptical = shape_type == LabelShape.ROUND.value
    corner_radius = 0.0
    if not elliptical and rounded_fraction > 0.0:
        # The gate needs one radius; the smaller of the two is the conservative
        # (more square-like) choice for a proportional spec.
        corner_radius = (
            min(rounded_fraction * width, rounded_fraction * height)
            if rounded_proportional
            else rounded_fraction
        )
    for index, line in enumerate(resolved_content):
        geometry = line.toolpath
        bands = (
            inline_slot_bands(line, f"{label_id} line {index}") if line.has_inline_toolpath else []
        )
        if geometry is not None:
            content_reach = ink_reach_ratio(
                geometry,
                content_width / 2.0,
                content_height / 2.0,
                elliptical=elliptical,
                corner_radius=corner_radius,
            )
            outline_reach = ink_reach_ratio(
                geometry, width / 2.0, height / 2.0, elliptical=elliptical, corner_radius=0.0
            )
            shift = geometry.translate_y
            offset_note = (
                abs(geometry.translate_x) > FIT_TOLERANCE_INCHES
                or abs(shift) > FIT_TOLERANCE_INCHES
            )
            offsets_note = (
                f"Its authored offset (translate_x {geometry.translate_x:+.3f} in, "
                f"translate_y {shift:+.3f} in) is included in that "
                "measurement; reduce it along with the size. "
            )
            message = (
                f"Label {label_id!r}: content item {index}: toolpath {geometry.source!r} "
                f"engraves {geometry.width_inches:.3f} x {geometry.height_inches:.3f} in "
                "(after scale/rotation) and its ink reaches "
                f"{content_reach:.3f}x the label's content area "
                f"({content_width:.3f} x {content_height:.3f} in), overflowing it by "
            )
        elif bands:
            # An inline slot: measured as the ink band of the line that carries
            # it (see _inline_content_reach). Its x is owned by the text cursor,
            # so there is no translate_x to report -- only the authored
            # translate_y, which moves the band's ink toward one edge.
            span: Optional[float] = None
            if inline_widths is not None and index < len(inline_widths):
                span = inline_widths[index]
            if span is None:
                span = sum(band.width_inches for band in bands)
            content_reach = _inline_content_reach(
                bands,
                float(span),
                content_width,
                content_height,
                elliptical=elliptical,
                corner_radius=corner_radius,
            )
            outline_reach = _inline_content_reach(
                bands,
                float(span),
                width,
                height,
                elliptical=elliptical,
                corner_radius=0.0,
            )
            shift = max(abs(band.translate_y) for band in bands)
            offset_note = shift > FIT_TOLERANCE_INCHES
            offsets_note = (
                f"Its authored offset (translate_y {shift:+.3f} in) is included in that "
                "measurement; reduce it along with the size. "
            )
            names = ", ".join(repr(band.source) for band in bands)
            sizes = ", ".join(
                f"{band.width_inches:.3f} x {band.height_inches:.3f} in" for band in bands
            )
            message = (
                f"Label {label_id!r}: line {index}: inline toolpath {names} engraves {sizes} "
                "(after scale/rotation) on the text line and its ink reaches "
                f"{content_reach:.3f}x the label's content area "
                f"({content_width:.3f} x {content_height:.3f} in), overflowing it by "
            )
        else:
            continue
        tolerance = FIT_TOLERANCE_INCHES / min(content_width, content_height)
        if content_reach <= 1.0 + tolerance:
            continue
        over_inches = (content_reach - 1.0) * min(content_width, content_height)
        message += f"{over_inches:.3f} in. "
        if offset_note:
            # The ink is measured where the authored offset puts it, so a nudge
            # that runs off the label is reported (and an outline crossing is a
            # hard error) under every policy.
            message += offsets_note
        if outline_reach > 1.0 + FIT_TOLERANCE_INCHES / min(width, height):
            raise ToolpathFitError(
                message
                + "It overflows the label's OUTLINE and would engrave off the label; reduce "
                "'scale', rotate the item, enlarge the label, or reduce its margins."
            )
        if policy == ToolpathOverflowPolicy.ERROR.value:
            raise ToolpathFitError(
                message
                + "Reduce 'scale', rotate the item, enlarge the label, or reduce its margins "
                "(set 'toolpath_overflow_policy: warn' to engrave it and judge the proof)."
            )
        logger.warning(
            "%sIt will engrave closer to the border than the label's margin -- check the proof "
            "image; reduce 'scale', rotate the item, enlarge the label, or reduce its margins to "
            "silence this.",
            message,
        )


# ---------------------------------------------------------------------------
# Label identity - the key contract of the ``usage`` report block
# ---------------------------------------------------------------------------

#: Prefix of an auto-generated label id (a label that declares no ``id``).
LABEL_ID_PREFIX: str = "label_"

#: Hex characters of the content digest in an auto-generated label id.
LABEL_ID_DIGEST_CHARS: int = 8

#: Version tag mixed into the digest input. Bump it (``plt-label-identity/2``)
#: together with a change to :data:`_LABEL_ID_EXCLUDED_FIELDS`, so consumers of
#: the ``usage`` keys see one loud, deliberate re-key instead of a silent
#: change of meaning.
LABEL_ID_SCHEME: str = "plt-label-identity/1"

#: Model fields left OUT of the identity digest. Everything not listed here IS
#: the label's identity, so a new schema field joins the digest automatically:
#: the safe failure mode of adding a field is a one-time re-key (loud), never
#: two different labels sharing a key (silent - it merges two labels' usage
#: rows and corrupts a joined accounting history).
#:
#: * ``id`` - the digest's own output (self-referential).
#: * ``name`` - display text; renaming a job engraves the same label.
#: * ``count`` - how many COPIES to pack. Copies carry their own index in the
#:   placement id (``"{spec_id}_{i}"``, ``packing/layout.py``), so adding a
#:   copy adds a row and must not re-key the copies already accounted for.
#: * ``order`` - report/presentation ordering only.
#: * ``labels`` - sibling labels: editing one must not re-key the others.
#: * ``plates`` / ``packing_priority`` + the ``<term>_band`` fields /
#:   ``rotation_arms`` / ``layout`` / ``label_spacing`` / ``allow_rotation`` /
#:   ``left_clearance`` / ``top_clearance`` - the sheet and the packer, not the
#:   label. Placement
#:   coordinates are packer OUTPUT: keying identity to them re-imports exactly
#:   the run-sensitivity the 2026-12-02 determinism fix removed (a plate-size
#:   edit moves every label and would silently re-key every accounting row).
#: * ``material_weight_per_square_inch`` - a reporting density for the weight
#:   estimate; nothing the machine engraves.
#:
#: A jobset run is not a second identity scheme: it namespaces the ids of its
#: members as ``"{job_key}::{id}"`` (``jobset.py``), so the same label appearing
#: under two members stays two keys, and each member's own ids keep digesting
#: from their own content.
_LABEL_ID_EXCLUDED_FIELDS: FrozenSet[str] = frozenset(
    {
        "id",
        "name",
        "count",
        "order",
        "labels",
        "plates",
        "layout",
        "label_spacing",
        "allow_rotation",
        "left_clearance",
        # The packing ranking policy: packer input, not label content.
        "packing_priority",
        *PACKING_BAND_FIELDS,
        # How many selective-rotation candidates the ensemble tries is the same
        # kind of input as the order it ranks by -- it moves WHERE a label lands,
        # never WHAT it engraves -- so turning arms on must not re-key a year of
        # accounting rows.
        "rotation_arms",
        "top_clearance",
        "material_weight_per_square_inch",
    }
)


#: Exceptions a string can raise on the way to canonical form. A string that is
#: not markup, not an expression, or an expression with a domain error
#: (``sqrt(-1)`` is a VALID job - the renderer reports it, identity must not)
#: canonicalizes to itself.
_CANONICALIZE_ERRORS = (
    ExpressionError,
    MarkupError,
    ValueError,
    TypeError,
    ArithmeticError,
)


def _canonical_number(value: int | float) -> int | float:
    """Canonicalize one number for the identity digest.

    An integral value becomes an ``int``, so a field authored ``75``, ``75.0``
    and ``"150/2"`` all serialize to the same JSON token. Non-integral values
    keep their ``float`` form (exact byte form is the requirement - the digest
    must be identical in both twin runs, not merely close).

    Args:
        value: The numeric leaf of a serialized model.

    Returns:
        ``int(value)`` when the value is integral, otherwise ``float(value)``.
    """
    number = float(value)
    return int(number) if number.is_integer() else number


def _canonical_text_for_digest(text: str) -> Any:
    """Canonicalize one authored string for the identity digest.

    Two passes, both best-effort:

    1. Markup round-trip (:func:`~plt_optimizer.generate.markup.parse_markup`
       then :func:`~plt_optimizer.generate.markup.serialize_runs`), which
       re-emits every tag argument through its canonical value, so
       ``"<scale:3/4>TWIN</scale>"`` and ``"<scale:0.75>TWIN</scale>"``
       canonicalize identically.
    2. Whole-string expression evaluation, which is how the pipeline reads a
       numeric string (``tool_options`` values are evaluated at consumption, so
       the validated model still carries ``"3/4"``). A number is returned as a
       number, not as text, so the canonical JSON writes it bare and
       ``"3/4"`` matches a field authored ``0.75``.

    Args:
        text: The authored string.

    Returns:
        The canonical form: a number for a numeric expression, otherwise the
        markup-canonicalized text (the input itself when it does not parse).
    """
    try:
        canonical = serialize_runs(parse_markup(text).runs)
    except _CANONICALIZE_ERRORS:
        canonical = text
    try:
        return _canonical_number(evaluate_expression(canonical))
    except _CANONICALIZE_ERRORS:
        return canonical


def _canonical_for_digest(value: Any) -> Any:
    """Recursively canonicalize a serialized model for the identity digest.

    Args:
        value: Any node of a :meth:`pydantic.BaseModel.model_dump` result.

    Returns:
        The same tree with every string canonicalized by
        :func:`_canonical_text_for_digest`.
    """
    if isinstance(value, str):
        return _canonical_text_for_digest(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return _canonical_number(value)
    if isinstance(value, Mapping):
        return {str(key): _canonical_for_digest(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_for_digest(item) for item in value]
    return value


def label_content_digest(label_input: LabelSpec | JobSpec) -> str:
    """Return the stable content digest of a label specification.

    The digest is taken over the label as authored, in canonical form: every
    ``ExprFloat`` / ``ExprInt`` has already evaluated during validation, and the
    expression strings that validation deliberately leaves alone -
    ``tool_options`` values (evaluated at consumption) and markup tag arguments
    (glyph text) - are canonicalized by :func:`_canonical_for_digest`. So
    ``width: 3 + 1/2`` and ``width: 3.5``, and ``<scale:3/4>`` and
    ``<scale:0.75>``, digest identically (pinned by the twin fixtures
    ``tests_deps/expr_twin_*_spec.yaml``). The model is serialized to canonical
    JSON (keys sorted, no whitespace) so the mapping order a user typed in the
    YAML cannot change the id, then hashed with SHA-256 and truncated to
    :data:`LABEL_ID_DIGEST_CHARS` hex characters.

    Deliberately NOT in the digest: :data:`_LABEL_ID_EXCLUDED_FIELDS` - above
    all the placement coordinates, which are the packer's output, not the
    label's content. And deliberately NOT canonicalized: font names and stroke
    colors, which :func:`_canonical_font_name` / :func:`_canonical_text_color`
    canonicalize for *lookup*. Identity must not depend on which fonts the
    machine has installed, so a cosmetic re-spelling of a font re-keys the label
    (loud, the safe direction) rather than merging two spellings that a given
    catalog happens to resolve to the same face (silent).

    Args:
        label_input: The authored label, or a root-level job masquerading as a
            single label (see :func:`resolve_job_spec`).

    Returns:
        The truncated hex digest of the label's content.
    """
    payload = _canonical_for_digest(
        label_input.model_dump(mode="json", exclude=set(_LABEL_ID_EXCLUDED_FIELDS))
    )
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    digest = hashlib.sha256(f"{LABEL_ID_SCHEME}\n{canonical}".encode()).hexdigest()
    return digest[:LABEL_ID_DIGEST_CHARS]


def generate_label_id(label_input: LabelSpec | JobSpec) -> str:
    """Mint the deterministic id of a label that declares no ``id``.

    Deterministic is a product requirement, not a nicety: the ``usage`` block
    keys its per-label accounting rows on this id (``distance.by_label`` /
    ``time.by_label`` / ``time.by_spec`` / ``weight.by_label``), so the shop joins
    a job's production accounting between runs on it (a fresh ``uuid4`` per call
    made every one of those keys move, see ``docs/DONE.md``).

    Args:
        label_input: The label (or root-level job) being resolved.

    Returns:
        ``"label_{digest}"`` - stable for stable content.
    """
    return f"{LABEL_ID_PREFIX}{label_content_digest(label_input)}"


def mint_label_ids(label_inputs: Sequence[LabelSpec | JobSpec]) -> List[str]:
    """Assign one id to every label of a job, declared ids first.

    A label that declares an ``id`` keeps it verbatim - user-authored ids are
    the contract, and :class:`~plt_optimizer.generate.schema.LabelSpec` makes
    ``id`` required, so the auto-generated form is only reached by a root-level
    job (``JobSpec`` has no ``id`` field) and by an explicit empty ``id: ""``.
    A generated id that collides with a declared one (the pathological case of
    a user authoring the very digest string) is suffixed ``~2``, ``~3``, ... in
    resolution order - never a random suffix, and never ``_2``, which the
    placement-id join (``"{spec_id}_{i}"``) would make ambiguous with copy 2 of
    the colliding spec.

    Args:
        label_inputs: The labels to resolve, in job order.

    Returns:
        One id per input, in the same order.
    """
    taken: set[str] = {
        str(declared)
        for declared in (getattr(item, "id", None) for item in label_inputs)
        if declared
    }
    ids: List[str] = []
    for label_input in label_inputs:
        declared = getattr(label_input, "id", None)
        if declared:
            ids.append(str(declared))
            continue
        base = generate_label_id(label_input)
        candidate = base
        suffix = 2
        while candidate in taken:
            candidate = f"{base}~{suffix}"
            suffix += 1
        taken.add(candidate)
        ids.append(candidate)
    return ids


def _resolve_label(
    label_input: LabelSpec | JobSpec,
    job: JobSpec,
    available_cutters: Optional[list[float]] = None,
    tolerance_factor: float = 3.0,
    boundary_hole_cutter_size: Optional[float] = None,
    extents_probe: Optional[LineExtentsProbe] = None,
    spec_dir: Optional[Path] = None,
    assigned_id: Optional[str] = None,
) -> ResolvedLabel:
    """Resolve a single label (or root-level job) into a ResolvedLabel.

    Args:
        label_input: The label (or root-level job) being processed.
        job: The outer JobSpec providing fallback values.
        available_cutters: Optional list of cutter diameters available in
            the shop.
        tolerance_factor: The multiplier used to decide between narrower and
            wider cutters. See `get_cutter_diameter` for details.
        boundary_hole_cutter_size: Optional requested cutter diameter in
            inches for label boundaries and drill holes (from
            `tools.json`). Snapped to `available_cutters` via
            :func:`snap_boundary_hole_cutter`; `None` falls back to
            `DEFAULT_BOUNDARY_HOLE_CUTTER`.
        extents_probe: Optional probe measuring a line's `(ascender,
            descender)` ink extents in inches. When provided **and** the
            label resolves `use_baseline_spacing` on, the auto-spacing and
            margin-fitting math measures the real descender extents (see
            :func:`_resolve_auto_line_spacing`); `None` (the default) keeps
            the nominal-height arithmetic and costs no renders.
        assigned_id: The id to give this label, from :func:`mint_label_ids`
            (which resolves a collision between a generated id and a declared
            one across the whole job). `None` (a direct caller resolving one
            label) mints it from this label alone: :func:`generate_label_id`
            for a label with no declared `id`, which cannot collide with a
            sibling because there is no sibling in scope.

    Returns:
        A fully resolved label with all dimensions guaranteed non-None.
    """
    # Identity: the id assigned by resolve_job_spec, else the label's own
    # declared id, else a digest of its content. Never random - the `usage`
    # report keys production accounting on this id, so two runs of one spec
    # must produce the same key (see "Label identity" above, and
    # docs/skills/engraving-jobs/running-and-troubleshooting/references/
    # semantics.md for the key contract the shop reads).
    label_id: str = str(
        assigned_id or getattr(label_input, "id", None) or generate_label_id(label_input)
    )
    key_source: str = "declared" if getattr(label_input, "id", None) else "content_hash"
    label_count: int = getattr(label_input, "count", 1) or 1

    # Resolve label-level styles (Label -> Job -> Fallback)
    label_margin: float = label_input.margin or job.margin or DEFAULT_MARGIN

    # Resolve h_margin and v_margin with fallback to margin then defaults
    label_h_margin, label_v_margin = _resolve_margins(label_input, job)

    # Resolve hole margin explicitly so an intentional `0.0` (hole tangent
    # to the edge) is honored instead of falling through to the default.
    if label_input.hole_margin is not None:
        label_hole_margin: float = label_input.hole_margin
    elif job.hole_margin is not None:
        label_hole_margin = job.hole_margin
    else:
        label_hole_margin = DEFAULT_HOLE_MARGIN

    # Resolve the collision-avoidance floor for hole margin explicitly so an
    # intentional `0.0` (shrink all the way to tangent) is honored instead
    # of falling through to the parent value.
    if label_input.min_hole_margin is not None:
        label_min_hole_margin: Optional[float] = label_input.min_hole_margin
    elif job.min_hole_margin is not None:
        label_min_hole_margin = job.min_hole_margin
    else:
        label_min_hole_margin = DEFAULT_MIN_HOLE_MARGIN

    # Resolve the collision-avoidance floor for the inter-line gap explicitly
    # so an intentional `0.0` (a gap may close all the way to tangent) is
    # honored instead of falling through to the parent value. Same cascade
    # shape as `min_hole_margin` (label -> job -> `job-config.json`); the plate
    # tier is schema parity only, see `schema.PlateSpec`.
    if label_input.min_line_spacing is not None:
        label_min_line_spacing: Optional[float] = label_input.min_line_spacing
    elif job.min_line_spacing is not None:
        label_min_line_spacing = job.min_line_spacing
    else:
        label_min_line_spacing = DEFAULT_MIN_LINE_SPACING

    # Resolve the engraved-stroke air gap explicitly so an intentional
    # `0.0` (strokes may touch but never overlap) is honored instead of
    # falling through to the 0.15in default.
    if label_input.hole_text_collision_distance is not None:
        label_collision_distance: float = label_input.hole_text_collision_distance
    elif job.hole_text_collision_distance is not None:
        label_collision_distance = job.hole_text_collision_distance
    else:
        label_collision_distance = DEFAULT_HOLE_TEXT_COLLISION_DISTANCE

    # Cutter-compensated drill holes (cascades label -> job; the plate tier
    # is schema parity only, see schema.PlateSpec). Resolved at the LABEL
    # level because hole geometry is a per-label property. Explicit `False`
    # is honored (the emitted circle keeps the specified diameter), and only
    # `None` means unset. Consumed by the renderer's
    # `_hole_circles_local` (see `hole_engraved_radius`).
    if label_input.hole_adjust_for_cutter is not None:
        label_hole_adjust_for_cutter: bool = label_input.hole_adjust_for_cutter
    elif job.hole_adjust_for_cutter is not None:
        label_hole_adjust_for_cutter = job.hole_adjust_for_cutter
    else:
        label_hole_adjust_for_cutter = DEFAULT_HOLE_ADJUST_FOR_CUTTER

    # Gap-balanced centering (cascades label -> job; the plate tier is schema
    # parity only, see schema.PlateSpec). Resolved at the LABEL level because
    # the rule places one label's text block. Explicit `False` is honored; only
    # `None` means unset. Consumed by the renderer's
    # `_center_text_layer_vertically` and by the plate optimizer's mirror of it.
    if label_input.balanced_centering is not None:
        label_balanced_centering: bool = label_input.balanced_centering
    elif job.balanced_centering is not None:
        label_balanced_centering = job.balanced_centering
    else:
        label_balanced_centering = DEFAULT_BALANCED_CENTERING

    # The two knobs of that rule (same cascade, same plate-parity convention as
    # the flag above). Resolved at the LABEL level because the rule places one
    # label's text block. An explicit `0.0` factor is honored (text against the
    # border); only `None` means unset. Consumed by
    # :mod:`plt_optimizer.generate.collision.balance`.
    if label_input.balanced_centering_hole_text_mode is not None:
        label_balance_mode: str = label_input.balanced_centering_hole_text_mode.value
    elif job.balanced_centering_hole_text_mode is not None:
        label_balance_mode = job.balanced_centering_hole_text_mode.value
    else:
        label_balance_mode = DEFAULT_BALANCED_CENTERING_HOLE_TEXT_MODE

    if label_input.balanced_centering_hole_border_factor is not None:
        label_balance_factor: float = label_input.balanced_centering_hole_border_factor
    elif job.balanced_centering_hole_border_factor is not None:
        label_balance_factor = job.balanced_centering_hole_border_factor
    else:
        label_balance_factor = DEFAULT_BALANCED_CENTERING_HOLE_BORDER_FACTOR

    # Sharing of the collision-avoidance edge-margin increase (cascades
    # label -> job; the plate tier is schema parity only, see
    # schema.PlateSpec). Resolved at the LABEL level because the adjustment
    # spreads across the label's own text lines. Explicit `False` is honored
    # (only the colliding line moves), and only `None` means unset. Consumed
    # by the Phase-3 edge-margin sweep in `collision.detection`.
    if label_input.align_margin_adjust_global is not None:
        label_align_margin_adjust_global: bool = label_input.align_margin_adjust_global
    elif job.align_margin_adjust_global is not None:
        label_align_margin_adjust_global = job.align_margin_adjust_global
    else:
        label_align_margin_adjust_global = DEFAULT_ALIGN_MARGIN_ADJUST_GLOBAL

    # Relief engraving cascade (job -> plate -> label; the plate tier is
    # applied to pinned labels by the JobSpec validator, so at resolution
    # the label already carries its plate's value when pinned). Only `None`
    # means unset; an explicit `false` / `"coarse"` / `[]` is a value. The
    # cutter ladder itself is selected at export (it needs the rendered
    # engrave-region geometry); resolution only lands the configuration.
    label_relief_engraving: bool = DEFAULT_RELIEF_ENGRAVING
    if label_input.relief_engraving is not None:
        label_relief_engraving = label_input.relief_engraving
    elif job.relief_engraving is not None:
        label_relief_engraving = job.relief_engraving

    label_relief_quality: str = DEFAULT_RELIEF_ENGRAVING_QUALITY
    if label_input.relief_engraving_quality is not None:
        label_relief_quality = label_input.relief_engraving_quality
    elif job.relief_engraving_quality is not None:
        label_relief_quality = job.relief_engraving_quality

    label_relief_cutters: tuple[float, ...] = ()
    if label_input.relief_engraving_cutters is not None:
        label_relief_cutters = tuple(label_input.relief_engraving_cutters)
    elif job.relief_engraving_cutters is not None:
        label_relief_cutters = tuple(job.relief_engraving_cutters)

    label_relief_preserve_border: bool = DEFAULT_RELIEF_ENGRAVING_PRESERVE_BORDER
    if label_input.relief_engraving_preserve_border is not None:
        label_relief_preserve_border = label_input.relief_engraving_preserve_border
    elif job.relief_engraving_preserve_border is not None:
        label_relief_preserve_border = job.relief_engraving_preserve_border

    label_relief_overlap: float = DEFAULT_RELIEF_ENGRAVING_STROKE_OVERLAP_PERCENT
    if label_input.relief_engraving_stroke_overlap_percent is not None:
        label_relief_overlap = label_input.relief_engraving_stroke_overlap_percent
    elif job.relief_engraving_stroke_overlap_percent is not None:
        label_relief_overlap = job.relief_engraving_stroke_overlap_percent

    # Relief fills the whole label: the margins only exist to keep text out
    # of the plate border area, which relief does not engrave. Zero them so
    # the rendered ink keeps its natural width (margin-fit compression
    # would shrink the raised islands under their engraved width).
    if label_relief_engraving:
        label_margin = 0.0
        label_h_margin = 0.0
        label_v_margin = 0.0

    # Snap the boundary/hole cutter to the shop inventory (next size down,
    # else next size up). The physical tool: the `*_bh_*.plt` file name.
    requested_hole_cutter = (
        DEFAULT_BOUNDARY_HOLE_CUTTER
        if boundary_hole_cutter_size is None
        else boundary_hole_cutter_size
    )
    hole_cutter = snap_boundary_hole_cutter(requested_hole_cutter, available_cutters)

    # Resolve the boundary/hole kerf buffer with the explicit-None precedence
    # (label -> job -> default; the plate tier is schema parity only, see
    # schema.PlateSpec). Hole geometry is a per-label property, so the label
    # tier is authoritative. An intentional 0.0 (engraved = nominal) is
    # honored. Added to the snapped tool to get the engraved width the hole
    # compensation, the hole margin offset, the collision stroke floor, the
    # round-label packing kerf and the PDF proof use.
    if label_input.cutter_buffer_routing is not None:
        label_hole_cutter_buffer: float = label_input.cutter_buffer_routing
    elif job.cutter_buffer_routing is not None:
        label_hole_cutter_buffer = job.cutter_buffer_routing
    else:
        label_hole_cutter_buffer = DEFAULT_CUTTER_BUFFER_ROUTING

    # Text chunk mode is job-level only (like allow_rotation); a root-level
    # job masquerading as a label carries the field itself.
    label_text_chunk_mode: str = (
        getattr(label_input, "text_chunk_mode", None) or job.text_chunk_mode
    )

    # Plate pinning (plate-level replacement expansion / explicit
    # LabelSpec.plate_id); a root-level job has no plate_id attribute.
    label_plate_id: Optional[str] = getattr(label_input, "plate_id", None)

    # Placement rank for the simple grid-fill modes; `None` = unset. Read
    # verbatim by
    # :func:`plt_optimizer.generate.packing.simple_grid.pack_simple_grid`.
    # There is no cascade: a label's rank is its own, and a job-level rank is
    # legal only as the single-label shorthand (a job declaring a `labels` list
    # alongside a job-level `order` is rejected by
    # :meth:`plt_optimizer.generate.schema.JobSpec._reject_job_level_order_with_labels`),
    # so this read picks up the job's own value exactly for the root-level job
    # masquerading as a label -- a cascade there would silently reorder every
    # label of a job that declares none.
    label_order: Optional[int] = getattr(label_input, "order", None)

    # Stock material (cascades label -> job; both tiers carry the field, so
    # a root-level job masquerading as a label resolves to its own value).
    # `None` stays `None`: unset labels group with the job-level material
    # at packing time, and a fully unset job packs exactly like before.
    label_material: Optional[str] = (
        label_input.material if label_input.material is not None else job.material
    )

    # Tool options (header commands) this label declares. Normalized to
    # per-cutter-class form, and NOT cascaded with the job block on purpose:
    # `job.tool_options` reaches every plate through the header resolver, so
    # merging it in here would give every label the same block, defeat the
    # plate split, and make every plate title report the job-wide setting.
    # No job-config registry is available at resolution, so values are
    # unclamped here; `resolve_tool_option_values` clamps at emission.
    label_tool_options: Optional[ToolOptionBlock] = (
        normalize_tool_options(label_input.tool_options, source="label.tool_options") or None
    )
    # The job's own block, kept beside the label's (never merged into it, for
    # the reason above). A single-spec run reaches it through ``job_spec`` at
    # emission; a jobset exports the BATCH spec, so this is the only record a
    # member's job-level block has at that point -- the line-level tool split
    # needs it, or every line of every member looks like a declaration.
    job_tool_options: Optional[ToolOptionBlock] = (
        normalize_tool_options(job.tool_options, source="job.tool_options") or None
    )

    # Baseline-to-baseline line spacing (cascades label -> job; the plate tier
    # is schema parity only, see schema.PlateSpec). Resolved at the LABEL level
    # because spacing governs the stacked block, never one line -- an
    # intentional `False` (ink-box stacking) is honored, and only `None`
    # means unset. A root-level job masquerading as a label carries the field
    # itself, so its own value resolves.
    if label_input.use_baseline_spacing is not None:
        label_use_baseline_spacing: bool = label_input.use_baseline_spacing
    elif job.use_baseline_spacing is not None:
        label_use_baseline_spacing = job.use_baseline_spacing
    else:
        label_use_baseline_spacing = DEFAULT_USE_BASELINE_SPACING

    # Vertical centering mode (cascades label -> job; the plate tier is schema
    # parity only, see schema.PlateSpec). Resolved at the LABEL level because
    # centering is a property of the stacked block, never of one line.
    # Explicit `True` is honored (ink centering), and only `None` means
    # unset. Band centering is applied only together with an enabled
    # descending-character relief -- see `ResolvedLabel.center_text_by_band`.
    if label_input.v_center_by_content is not None:
        label_v_center_by_content: bool = label_input.v_center_by_content
    elif job.v_center_by_content is not None:
        label_v_center_by_content = job.v_center_by_content
    else:
        label_v_center_by_content = DEFAULT_V_CENTER_BY_CONTENT

    # Automatic descending-character relief (cascades label -> job; the plate
    # tier is schema parity only, see schema.PlateSpec). Resolved at the LABEL
    # level because the mechanism compares a line's glyphs against the
    # following line's -- it is a property of the stacked block, never of one
    # line. Explicit `False` is honored, and only `None` means unset; the
    # four numeric allowances follow the same explicit-`None` precedence so
    # an explicit `0.0` clearance is honored (only true touching triggers).
    if label_input.auto_descending_character_adjustment is not None:
        label_descender_adjustment: bool = label_input.auto_descending_character_adjustment
    elif job.auto_descending_character_adjustment is not None:
        label_descender_adjustment = job.auto_descending_character_adjustment
    else:
        label_descender_adjustment = DEFAULT_AUTO_DESCENDING_CHARACTER_ADJUSTMENT

    if label_input.descending_character_v_scale is not None:
        label_descender_v_scale: float = label_input.descending_character_v_scale
    elif job.descending_character_v_scale is not None:
        label_descender_v_scale = job.descending_character_v_scale
    else:
        label_descender_v_scale = DEFAULT_DESCENDING_CHARACTER_V_SCALE

    if label_input.descending_character_raise is not None:
        label_descender_raise: float = label_input.descending_character_raise
    elif job.descending_character_raise is not None:
        label_descender_raise = job.descending_character_raise
    else:
        label_descender_raise = DEFAULT_DESCENDING_CHARACTER_RAISE

    if label_input.descending_character_clearance is not None:
        label_descender_clearance: float = label_input.descending_character_clearance
    elif job.descending_character_clearance is not None:
        label_descender_clearance = job.descending_character_clearance
    else:
        label_descender_clearance = DEFAULT_DESCENDING_CHARACTER_CLEARANCE

    if label_input.descending_character_reciprocal_scale is not None:
        label_descender_recip: float = label_input.descending_character_reciprocal_scale
    elif job.descending_character_reciprocal_scale is not None:
        label_descender_recip = job.descending_character_reciprocal_scale
    else:
        label_descender_recip = DEFAULT_DESCENDING_CHARACTER_RECIPROCAL_SCALE

    # Hole-aware horizontal centering (cascades label -> job; the plate tier
    # is schema parity only, see schema.PlateSpec). Resolved at the LABEL
    # level because the adjustment affects the entire label's text layout.
    # Explicit `False` is honored, and only `None` means unset.
    if label_input.adjust_h_center_for_single_side_hole is not None:
        label_adjust_h_for_side_holes: bool = label_input.adjust_h_center_for_single_side_hole
    elif job.adjust_h_center_for_single_side_hole is not None:
        label_adjust_h_for_side_holes = job.adjust_h_center_for_single_side_hole
    else:
        label_adjust_h_for_side_holes = False

    # Resolve text lines with cutter compensation
    resolved_content = _resolve_content(
        label_input, job, available_cutters, tolerance_factor, label_id, spec_dir
    )

    # The margin box an imported `toolpath` is checked against is the label's
    # DECLARED one, captured before the auto-spacing pass below: that pass
    # shrinks the vertical margin (and the line spacing) until the stacked
    # content fits, and an imported path is never shrunk -- checking against a
    # margin the fitter gave up would let an over-sized item silently eat the
    # whole margin and engrave to the label's edge.
    declared_h_margin = label_h_margin
    declared_v_margin = label_v_margin

    # Resolve holes
    resolved_holes = _resolve_holes(label_input, job)

    # Resolve final width and height (both must be defined at schema validation time)
    # After schema validation, one of (label_width, job_width) is always non-None
    final_width: float = label_input.width if label_input.width is not None else job.width  # type: ignore[assignment]
    final_height: float = label_input.height if label_input.height is not None else job.height  # type: ignore[assignment]

    # Label boundary shape (cascades label -> job; the plate tier is schema
    # parity only, see schema.PlateSpec). Only `None` means unset; an
    # explicit `rect` is honored. A `round` label declaring only one
    # dimension is a **circle** of that diameter (the schema validator allows
    # exactly one dimension for round labels), so fill the missing dimension
    # from the declared one before the dimension sanity check below.
    if label_input.type is not None:
        label_shape: str = label_input.type.value
    elif job.type is not None:
        label_shape = job.type.value
    else:
        label_shape = DEFAULT_LABEL_SHAPE
    if label_shape == LabelShape.ROUND.value:
        if final_width is None:
            final_width = final_height
        elif final_height is None:
            final_height = final_width

    # Rectangular-border corner rounding (cascades label -> job; the plate
    # tier is schema parity only, see schema.PlateSpec). The border is a
    # per-label property, so it resolves here next to the shape. Only `None`
    # means unset; an explicit `0.0` (sharp) is honored. Inert on `round`
    # labels -- the ellipse already owns the boundary.
    # Overflow policy of an imported toolpath (cascades label -> job ->
    # job-config.json's shop default, mirrored from the shape above).
    label_toolpath_overflow_policy = (
        label_input.toolpath_overflow_policy
        or job.toolpath_overflow_policy
        or ToolpathOverflowPolicy.WARN
    )
    # How the label's borders and drill holes are written to PLT files
    # (cascades label -> job -> job-config.json's shop default). A label's
    # boundary and holes share one cutter, so the mode splits the FILES, never
    # the layout: the plate is packed and proofed with both layers under every
    # mode. See vectorize.export_per_cutter_plts.
    label_borders_holes_output = (
        label_input.borders_holes_output or job.borders_holes_output or DEFAULT_BORDERS_HOLES_OUTPUT
    )
    if label_input.rounded_rectangle_fraction is not None:
        label_rounded_fraction: float = label_input.rounded_rectangle_fraction
    elif job.rounded_rectangle_fraction is not None:
        label_rounded_fraction = job.rounded_rectangle_fraction
    else:
        label_rounded_fraction = DEFAULT_ROUNDED_RECTANGLE_FRACTION

    if label_input.rounded_rectangle_proportional is not None:
        label_rounded_proportional: bool = label_input.rounded_rectangle_proportional
    elif job.rounded_rectangle_proportional is not None:
        label_rounded_proportional = job.rounded_rectangle_proportional
    else:
        label_rounded_proportional = DEFAULT_ROUNDED_RECTANGLE_PROPORTIONAL

    # Sanity check: schema validation guarantees both are non-None
    assert final_width is not None and final_height is not None

    # Check if v_margin was explicitly specified (not derived from cascading margins)
    v_margin_is_explicit = label_input.v_margin is not None or job.v_margin is not None

    # Resolve auto line spacing ratio (job level only)
    interline_to_top_bottom_ratio = job.auto_line_spacing_interline_to_top_bottom_ratio or 1.0

    # Band centering (see ResolvedLabel.center_text_by_band): the margin fit
    # and auto-spacing size the block as its baseline-to-capline band, so
    # descenders are not charged to the inner area -- they hang into the bottom
    # margin for the relief to handle. Mirrors the renderer's centering rule.
    label_center_by_band = label_descender_adjustment and not label_v_center_by_content

    # Resolve any auto line spacing (must happen before margin fitting)
    resolved_content, calculated_v_margin = _resolve_auto_line_spacing(
        resolved_content,
        final_height,
        label_v_margin if v_margin_is_explicit else None,
        hole_cutter,
        label_id,
        interline_to_top_bottom_ratio,
        use_baseline_spacing=label_use_baseline_spacing,
        extents_probe=extents_probe,
        charge_descenders=not label_center_by_band,
        label_width=final_width,
        h_margin=label_h_margin,
        shape_type=label_shape,
        rounded_fraction=label_rounded_fraction,
        rounded_proportional=label_rounded_proportional,
    )

    # If auto v_margin was calculated, use it instead of the default
    if calculated_v_margin is not None:
        label_v_margin = calculated_v_margin

    # Margin precedence: shrink line spacing (never margins) so the stacked
    # text block fits within the inner content area.
    # Skip this when auto line spacing was used, since the spacing was already
    # calculated to fit perfectly within the v_margin.
    if calculated_v_margin is None:
        resolved_content = _fit_content_to_margins(
            resolved_content,
            final_height,
            label_margin,
            label_id,
            use_baseline_spacing=label_use_baseline_spacing,
            extents_probe=extents_probe,
            charge_descenders=not label_center_by_band,
            label_width=final_width,
            shape_type=label_shape,
            rounded_fraction=label_rounded_fraction,
            rounded_proportional=label_rounded_proportional,
        )

    # Imported toolpaths: a relief label cannot render them (its raised-island
    # fill is a raster of the rendered ink over the whole plate region and has
    # no defined interaction with authored artwork), and an item bigger than
    # the content area is a hard error (an imported path is never scaled to
    # fit the way text compresses, so it would engrave off the label). Both
    # checks run after the final dimensions/margins are resolved, on the
    # rotated sizes the geometry already carries.
    toolpath_items = [
        (index, line.toolpath) for index, line in enumerate(resolved_content) if line.toolpath
    ]
    inline_paths = [
        f"line {index} (" + ", ".join(repr(ref.path) for ref in line.inline_toolpath_refs) + ")"
        for index, line in enumerate(resolved_content)
        if line.has_inline_toolpath
    ]
    if label_relief_engraving and (toolpath_items or inline_paths):
        paths = ", ".join([repr(geometry.source) for _, geometry in toolpath_items] + inline_paths)
        count = len(toolpath_items) + len(inline_paths)
        raise ToolpathError(
            f"Label {label_id!r}: relief engraving cannot render imported toolpath geometry "
            f"({count} item(s): {paths}). Relief fills "
            "the whole label with a raster of the rendered ink and has no "
            "defined interaction with imported geometry; disable "
            "relief_engraving for this label or remove the toolpath content "
            "item(s)/inline <toolpath> tag(s)."
        )
    _verify_toolpath_items(
        resolved_content,
        width=final_width,
        height=final_height,
        h_margin=declared_h_margin,
        v_margin=declared_v_margin,
        shape_type=label_shape,
        rounded_fraction=label_rounded_fraction,
        rounded_proportional=label_rounded_proportional,
        label_id=label_id,
        policy=label_toolpath_overflow_policy.value,
        # The band an inline slot's ink sweeps is its line's NATURAL width,
        # measured through the renderer-registered hook (see
        # :data:`inline_line_width_hook`); a line with no slot reports None.
        inline_widths=[
            inline_line_width_hook(line)
            if (line.has_inline_toolpath and inline_line_width_hook is not None)
            else None
            for line in resolved_content
        ],
    )

    # Construct the resolved label (before computing hole-aware shifts)
    resolved = ResolvedLabel(
        id=label_id,
        key_source=key_source,
        count=label_count,
        width=final_width,
        height=final_height,
        margin=label_margin,
        h_margin=label_h_margin,
        v_margin=label_v_margin,
        hole_margin=label_hole_margin,
        holes=resolved_holes,
        content=resolved_content,
        toolpath_optimizations=(
            # Content items first (line order), then every inline slot (line
            # order, then text order): each engraving pays its own rapid travel,
            # so two slots of one file and pose report twice.
            *(
                geometry.optimization
                for _, geometry in toolpath_items
                if geometry.optimization is not None
            ),
            *(
                geometry.optimization
                for index, line in enumerate(resolved_content)
                if line.has_inline_toolpath
                for geometry in inline_slot_geometries(line, f"{label_id} line {index}")
                if geometry.optimization is not None
            ),
        ),
        min_hole_margin=label_min_hole_margin,
        min_line_spacing=label_min_line_spacing,
        hole_text_collision_distance=label_collision_distance,
        hole_cutter_diameter=hole_cutter,
        hole_cutter_buffer=label_hole_cutter_buffer,
        hole_adjust_for_cutter=label_hole_adjust_for_cutter,
        balanced_centering=label_balanced_centering,
        balanced_centering_hole_text_mode=label_balance_mode,
        balanced_centering_hole_border_factor=label_balance_factor,
        text_chunk_mode=label_text_chunk_mode,
        plate_id=label_plate_id,
        order=label_order,
        material=label_material,
        tool_options=label_tool_options,
        tool_options_job=job_tool_options,
        use_baseline_spacing=label_use_baseline_spacing,
        v_center_by_content=label_v_center_by_content,
        auto_descending_character_adjustment=label_descender_adjustment,
        descending_character_v_scale=label_descender_v_scale,
        descending_character_raise=label_descender_raise,
        descending_character_clearance=label_descender_clearance,
        descending_character_reciprocal_scale=label_descender_recip,
        adjust_h_center_for_single_side_hole=label_adjust_h_for_side_holes,
        align_margin_adjust_global=label_align_margin_adjust_global,
        shape_type=label_shape,
        rounded_rectangle_fraction=label_rounded_fraction,
        rounded_rectangle_proportional=label_rounded_proportional,
        relief_engraving=label_relief_engraving,
        relief_engraving_quality=label_relief_quality,
        relief_engraving_cutters=label_relief_cutters,
        relief_engraving_preserve_border=label_relief_preserve_border,
        relief_engraving_stroke_overlap_percent=label_relief_overlap,
        has_toolpath_item=bool(toolpath_items) or bool(inline_paths),
        borders_holes_output=label_borders_holes_output,
    )

    # Compute and apply hole-aware shifts after the label is constructed.
    # Relief labels fill over their drill holes (the holes are not engraved),
    # so the hole-aware centering shift is inert for them: force it to zero
    # so the relief frame stays the plain label box and the plate transform
    # of the fill content is a pure centering of the symmetric fill box.
    v_shift, h_shift = _compute_hole_aware_shifts(resolved)
    if resolved.relief_engraving:
        v_shift = 0.0
        h_shift = 0.0
    return replace(
        resolved,
        hole_aware_vertical_shift_inches=v_shift,
        hole_aware_horizontal_shift_inches=h_shift,
    )


def build_cutter_pen_map(
    resolved_labels: Sequence[ResolvedLabel],
    extra_layers: Sequence[tuple[float, str]] = (),
) -> dict[tuple[float, str], int]:
    """Map each distinct text (cutter, color) layer to an HPGL pen number.

    Per-cutter export assigns one pen (HPGL `SP` layer) per distinct
    text cutter diameter *and* stroke-color tag so every cutter ends up
    in its own PLT file, and lines sharing a cutter but carrying
    different `text_color` values still split into separate toolpaths
    (depth changes between runs on 3-layer material). Pen numbers are
    reserved for the structural layers:

    - `SP1`: the smallest text layer (kept as pen 1 for backward
      compatibility with single-cutter jobs, where all text lands on the
      historical text layer).
    - `SP2`: label boundaries (reserved, never a text pen).
    - `SP3`: drill holes (reserved, never a text pen).
    - `SP4+`: remaining text layers, sorted by `(cutter, color)`.

    A text cutter that happens to equal the boundary/hole cutter still
    gets its own pen (it is engraved in a separate run). Jobs whose lines
    all carry the implicit `"none"` color produce exactly the
    historical cutter-only pen assignment. A line with a `<b>` bold run
    contributes *two* layers -- its plain cutter and its
    `bold_cutter_diameter` -- so the bold strokes land on the thicker
    tool's pen (and PLT file) while the rest of the line stays on its own.
    A line with `<scale:N>` runs contributes a layer per distinct
    effective-height cutter (see
    :attr:`ResolvedTextLine.used_cutters`), so each scaled run engraves with
    its own tool. A line with inline `<tc:color>` runs contributes a layer
    per distinct `(cutter, color)` pair (see
    :attr:`ResolvedTextLine.used_layers`), so each colored run's strokes land
    on their own color's pen (and per-color PLT file) exactly like the
    line-level `text_color` split does.

    Args:
        resolved_labels: Fully resolved labels whose text lines carry
            `cutter_diameter` and `text_color` values.
        extra_layers: Additional `(cutter, color)` layers to reserve pens
            for -- relief engraving ladders, whose cutter set is selected at
            export time from the rendered geometry (so it cannot be derived
            from the text lines here). A relief pen that no relief geometry
            lands on stays empty, and the per-cutter writer skips empty
            pen groups, so over-reserving candidates is free.

    Returns:
        Mapping of `(cutter diameter (inches), text color)` to pen
        number. Empty when no label has any text content.

    Example:
        >>> # cutters 0.03 and 0.06 present -> smallest keeps pen 1
        >>> build_cutter_pen_map(labels)  # doctest: +SKIP
        {(0.03, "none"): 1, (0.06, "none"): 4}
    """
    layers = sorted(
        {layer for label in resolved_labels for line in label.content for layer in line.used_layers}
        | set(extra_layers)
    )
    pen_map: dict[tuple[float, str], int] = {}
    for index, layer in enumerate(layers):
        # First (smallest) layer keeps the historical text pen 1; the
        # remaining layers start at SP4 because SP2 (borders) and SP3
        # (holes) are reserved for the structural layers.
        pen_map[layer] = 1 if index == 0 else index + 3
    return pen_map


def build_tool_option_pens(
    resolved_labels: Sequence[ResolvedLabel],
    pen_map: Mapping[tuple[float, str], int],
    base_values_by_label: Mapping[str, Mapping[str, Any]],
) -> Tuple[Dict[ToolPenKey, int], Dict[int, ToolSignature]]:
    """Give every tool-option split its own HPGL pen.

    A content line that declares ``tool_options`` engraves its own strokes with
    its own header commands. Header commands are written once per file, so those
    strokes cannot share a pen (and a PLT) with the strokes that use the run's
    values: each distinct ``(layer, delta)`` pair gets a spare pen number, and
    the export step writes the file's header from the delta.

    A line that restates a value the run would use anyway (its label, plate,
    job, or job-config default) is not a split: the delta is empty, so it keeps
    the shared pen and the shared file.

    Args:
        resolved_labels: Labels whose lines carry :attr:`ResolvedTextLine.tool_options`.
        pen_map: The base :func:`build_cutter_pen_map` mapping; spare pens start
            above its highest pen (``SP2``/``SP3`` stay reserved).
        base_values_by_label: Label id to the resolved ``text``-class values that
            label's lines engrave with WITHOUT their own declaration.

    Returns:
        ``(tool_pens, signature_by_pen)``: ``tool_pens`` maps a
        :data:`ToolPenKey` (label id, content index, layer) to the pen that
        line's strokes must use, and ``signature_by_pen`` maps every allocated
        pen back to the ``(option, value)`` pairs its file header must carry.
        Both are empty when no line declares anything.
    """
    per_key: Dict[ToolPenKey, Tuple[tuple[float, str], ToolSignature]] = {}
    for label in resolved_labels:
        base = base_values_by_label.get(label.id, {})
        for index, line in enumerate(label.content):
            if not line.tool_options:
                continue
            signature = tool_delta_signature(line.tool_options, base)
            if not signature:
                continue
            for layer in line.used_layers:
                per_key[(label.id, index, layer)] = (layer, signature)

    signature_by_pen: Dict[int, ToolSignature] = {}
    pen_by_pair: Dict[Tuple[tuple[float, str], ToolSignature], int] = {}
    # Spare pens start above the highest pen in use AND above the reserved
    # structural pens: a single-layer job's only text pen is SP1, and SP2
    # (borders) / SP3 (holes) belong to the structural layers.
    next_pen = max(max(pen_map.values(), default=1), 3) + 1
    # Sorted by layer then by the option NAMES only: the values are typed `Any`
    # and two signatures that share a name always share its type, so ordering
    # never compares values of unlike kinds.
    for layer, signature in sorted(
        per_key.values(), key=lambda pair: (pair[0], tuple(n for n, _v in pair[1]))
    ):
        pen_by_pair[(layer, signature)] = next_pen
        signature_by_pen[next_pen] = signature
        next_pen += 1

    tool_pens = {key: pen_by_pair[pair] for key, pair in per_key.items()}
    return tool_pens, signature_by_pen


def resolve_job_spec(
    job: JobSpec,
    available_cutters: Optional[list[float]] = None,
    tolerance_factor: float = 3.0,
    boundary_hole_cutter_size: Optional[float] = None,
    extents_probe: Optional[LineExtentsProbe] = None,
    spec_dir: Optional[Path] = None,
) -> list[ResolvedLabel]:
    """Flatten a JobSpec into a list of fully resolved labels.

    Handles both the explicit `labels` form and the root-level
    `content`/`count` form. For root-level jobs, a synthetic ID is
    generated.

    Args:
        job: The parsed and validated JobSpec.
        available_cutters: Optional list of cutter diameters available in
            the shop. If provided, the cutter matching will snap to the
            closest available tool.
        tolerance_factor: The multiplier used to decide between narrower and
            wider cutters. See `get_cutter_diameter` for details.
        boundary_hole_cutter_size: Optional requested cutter diameter in
            inches for label boundaries and drill holes (from
            `tools.json` `boundary_hole_cutter_size`). Snapped to
            `available_cutters` (next size down, else next size up);
            `None` falls back to `DEFAULT_BOUNDARY_HOLE_CUTTER`.
            Feeds the text-hole collision stroke floor only.
        extents_probe: Optional probe measuring a text line's `(ascender,
            descender)` ink extents in inches, used by labels that resolve
            `use_baseline_spacing` on so auto spacing and margin fitting
            account for descenders. `None` (the default) keeps the
            nominal-height spacing math and costs no renders. Production
            callers pass
            :func:`plt_optimizer.generate.label_renderer.measure_line_vertical_extents`
            (memoized) via :func:`measure_baseline_extents`.
        spec_dir: Directory of the job specification file, used as the base for
            a relative `toolpath` path (see
            :mod:`plt_optimizer.generate.toolpath`). `None` (a spec built in
            memory, an API caller) resolves relative paths against the current
            working directory.

    Returns:
        A list of ResolvedLabel objects with all dimensions guaranteed
        non-None.

    Example:
        >>> job = JobSpec(
        ...     name="Batch",
        ...     width=3.0,
        ...     height=1.5,
        ...     count=10,
        ...     content=[TextLine(text="DANGER")],
        ... )
        >>> labels = resolve_job_spec(job)
        >>> len(labels)
        1
        >>> labels[0].width
        3.0
    """
    # Determine if job is root-level content or a list of labels
    if job.labels:
        labels_to_process: list[LabelSpec | JobSpec] = list(job.labels)
    else:
        # Root-level job: treat the JobSpec itself as a single label
        labels_to_process = [job]

    if spec_dir is None and any(
        getattr(line, "toolpath", None) is not None
        for label in labels_to_process
        for line in (label.content or [])
    ):
        # The trap this guards: a spec run through an entry point that does not
        # thread spec_dir (a library caller, a hand-rolled script) resolves a
        # relative `toolpath` against the CURRENT directory and fails with "no
        # such file" even though the file sits beside the spec.
        logger.warning(
            "This job imports `toolpath` files and was resolved without a "
            "spec_dir, so a RELATIVE toolpath path resolves against the current "
            "working directory, not the job spec's directory. Pass "
            "spec_dir=<the spec file's parent> (prepare_job, the CLI and the "
            "scripts all do) to author paths relative to the spec.",
        )

    return [
        _resolve_label(
            label_input,
            job,
            available_cutters,
            tolerance_factor,
            boundary_hole_cutter_size,
            extents_probe,
            spec_dir,
            assigned_id=label_id,
        )
        for label_input, label_id in zip(labels_to_process, mint_label_ids(labels_to_process))
    ]
