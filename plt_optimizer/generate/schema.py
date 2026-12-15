"""Schema definitions for YAML job specification parsing and validation.

This module provides Pydantic models that define the data contract for
job specifications used by the generate pipeline. It handles:
- Parsing YAML files into typed Python objects
- Top-down inheritance via two-tier mixins (TextAttributes, LabelAttributes)
- Root-level single-label jobs (no explicit `labels` list required)
- Strict schema adherence: every model forbids unknown fields
  (`extra="forbid"`), so a misspelled key fails loudly at parse time
  with its exact path (e.g. `labels.0.content.0.tex_height`)

Example:
    >>> job = parse_yaml("tests_deps/sample_spec.yaml")
    >>> print(job.name)
    'Control Panel Tags - Batch 01'
"""

from __future__ import annotations

import logging
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

import yaml

# A content entry makes the inherited required `text` optional on purpose: a
# content entry carries exactly one of four mutually exclusive forms (`text`,
# `itemize`, `enumerate`, `toolpath`). Pydantic models are mutable, so the
# narrower override trips pyright's dataclass-invariance rule; mypy --strict
# (this repo's gate, AGENTS.md) accepts the field. Scoped to the checker that
# disagrees, so nothing mypy verifies is hidden.
# pyright: reportIncompatibleVariableOverride=false
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from plt_optimizer.generate.expr_fields import ExprFloat, ExprInt
from plt_optimizer.generate.font_registry import (
    DEFAULT_FONT_NAME,
    normalize_font_name,
)
from plt_optimizer.generate.tool_options import TEXT_CLASS, validate_tool_options_shape

logger = logging.getLogger(__name__)


class HoleLocation(str, Enum):
    """Enumeration of valid hole locations on a label.

    Besides the eight atomic positions (four edges and four corners), two
    group shorthands are accepted for the most common drilling patterns:
    `corners` (all four corner holes) and `sides` (the left and right
    edge holes). Groups are expanded into their atomic members at schema
    validation time (see :data:`HOLE_LOCATION_GROUPS`), so downstream
    consumers only ever see the eight atomic locations.

    Attributes:
        left: Hole on the left edge.
        right: Hole on the right edge.
        top: Hole on the top edge.
        bottom: Hole on the bottom edge.
        top_left: Hole at the top-left corner.
        top_right: Hole at the top-right corner.
        bottom_left: Hole at the bottom-left corner.
        bottom_right: Hole at the bottom-right corner.
        corners: Group shorthand for all four corner holes.
        sides: Group shorthand for the left and right edge holes.
    """

    LEFT = "left"
    RIGHT = "right"
    TOP = "top"
    BOTTOM = "bottom"
    TOP_LEFT = "top-left"
    TOP_RIGHT = "top-right"
    BOTTOM_LEFT = "bottom-left"
    BOTTOM_RIGHT = "bottom-right"
    CORNERS = "corners"
    SIDES = "sides"


# Group shorthand locations mapped to the atomic locations they expand to.
# Expansion preserves the order listed here and replaces the group entry
# in place within the `holes` list (see :meth:`HoleSpec.expand`).
HOLE_LOCATION_GROUPS: dict[HoleLocation, tuple[HoleLocation, ...]] = {
    HoleLocation.CORNERS: (
        HoleLocation.TOP_LEFT,
        HoleLocation.TOP_RIGHT,
        HoleLocation.BOTTOM_LEFT,
        HoleLocation.BOTTOM_RIGHT,
    ),
    HoleLocation.SIDES: (HoleLocation.LEFT, HoleLocation.RIGHT),
}


# Default drill-hole diameter (inches) used when a hole specification omits
# `diameter`. 0.125" is the common drill size across the example jobspecs.
DEFAULT_HOLE_DIAMETER: float = 0.125


class HoleSpec(BaseModel):
    """Specification for a hole to be drilled in a label.

    `location` is the primary (and only required) field: the common case
    is a standard 0.125" drill hole, which can be written as `location`
    alone. `diameter` is an optional override for non-standard sizes.

    Group locations (`corners` / `sides`) are expanded into their
    atomic member holes at validation time by the `holes` field
    validator on :class:`LabelAttributes`; each expanded member inherits
    this spec's `diameter`.
    """

    # Unknown keys are typos: every spec model forbids them so a misspelled
    # field fails loudly at parse time. Inherited by every model below
    # (TextAttributes, PlateSpec re-declare it as their own roots).
    model_config = ConfigDict(extra="forbid")

    location: HoleLocation = Field(
        description=(
            "Hole position on the label edge. Group shorthands `corners` "
            "(all four corners) and `sides` (left + right) expand into their "
            "atomic members at validation time."
        )
    )
    diameter: ExprFloat = Field(
        default=DEFAULT_HOLE_DIAMETER,
        gt=0.0,
        description=(
            "Hole diameter in inches (default 0.125). A job-config.json "
            "`hole_diameter` fills entries that omit this field."
        ),
    )

    def expand(self) -> list[HoleSpec]:
        """Expand a group location into its atomic hole specifications.

        Returns:
            A single-element list containing this spec for atomic
            locations; for group locations (`corners` / `sides`), one
            clone per member location (in :data:`HOLE_LOCATION_GROUPS`
            order), each preserving this spec's diameter.
        """
        members = HOLE_LOCATION_GROUPS.get(self.location)
        if members is None:
            return [self]
        return [self.model_copy(update={"location": member}) for member in members]


class TextHAlignment(str, Enum):
    """Enumeration of valid horizontal text alignment modes for a text line.

    The alignment anchors the rendered line within the label's inner content
    area (label width minus both margins). `left` places the line's
    left-most point precisely at the left margin; `right` places the
    line's right-most point precisely at the right margin; `center`
    (the default) centers the line horizontally.

    Attributes:
        LEFT: Align text to the left margin.
        CENTER: Center text horizontally.
        RIGHT: Align text to the right margin.
    """

    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"


class LabelShape(str, Enum):
    """Enumeration of valid label boundary shapes.

    `rect` (the default) is the historical behavior: the label boundary is
    the `width` x `height` rectangle, the packer packs that rectangle, and
    every collision check measures the rectangle. `round` makes the boundary
    an ellipse with semi-axes `width / 2` and `height / 2` -- a circle when
    the two are equal -- which switches the label onto the adjacent
    ellipse-packing pipeline (see :mod:`plt_optimizer.generate.packing.ellipse_packer`)
    and makes the collision checks measure the ellipse boundary.

    Attributes:
        RECT: Rectangular label boundary.
        ROUND: Elliptical (round) label boundary.
    """

    RECT = "rect"
    ROUND = "round"


class BalancedCenteringHoleTextMode(str, Enum):
    """Enumeration of hole-text distance metrics for gap-balanced centering.

    Gap-balanced centering (see
    :attr:`plt_optimizer.generate.schema.LabelAttributes.balanced_centering`
    and :mod:`plt_optimizer.generate.collision.balance`) slides a label's text
    block so the block's gap to its lone top (or lone bottom) drill hole and
    its gap to the opposite border hit a chosen split. This field picks how the
    **hole-side** gap is measured; the border side stays ink-to-ink.

    Attributes:
        CLOSEST_INK: True ink-to-ink. The minimum distance from the hole's
            engraved edge to the closest stroke of any character in the
            hole-side line -- a glyph that reaches furthest toward the hole
            decides the gap. The shipped metric (the legacy behavior).
        TOP_LINE: Vertical face-to-face. The distance from the hole's engraved
            edge to the **edge of the text box** on the facing side: for a hole
            above the block, `(hole_center_y - hole_radius) - (top line's
            y_max)`; mirrored for a hole below. The box edge the user reasons
            about, independent of which glyph happens to be tallest.
    """

    CLOSEST_INK = "closest_ink"
    TOP_LINE = "top_line"


class CounterStyle(str, Enum):
    """Enumeration of enumerated-list counter styles.

    The style decides how an :class:`EnumerateBlock` renders the number of
    each of its items (see :func:`plt_optimizer.generate.list_counter.format_counter`).
    `decimal` is the historical/plain numbering; the alpha styles count in
    letters (bijective base 26, so `z` is followed by `aa`); the roman
    styles count in Roman numerals.

    Attributes:
        DECIMAL: Arabic numerals: 1, 2, 3, ...
        LOWER_ALPHA: Lowercase letters: a, b, c, ..., z, aa, ab, ...
        UPPER_ALPHA: Uppercase letters: A, B, C, ..., Z, AA, AB, ...
        LOWER_ROMAN: Lowercase Roman numerals: i, ii, iii, iv, ...
        UPPER_ROMAN: Uppercase Roman numerals: I, II, III, IV, ...
    """

    DECIMAL = "decimal"
    LOWER_ALPHA = "lower-alpha"
    UPPER_ALPHA = "upper-alpha"
    LOWER_ROMAN = "lower-roman"
    UPPER_ROMAN = "upper-roman"


# Canonical stroke-color layer names mapped to their single-letter
# abbreviations (EngraveLab/Vision Pro-style; black is "k" following the
# CMYK convention). Used both to resolve abbreviations on input
# (:meth:`TextColor._missing_`) and to tag color-split output files
# (see `plt_optimizer.generate.vectorize.export_per_cutter_plts`).
TEXT_COLOR_ABBREVIATIONS: dict[str, str] = {
    "cyan": "c",
    "magenta": "m",
    "yellow": "y",
    "black": "k",
    "red": "r",
    "green": "g",
    "blue": "b",
    "violet": "v",
    "orange": "o",
    "pink": "p",
    "teal": "t",
    "none": "n",
}

# Reverse lookup (abbreviation -> canonical name) for input normalization.
_TEXT_COLOR_BY_ABBREVIATION: dict[str, str] = {
    letter: name for name, letter in TEXT_COLOR_ABBREVIATIONS.items()
}


class TextColor(str, Enum):
    """Enumeration of stroke-color layer tags for text lines and labels.

    The color carries no visual meaning in the emitted PLT: it is a layer
    tag that splits otherwise-identical text into separate toolpaths (one
    HPGL `SP` layer and one PLT file per color), so the cutter depth can
    be changed between runs to expose a different material layer color on
    3-layer stock. This mirrors the EngraveLab/Vision Pro workflow where a
    different stroke color forces a separate toolpath.

    Values may be written as the full name (`cyan`) or as the
    single-letter abbreviation (`c`); both forms are case-insensitive.
    The inline `<tc:color>...</tc>` markup accepts exactly the same
    values and applies the split per character (the tag wins over the
    `text_color` field inside its span; see
    `plt_optimizer/generate/markup/AGENTS.md`).
    `none` is the implicit default for every line that does not declare
    a color and must never be specified explicitly (see the `text_color`
    field validator): users pick a real color name to force a toolpath
    split.

    Attributes:
        CYAN: Cyan color layer. Abbreviation: `c`.
        MAGENTA: Magenta color layer. Abbreviation: `m`.
        YELLOW: Yellow color layer. Abbreviation: `y`.
        BLACK: Black color layer. Abbreviation: `k`.
        RED: Red color layer. Abbreviation: `r`.
        GREEN: Green color layer. Abbreviation: `g`.
        BLUE: Blue color layer. Abbreviation: `b`.
        VIOLET: Violet color layer. Abbreviation: `v`.
        ORANGE: Orange color layer. Abbreviation: `o`.
        PINK: Pink color layer. Abbreviation: `p`.
        TEAL: Teal color layer. Abbreviation: `t`.
        NONE: No color layer.
    """

    CYAN = "cyan"
    MAGENTA = "magenta"
    YELLOW = "yellow"
    BLACK = "black"
    RED = "red"
    GREEN = "green"
    BLUE = "blue"
    VIOLET = "violet"
    ORANGE = "orange"
    PINK = "pink"
    TEAL = "teal"
    NONE = "none"

    @classmethod
    def _missing_(cls, value: object) -> Optional[TextColor]:
        """Normalize full names and abbreviations case-insensitively.

        Args:
            value: The raw input that failed exact value matching.

        Returns:
            The matching member for a case-insensitive full name or a
            (case-insensitive) single-letter abbreviation; `None` for
            anything else, which re-raises the standard enum error.
        """
        if not isinstance(value, str):
            return None
        key = value.strip().lower()
        key = _TEXT_COLOR_BY_ABBREVIATION.get(key, key)
        for member in cls:
            if member.value == key:
                return member
        return None

    @property
    def abbreviation(self) -> str:
        """Return the single-letter abbreviation of this color.

        Returns:
            The one-letter tag (`k` for black, `m` for magenta, ...)
            used in color-split output file names.
        """
        return TEXT_COLOR_ABBREVIATIONS[self.value]


class LayoutMode(str, Enum):
    """Enumeration of plate fill-order preferences for bin packing.

    `rectpack` has no sort option that controls fill order directly (the
    emergent order is a side effect of placement tie-breaking), so
    `columns` is realized by packing in a transposed frame with a
    bottom-row fill algorithm and mapping every placement back into plate
    space (see `plt_optimizer.generate.packing.layout`).

    The `*-simple` modes bypass `rectpack` entirely: labels are placed
    one at a time in strict content order on a flush grid, never rotated
    (this mirrors the VisionPro "Multiples" / EngraveLab "Badges"
    behavior). `columns-simple` fills each column top-to-bottom before
    extending rightward; `rows-simple` fills each row left-to-right
    before extending downward. A column (resp. row) spans the widest
    (resp. tallest) label placed in it, fixed for its whole length, so a
    1x3/1x4 mix starts the second column at x=4 for the entire column.
    Round labels are exempt: they always keep the ellipse-packer layout
    optimization regardless of mode.

    Attributes:
        ROWS: Fill the plate row by row (rectpack).
        COLUMNS: Fill the plate column by column (rectpack).
        ROWS_SIMPLE: Grid-fill each row left-to-right, then down.
        COLUMNS_SIMPLE: Grid-fill each column top-to-bottom, then right.
    """

    ROWS = "rows"
    COLUMNS = "columns"
    ROWS_SIMPLE = "rows-simple"
    COLUMNS_SIMPLE = "columns-simple"


# Default plate fill order: column-major, so labels stack up the plate
# height and only extend rightward as far as necessary.
DEFAULT_LAYOUT_MODE: LayoutMode = LayoutMode.COLUMNS

#: Layout modes that use the simple grid-fill engine instead of `rectpack`.
SIMPLE_LAYOUT_MODES: frozenset[LayoutMode] = frozenset(
    {LayoutMode.ROWS_SIMPLE, LayoutMode.COLUMNS_SIMPLE}
)


def is_simple_layout(layout: LayoutMode) -> bool:
    """Return True when the fill-order mode uses the simple grid engine.

    Args:
        layout: The plate/job fill-order mode.

    Returns:
        True for `rows-simple` / `columns-simple` (no rectpack, no
        rotation), False for the bin-packed modes.
    """
    return layout in SIMPLE_LAYOUT_MODES


class PackingTerm(str, Enum):
    """One measure a packing plan is ranked by, in `packing_priority` order.

    The packer generates a large ensemble of candidate layouts (every packing
    algorithm/sort combination, both axis orientations) and keeps the best. The
    priority list says *which measure decides*, in order: the first term that
    separates two candidates decides, and the terms below it only break the
    remaining ties. Each term has a matching `<term>_band` slack: two plans
    whose difference on a term is within one band are treated as equal and the
    decision falls through to the next term, so a preference only wins ties
    that are genuinely close instead of buying the preference with real cost.

    Directions are all 'smaller wins' after sign: `material` and `cross_axis`
    and `ink_bbox` and `rotations` are minimized, `plate_fill`, `coverage`,
    `fill_axis`, `head_fill` and `head_coverage` are maximized (stored negated
    in the ranking key).

    `plate_fill`, `coverage` and `fill_axis` read the *least*-filled plate, so
    they score balanced fill: spreading labels onto the emptiest plate scores
    best. `head_fill` / `head_coverage` read the *first* plate instead, which is
    the greedy objective a shop that runs full sheets and one short one wants
    (fill plate 1 to the brim, then spill). Put a head term at the head of the
    priority to make that decide; at the tail it only breaks exact ties, because
    plate 1 is already the first entry of the plate-vector comparison.

    Attributes:
        MATERIAL: Nominal plate area consumed (plate area x plates used). The
            plate list is fixed and paid for, so this stays first by default.
            Band unit: fraction of one plate's area.
        HEAD_FILL: How far along the fill axis the *first* plate reaches - the
            greedy counterpart of `plate_fill`, which reads the least-filled
            plate. Use it at the head of the priority to fill plate 1 to the
            brim and spill onto the rest. Band unit: fraction of the fill axis.
        HEAD_COVERAGE: Label area over plate area on the *first* plate - the
            greedy counterpart of `coverage`. Band unit: fraction of one
            plate's area.
        PLATE_FILL: How far along the fill axis the *least*-filled plate reaches
            (plate 1 saturates first -- the shop runs full sheets and one short
            one). Band unit: fraction of the fill axis.
        COVERAGE: Label area over plate area on the least-covered plate; the
            'engrave a full sheet, keep the scrap' measure. It tolerates a
            partly-filled last plate, which a raw extent measure punishes.
            Band unit: fraction of one plate's area.
        FILL_AXIS: Extent along the fill axis on the least-filled plate (the
            raw version of `plate_fill`, no area weighting). Band unit:
            fraction of the fill axis.
        CROSS_AXIS: Extent along the *other* axis on the least-filled plate;
            laterally compact plates, the anti-overhang term. Band unit:
            fraction of the cross axis.
        INK_BBOX: Total ink envelope across plates (bounding box of everything
            that engraves). Band unit: fraction of one plate's area.
        ROTATIONS: Number of rotated labels. A cosmetic tiebreak by default;
            raise its band, or move it up, to prefer upright engraving.
            Band unit: labels (1.0 = one rotation is a tie).
    """

    MATERIAL = "material"
    HEAD_FILL = "head_fill"
    HEAD_COVERAGE = "head_coverage"
    PLATE_FILL = "plate_fill"
    COVERAGE = "coverage"
    FILL_AXIS = "fill_axis"
    CROSS_AXIS = "cross_axis"
    INK_BBOX = "ink_bbox"
    ROTATIONS = "rotations"


# Default ranking: least material, then the most-saturated plate, then the
# loose-fill bands that let an equally-good upright plan win a near-tie on
# fill/extent (measured over the shipped job specs: no plate-count or material
# regression, 22.7 sq ft less envelope and 86 fewer rotations than the
# historical exact-tie ranking). Shop-level defaults live in `job-config.json`.
DEFAULT_PACKING_PRIORITY: tuple[PackingTerm, ...] = (
    PackingTerm.MATERIAL,
    PackingTerm.PLATE_FILL,
    PackingTerm.COVERAGE,
    PackingTerm.FILL_AXIS,
    PackingTerm.CROSS_AXIS,
    PackingTerm.INK_BBOX,
    PackingTerm.ROTATIONS,
)

# Default per-term slack. `material` is exact -- no plan is accepted for paying
# more plate. The fill/extent terms are loose enough that 'the 12in-wide upright
# layout' and 'the 18in-wide rotated layout' tie and fall through to coverage
# and rotations. See docs/packing_priority_exploration.md.
DEFAULT_MATERIAL_BAND: float = 0.0
# The greedy head terms are loose by default: they gate on "is plate 1
# essentially full" (a tenth of the fill axis / a twentieth of the plate area),
# which is what makes a plan that closes plate 1's last inch win without
# trading away real coverage. Provisional until re-swept over the example
# specs (the sweep harness is being ported to the shipped ranking key).
DEFAULT_HEAD_FILL_BAND: float = 0.1
DEFAULT_HEAD_COVERAGE_BAND: float = 0.05
DEFAULT_PLATE_FILL_BAND: float = 0.25
DEFAULT_COVERAGE_BAND: float = 0.15
DEFAULT_FILL_AXIS_BAND: float = 0.15
DEFAULT_CROSS_AXIS_BAND: float = 0.30
DEFAULT_INK_BBOX_BAND: float = 0.05
DEFAULT_ROTATIONS_BAND: float = 1.0

# How many sizes of the rotation-arm ladder the packing ensemble tries: 0 turns
# selective rotation off, 4 tries arms of 1, 2, 3 and 5 labels (the ladder lives
# in ``packing.layout.ROTATION_ARM_LADDER``). Each arm re-runs the whole ensemble
# with its chosen labels pre-rotated, and an arm's plan only wins if this policy
# ranks it first, so arms can add a plan but never remove one. The cost is pure
# packing time (roughly one extra ensemble sweep per arm), the gain is plans the
# ensemble cannot otherwise express -- "stand these two wide labels up and let
# every other label stay upright". The shop default is 0: packing quality for jobs
# being tuned is worth seconds, and a job that ships should pack identically
# tomorrow.
DEFAULT_ROTATION_ARMS: int = 0

# Default `packing_tail_arms`: how far the tail-plate rotation search goes
# (see ``packing.layout._tail_rotation_arm_subsets``). Measured on a 62-spec
# corpus, single labels plus pairs of the tail's 12 largest are accepted by 28
# specs and remove 80 rotated labels between them, at about 1.5x the packing
# time of the tail group. Re-ranking only, so a plan can be added and never
# removed -- the shop default is on, because the shop asked for fewer rotated
# labels on tail plates.
DEFAULT_TAIL_ARMS: int = 2

# The default band of every ranking term, keyed by term (the values above, in
# vocabulary order). Shop-level overrides live in `job-config.json`.
DEFAULT_PACKING_BANDS: Dict[PackingTerm, float] = {
    PackingTerm.MATERIAL: DEFAULT_MATERIAL_BAND,
    PackingTerm.HEAD_FILL: DEFAULT_HEAD_FILL_BAND,
    PackingTerm.HEAD_COVERAGE: DEFAULT_HEAD_COVERAGE_BAND,
    PackingTerm.PLATE_FILL: DEFAULT_PLATE_FILL_BAND,
    PackingTerm.COVERAGE: DEFAULT_COVERAGE_BAND,
    PackingTerm.FILL_AXIS: DEFAULT_FILL_AXIS_BAND,
    PackingTerm.CROSS_AXIS: DEFAULT_CROSS_AXIS_BAND,
    PackingTerm.INK_BBOX: DEFAULT_INK_BBOX_BAND,
    PackingTerm.ROTATIONS: DEFAULT_ROTATIONS_BAND,
}

PACKING_BAND_FIELDS: tuple[str, ...] = (
    "material_band",
    "head_fill_band",
    "head_coverage_band",
    "plate_fill_band",
    "coverage_band",
    "fill_axis_band",
    "cross_axis_band",
    "ink_bbox_band",
    "rotations_band",
)

# The vocabulary term each band field tunes, in vocabulary order. Packing reads
# a policy keyed by term; this is the field <-> term bridge.
PACKING_BAND_FIELDS_BY_TERM: dict[PackingTerm, str] = {
    PackingTerm.MATERIAL: "material_band",
    PackingTerm.HEAD_FILL: "head_fill_band",
    PackingTerm.HEAD_COVERAGE: "head_coverage_band",
    PackingTerm.PLATE_FILL: "plate_fill_band",
    PackingTerm.COVERAGE: "coverage_band",
    PackingTerm.FILL_AXIS: "fill_axis_band",
    PackingTerm.CROSS_AXIS: "cross_axis_band",
    PackingTerm.INK_BBOX: "ink_bbox_band",
    PackingTerm.ROTATIONS: "rotations_band",
}

# The tunable packing ranking fields (the ranking order plus the per-term
# slack), in vocabulary order. Used by the job -> plate cascade and by config
# plumbing.
PACKING_CONFIG_FIELDS: tuple[str, ...] = (
    "packing_priority",
    "rotation_arms",
    "packing_tail_arms",
) + PACKING_BAND_FIELDS


# Default air kept between neighbouring labels on a plate, inches. `0.0` is
# the historical flush packing (labels touch). This is the label-to-label
# spacing knob: plate-edge air is `left_clearance`/`top_clearance`, air inside
# one label is its own `margin`/`h_margin`/`v_margin`, hole-to-text air is
# `hole_text_collision_distance` -- none of them spaces one label away from its
# neighbour. Shop-level defaults live in `job-config.json` (see
# `JobDefaults.label_spacing`).
DEFAULT_LABEL_SPACING: float = 0.0


class BordersHolesOutput(str, Enum):
    """Enumeration of how a label's border and drill-hole strokes are written.

    The plate-cut border (SP2) and the drill holes (SP3) share the boundary/hole
    cutter, so they share one engraving run: the border is cut on the way and the
    holes punched last, all inside one `<cutter>_bh_*` file. This field splits
    that run when the shop needs the layers as separate passes — holes punched
    after the sheet is cut out, borders engraved last, or one layer simply not
    engraved at all. Splitting a layer splits the FILE, never the artwork: the
    plate's proof image and packing always show both layers.

    Attributes:
        COMBINED: One file with both layers, engraved in one run — the shipped
            behavior, and the historical spelling.
        SEPARATE: Two files, borders-only and holes-only, each carrying the same
            `borders_holes` tool options. The cutter is physically run twice.
        BORDERS_ONLY: The borders file alone; the label's drill holes are not
            written and the job logs a warning naming them.
        HOLES_ONLY: The holes file alone; the label's borders are not written
            and the job logs a warning naming them.
    """

    COMBINED = "combined"
    SEPARATE = "separate"
    BORDERS_ONLY = "borders_only"
    HOLES_ONLY = "holes_only"


# Default structural output: one borders-and-holes file per cutter. `separate`
# is the shop's two-pass workflow (punch after cut-out); the single-layer modes
# engrave one layer of the pair. Shop-level defaults live in `job-config.json`
# (see JobConfig.borders_holes_output).
DEFAULT_BORDERS_HOLES_OUTPUT: BordersHolesOutput = BordersHolesOutput.COMBINED


def normalize_material(value: Optional[str]) -> Optional[str]:
    """Normalize a `material` name (shared by every level declaring it).

    Trims surrounding whitespace and rejects whitespace-only values. The
    first-declared spelling is preserved for display; grouping uses
    :func:`material_key` (case-insensitive).

    Args:
        value: The declared material name, or `None` (unset).

    Returns:
        The trimmed material name, or `None` when unset.

    Raises:
        ValueError: If the value is whitespace-only.
    """
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        raise ValueError("'material' cannot be empty or whitespace-only")
    return trimmed


def material_key(value: Optional[str]) -> Optional[str]:
    """Return the case-insensitive grouping key for a `material` name.

    Two materials are considered the same when their keys match: the value
    is trimmed and case-folded (`"WK(UV)"` and `"wk(uv)"` group
    together). `None` (unset) maps to `None`.

    Args:
        value: A normalized material name, or `None` (unset).

    Returns:
        The case-folded key, or `None` when unset.
    """
    if value is None:
        return None
    return value.strip().casefold()


def _validate_html_brackets_value(v: Optional[str]) -> Optional[str]:
    """Validate an `html_brackets` delimiter pair (shared by all levels).

    The value is an even-length string whose first half is the left
    delimiter and second half the right delimiter (`"<>"` -> `<` and
    `>`; `"<<>>"` -> `<<` and `>>`; `"\u00ab\u00bb"` -> `\u00ab` and
    `\u00bb`).

    Args:
        v: The configured bracket pair, or None (unset).

    Returns:
        The validated bracket pair.

    Raises:
        ValueError: If the length is odd, the two halves are identical, a
            delimiter contains a newline, or a delimiter contains an
            alphanumeric character.
    """
    if v is None:
        return v
    if len(v) % 2 != 0:
        raise ValueError(
            "html_brackets must have an even number of characters "
            "(the first half is the left delimiter, the second half the "
            f"right delimiter); got {len(v)} character(s): {v!r}"
        )
    left, right = v[: len(v) // 2], v[len(v) // 2 :]
    if left == right:
        raise ValueError(
            f"html_brackets left and right delimiters must differ; both halves "
            f"of {v!r} are {left!r}"
        )
    for part, name in ((left, "left"), (right, "right")):
        if "\n" in part or "\r" in part:
            raise ValueError(f"html_brackets {name} delimiter cannot contain a newline")
        if any(ch.isalnum() for ch in part):
            raise ValueError(
                f"html_brackets {name} delimiter {part!r} must contain no alphanumeric characters"
            )
    return v


def _validate_kern_string_value(v: Optional[str], name: str) -> Optional[str]:
    """Validate one manual-kern marker string (shared by all levels).

    Enforces the bracket-agnostic invariants only: non-empty and no
    newline. The markup-shape check runs at resolution time (the effective
    `html_brackets` + the tag registry are not known at field-validation
    time -- the field cascades), so a custom-bracket job may legally use a
    marker that is markup-shaped under the default `<>`.

    Args:
        v: The configured marker string, or `None` (unset).
        name: The field name, for the error messages.

    Returns:
        The validated marker string.

    Raises:
        ValueError: If the value is empty or contains a newline.
    """
    if v is None:
        return v
    if not v:
        raise ValueError(f"{name} must be a non-empty string when set; omit the field to disable")
    if "\n" in v or "\r" in v:
        raise ValueError(f"{name} cannot contain a newline")
    return v


# Shared prose for the replacement-text options. Each of these fields does
# exactly the same thing at every tier it is declared on (job, plate, label);
# only the cascade chain and the file-requirement tail vary per tier, so the
# contract sentence is stated once here.
_REPLACEMENT_FILE_LEAD = "Path to an EngraveLab/Vision Pro-style replacement text file. "
_DELIMITER_CORE = (
    "Single-character delimiter separating text items within a replacement file line (default ';')."
)
_COMMENT_HEAD = (
    "Comment marker for replacement file lines: a line whose "
    "whitespace-stripped text starts with this string is dropped "
    "(it produces no label copy) and reported in a per-file WARNING. "
)
_COMMENT_TAIL = (
    "; an explicit '' disables comment handling (every non-blank line is raw "
    "data; blank lines are still dropped). "
)
_BLANK_LINES_CORE = (
    "Allow whitespace-only lines in a replacement text file to produce blank "
    "labels with no drill holes. When enabled (true), such lines produce "
    "instances with empty content and no holes (even if the label definition "
    "specifies holes). When disabled (false), blank lines are dropped with a "
    "warning. "
)

#: Sentence tail marking a label/job-tier field as also accepted on plates.
#: The plate model re-declares the cascading fields for key acceptance only
#: (see :class:`PlateSpec`), so the upper-tier prose points at that fact and
#: :func:`_parity` states it from the plate side.
PLATE_PARITY_TAIL = " Accepted on plates for schema parity only."


def _parity(
    core: str,
    note: Optional[str] = None,
    reason: Optional[str] = None,
) -> str:
    """Build a plate-tier field description.

    ``PlateSpec`` re-declares every cascading label/job field so a plate
    mapping accepts the key, but the field is resolved per label before
    packing and never applied at plate level. The core names the field; the
    parity clause is shared boilerplate and lives here.

    Args:
        core: The field's short name phrase (no trailing period).
        note: Clause inserted before ``not applied at plate level`` (e.g.
            ``"the border is resolved per label before packing"``).
        reason: Clause appended after it (e.g. ``"labels render before
            packing"``).

    Returns:
        The full description sentence.
    """
    if note is not None:
        return f"{core} (schema parity; {note}; not applied at plate level)."
    if reason is not None:
        return f"{core} (schema parity; not applied at plate level -- {reason})."
    return f"{core} (schema parity; not applied at plate level)."


#: How the PLT profile-envelope kerning measures a glyph pair. Canonical here;
#: :mod:`plt_optimizer.generate.plt_font_renderer` keeps matching
#: ``KERNING_METRIC_FLAT`` / ``KERNING_METRIC_DISTANCE`` constants (its own copy
#: keeps the watch-path import graph free of pydantic) and
#: ``tests/test_kerning_distance_metric.py`` pins the two together.
KerningMetric = Literal["flat", "distance"]


class TextAttributes(BaseModel):
    """Attributes that can cascade down to individual text lines.

    These fields are safe to inherit at the TextLine level because they
    describe typographic properties that apply to rendered glyphs.
    """

    # Root of the cascading text/label/job tier: unknown keys on any tier
    # (and every subclass below) are typos, so forbid them.
    model_config = ConfigDict(extra="forbid")

    text_height: Optional[ExprFloat] = Field(
        default=None,
        description="Font height in inches. Cascades line -> label -> job (fallback 0.25).",
    )
    font: Optional[str] = Field(
        default=None,
        description=(
            "Font name: a PLT-extracted font key (the `font_name` fields of "
            "`fonts/VP-EL-fonts/catalog/*.json`, rendered arc-native with arcs "
            "preserved) or a TrueType basename "
            "(`*.ttf` under fonts/, extension stripped); case-insensitive, "
            "canonicalized at validation. Appending ' SC' to any name "
            "selects its synthetic small-caps variant (uppercase glyphs "
            "verbatim, ASCII lowercase a-z downscaled by `sc_scale`). "
            "Cascades line -> label -> job "
            f"(fallback {DEFAULT_FONT_NAME}). Unknown names are rejected; run "
            "docs/schema/generate_schema_docs.py --show-fonts for the full "
            "valid list. The inline `<f:font name>...</f>` markup tag selects "
            "any of these names for the wrapped characters of a text line "
            "(the run engraves with the cutter its own font's ladder gives "
            "that text height); '+' is the canonical space in the tag "
            "argument (e.g. `<f:Dino+SC>`)."
        ),
    )
    character_spacing: Optional[ExprFloat] = Field(
        default=None,
        description=(
            "Extra spacing between characters in inches (fallback: 1.5x the "
            "resolved cutter diameter)."
        ),
    )
    line_spacing: Optional[Union[ExprFloat, Literal["auto"]]] = Field(
        default=None,
        description=(
            "Extra spacing between text lines in inches, or "
            "`auto` to calculate spacing automatically based on label height, "
            "margins, and text line count (default when unspecified). Fallback when "
            "not specified at any level is `auto`."
        ),
    )
    min_line_spacing: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Minimum inter-line spacing in inches; text-hole collision "
            "avoidance will not shrink a gap below this value when it packs "
            "a label's text block vertically to clear a top/bottom drill "
            "hole. Cascades line -> label -> job -> `job-config.json`; unset "
            "(`null`, the default) allows a gap to close all the way to "
            "`0.0` (adjacent lines' ink touch). Explicit `0.0` is honored; "
            "only `null` means unset. The floor is a LOWER bound in both "
            "directions: the side-hole spread phase GROWS the gaps to move the "
            "middle lines off mid-height holes and this value never caps that "
            "— the label's vertical margins do. Inert on a single-line label "
            "(no gap to pack)."
        ),
    )
    max_h_compress: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Maximum horizontal compression fraction in `[0.0, 1.0]`.",
    )
    text_h_alignment: Optional[TextHAlignment] = Field(
        default=None,
        description="Horizontal text alignment: `left`, `center`, or `right`.",
    )
    min_hole_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Minimum hole margin in inches; hole margins will not shrink "
            "below this value during collision avoidance."
        ),
    )
    hole_text_collision_distance: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Minimum air gap in inches between engraved text and drill "
            "hole strokes, on top of the stroke floor "
            "`0.5 * (hole_cutter + text_cutter)`."
        ),
    )
    space_width_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Space advance as a fraction of the rendered text height "
            "(PLT-extracted fonts): a space advances "
            "`space_width_fraction * text_height + character_spacing`. "
            "Cascades line -> label -> job (fallback 0.3); explicit 0.0 "
            "is honored."
        ),
    )
    min_glyph_width_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Global minimum glyph advance width as a fraction of the "
            "rendered cap height `(capline - baseline)` for PLT-extracted "
            "fonts: clamps the profile-envelope kerning so zero-width "
            "glyphs still reserve real air. Cascades line -> label -> job "
            "(fallback 0.0 = pure envelope kerning); explicit 0.0 is honored."
        ),
    )
    kerning_window_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Kerning window for PLT-extracted fonts as a fraction of the "
            "rendered text height in `[0.0, 1.0]`: each envelope sample "
            "compares against the opposite silhouette within +/- (half of "
            "this fraction) of the text height and the effective "
            "penetration is the worst windowed penetration, so a wider "
            "window only ever widens the advance. Profile envelopes are "
            "dilated to the engraved tool disc before they are compared, "
            "and the kernel floors this window at the engraved tool "
            "diameter, so a narrower value cannot make a pair unsafe. "
            "Cascades line -> label -> job (fallback 0.0 = the tool-only "
            "window); explicit 0.0 is honored."
        ),
    )
    kerning_metric: Optional[KerningMetric] = Field(
        default=None,
        description=(
            "How the PLT profile-envelope kerning measures a glyph pair. "
            "`distance` (the default when unset) charges the straight-line "
            "distance between the closest points of the two facing profile "
            "envelopes: a disc of radius `character_spacing + "
            "kerning_min_gap_fraction x text height + both engraved radii` is "
            "swept along the left silhouette, so an oblique pair (`L-`, `Y4`, "
            "`AV`) pays the hypotenuse and lands at exactly that target air, "
            "while an equal-height contact reduces to the rectilinear charge "
            "bit for bit. `flat` is the historical rectilinear scan - it "
            "charges every envelope band inside `kerning_window_fraction` as "
            "if it sat at the same height, which is why a window wide enough "
            "to catch `L-` also inflates `OX` and `Y4`; kept as the "
            "config-only rollback. Under `distance` the window is floored at "
            "the target distance, so it can only widen the look, never blind "
            "the kernel. Cascades line -> label -> job (fallback `distance`); "
            "an explicit `flat` is honored."
        ),
    )
    kerning_penetration_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Multiplier on the penetration of the engraved-tool-dilated "
            "profile envelopes detected for PLT-extracted fonts: 1.0 closes "
            "the pair until the engraved silhouettes touch - the physical "
            "minimum, since the dilation already carries the tool allowance "
            "- and >1.0 over-kerns tight pairs proportionally. Cascades "
            "line -> label -> job (fallback 1.0); explicit 0.0 is honored "
            "(ignores detected closeness entirely)."
        ),
    )
    kerning_recession_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Multiplier on a *recessed* (negative) profile-envelope "
            "penetration for PLT-extracted fonts - the case where the two "
            "engraved silhouettes never meet at any sampled height. 1.0 keeps "
            "the geometric recession, so lowering `kerning_penetration_scale` "
            "also pulls gapped pairs closer; `0.0` makes a recessed pair "
            "advance by nothing beyond its floors. The advance is always at "
            "least the structural pair floor "
            "`min(character_spacing, 0.05 x engraved pair diameter)`, and "
            "because the comparison window is floored at the tool diameter a "
            "recessed pair is separated by a full pair diameter before this "
            "knob acts. Cascades line -> label -> job (fallback 1.0); "
            "explicit 0.0 is honored."
        ),
    )
    kerning_min_gap_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Extra air added to every kerned character pair advance "
            "(PLT-extracted fonts) as a fraction of the rendered cap height "
            "(capline - baseline), on top of `character_spacing`. The tool "
            "allowance is NOT part of this term - it is charged inside the "
            "kerning kernel, which dilates the profile envelopes to the "
            "engraved cutter disc - so this knob adds look on top of a pair "
            "that is already safe. Cascades line -> label -> job (fallback "
            "0.0 = no extra gap); explicit 0.0 is honored."
        ),
    )
    fallback_advance_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Multiplier on the bounding-box-width fallback advance used for "
            "PLT-extracted glyph pairs without overlapping height (or "
            "lacking envelopes). Cascades line -> label -> job (fallback "
            "1.0 = the left glyph's own width); explicit 0.0 is honored."
        ),
    )
    kern_pos_string: Optional[str] = Field(
        default=None,
        description=(
            "Manual-kern positive marker string: every occurrence in a text "
            "line is stripped (it never engraves) and replaced by a forward "
            "cursor shift of `kern_width_fraction * cap height` (capline - "
            "baseline) applied to the following character. Multi-character "
            "strings are legal (e.g. `<->`); the value must be non-empty, "
            "contain no newline, and differ from `kern_neg_string`. A marker "
            "that parses as inline markup under the line's effective "
            "`html_brackets` (e.g. `<s>` with the default brackets - the "
            "strikethrough tag consumes it before the kern strip) is "
            "rejected at resolution; `<->` is a legal marker. Unset (`None`) "
            "disables the positive marker. Cascades line -> label -> job "
            "(`job-config.json` supplies the shop default); works on PLT and "
            "TTF fonts."
        ),
    )
    kern_neg_string: Optional[str] = Field(
        default=None,
        description=(
            "Manual-kern negative marker string: every occurrence in a text "
            "line is stripped (it never engraves) and replaced by a "
            "backward cursor shift of `kern_width_fraction * cap height` "
            "(capline - baseline) applied to the following character (no "
            "clamp, so a large value lets glyphs overlap). Same validation "
            "as `kern_pos_string`; the two strings must differ. Unset (`None`) "
            "disables the negative marker. Cascades line -> label -> job "
            "(`job-config.json` supplies the shop default); works on PLT and "
            "TTF fonts."
        ),
    )
    kern_width_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Manual-kern width as a fraction of the rendered cap height "
            "(capline - baseline): one `kern_pos_string` marker advances the "
            "cursor by `+fraction * cap height`, one `kern_neg_string` marker "
            "retreats it by `-fraction * cap height` (adjacent markers "
            "accumulate). Cascades line -> label -> job (fallback `0.1`); "
            "explicit `0.0` is honored (markers consume their characters but "
            "shift nothing)."
        ),
    )
    sc_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            "Downscale applied to ASCII lowercase a-z by a small-caps font "
            "(a font name ending in ' SC', e.g. 'Dino SC'): the lowercase "
            "character renders as the base font's uppercase glyph uniformly "
            "shrunk to `sc_scale` of the cap height, top-down (the glyph's "
            "own bottom stays in place and its top descends). Uppercase and "
            "caseless characters engrave at full size; the nominal "
            "`text_height` is untouched (no cutter change). The same field "
            "drives the inline `<sc>` small-caps markup tag (the per-character "
            "selection); inert on a non-SC font carrying no `<sc>` run. "
            "Cascades line -> label -> job (fallback "
            "0.7); explicit 0.2/1.0 are honored."
        ),
    )
    supersubscript_downscale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            "Downscale applied to a bare `<sup>`/`<sub>` markup run: the run's "
            "glyphs engrave uniformly shrunk to this fraction of the line's "
            "size, and the baseline shift derives from it, centering the "
            "shrunken glyph on the line it belongs to (superscript rises "
            "$1 - d/2$ cap heights, its centre landing on the capline; "
            "subscript drops $d/2$ cap heights, its centre landing on the "
            "baseline). The "
            "argumented forms `<sup:0.3>`/`<sub:-0.2>` set the shift explicitly "
            "(cap-height units) and apply no scaling, so this field is "
            "inert on them. The run engraves with the cutter for its "
            "downscaled height (the `<scale:N>` ladder). Cascades "
            "line -> label -> job (fallback 0.5); explicit 0.2/1.0 are "
            "honored."
        ),
    )
    html_brackets: Optional[str] = Field(
        default=None,
        description=(
            "Delimiter pair for the inline markup syntax (`<i>` italic and "
            "future tags): an even-length string whose first half is the "
            "left delimiter and second half the right delimiter (`<>` -> "
            "`'<' + '>'`, `<<>>` -> `<<' + '>>`). The halves must differ and "
            "contain no alphanumeric characters or newlines. A bracketed "
            "body that is not a registered tag engraves verbatim, so "
            "choosing a pair absent from the data keeps chevrons from "
            "being read as markup. Cascades line -> label -> job (fallback "
            "`<>`); the slash is only special inside the delimiters."
        ),
    )
    italic_angle: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=45.0,
        description=(
            "Slant angle in degrees for italic markup (`<i>`): PLT-extracted "
            "glyphs (and TTF glyphs with no native italic face) are sheared "
            "about the baseline, $x' = x + y * tan(angle)$, so the baseline "
            "stays fixed and the glyph leans right. Bound to `[0, 45]`; 0 "
            "means upright (the shear is skipped). Cascades line -> label -> "
            "job (fallback 12); explicit 0.0/45.0 are honored."
        ),
    )
    underline_offset_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Extra air for underline markup (`<u>`) as a fraction of the "
            "rendered cap height (capline - baseline): the underline "
            "centerline (cut with the line's own text cutter) sits $cutter "
            "diameter + fraction * cap height$ below the baseline, so the "
            "engraved underline's top edge floats exactly that air below the "
            "engraved baseline stroke. The break test is strictly horizontal: "
            "a glyph breaks the underline where its ink crosses the underline's "
            "centerline, so raising it lifts the underline "
            "clear and stops it breaking. 0.0 = the underline's top edge "
            "touches the baseline "
            "stroke. Must "
            "be >= 0. Cascades line -> label -> job (fallback 0.0); "
            "explicit 0.0 is honored."
        ),
    )
    underline_break_clearance_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Extra air at each underline (`<u>`) break as a fraction of the "
            "rendered cap height (capline - baseline): each cut is "
            "padded horizontally by `0.5 * cutter + fraction * cap height` (the half "
            "cutter is the glyph stroke's own half-width), so the "
            "engraved air between a descending glyph's stroke and the "
            "underline's cut edge is exactly this value. 0.0 = the cut sits "
            "at the ink. Independent of "
            "`underline_offset_fraction` (which decides which glyphs break). Must be >= 0. "
            "Cascades line -> label -> job (fallback 0.0); explicit 0.0 "
            "is honored."
        ),
    )
    underline_break_spaces: Optional[bool] = Field(
        default=None,
        description=(
            "Break an underline (`<u>`) at the spaces between words: false "
            "(default) draws one continuous underline across the whole "
            "underlined run (spaces included, broken only by descending "
            "glyphs); true ends the underline at each space so every word "
            "gets its own underline and the inter-word space stays bare. "
            "Cascades line -> label -> job (fallback false); explicit false "
            "is honored."
        ),
    )
    strikethrough_offset_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Strikethrough (`<s>`) height ABOVE the baseline as a fraction of "
            "the rendered cap height (`capline - baseline`): the stroke (cut "
            "with the line's own text cutter) sits `fraction * cap height` "
            "above the baseline, so `0.0` puts it on the baseline and `1.0` puts "
            "it on the capline. "
            "Unlike the underline the stroke is never broken -- a descender "
            "punches through it. `null` (default) centres the stroke on the "
            "cap-band midline (half the rendered cap height). Must be >= 0. "
            "Cascades line -> label -> job (fallback `null` = mid-cap); "
            "explicit 0.0 is honored."
        ),
    )
    strikethrough_break_spaces: Optional[bool] = Field(
        default=None,
        description=(
            "Break a strikethrough (`<s>`) at the spaces between words: false "
            "(default) draws one continuous stroke across the whole struck "
            "run (spaces included); true ends the stroke at each space so "
            "every word gets its own strike and the inter-word space stays "
            "bare. Cascades line -> label -> job (fallback false); explicit "
            "false is honored."
        ),
    )
    v_center_chars: Optional[str] = Field(
        default=None,
        description=(
            "Character set auto-centred vertically between the baseline and "
            "the capline: every text character occurring in this string is "
            "raised or lowered (a pure vertical translate) so its own ink is "
            "centred on the cap-band midline (half the rendered cap height "
            "above the baseline) - the characters a font typically draws too "
            "high (hyphen, colon, en/em dash, '=', '<', '>'). The inline "
            "`<vc>...</vc>` markup tag applies the same centering to any other "
            "Empty string `''` disables the auto-apply "
            "(the `<vc>` tag keeps working on its own). Cascades "
            "line -> label -> job (code fallback `''` = auto-apply off; "
            "`job-config.json` ships the shop set '-:–—=<>'); an explicit `''` is "
            "honored."
        ),
    )
    cutter_size: Optional[ExprFloat] = Field(
        default=None,
        gt=0.0,
        description=(
            "Cutter diameter in inches to use for this text instead of the "
            "tool auto-selected from `text_height`. Snapped to the shop "
            "inventory (`tools.json` `available_cutters`: next size down, else "
            "next size up); the rendered toolpath height becomes "
            "`text_height - (cutter_size + cutter_buffer_text)`. Omit (`null`) "
            "to keep automatic cutter selection from `text_height`. Must be > 0 "
            "and below the line's `text_height` (the buffer included). No "
            "`job-config.json` counterpart. Cascades line -> label -> job."
        ),
    )
    cutter_buffer_text: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Kerf buffer in inches ADDED to a text line's cutter diameter to "
            "get the width it actually engraves. A V-bit with roughly 45-degree "
            "flanks cuts wider than its nominal diameter (the deeper the cut, "
            "the wider the stroke), so the nominal tool under-reports the "
            "engraved stroke. The effective width drives every geometry that is "
            "a width of material removed - glyph kerning clearance, the "
            "character-spacing fallback, the text/hole collision stroke floor, "
            "the compression margin, the descender relief and the `all_*.pdf` "
            "proof stroke widths - and the toolpath height compensates "
            "(`text_height - effective`) so the engraved text stays exactly "
            "`text_height` tall. The TOOL itself stays physical: pen map, "
            "per-cutter PLT file names, inventory snapping, the `<b>` bold rung "
            "and the compression-driven downsize ladder all use the nominal "
            "diameter. The inline `<cb:D>...</cb>` markup tag replaces this "
            "value for the wrapped characters (per character; `0.0` explicitly "
            "zeroes the buffer for the span) - a pure width modifier that "
            "widens whatever tool the run already engraves with, so unlike "
            "`<c:D>` it snaps to no inventory, adds no pen and writes no extra "
            "PLT file. There is no inline form of `cutter_buffer_routing` "
            "(hole geometry is a per-label property). Cascades line -> label -> "
            "job (fallback 0.0 = legacy behaviour; `job-config.json` ships the "
            "shop value)."
        ),
    )
    cutter_buffer_routing: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Kerf buffer in inches ADDED to the boundary/drill-hole cutter "
            "diameter (`tools.json` `boundary_hole_cutter_size`) to get the "
            "width it actually engraves - the structural sibling of "
            "`cutter_buffer_text`, same 45-degree-flank rationale. The "
            "effective width drives the cutter-compensated drill-hole radius, "
            "the hole-margin edge offset, the text/hole collision stroke floor, "
            "the round-label packing kerf, the descender relief against the "
            "border and the `all_*.pdf` proof stroke widths for the border/hole "
            "pens. The TOOL stays physical (the `*_bh_*.plt` file name keeps "
            "the nominal tool size). Cascades line -> label -> job (the label "
            "tier is authoritative - hole geometry is per label; fallback 0.0 = "
            "legacy behaviour; `job-config.json` ships the shop value)."
        ),
    )
    target_boldness_factor: Optional[ExprFloat] = Field(
        default=None,
        ge=0.05,
        le=0.30,
        description=(
            "Target engraved stroke width as a fraction of `text_height` for "
            "multi-stroke (bold) PLT fonts - fonts whose glyphs carry `N > 1` "
            "parallel cutter passes (the `stroke_count` stored in the font's "
            "catalog file). The automatic cutter is sized so the `N` passes "
            "plus their overlaps engrave this total width, with "
            "`multistroke_overlap_ratio` guarding against unengraved stripes; "
            "the resulting cutter is snapped to the shop inventory. The "
            "implicit pass overlap is derived and logged. Inert on "
            "single-stroke fonts, TTF fonts, and lines with an explicit "
            "`cutter_size`. Bound to [0.05, 0.30]. Cascades line -> label -> "
            "job (fallback 0.14); accepted on plates for schema parity only."
        ),
    )
    multistroke_overlap_ratio: Optional[ExprFloat] = Field(
        default=None,
        ge=0.1,
        le=0.5,
        description=(
            "Minimum overlap fraction between adjacent cutter passes of a "
            "multi-stroke (bold) PLT font: the automatic cutter is never "
            "smaller than `pass_spacing / (1 - this ratio)`, so adjacent "
            "engraved strokes always overlap by at least this fraction and "
            "no unengraved stripe can appear between passes (an overlap of "
            "0.25 means the stepover stays within 75% of the cutter width). "
            "The actual overlap is derived from the chosen cutter and "
            "logged. Inert on single-stroke fonts, TTF fonts, and lines "
            "with an explicit `cutter_size`. Bound to [0.1, 0.5]. Cascades "
            "line -> label -> job (fallback 0.25); accepted on plates for "
            "schema parity only."
        ),
    )
    bold_boldness_multiplier: Optional[ExprFloat] = Field(
        default=None,
        ge=1.0,
        le=4.0,
        description=(
            "Boldness boost applied by inline `<b>` markup to a multi-stroke "
            "(bold) PLT font: the bold runs re-run the cutter ladder at "
            "`target_boldness_factor` * this multiplier (clamped to 0.30 with "
            "a WARNING), so their parallel passes engrave heavier than the "
            "line's plain text. On single-stroke PLT and TTF fonts `<b>` "
            "instead steps to the next larger inventory cutter and this "
            "multiplier is inert. Bound to [1.0, 4.0]; 1.0 disables the "
            "boost. Cascades line -> label -> job (fallback 1.5); accepted "
            "on plates for schema parity only."
        ),
    )
    cutter_downsize: Optional[bool] = Field(
        default=None,
        description=(
            "Allow the automatically selected cutter to be reduced when the "
            "text line is horizontally compressed: a line squeezed past the "
            "midpoint toward the next smaller inventory tool swaps to it and "
            "re-renders at `text_height - smaller_cutter`. One-way (a downsized "
            "cutter is never enlarged again within the same line) and fully "
            "overridden by an explicit `cutter_size`. Requires a tools.json "
            "`available_cutters` inventory. Cascades line -> label -> job "
            "(fallback true); explicit false is honored."
        ),
    )
    max_cutter_downsizes: Optional[ExprInt] = Field(
        default=None,
        ge=0,
        description=(
            "Maximum number of successive cutter downsizings applied to one "
            "text line (0 disables the mechanism, 1 = at most one size down). "
            "Each step re-measures the line, since a smaller cutter renders "
            "wider. Cascades line -> label -> job (fallback 1); explicit 0 is "
            "honored."
        ),
    )
    cutter_downsize_global: Optional[bool] = Field(
        default=None,
        description=(
            "Share a compression-driven cutter downsize across the text lines "
            "of one label: when a line's compression triggers a swap to a "
            "smaller inventory tool, every other eligible line of the same "
            "`text_height` in the same label receives the same swap (then each "
            "continues its own one-way step loop). Lines with an explicit "
            "`cutter_size`, `cutter_downsize` false, `max_cutter_downsizes` 0, or a "
            "zero `max_h_compress` budget are never touched. Setting the option "
            "at the job level enables it for every label; sharing is always "
            "per-label. Cascades line -> label -> job (fallback true); "
            "explicit false is honored."
        ),
    )
    cutter_downsize_global_job_wide: Optional[bool] = Field(
        default=None,
        description=(
            "Widen the scope of the shared cutter downsize from the label to "
            "the whole job: when a line's compression triggers a swap, every "
            "eligible line of the same `text_height` in ANY label of the job "
            "receives the same swap (the job converges on one tool per text "
            "size). Requires `cutter_downsize_global` true; a line with this "
            "flag false keeps exactly the per-label behavior (it neither "
            "shares to nor receives from the job-wide group). The same "
            "eligibility opt-outs apply. Cascades line -> label -> job "
            "(fallback false); explicit true is honored."
        ),
    )
    h_compress_global: Optional[bool] = Field(
        default=None,
        description=(
            "Share horizontal compression across the text lines of one label: "
            "when a line's width forces horizontal compression, every other "
            "eligible line of the same `text_height` in the same label is "
            "compressed to the same scale (the most-compressed scale among "
            "the triggering lines, clamped to each line's own `max_h_compress` "
            "budget floor). Lines with a zero `max_h_compress` budget are never "
            "touched. Setting the option at the job level enables it for every "
            "label; sharing is always per-label. Cascades line -> label -> job "
            "(fallback false); explicit true is honored."
        ),
    )
    h_compress_global_same_height_only: Optional[bool] = Field(
        default=None,
        description=(
            "The grouping scope of the shared horizontal compression: true "
            "(the default) shares the compression only between the lines of "
            "the same `text_height` in the label (one text size, one glyph "
            "density); false shares it across EVERY eligible line of the "
            "label, whatever their `text_height`, so one label engraves at one "
            "glyph density throughout. Cascades line -> label -> job "
            "(fallback true); explicit false is honored."
        ),
    )
    arc_preserve_compression: Optional[bool] = Field(
        default=None,
        description=(
            "Keep PLT-font glyphs arc-native through the non-uniform text "
            "transforms (horizontal compression, the cap-line clamp, the "
            "descender relief and the italic shear): each arc's ellipse image "
            "is refit with a short chain of circular AA arcs (bounded "
            "deviation, see `plt_optimizer/generate/arc_fit.py`) instead of "
            "polygonizing into line segments, so a compressed line engraves "
            "far faster. True (the default) preserves arcs; false restores the "
            "historical polygonized output. Cascades line -> label -> job "
            "(fallback true); explicit false is honored."
        ),
    )
    optimize_line_content: Optional[bool] = Field(
        default=None,
        description=(
            "Redistribute this line's words across the consecutive lines that "
            "also enable the option: whole words move between the enabled "
            "lines of the group (word order is never changed, only the line "
            "breaks) so the group's lines reach equal rendered width, "
            "minimizing the horizontal compression the label would otherwise "
            "need. Consecutive enabled lines form one independent group; a "
            "disabled line breaks the group. Runs as an export pre-pass "
            "before the cutter-reduction and shared-compression pre-passes. "
            "Cascades line -> label -> job (fallback false); explicit true is "
            "honored."
        ),
    )
    optimize_line_content_max_lines: Optional[ExprInt] = Field(
        default=None,
        ge=1,
        description=(
            "Ceiling N on how many consecutive lines an `optimize_line_content` "
            "group may use. This option can only ever ADD lines to a label; it "
            "never removes, blanks or collapses one. Unset reflows across the "
            "group's existing lines and adds none. When set, the reflow starts "
            "at the group's existing line count G and grows the group "
            "(inserting lines cloned from the group's typography) until its "
            "lines need no horizontal compression, M reaches N, or M reaches "
            "the group's word count. N <= G leaves the cap inert. Setting it "
            "on any one line of a group applies it to the whole group; two "
            "different values in one group are an error, and so is specifying "
            "it while `optimize_line_content` is not enabled. Cascades "
            "line -> label -> job (unset by default = no growth)."
        ),
    )
    enforce_cap_line: Optional[bool] = Field(
        default=None,
        description=(
            "Clamp alphanumeric characters to the capline: when true (the "
            "default), every ASCII alphanumeric `[0-9a-zA-Z]` glyph whose ink "
            "extends above the per-font cap height is downscaled top-down "
            "(a vertical downscale about the glyph's own bottom, X untouched "
            "-- the aspect ratio changes) so its top lands exactly on the "
            "capline. The enforcement is strictly pre-markup: it applies "
            "before the small-caps, bold, scale, italic and superscript/"
            "subscript transforms. Non-alphanumeric characters (punctuation, "
            "spaces, derived Unicode symbols) are never clamped. Cascades "
            "line -> label -> job (fallback true); explicit false is honored."
        ),
    )
    text_color: Optional[TextColor] = Field(
        default=None,
        description=(
            "Stroke-color layer tag splitting otherwise-identical text into "
            "separate toolpaths (labels and text lines only; rejected at the "
            "job level; never cascades). Full name or case-insensitive "
            "single-letter abbreviation (c, m, y, k, r, g, b, v, o, p, t); "
            "`none` is the implicit default and cannot be specified. The "
            "inline `<tc:color>...</tc>` markup applies the same split to the "
            "wrapped segment, overriding this field per character."
        ),
    )
    bullet_string: Optional[str] = Field(
        default=None,
        description=(
            "Character(s) used for each bullet of an itemize list. Cascades "
            "item -> itemize block -> label -> job (fallback '•' -- the "
            "derived bullet glyph, engraved by every PLT catalog font except "
            "the symbol fonts); an explicit empty string '' engraves no "
            "marker (an indent-only list). Settable on a list item to "
            "override one bullet."
        ),
    )
    counter_start_index: Optional[ExprInt] = Field(
        default=None,
        ge=1,
        description=(
            "Starting number for an enumerate list (the first item's "
            "counter). Cascades item -> enumerate block -> label -> job "
            "(fallback 1)."
        ),
    )
    counter_style: Optional[CounterStyle] = Field(
        default=None,
        description=(
            "Style of an enumerate list's counters: `decimal` (1, 2, 3), "
            "`lower-alpha` (a, b, ..., z, aa), `upper-alpha` (A, B, ...), "
            "`lower-roman` (i, ii, iii) or `upper-roman` (I, II, III). "
            "Cascades item -> enumerate block -> label -> job (fallback "
            "'decimal')."
        ),
    )
    counter_prefix: Optional[str] = Field(
        default=None,
        description=(
            "String prepended to each enumerate counter (e.g. 'Step ' for "
            "'Step 1', 'Step 2'). Cascades item -> enumerate block -> label "
            "-> job (fallback '' = no prefix)."
        ),
    )
    counter_suffix: Optional[str] = Field(
        default=None,
        description=(
            "String appended to each enumerate counter (e.g. '.' for '1.', "
            "')' for '1)'). Cascades item -> enumerate block -> label -> job "
            "(fallback '' = no suffix)."
        ),
    )
    list_marker_gap_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Air gap between a list item's marker (bullet or counter) and "
            "its text, as a unitless fraction of the line's rendered cap "
            "height, so it scales with the text size. The marker column is "
            "the widest marker of the list plus this gap, and every item's "
            "text (and every continuation line) starts at that column -- the "
            "hanging indent. Cascades item -> list block -> label -> job "
            "(fallback 0.5); explicit 0.0 is honored (marker flush against "
            "the text)."
        ),
    )

    @field_validator("text_color")
    @classmethod
    def _reject_explicit_none_color(cls, value: Optional[TextColor]) -> Optional[TextColor]:
        """Reject an explicitly specified `none` stroke color.

        `none` is the implicit default applied to every line that omits
        `text_color`; specifying it explicitly is always a user mistake
        (it requests no split while looking like a color), so it is
        rejected wherever the field is accepted.

        Args:
            value: The validated color, or `None` (unset).

        Returns:
            The validated color.

        Raises:
            ValueError: If the value is explicitly `none` / `n`.
        """
        if value is TextColor.NONE:
            raise ValueError(
                "text_color 'none' is the implicit default and cannot be "
                "specified explicitly; omit the field instead"
            )
        return value

    @field_validator("html_brackets")
    @classmethod
    def _validate_html_brackets(cls, value: Optional[str]) -> Optional[str]:
        """Validate the markup delimiter pair (shared rule with plates).

        Args:
            value: The configured bracket pair, or `None` (unset).

        Returns:
            The validated bracket pair.

        Raises:
            ValueError: If the length is odd, the halves are identical, a
                delimiter contains a newline, or a delimiter contains an
                alphanumeric character.
        """
        return _validate_html_brackets_value(value)

    @field_validator("kern_pos_string")
    @classmethod
    def _validate_kern_pos_string(cls, value: Optional[str]) -> Optional[str]:
        """Validate the manual-kern positive marker (shared rule with plates).

        Args:
            value: The configured marker string, or `None` (unset).

        Returns:
            The validated marker string.

        Raises:
            ValueError: If the value is empty, contains a newline, or has
                the shape of a default-bracket markup tag.
        """
        return _validate_kern_string_value(value, "kern_pos_string")

    @field_validator("kern_neg_string")
    @classmethod
    def _validate_kern_neg_string(cls, value: Optional[str]) -> Optional[str]:
        """Validate the manual-kern negative marker (shared rule with plates).

        Args:
            value: The configured marker string, or `None` (unset).

        Returns:
            The validated marker string.

        Raises:
            ValueError: If the value is empty, contains a newline, or has
                the shape of a default-bracket markup tag.
        """
        return _validate_kern_string_value(value, "kern_neg_string")

    @model_validator(mode="after")
    def _reject_equal_kern_strings(self) -> TextAttributes:
        """Reject identical positive and negative kern markers.

        Equal strings are ambiguous (the sign of the shift would depend on
        the strip's check order), so the pair must differ wherever both are
        set at the same cascade level. A cross-level collision (the job
        sets one, the label the other) resolves per-field; the strip's
        documented positive-first order decides the sign there.

        Returns:
            The validated model.

        Raises:
            ValueError: If both strings are set and equal.
        """
        if (
            self.kern_pos_string is not None
            and self.kern_neg_string is not None
            and self.kern_pos_string == self.kern_neg_string
        ):
            raise ValueError(
                "kern_pos_string and kern_neg_string must differ; both are "
                f"{self.kern_pos_string!r}"
            )
        return self

    @model_validator(mode="after")
    def _validate_list_marker_strings(self) -> TextAttributes:
        """Reject newline-carrying list marker strings.

        A list marker (the bullet, the counter prefix or the counter suffix)
        engraves on one line, so a newline in any of them is always a
        mistake. Checked at every cascade tier that accepts the fields (item,
        list block, label, job).

        Returns:
            The validated model.

        Raises:
            ValueError: If any of the three strings contains a newline.
        """
        for name in ("bullet_string", "counter_prefix", "counter_suffix"):
            value = getattr(self, name)
            if value is not None and ("\n" in value or "\r" in value):
                raise ValueError(f"{name} cannot contain a newline character")
        return self

    @field_validator("font")
    @classmethod
    def _canonicalize_font_name(cls, value: Optional[str]) -> Optional[str]:
        """Canonicalize a requested font name against the font registry.

        Applies to every model inheriting the `font` field (TextLine,
        LabelSpec, JobSpec). Matching is case-insensitive; the stored value
        becomes the canonical font name (catalog `font_name` key or TTF
        basename), so downstream consumers never re-match case.

        Args:
            value: The requested font name, or `None` (unset).

        Returns:
            The canonical font name, or `None` when unset.

        Raises:
            ValueError: If the name matches no known PLT or TrueType font
                (the message lists every valid name).
        """
        if value is None:
            return None
        return normalize_font_name(value)


class ToolpathOverflowPolicy(str, Enum):
    """How an imported `toolpath` item that overflows the label's margins fails.

    `warn` (the default) records the overflow on the job's warning stream and
    engraves the item as authored, leaving the call to the proof image: the
    check can only ever be conservative about artwork it does not model, and a
    shop that knows the art fits should not have its job aborted. `error` keeps
    the historic behaviour -- the job fails at resolve time. An item whose ink
    overflows the label's OUTLINE (not merely its margin box) fails the job
    under both policies: that engraves off the label.
    """

    WARN = "warn"
    ERROR = "error"


class LabelAttributes(TextAttributes):
    """Attributes that cascade down to labels.

    Extends TextAttributes with physical label dimensions and layout
    properties. These fields must NOT be inherited by TextLine because
    they describe the label container, not individual glyphs.
    """

    width: Optional[ExprFloat] = Field(
        default=None,
        gt=0.0,
        description="Label width in inches (must be > 0). Cascades label -> job; must be defined at one level.",
    )
    height: Optional[ExprFloat] = Field(
        default=None,
        gt=0.0,
        description="Label height in inches (must be > 0). Cascades label -> job; must be defined at one level.",
    )
    type: Optional[LabelShape] = Field(
        default=None,
        description=(
            "Label boundary shape: `rect` (default, historical) or `round` (ellipse with semi-axes `width/2` and `height/2`; a circle when width == height). Cascades label -> job; unset (null) falls back to `rect`."
            + PLATE_PARITY_TAIL
        ),
    )
    rounded_rectangle_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Corner rounding fraction in [0.0, 1.0] of the rectangular border "
            "(0.0 = sharp rectangle, the default). Corners are superellipse-"
            "quadrant patches with exponent 2/fraction, so curvature varies "
            "continuously along the boundary (no circular-fillet curvature "
            "jump). The rounding spans 'fraction' of the shorter edge: a 4x8 "
            "label at 0.5 rounds 2in (50%) of the 4in sides, starting 1in from "
            "each corner. At 1.0 with `rounded_rectangle_proportional` true (or "
            "on a square) the boundary is the exact ellipse/circle of "
            "type: round; on a non-square at 1.0 with proportional false the "
            "short edges fully round and the long edges keep straights. "
            "Cascades job -> plate -> label; unset (`null`) falls back to "
            "`job-config.json` then 0.0. Accepted on plates for schema parity "
            "only. Inert on type: round labels."
        ),
    )
    rounded_rectangle_proportional: Optional[bool] = Field(
        default=None,
        description=(
            "Whether `rounded_rectangle_fraction` applies proportionately to width and height (true: corner semi-axes `fraction*width/2` and `fraction*height/2`) or as one identical rounding distance on every side (false, the default: the shorter edge determines the rounding for all sides). Cascades job -> plate -> label; unset (`null`) falls back to `job-config.json` then `false`."
            + PLATE_PARITY_TAIL
        ),
    )
    margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Universal margin in inches (fallback for `h_margin` and `v_margin`); "
            "cascades label -> job (fallback 0.125)."
        ),
    )
    h_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Horizontal margin in inches (left and right edges); cascades "
            "label -> job; falls back to margin if unset."
        ),
    )
    v_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Vertical margin in inches (top and bottom edges); cascades "
            "label -> job; falls back to margin if unset."
        ),
    )
    hole_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Distance from hole edge to label edge in inches (label -> job, fallback 0.1875)."
        ),
    )
    holes: Optional[list[HoleSpec]] = Field(
        default=None,
        description=(
            "Drill holes; a label value replaces the job-level list entirely "
            "(an empty list suppresses holes). `corners`/`sides` expand to members."
        ),
    )
    material: Optional[str] = Field(
        default=None,
        description=(
            "Stock material name (free-form, e.g. 'wk' or 'wk(uv)'); cascades "
            "job -> label. Labels sharing a material pack together and a plate "
            "never mixes materials. Comparison trims whitespace and ignores "
            "case; unset (`null`) labels pack with the job-level material."
        ),
    )
    tool_options: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Engraver tool options (header commands) for this label; cascades "
            "job -> label. Keys are underscored header names (e.g. "
            "`cutting_velocity`) registered in job-config.json `tool_options`; "
            "each value is a scalar, which applies to both cutter classes, or a "
            "mapping of cutter class (`text` and/or `borders_holes`) to value, "
            "mirroring the config's dual `default`. Per option and class the "
            "priority is label -> plate -> job -> job-config `default` -> omit, "
            "and out-of-range values are clamped with a WARNING. Labels whose "
            "declared options differ pack onto separate plates -- the rule that "
            "keeps materials apart -- because a plate engraves with exactly one "
            "set of header commands."
        ),
    )
    order: Optional[ExprInt] = Field(
        default=None,
        description=(
            "Placement rank on the plate, honoured by the simple grid-fill "
            "modes ('columns-simple' / 'rows-simple') only: the lowest value "
            "is placed first (the head of the first plate) and the rest "
            "follow ascending, so a job decides which label sits at the head "
            "of the sheet and the reading/emission order of every label "
            "after it. Labels that omit it keep declaration order and place "
            "after every declared rank; equal ranks keep declaration order; "
            "all instances of a `count` / `replacement_text_file` label keep "
            "their own expansion order. Ignored on a job that bin packs "
            "('columns' / 'rows') -- that engine ranks layouts by used "
            "material, so the rank is dropped with a warning naming the labels "
            "and they place in declaration order -- and ignored for round "
            "labels, which place through the ellipse packer (adjacency). At "
            "the job level it is the "
            "single-label shorthand: accepted only when the job declares no "
            "`labels` list, where it ranks the one label the job produces "
            "(together with the other jobs of a jobset on a shared sheet); "
            "with a `labels` list it is rejected, because a rank belongs to "
            "each label, not to the job."
        ),
    )
    use_baseline_spacing: Optional[bool] = Field(
        default=None,
        description=(
            "Stack a label's text lines by baseline-to-baseline pitch (`text_height` + `line_spacing`) so descenders hang into the gap and every gap reads as one uniform visual spacing; false stacks by rendered ink box (historical). Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then true."
            + PLATE_PARITY_TAIL
        ),
    )
    v_center_by_content: Optional[bool] = Field(
        default=None,
        description=(
            "Center a label's text block by its rendered ink (`true`, historical -- the deepest descender is charged to the block, so lines with descenders ride high) or by its baseline-to-capline band (false, the default -- the visible text is optically centered and descenders hang into the bottom margin for the descending-character relief to handle). Band centering is active only when `auto_descending_character_adjustment` is enabled; with the relief off, ink centering is kept and this field is inert. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then `false`."
            + PLATE_PARITY_TAIL
        ),
    )
    auto_descending_character_adjustment: Optional[bool] = Field(
        default=None,
        description=(
            "Automatically downscale and raise a descending glyph that comes (close to) colliding with a glyph on the following line. Per-descending-character, triggered by a measured near-miss against the line below -- never a blanket adjustment. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then `true`."
            + PLATE_PARITY_TAIL
        ),
    )
    descending_character_v_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            "Maximum vertical downscale allowed for a triggering descending glyph in [0.2, 1.0] (1.0 = no downscaling, 0.5 = 50% downscaling), about the glyph's own baseline. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then 0.5."
            + PLATE_PARITY_TAIL
        ),
    )
    descending_character_raise: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Maximum vertical raise allowed for a triggering descending glyph as a fraction of its own descender depth in [0.0, 1.0] (0.0 = no raising, 1.0 = lift until the glyph's lowest point sits exactly at the baseline). Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then 0.7."
            + PLATE_PARITY_TAIL
        ),
    )
    descending_character_clearance: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Extra air demanded between the engraved stroke of a descending glyph and the engraved stroke of a glyph on the following line, as a unitless factor of the stroke floor (required gap = $floor * (1 + clearance)$), so it scales with the cutter width and reads the same at every text size. Cascades job -> plate -> label (never text lines); explicit 0.0 is honored (only true touching triggers); unset (`null`) falls back to `job-config.json` then 0.0."
            + PLATE_PARITY_TAIL
        ),
    )
    descending_character_reciprocal_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            "Maximum vertical downscale allowed for the would-be-colliding glyphs on the FOLLOWING line in [0.2, 1.0] (1.0 = no reciprocal downscaling, 0.5 = 50% downscaling). The lower glyphs are scaled top-down about their own lowest ink point, so their lowest point never moves; they share the relief with the descending glyph in proportion to the same ramp driving its downscale/raise. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then 0.5."
            + PLATE_PARITY_TAIL
        ),
    )
    adjust_h_center_for_single_side_hole: Optional[bool] = Field(
        default=None,
        description=(
            "Permission to apply horizontal shift for asymmetric `left`/`right` drill holes. When enabled (true), text is horizontally shifted to center between `left` and `right` holes: shift = (left_diameter - right_diameter) / 2. Only applied to center-aligned text; `left`/`right` alignment ignores the shift. Vertical shifts (for `top`/`bottom` holes) are always applied and are not gated by this field. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then `false`."
            + PLATE_PARITY_TAIL
        ),
    )
    hole_adjust_for_cutter: Optional[bool] = Field(
        default=None,
        description=(
            "Shrink the emitted drill-hole circle by the boundary/hole cutter diameter (the cutter radius on each side of the hole's path) so the engraved hole measures the specified diameter: a 0.1in hole cut by a 0.015in cutter emits a 0.085in circle. The hole centre is untouched (placed from the specified diameter); a hole at or below the cutter diameter clamps to the smallest emittable circle with a WARNING. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then `true`."
            + PLATE_PARITY_TAIL
        ),
    )
    balanced_centering: Optional[bool] = Field(
        default=None,
        description=(
            "Gap-balanced vertical centering for a label with a lone `top` (or lone `bottom`) drill hole. The hole-aware shift centers the text between the lone hole and the OPPOSITE vertical margin, which leaves the block about a quarter of a hole diameter off true center; this rule equalizes the two gaps instead -- the top text line's gap to the lone hole equals the bottom text line's gap to the opposite label BORDER (the engraved outline). Both distances are measured ink to ink: from the strokes the plotter actually cuts to the hole's engraved circle and to the border's engraved outline, so a round border or a line narrower than the block reads true. (A swept bounding box reads the block's corners instead, which on a round label reach into empty space past the ink and leave the text visibly off center -- the reason this rule measures ink.) Only the axis holes (`top`/`bottom`) count, so corner holes never trigger it, and a label with holes on both sides keeps the plain centering. Inert when there is no border ink to measure against, when the block cannot be balanced inside its band, and when the equal-gaps point would put less than the collision threshold between the text and the hole. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then `false`."
            + PLATE_PARITY_TAIL
        ),
    )
    balanced_centering_hole_text_mode: Optional[BalancedCenteringHoleTextMode] = Field(
        default=None,
        description=(
            "How gap-balanced centering measures the hole-text distance (the hole-side gap `A`). `closest_ink` (the legacy metric) is the true stroke-to-circle minimum: the distance from the closest ink of any character in the hole-side line to the lone hole's engraved edge, so the glyph that reaches furthest toward the hole decides the gap. `top_line` is the vertical face-to-face gap: from the hole's engraved edge to the facing edge of the text box -- `(hole_center_y - hole_radius) - (top line's y_max)` for a lone top hole, mirrored for a lone bottom hole -- which ignores which glyph happens to be tallest. The border-side gap is ink-to-ink under both values. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then `top_line`."
            + PLATE_PARITY_TAIL
        ),
    )
    balanced_centering_hole_border_factor: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Where gap-balanced centering lands the text block in the span between the lone hole and the opposite border, as a factor `f` in [0.0, 1.0] charged to the border side: the solve equalizes `f * A = (1 - f) * B`, where `A` is the hole-text gap (see `balanced_centering_hole_text_mode`) and `B` the text-border gap. 0.5 (the default) puts the block at equal gaps, 0.0 pushes it against the border (the text's border-side ink touches the border ink) and 1.0 against the hole. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then 0.5."
            + PLATE_PARITY_TAIL
        ),
    )
    align_margin_adjust_global: Optional[bool] = Field(
        default=None,
        description=(
            "Share the collision-avoidance edge-margin increase across the text lines of one label: when a `left`/`right`-aligned line has to slide off its anchored margin to clear a drill hole, every other line of the label sharing that exact `text_h_alignment` matches the increased margin, so the group's anchored edges stay flush. When the avoidance switches a colliding line to `center`, the unswitched same-alignment lines are additionally flushed onto the switched lines' final anchored edge. Flushness is a guarantee: a shared slide that pushes a line's far end past the content area is absorbed by horizontal compression, and a line whose `max_h_compress` budget cannot absorb it fails the job. False (the default) moves only the colliding line. Only the automatic collision-avoidance slide is shared - declared margins are never touched. Setting the option at the job level enables it for every label; sharing is always per-label. Cascades label -> job (fallback false); explicit true is honored."
            + PLATE_PARITY_TAIL
        ),
    )
    relief_engraving: Optional[bool] = Field(
        default=None,
        description=(
            "Engrave the label in relief: instead of cutting the text strokes as grooves, the material AROUND the engraved stroke silhouette is rastered away so the text survives as a raised island of the exact stroke width normal engraving would cut. The `cutter_buffer_text` kerf buffer is neglected for relief engraving under all circumstances: the islands are the ink swept by the PHYSICAL text cutters, so a shop buffer never inflates them past the engraved marks. The normal text strokes are not emitted; drill holes are ignored (filled over). The passes use the relief cutter set selected automatically from `relief_engraving_quality` (largest admissible tool first, progressively finer tools for the corners and interior holes it cannot reach) or the explicit `relief_engraving_cutters` list when given. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then false."
            + PLATE_PARITY_TAIL
        ),
    )
    relief_engraving_quality: Optional[Literal["coarse", "medium", "fine"]] = Field(
        default=None,
        description=(
            "Relief engraving detail preset: the maximum number of cutters a relief pass ladder may use - `coarse` 1 (the largest cutter that engraves every region of the label without skipping a text interior hole), `medium` 2 (the largest inventory cutter for the open background, the finest tool for counters and corners: a time saver over `coarse`), `fine` 3 (largest background cutter, an intermediate cutter that fits at least one full raster stroke inside every interior text hole, and the finest tool in inventory). Selection collapses gracefully when the inventory or the artwork admits fewer cutters. Inert when `relief_engraving_cutters` is specified. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then medium."
            + PLATE_PARITY_TAIL
        ),
    )
    relief_engraving_cutters: Optional[list[Annotated[ExprFloat, Field(gt=0.0)]]] = Field(
        default=None,
        description=(
            "Explicit relief cutter ladder in inches, largest first (e.g. `[0.06, 0.005]`). Each value is used as the exact engraved width of one relief pass: the list completely bypasses `tools.json` (no inventory snap, no `cutter_buffer_text`), so a job reproduces a reference toolpath regardless of the shop inventory. Inert overrides `relief_engraving_quality`. Each diameter must be > 0; a value that cannot fit anywhere is a no-op pass. Cascades job -> plate -> label (never text lines); a lower tier's list replaces the inherited one entirely; unset (`null`) selects the automatic preset behavior."
            + PLATE_PARITY_TAIL
        ),
    )
    relief_engraving_preserve_border: Optional[bool] = Field(
        default=None,
        description=(
            "With `relief_engraving` enabled: false (the default, the EngraveLab reference behavior) raster-fills the whole label, edge to edge, and the coarsest relief cutter engraves the border outline inset by its own radius (the plate-cut border in the borders/holes file is unchanged). true keeps the label border as a raised ridge: the border band (the boundary/hole cutter's engraved width, offset by the coarsest relief cutter radius) is excluded from the engrave region. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then false."
            + PLATE_PARITY_TAIL
        ),
    )
    relief_engraving_stroke_overlap_percent: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        lt=100.0,
        description=(
            "With `relief_engraving` enabled: percent overlap between adjacent relief raster rows. The row pitch is `cutter_diameter * (1 - overlap/100)`: 60.0 (the EngraveLab reference grid) gives a 0.4d pitch - a 0.036in overlap for a 0.06in cutter, 0.003in for a 0.005in cutter. Higher values engrave denser (more rows, more travel); 0.0 leaves rows merely touching. Cascades job -> plate -> label (never text lines); unset (`null`) falls back to `job-config.json` then 60.0."
            + PLATE_PARITY_TAIL
        ),
    )
    toolpath_overflow_policy: Optional[ToolpathOverflowPolicy] = Field(
        default=None,
        description=(
            "How a `toolpath` content item that overflows the label's content "
            "area (the label inside its margins) fails: `warn` records the "
            "overflow on the job's warnings and engraves the item as authored, "
            "so the proof image decides; `error` aborts the job at resolve time. "
            "An item whose ink overflows the label's OUTLINE fails under both "
            "policies. Cascades job -> plate -> label; unset (`null`) falls back "
            "to `job-config.json` then `warn`. See `toolpath`."
        ),
    )
    borders_holes_output: Optional[BordersHolesOutput] = Field(
        default=None,
        description=(
            "How this label's border and drill-hole strokes are written to the "
            "per-cutter PLT files of the boundary/hole cutter: `combined` writes "
            "one `*_bh_*` file with both layers engraved in one run; `separate` "
            "writes a borders-only `*_b_*` file and a holes-only `*_h_*` file "
            "carrying the same tool options, so the cutter is run twice; "
            "`borders_only` writes the borders file and does not write the "
            "label's drill holes; `holes_only` writes the holes file and does not "
            "write the label's borders. A layer that is not written logs a "
            "warning. Cascades label -> job (never text lines); unset (`null`) "
            "falls back to `job-config.json` then `combined`. Packing, clearances "
            "and the plate's proof image always account for BOTH layers, so the "
            "mode changes the files only. See `hole_text_collision_distance`."
        ),
    )

    @field_validator("material")
    @classmethod
    def _normalize_material(cls, value: Optional[str]) -> Optional[str]:
        """Normalize the cascading `material` field.

        Args:
            value: The declared material name, or `None` (unset).

        Returns:
            The trimmed material name, or `None` when unset.

        Raises:
            ValueError: If the value is whitespace-only.
        """
        return normalize_material(value)

    @field_validator("tool_options", mode="before")
    @classmethod
    def _validate_tool_options(cls, value: Any) -> Any:
        """Validate the cascading `tool_options` field shape.

        Args:
            value: The declared mapping, or `None` (unset).

        Returns:
            The mapping unchanged; range clamping happens at resolution.

        Raises:
            ValueError: A value is neither a scalar nor a cutter-class mapping,
                or a cutter-class mapping names an unknown class.
        """
        return validate_tool_options_shape(value, source="tool_options")

    @field_validator("holes", mode="after")
    @classmethod
    def _expand_hole_location_groups(
        cls, value: Optional[list[HoleSpec]]
    ) -> Optional[list[HoleSpec]]:
        """Expand group hole locations (`corners` / `sides`) into members.

        Applies to every model inheriting the `holes` field (LabelSpec,
        JobSpec). Group entries are replaced in place by their atomic
        member holes; atomic entries pass through unchanged, so drill
        geometry and ordering semantics for existing specs are untouched.

        Args:
            value: The validated hole list, or `None` (unset).

        Returns:
            The expanded hole list (or `None` / empty list unchanged).
        """
        if not value:
            return value
        return [hole for spec in value for hole in spec.expand()]


class TextLine(TextAttributes):
    """A single line of text content within a label."""

    text: str = Field(description="The text string to render (non-empty).")
    placeholder: bool = Field(
        default=False,
        description=(
            "Mark this line for selective replacement. When True, the line's "
            "text is replaced by the corresponding replacement-file item; its "
            "other attributes are preserved. Non-placeholder lines copy verbatim "
            "to every instance. Requires the parent label to declare "
            "`replacement_text_file`."
        ),
    )
    new_line: bool = Field(
        default=False,
        description=(
            "Force this line to begin on its own line. When `True`, the line "
            "starts a new `optimize_line_content` reflow group: the lines that "
            "follow it reflow with it rather than with the lines above it, so "
            "the group's words fill the lines from this one downward. The "
            "flag has no effect unless this line also enables "
            "`optimize_line_content`. Line-level only: it is not inherited from "
            "the label or the job, and `job-config.json` has no counterpart."
        ),
    )
    tool_options: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Engraver header commands for THIS LINE's strokes, e.g. "
            "`{cutting_velocity: 0.8}` or the equivalent "
            "`{cutting_velocity: {text: 0.8}}`. Cascade: the line overrides "
            "the label, the plate, the job, then the `job-config.json` default "
            "of the same option, and the option's `min`/`max` range clamps an "
            "out-of-range value with a warning. A line's strokes always "
            "engrave on a text pen, so the per-cutter-class form may name only "
            "`text`; `borders_holes` is rejected (borders and holes are set at "
            "the label, plate, or job level). Strokes whose resolved commands "
            "differ from the rest of their cutter's text engrave on their own "
            "pen and export to their own PLT file (`25_txt.plt`, `25_txt_2.plt`) "
            "so the operator can run that file with the slower setup. Layout is "
            "unaffected: the option changes no cutter and no glyph size, and "
            "labels with different line options may share a plate."
        ),
    )

    @field_validator("tool_options", mode="before")
    @classmethod
    def _validate_tool_options(cls, value: Any) -> Any:
        """Validate the shape of a line's ``tool_options`` block.

        Args:
            value: The raw declared mapping.

        Returns:
            The validated mapping, unchanged.

        Raises:
            ValueError: A key is not a configured option, a value is not a
                scalar, or the mapping names `borders_holes`, which a line
                cannot reach.
        """
        return validate_tool_options_shape(
            value,
            source="content line tool_options",
            classes=(TEXT_CLASS,),
        )


class ListAttributes(TextAttributes):
    """Shared fields of a bullet/enumerated list block.

    Extends the cascading text attributes with the list's items. The
    list-level marker settings (`bullet_string`, the counter fields and
    `list_marker_gap_fraction`) are inherited from :class:`TextAttributes`
    and cascade item -> list block -> label -> job -> job-config.json, so a
    block declares them exactly where a label would.
    """

    items: list[TextLine] = Field(
        ...,
        min_length=1,
        description=(
            "The list's text items. Each item is a text line carrying the "
            "list block's attributes (cascading item -> block -> label -> "
            "job); at least one item is required."
        ),
    )


class ItemizeBlock(ListAttributes):
    """A bullet list nested inside a label's `content` list.

    Every item engraves with the resolved `bullet_string` as its marker
    (default `"•"`), placed in one flush marker column shared by the whole
    list; the item's text (and every continuation line it grows to) starts at
    the hanging-indent column right of the markers.
    """


class EnumerateBlock(ListAttributes):
    """An enumerated list nested inside a label's `content` list.

    Every item's marker is the computed counter
    (`counter_prefix + format_counter(start_index + k, counter_style) +
    counter_suffix`) for the item's zero-based position `k` in the block.
    The counter is always computed -- an item's own `bullet_string` has no
    effect here.
    """


#: Fields a `toolpath` entry rejects: every knob that shapes a rendered text
#: run (font, markup variants, kerning, decoration, the bold ladder,
#: horizontal compression, the cutter-downsize walk, word reflow, the list
#: marker contract) plus the substitution `placeholder` flag. An imported
#: toolpath is geometry at an authored size: none of these can act on it, so
#: declaring one is an authoring mistake the spec should name rather than
#: silently ignore. Fields that act on ink rather than glyphs (`line_spacing`,
#: `text_h_alignment`, `cutter_size`, `cutter_buffer_text`, `text_color`, the
#: hole/collision clearances) stay allowed, as does `text_height`, which
#: selects the cutter the item engraves with when no `cutter_size` is declared.
#: Every name here must be a real :class:`ContentEntry` field.
_TOOLPATH_INCOMPATIBLE_FIELDS: tuple[str, ...] = (
    # Font, markup variants and metrics.
    "font",
    "italic_angle",
    "character_spacing",
    "html_brackets",
    "kern_pos_string",
    "kern_neg_string",
    "kern_width_fraction",
    "kerning_min_gap_fraction",
    "kerning_penetration_scale",
    "kerning_recession_scale",
    "kerning_window_fraction",
    "kerning_metric",
    "min_glyph_width_fraction",
    "fallback_advance_fraction",
    "sc_scale",
    "supersubscript_downscale",
    "space_width_fraction",
    "underline_offset_fraction",
    "underline_break_clearance_fraction",
    "underline_break_spaces",
    "strikethrough_offset_fraction",
    "strikethrough_break_spaces",
    "target_boldness_factor",
    "bold_boldness_multiplier",
    "multistroke_overlap_ratio",
    "enforce_cap_line",
    "v_center_chars",
    # Horizontal compression.
    "max_h_compress",
    "arc_preserve_compression",
    "h_compress_global",
    "h_compress_global_same_height_only",
    # The cutter-downsize walk.
    "cutter_downsize",
    "cutter_downsize_global",
    "cutter_downsize_global_job_wide",
    "max_cutter_downsizes",
    # Word reflow and line breaking.
    "min_line_spacing",
    "optimize_line_content",
    "optimize_line_content_max_lines",
    "new_line",
    # Substitution (a toolpath carries no text to substitute).
    "placeholder",
    # The list-block marker contract (a toolpath entry is not a list block).
    "bullet_string",
    "counter_prefix",
    "counter_start_index",
    "counter_style",
    "counter_suffix",
    "list_marker_gap_fraction",
)


class ContentEntry(TextLine):
    """One entry of a label's `content` list: a text line, a list block, or a
    toolpath.

    A plain entry carries `text` (the historical :class:`TextLine` shape,
    so every existing spec validates unchanged). A list entry carries exactly
    one of `itemize` / `enumerate`, nesting the list block's fields and items.
    A toolpath entry carries `toolpath`, the path of a PLT file whose geometry
    engraves as this item (see :mod:`plt_optimizer.generate.toolpath`). The four
    slots are mutually exclusive.
    """

    text: Optional[str] = Field(  # type: ignore[assignment]
        default=None,
        description=(
            "The text string to render. Required on a plain content entry; "
            "must be omitted on a list entry (which carries itemize or "
            "enumerate instead)."
        ),
    )
    itemize: Optional[ItemizeBlock] = Field(
        default=None,
        description=(
            "Bullet-list block: every item engraves with the resolved "
            "`bullet_string` marker in one shared marker column. Mutually "
            "exclusive with text, enumerate and toolpath."
        ),
    )
    enumerate: Optional[EnumerateBlock] = Field(
        default=None,
        description=(
            "Enumerated-list block: every item's marker is the computed "
            "counter (prefix + style + suffix). Mutually exclusive with "
            "text, itemize and toolpath."
        ),
    )
    toolpath: Optional[str] = Field(
        default=None,
        description=(
            "Path to a PLT/HPGL file whose geometry engraves as this content "
            "item (e.g. `art/logo.plt`), for artwork that is authored rather "
            "than typed. A relative path resolves against the job "
            "specification's directory first, then the current working "
            "directory (a jobset folder resolves each member against that "
            "member's own file, and separators authored on Windows — `art\\logo.plt` "
            "— are accepted). Mutually exclusive with `text`, `itemize` and "
            "`enumerate`. The file is read at its device scale (1016 plotter "
            "units per inch) in the device frame (`+y` downward, the "
            "convention of the files this pipeline engraves), mirrored "
            "upright, and stacked on its own line below the item above it, "
            "aligned by `text_h_alignment`. Its native arcs are preserved and "
            "its size is never compressed: it engraves with the label's text "
            "cutter unless `cutter_size` is declared, `scale`/`rotation` and "
            "`translate_x`/`translate_y` are the only size/pose knobs, an item "
            "larger than the label's "
            "content area is checked at resolve time and, per "
            "`toolpath_overflow_policy`, warns (the default) or fails the job; "
            "ink that overflows the label's outline always fails the job, and "
            "relief-engraved labels reject "
            "`toolpath` items. Every pen of the source file merges into this "
            "item's single cutter/color layer."
        ),
    )
    scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.01,
        description=(
            "Uniform size multiplier of a `toolpath` item: `1.0` (the default "
            "when unset) engraves the file at its natural size, `0.5` halves "
            "it, `2.0` doubles it. Accepted on a `toolpath` item only -- text "
            "lines are sized by `text_height`, never by this field. Must be "
            "at least 0.01."
        ),
    )
    rotation: Optional[ExprFloat] = Field(
        default=None,
        gt=-360.0,
        lt=360.0,
        description=(
            "Rotation of a `toolpath` item in degrees, clockwise positive as "
            "viewed, about the geometry's bounding-box center; the default "
            "when unset is `0.0` (no rotation) and the value must lie inside "
            "`(-360.0, 360.0)`. Accepted on a `toolpath` item only. The "
            "ROTATED bounding box is what stacks on the line and what the "
            "label's content area must contain, so turning a wide logo 90 "
            "degrees makes it a tall item."
        ),
    )
    translate_x: Optional[ExprFloat] = Field(
        default=None,
        description=(
            "Horizontal offset of a `toolpath` item in inches: positive moves "
            "the engraved ink RIGHT, negative LEFT, the default when unset "
            "being `0.0` (no offset). Accepted on a `toolpath` item only. "
            "Applied AFTER `scale` and `rotation`, in the LABEL's axes (a "
            "rotated item still shifts right, not along its own axis), on top "
            "of the position `text_h_alignment` gives it. The magnitude must "
            "not exceed the job's largest plate dimension (the bound of a "
            "physical sheet); the shifted ink is what the fit gate measures "
            "and what the next line is spaced from."
        ),
    )
    translate_y: Optional[ExprFloat] = Field(
        default=None,
        description=(
            "Vertical offset of a `toolpath` item in inches: positive moves "
            "the engraved ink DOWN the label, negative UP, the default when "
            "unset being `0.0` (no offset). Accepted on a `toolpath` item "
            "only. Applied AFTER `scale` and `rotation`, in the LABEL's axes, "
            "from the baseline the item is stacked on -- the item still owns "
            "its own line, so a downward offset spends room in the gap BELOW "
            "it and the next line is pushed down to keep the requested "
            "`line_spacing`. The magnitude must not exceed the job's largest "
            "plate dimension."
        ),
    )
    optimize_toolpath: Optional[bool] = Field(
        default=None,
        description=(
            "Run the full stroke-level optimization pre-pass on a `toolpath` "
            "item: every stroke of the imported file becomes one routing node "
            "(no chunking), the strokes are re-ordered and re-oriented to "
            "shorten the rapid travel between them, and tip-to-tail junctions "
            "are stitched into one continuous cut. The default when unset is "
            "`true`; set it to `false` to engrave the file's own stroke order "
            "verbatim — the escape hatch for artwork whose order is authored "
            "on purpose. Accepted on a `toolpath` item only. It reorders and "
            "reverses strokes and removes redundant pen-ups; it never breaks, "
            "fractures, merges overlapping ink, or moves a point, so the "
            "item's bounding box (and therefore its placement) is unchanged. "
            "The run log and `generation_report/report.json` report the rapid "
            "travel before and after."
        ),
    )

    @field_validator("toolpath")
    @classmethod
    def _normalize_toolpath(cls, value: Optional[str]) -> Optional[str]:
        """Trim the authored `toolpath` path and reject a blank one.

        Args:
            value: The authored path, or `None` (unset).

        Returns:
            The trimmed path, or `None` when unset.

        Raises:
            ValueError: If the value is whitespace-only.
        """
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("'toolpath' cannot be empty or whitespace-only")
        return trimmed

    @model_validator(mode="after")
    def _validate_exactly_one_form(self) -> ContentEntry:
        """Require exactly one of `text` / `itemize` / `enumerate` / `toolpath`.

        Raises:
            ValueError: If none of the four is set, or more than one is.

        Returns:
            Self for method chaining.
        """
        forms = sum(
            1
            for present in (
                self.text is not None,
                self.itemize is not None,
                self.enumerate is not None,
                self.toolpath is not None,
            )
            if present
        )
        if forms != 1:
            raise ValueError(
                "content entry must define exactly one of 'text', 'itemize', "
                f"'enumerate' or 'toolpath' ({forms} found)"
            )
        block = self.itemize if self.itemize is not None else self.enumerate
        if block is not None:
            bad = [item.text for item in block.items if item.placeholder]
            if bad:
                raise ValueError(
                    "content entry with 'placeholder: true' is only valid on a "
                    f"plain text line, not inside a list ({len(bad)} item(s)); "
                    "a list's items are authored in the spec, never substituted"
                )
        return self

    @model_validator(mode="after")
    def _validate_toolpath_item_fields(self) -> ContentEntry:
        """Gate the `toolpath`-only knobs and the text-only knobs on each form.

        A field counts as declared when it is set to anything other than
        `None`/`False` (the schema's own defaults), so an entry that merely
        inherits a field is never rejected. The list blocks gate
        `scale`/`rotation` on their own models, which mirror the text fields
        for the marker run and have no toolpath counterpart.

        Raises:
            ValueError: If `scale`/`rotation`/`translate_x`/`translate_y`/
                `optimize_toolpath` are declared on an entry that is not a
                toolpath, or if a toolpath entry declares a field that can
                only shape a rendered text run.

        Returns:
            Self for method chaining.
        """
        if self.toolpath is None:
            knobs = [
                name
                for name in (
                    "scale",
                    "rotation",
                    "translate_x",
                    "translate_y",
                    "optimize_toolpath",
                )
                if getattr(self, name) is not None
            ]
            if knobs:
                raise ValueError(
                    "'scale', 'rotation', 'translate_x', 'translate_y' and "
                    "'optimize_toolpath' apply to a 'toolpath' content item only "
                    f"(declared on {'a list block' if self._is_list_entry() else 'a text'} "
                    f"item: {', '.join(knobs)})"
                )
            return self
        incompatible = [
            name
            for name in _TOOLPATH_INCOMPATIBLE_FIELDS
            if getattr(self, name, None) not in (None, False)
        ]
        if incompatible:
            raise ValueError(
                "a 'toolpath' content item imports geometry and cannot declare "
                "fields that shape a rendered text run: " + ", ".join(sorted(incompatible))
            )
        return self

    def _is_list_entry(self) -> bool:
        """Return `True` when this entry is a list block (`itemize`/`enumerate`)."""
        return self.itemize is not None or self.enumerate is not None


def _coerce_content_entries(value: Any) -> Any:
    """Coerce plain :class:`TextLine` content entries to :class:`ContentEntry`.

    `content` accepts the historical bare :class:`TextLine` objects (and
    their dicts) everywhere it accepted them: a direct API caller building
    `LabelSpec(content=[TextLine(text=...)])` never sees the new entry
    model. A value that is already a `ContentEntry` (or a dict carrying a
    list block) passes through for normal validation.

    Args:
        value: The raw `content` value (list, or anything else).

    Returns:
        The value with every bare `TextLine` replaced by an equivalent
        `ContentEntry`.
    """
    if not isinstance(value, list):
        return value
    coerced: list[Any] = []
    for entry in value:
        if isinstance(entry, TextLine) and not isinstance(entry, ContentEntry):
            coerced.append(ContentEntry.model_validate(entry.model_dump()))
        else:
            coerced.append(entry)
    return coerced


def _validate_replacement_delimiter_value(v: Optional[str]) -> Optional[str]:
    """Validate a replacement-text delimiter (shared by all levels).

    Args:
        v: The configured delimiter, or None (unset).

    Returns:
        The validated delimiter.

    Raises:
        ValueError: If the delimiter is not exactly one character, is a
            newline, or is alphanumeric.
    """
    if v is None:
        return v
    if len(v) != 1:
        raise ValueError("replacement_text_delimiter must be a single character")
    if v in ("\n", "\r"):
        raise ValueError("replacement_text_delimiter cannot be a newline character")
    if v.isalnum():
        raise ValueError(
            "replacement_text_delimiter must be a single special or whitespace character"
        )
    return v


def _validate_replacement_comment_value(v: Optional[str]) -> Optional[str]:
    """Validate a replacement-text comment string (shared by all levels).

    Any string is a legal marker (`"#"` and `"# "` are the idiomatic
    choices, and multi-character forms like `"## "` work), and the empty
    string is meaningful: it **disables** comment handling, so every
    non-blank line -- including one that starts with `#` -- is raw data
    (whitespace-only/empty lines are still dropped). Only newlines are
    rejected, since a marker can never occur inside a single file line.

    Args:
        v: The configured comment string, or None (unset = inherit).

    Returns:
        The validated comment string.

    Raises:
        ValueError: If the marker contains a newline character.
    """
    if v is None:
        return v
    if "\n" in v or "\r" in v:
        raise ValueError("replacement_text_file_comment_string cannot contain a newline character")
    return v


class LabelSpec(LabelAttributes):
    """Specification for a label to be generated.

    Inherits styling fields (`text_height`, `character_spacing`,
    `line_spacing`, `width`, `height`, `margin`, `holes`) from `LabelAttributes`.
    `width` and `height` must be defined either on this label or at
    the job level; they are no longer auto-sized from rendered content.

    A label may be defined in one of two ways:
    1. Statically, with a `content` list (and optional `count`).
    2. As a template driven by an EngraveLab/Vision Pro-style replacement
       text file (`replacement_text_file`). Each line of the file
       produces one label instance; delimited items within a line replace
       the template's text lines. In this mode `count` must not be set
       (the file's line count determines it) and `content` is optional:
       when omitted, every instance's lines inherit the label-level text
       attributes; when present, its `text` values act as placeholders
       declaring the per-line attributes (text height, alignment, etc.).
    """

    id: str = Field(description="Unique identifier for this label specification.")
    count: ExprInt = Field(
        ge=1, default=1, description="Number of instances to produce (must be >= 1)."
    )
    content: Optional[list[ContentEntry]] = Field(
        default=None,
        description=(
            "Content entries to render: plain text lines and nested "
            "`itemize`/`enumerate` list blocks. Required unless "
            "`replacement_text_file` is provided."
        ),
    )
    replacement_text_file: Optional[str] = Field(
        default=None,
        description=(
            "Path to an EngraveLab/Vision Pro-style `replacement_text_file`. "
            "Each line produces one label instance. Mutually exclusive with `count`."
        ),
    )
    replacement_text_delimiter: Optional[str] = Field(
        default=None,
        description=_DELIMITER_CORE,
    )
    replacement_text_file_comment_string: Optional[str] = Field(
        default=None,
        description=_COMMENT_HEAD + "Unset inherits the plate/job cascade (fallback '# '; "
        "job-config.json supplies the shop default)"
        + _COMMENT_TAIL
        + "Requires `replacement_text_file`.",
    )
    replacement_text_file_allow_blank_lines: Optional[bool] = Field(
        default=None,
        description=_BLANK_LINES_CORE
        + "Cascades label -> job; unset (`null`) falls back to `job-config.json` "
        "then `true`. Requires `replacement_text_file`.",
    )
    plate_id: Optional[str] = Field(
        default=None,
        description=(
            "Id of the plate this label is pinned to (packs exclusively "
            "onto that plate). Set by plate-level replacement expansion."
        ),
    )
    order: Optional[ExprInt] = Field(
        default=None,
        description=(
            "Placement rank of this label on the plate (see the job-level "
            "`order` for the full contract): honoured by the simple "
            "grid-fill modes ('columns-simple' / 'rows-simple') only, lowest "
            "value first, unset labels keeping declaration order after every "
            "declared rank, equal ranks keeping declaration order, and a "
            "label's own `count` / `replacement_text_file` instances staying "
            "together. Ignored on a job that bin packs ('columns' / 'rows'), "
            "which ranks layouts by used material and discards a declared "
            "sequence (the rank is dropped with a warning), and ignored for "
            "round labels, which place through the ellipse packer."
        ),
    )

    @field_validator("replacement_text_delimiter")
    @classmethod
    def _validate_replacement_delimiter(cls, v: Optional[str]) -> Optional[str]:
        """Validate the delimiter (shared rule with job/plate-level fields).

        Args:
            v: The configured delimiter, or None (unset).

        Returns:
            The validated delimiter.

        Raises:
            ValueError: If the delimiter is not exactly one character, is a
                newline, or is alphanumeric.
        """
        return _validate_replacement_delimiter_value(v)

    @field_validator("replacement_text_file_comment_string")
    @classmethod
    def _validate_replacement_comment(cls, v: Optional[str]) -> Optional[str]:
        """Validate the comment string (shared rule with job/plate-level fields).

        Args:
            v: The configured comment string, or None (unset).

        Returns:
            The validated comment string.

        Raises:
            ValueError: If the marker contains a newline character.
        """
        return _validate_replacement_comment_value(v)

    @field_validator("content", mode="before")
    @classmethod
    def _coerce_content_entries(cls, value: Any) -> Any:
        """Accept bare TextLine entries as plain content entries.

        Args:
            value: The raw `content` value.

        Returns:
            The value with every bare :class:`TextLine` coerced to a
            :class:`ContentEntry`.
        """
        return _coerce_content_entries(value)

    @model_validator(mode="after")
    def _validate_content_or_replacement(self) -> LabelSpec:
        """Enforce the static-content vs replacement-template contract.

        Raises:
            ValueError: If both `count` and `replacement_text_file` are
                set, if neither `content` nor `replacement_text_file` is
                set, if `content` is an empty list, if
                `replacement_text_delimiter` is set without a file, or if
                `replacement_text_file_comment_string` is set without a file.

        Returns:
            Self for method chaining.
        """
        if self.replacement_text_file is not None and "count" in self.model_fields_set:
            raise ValueError(
                f"label '{self.id}': 'count' cannot be combined with "
                "'replacement_text_file' (the file's line count determines the count)"
            )
        if self.replacement_text_delimiter is not None and self.replacement_text_file is None:
            raise ValueError(
                f"label '{self.id}': 'replacement_text_delimiter' requires "
                "'replacement_text_file' to be set"
            )
        if (
            self.replacement_text_file_comment_string is not None
            and self.replacement_text_file is None
        ):
            raise ValueError(
                f"label '{self.id}': 'replacement_text_file_comment_string' requires "
                "'replacement_text_file' to be set"
            )
        if self.content is None and self.replacement_text_file is None:
            raise ValueError(
                f"label '{self.id}': must define either 'content' or 'replacement_text_file'"
            )
        if self.content is not None and len(self.content) == 0:
            raise ValueError("content must contain at least one TextLine")
        if self.replacement_text_file is not None and self.content is not None:
            blocks = [
                entry.itemize if entry.itemize is not None else entry.enumerate
                for entry in self.content
                if entry.itemize is not None or entry.enumerate is not None
            ]
            if blocks:
                raise ValueError(
                    f"label '{self.id}': a replacement-text template's content "
                    "must be plain text lines; itemize/enumerate list blocks "
                    "cannot be substituted (their items are authored in the "
                    "spec)"
                )
        if self.replacement_text_file is None and self.content is not None:
            bad = [line.text for line in self.content if line.text is not None and line.placeholder]
            if bad:
                raise ValueError(
                    f"label '{self.id}': content lines with 'placeholder: true' require "
                    "'replacement_text_file' to be set"
                )
        return self


class PlateSpec(BaseModel):
    """Specification for a plate (material sheet) to cut labels from."""

    # Root of the plate tier: unknown plate keys are typos, so forbid them.
    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="Unique identifier for this plate specification.")
    width: ExprFloat = Field(ge=0.0, description="Usable plate width in inches (must be >= 0).")
    height: ExprFloat = Field(ge=0.0, description="Usable plate height in inches (must be >= 0).")
    left_clearance: ExprFloat = Field(
        default=0.0,
        ge=0.0,
        description=(
            "Unused material width along the plate's left edge in inches "
            "(shifts the usable area rightward; must be >= 0)."
        ),
    )
    top_clearance: ExprFloat = Field(
        default=0.0,
        ge=0.0,
        description=(
            "Unused material height along the plate's top edge in inches "
            "(shifts the usable area downward; must be >= 0)."
        ),
    )
    h_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Horizontal margin in inches"),
    )
    v_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Vertical margin in inches"),
    )
    hole_margin: Optional[ExprFloat] = Field(
        default=None, ge=0.0, description="Hole margin in inches (must be >= 0)."
    )
    max_h_compress: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Maximum horizontal compression fraction in [0.0, 1.0].",
    )
    text_h_alignment: Optional[TextHAlignment] = Field(
        default=None,
        description=_parity("Horizontal text alignment"),
    )
    type: Optional[LabelShape] = Field(
        default=None,
        description=(
            _parity(
                "Label boundary shape 'rect'/'round'",
                note="label shape is resolved per label before packing",
            )
        ),
    )
    rounded_rectangle_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            _parity(
                "Corner rounding fraction in [0.0, 1.0]",
                note="the border is resolved per label before packing",
            )
        ),
    )
    rounded_rectangle_proportional: Optional[bool] = Field(
        default=None,
        description=(
            _parity(
                "Proportional corner rounding",
                note="the border is resolved per label before packing",
            )
        ),
    )
    font: Optional[str] = Field(
        default=None,
        description=(
            _parity("Font name") + " Accepted and canonicalized like the cascading font field."
        ),
    )
    min_hole_margin: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Minimum hole margin in inches"),
    )
    min_line_spacing: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity(
            "Minimum inter-line spacing in inches",
            note="collision avoidance resolves the floor label -> job",
        ),
    )
    cutter_buffer_text: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Text kerf buffer in inches",
                reason="text lines resolve their cutter before packing",
            )
        ),
    )
    cutter_buffer_routing: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Boundary/hole kerf buffer in inches",
                reason="hole geometry is a per-label property",
            )
        ),
    )
    space_width_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Space advance fraction"),
    )
    min_glyph_width_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity("Global minimum glyph advance width as a fraction of the rendered cap height")
        ),
    )
    kerning_window_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=_parity("Kerning window fraction as a fraction of the rendered text height"),
    )
    kerning_metric: Optional[KerningMetric] = Field(
        default=None,
        description=_parity(
            "Kerning distance metric (`flat` = rectilinear scan, `distance` = straight-line)"
        ),
    )
    kerning_penetration_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Kerning penetration multiplier applied to the detected penetration"),
    )
    kerning_recession_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Kerning recession multiplier applied to a negative (recessed) detected penetration"
            )
        ),
    )
    kerning_min_gap_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Extra kerning air added to every kerned pair advance as a fraction of the rendered cap height"
            )
        ),
    )
    fallback_advance_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Fallback advance multiplier on the bounding-box width for pairs without overlapping height"
            )
        ),
    )
    kern_pos_string: Optional[str] = Field(
        default=None,
        description=_parity("Manual-kern positive marker string"),
    )
    kern_neg_string: Optional[str] = Field(
        default=None,
        description=_parity("Manual-kern negative marker string"),
    )
    kern_width_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Manual-kern width as a fraction of the rendered cap height"),
    )
    sc_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            _parity("Small-caps downscale applied to ASCII lowercase a-z by a ' SC' font variant")
        ),
    )
    supersubscript_downscale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=_parity("Bare `<sup>`/`<sub>` markup run downscale"),
    )
    html_brackets: Optional[str] = Field(
        default=None,
        description=(
            _parity(
                "Inline-markup delimiter pair (even length; first half left, second half right)"
            )
        ),
    )
    italic_angle: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=45.0,
        description=_parity("Italic slant angle in degrees for `<i>` markup"),
    )
    underline_offset_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Underline (`<u>`) extra air below the baseline stroke as a fraction of the rendered cap height"
            )
        ),
    )
    underline_break_clearance_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Underline (`<u>`) extra air at each break as a fraction of the rendered cap height"
            )
        ),
    )
    underline_break_spaces: Optional[bool] = Field(
        default=None,
        description=_parity("Underline (`<u>`) break-at-spaces flag"),
    )
    strikethrough_offset_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity(
                "Strikethrough (`<s>`) height above the baseline as a fraction of the rendered cap height"
            )
        ),
    )
    strikethrough_break_spaces: Optional[bool] = Field(
        default=None,
        description=_parity("Strikethrough (`<s>`) break-at-spaces flag"),
    )
    v_center_chars: Optional[str] = Field(
        default=None,
        description=(
            _parity("Auto-vertical-centred character set", reason="labels render before packing")
        ),
    )
    cutter_size: Optional[ExprFloat] = Field(
        default=None,
        gt=0.0,
        description=_parity("Cutter diameter in inches overriding automatic selection"),
    )
    target_boldness_factor: Optional[ExprFloat] = Field(
        default=None,
        ge=0.05,
        le=0.30,
        description=(
            _parity("Multi-stroke target engraved stroke width as a fraction of text height")
        ),
    )
    multistroke_overlap_ratio: Optional[ExprFloat] = Field(
        default=None,
        ge=0.1,
        le=0.5,
        description=_parity("Multi-stroke minimum pass overlap ratio"),
    )
    bold_boldness_multiplier: Optional[ExprFloat] = Field(
        default=None,
        ge=1.0,
        le=4.0,
        description=_parity("Bold markup (`<b>`) boldness multiplier for multi-stroke fonts"),
    )
    cutter_downsize: Optional[bool] = Field(
        default=None,
        description=_parity("Compression-driven cutter reduction permission"),
    )
    max_cutter_downsizes: Optional[ExprInt] = Field(
        default=None,
        ge=0,
        description=_parity("Maximum number of cutter downsizing steps"),
    )
    cutter_downsize_global: Optional[bool] = Field(
        default=None,
        description=_parity("Per-label sharing of compression-driven cutter downsizes"),
    )
    cutter_downsize_global_job_wide: Optional[bool] = Field(
        default=None,
        description=_parity("Job-wide scope of the shared compression-driven cutter downsizes"),
    )
    h_compress_global: Optional[bool] = Field(
        default=None,
        description=_parity("Per-label sharing of horizontal compression"),
    )
    h_compress_global_same_height_only: Optional[bool] = Field(
        default=None,
        description=_parity("Grouping scope of the shared horizontal compression"),
    )
    arc_preserve_compression: Optional[bool] = Field(
        default=None,
        description=_parity("Arc-preserving non-uniform text transforms"),
    )
    optimize_line_content: Optional[bool] = Field(
        default=None,
        description=_parity("Word-level line-content reflow permission"),
    )
    optimize_line_content_max_lines: Optional[ExprInt] = Field(
        default=None,
        ge=1,
        description=_parity("Ceiling on the number of consecutive lines a reflow group may use"),
    )
    enforce_cap_line: Optional[bool] = Field(
        default=None,
        description=(
            _parity("Alphanumeric cap-line clamping", reason="labels render before packing")
        ),
    )
    hole_text_collision_distance: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("Minimum engraved-stroke air gap in inches"),
    )
    use_baseline_spacing: Optional[bool] = Field(
        default=None,
        description=(
            _parity("Baseline-to-baseline line spacing", reason="labels render before packing")
        ),
    )
    v_center_by_content: Optional[bool] = Field(
        default=None,
        description=(
            "Vertical centering mode: rendered ink (true) or baseline-to-"
            "capline band (false, the default). Schema parity; not applied at "
            "plate level -- labels render before packing."
        ),
    )
    auto_descending_character_adjustment: Optional[bool] = Field(
        default=None,
        description=(
            _parity(
                "Automatic descending-character relief permission",
                reason="labels render before packing",
            )
        ),
    )
    descending_character_v_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            _parity("Maximum vertical downscale for a triggering descending glyph in [0.2, 1.0]")
        ),
    )
    descending_character_raise: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            _parity(
                "Maximum raise for a triggering descending glyph as a fraction of its descender depth in [0.0, 1.0]"
            )
        ),
    )
    descending_character_clearance: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            _parity("Extra engraved-stroke air gap in inches for descending-character relief")
        ),
    )
    descending_character_reciprocal_scale: Optional[ExprFloat] = Field(
        default=None,
        ge=0.2,
        le=1.0,
        description=(
            _parity(
                "Maximum top-down downscale for the following line's colliding glyphs in [0.2, 1.0]"
            )
        ),
    )
    hole_adjust_for_cutter: Optional[bool] = Field(
        default=None,
        description=(
            _parity("Cutter-compensated drill-hole diameter", reason="labels render before packing")
        ),
    )
    balanced_centering: Optional[bool] = Field(
        default=None,
        description=(
            _parity(
                "Gap-balanced centering for a lone top/bottom drill hole (equal gaps to the hole and the opposite border)",
                reason="labels render before packing",
            )
        ),
    )
    balanced_centering_hole_text_mode: Optional[BalancedCenteringHoleTextMode] = Field(
        default=None,
        description=(
            _parity(
                "Hole-text gap metric for gap-balanced centering: `closest_ink` (stroke-to-circle minimum) or `top_line` (vertical box-face-to-hole-face)",
                reason="labels render before packing",
            )
        ),
    )
    balanced_centering_hole_border_factor: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            _parity(
                "Border-side factor `f` in [0.0, 1.0] of the gap-balanced centering solve `f * A = (1 - f) * B` (0.5 = equal gaps, 0.0 = against the border, 1.0 = against the hole)",
                reason="labels render before packing",
            )
        ),
    )
    align_margin_adjust_global: Optional[bool] = Field(
        default=None,
        description=(
            _parity(
                "Per-label sharing of the collision-avoidance edge-margin increase",
                reason="labels render before packing",
            )
        ),
    )
    bullet_string: Optional[str] = Field(
        default=None,
        description=_parity("Bullet-list marker string"),
    )
    counter_start_index: Optional[ExprInt] = Field(
        default=None,
        ge=1,
        description=_parity("Enumerated-list starting counter"),
    )
    counter_style: Optional[CounterStyle] = Field(
        default=None,
        description=_parity("Enumerated-list counter style"),
    )
    counter_prefix: Optional[str] = Field(
        default=None,
        description=_parity("Enumerated-list counter prefix"),
    )
    counter_suffix: Optional[str] = Field(
        default=None,
        description=_parity("Enumerated-list counter suffix"),
    )
    list_marker_gap_fraction: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=_parity("List marker-to-text gap as a fraction of cap height"),
    )
    layout: Optional[LayoutMode] = Field(
        default=None,
        description=(
            "Per-plate fill-order override (None = inherit the job layout). "
            "Simple modes ('columns-simple'/'rows-simple') grid-fill this "
            "plate without bin packing and never rotate labels."
        ),
    )
    packing_priority: Optional[List[PackingTerm]] = Field(
        default=None,
        description=(
            "Per-plate packing-ranking override (None = inherit the job "
            "value): the ordered list of measures a packing is judged by, most "
            "important first. See the job-level `packing_priority`. One packing "
            "pass ranks by exactly one policy, so a pool of plates must agree."
        ),
    )
    rotation_arms: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Per-plate override for the job-level `rotation_arms`: how many "
            "rotation-arm sizes the ensemble tries for this plate's group. See the "
            "job-level `rotation_arms`."
        ),
    )
    packing_tail_arms: Optional[int] = Field(
        default=None,
        ge=0,
        le=2,
        description=(
            "Per-plate override for the job-level `packing_tail_arms`: how far the "
            "tail-plate rotation search goes on this plate's group (0 = off, "
            "1 = single-label arms, 2 = singles and pairs). See the job-level "
            "`packing_tail_arms`."
        ),
    )
    material_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'material' band: plans within this "
            "fraction of one plate's area tie on material. See the job-level "
            "`material_band`."
        ),
    )
    head_fill_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'head_fill' band (fraction of the fill "
            "axis, measured on the FIRST plate). See the job-level "
            "`head_fill_band`."
        ),
    )
    head_coverage_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'head_coverage' band (fraction of one "
            "plate's area, measured on the FIRST plate). See the job-level "
            "`head_coverage_band`."
        ),
    )
    plate_fill_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'plate_fill' band: plans whose fill "
            "extents differ by at most this fraction of the fill axis tie. See "
            "the job-level `plate_fill_band`."
        ),
    )
    coverage_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'coverage' band: plans within this "
            "fraction of one plate's area tie on coverage. See the job-level "
            "`coverage_band`."
        ),
    )
    fill_axis_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'fill_axis' band (fraction of the fill "
            "axis). See the job-level `fill_axis_band`."
        ),
    )
    cross_axis_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'cross_axis' band (fraction of the cross "
            "axis). See the job-level `cross_axis_band`."
        ),
    )
    ink_bbox_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'ink_bbox' band: plans within this "
            "fraction of one plate's area tie on ink envelope. See the job-level "
            "`ink_bbox_band`."
        ),
    )
    rotations_band: Optional[float] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate override for the 'rotations' band, counted in labels: "
            "plans using at most this many more rotations tie. See the job-level "
            "`rotations_band`."
        ),
    )
    label_spacing: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Per-plate inter-label spacing override in inches (None = inherit "
            "the job value): air kept between neighbouring labels, and "
            "between the labels and the plate border (the outermost labels "
            "sit half of it inside this plate's clearance rectangle, on top of "
            "its edge clearances). One "
            "packing pass packs with exactly one spacing, so a pool of plates "
            "must agree (a mixed pool packs at the largest value). See the "
            "job-level `label_spacing`."
        ),
    )
    material: Optional[str] = Field(
        default=None,
        description=(
            "Stock material this plate is cut from (free-form, e.g. 'wk' or "
            "'wk(uv)'); cascades job -> plate (an explicit plate value wins). "
            "A plate carries exactly one material: labels whose material "
            "matches pack onto it and no other material shares it. A plate "
            "that omits material (`null`) is claimed by one material group. "
            "Comparison trims whitespace and ignores case."
        ),
    )
    tool_options: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Engraver tool options (header commands) engraved on this plate; "
            "cascades job -> plate (an explicit plate value wins). Same keys "
            "and cutter-class shape as the label-level `tool_options`. A plate "
            "carries exactly one set of header commands: labels whose declared "
            "options match pack onto it and no other set shares it, and a plate "
            "that omits `tool_options` is claimable by any option group of its "
            "`material`. A label pinned to this plate with conflicting options "
            "is a layout error."
        ),
    )
    material_weight_per_square_inch: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Material weight per square inch in pounds (lb/in2), used only to "
            "estimate the weight of the labels engraved on this plate; cascades "
            "job -> plate (an explicit plate value, including 0.0, wins) and is "
            "never label-level. 0.00260417 is the shop's 16x24 sheet (approx. "
            "1 lb per sheet). Unset (`null`) everywhere means weight is not "
            "estimated (reported as null, never as 0)."
        ),
    )
    replacement_text_file: Optional[str] = Field(
        default=None,
        description=_REPLACEMENT_FILE_LEAD
        + "Each line produces one label packed onto this plate only.",
    )
    replacement_text_delimiter: Optional[str] = Field(
        default=None,
        description=_DELIMITER_CORE + " Requires a replacement file for this plate (its own, or a "
        "label-level file on a label pinned to it); cascades plate -> pinned label.",
    )
    replacement_text_file_comment_string: Optional[str] = Field(
        default=None,
        description=_COMMENT_HEAD + "Unset inherits the job cascade (fallback '# '; "
        "`job-config.json` supplies the shop default)"
        + _COMMENT_TAIL
        + "Same file requirement as `replacement_text_delimiter`; "
        "cascades plate -> pinned label.",
    )
    replacement_text_file_allow_blank_lines: Optional[bool] = Field(
        default=None,
        description=_BLANK_LINES_CORE
        + "Cascades job -> plate; unset (`null`) falls back to `job-config.json` "
        "then `true`. Requires a replacement file.",
    )
    relief_engraving: Optional[bool] = Field(
        default=None,
        description=(
            "Relief engraving permission; cascades job -> plate -> pinned label "
            "(a label's own value wins; an explicit `null` counts as unset). "
            "See the label-level `relief_engraving` field for semantics."
        ),
    )
    relief_engraving_quality: Optional[Literal["coarse", "medium", "fine"]] = Field(
        default=None,
        description=(
            "Relief engraving detail preset; cascades job -> plate -> pinned "
            "label (a label's own value wins; an explicit `null` counts as "
            "unset). See the label-level `relief_engraving_quality` field for "
            "semantics."
        ),
    )
    relief_engraving_cutters: Optional[list[Annotated[ExprFloat, Field(gt=0.0)]]] = Field(
        default=None,
        description=(
            "Explicit relief cutter ladder in inches, largest first; cascades "
            "job -> plate -> pinned label (a label's own list replaces the "
            "inherited one; an explicit `null` counts as unset). Each diameter "
            "must be > 0. See the label-level `relief_engraving_cutters` field "
            "for semantics."
        ),
    )
    relief_engraving_preserve_border: Optional[bool] = Field(
        default=None,
        description=(
            "Keep the label border as a raised ridge during relief engraving; "
            "cascades job -> plate -> pinned label (a label's own value wins; "
            "an explicit `null` counts as unset). See the label-level "
            "`relief_engraving_preserve_border` field for semantics."
        ),
    )
    relief_engraving_stroke_overlap_percent: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        lt=100.0,
        description=(
            "Relief raster row overlap percent; cascades job -> plate -> "
            "pinned label (a label's own value wins; an explicit `null` "
            "counts as unset). Must be in [0.0, 100.0). See the label-level "
            "`relief_engraving_stroke_overlap_percent` field for semantics."
        ),
    )

    @field_validator("replacement_text_delimiter")
    @classmethod
    def _validate_replacement_delimiter(cls, v: Optional[str]) -> Optional[str]:
        """Validate the delimiter (shared rule with label/job-level fields).

        Args:
            v: The configured delimiter, or None (unset).

        Returns:
            The validated delimiter.

        Raises:
            ValueError: If the delimiter is not exactly one character, is a
                newline, or is alphanumeric.
        """
        return _validate_replacement_delimiter_value(v)

    @field_validator("replacement_text_file_comment_string")
    @classmethod
    def _validate_replacement_comment(cls, v: Optional[str]) -> Optional[str]:
        """Validate the comment string (shared rule with label/job-level fields).

        Args:
            v: The configured comment string, or None (unset).

        Returns:
            The validated comment string.

        Raises:
            ValueError: If the marker contains a newline character.
        """
        return _validate_replacement_comment_value(v)

    @field_validator("html_brackets")
    @classmethod
    def _validate_html_brackets(cls, value: Optional[str]) -> Optional[str]:
        """Validate the parity `html_brackets` field like the cascading one.

        Args:
            value: The configured bracket pair, or `None` (unset).

        Returns:
            The validated bracket pair.

        Raises:
            ValueError: If the length is odd, the halves are identical, a
                delimiter contains a newline, or a delimiter contains an
                alphanumeric character.
        """
        return _validate_html_brackets_value(value)

    @field_validator("kern_pos_string")
    @classmethod
    def _validate_kern_pos_string(cls, value: Optional[str]) -> Optional[str]:
        """Validate the parity `kern_pos_string` field like the cascading one.

        Args:
            value: The configured marker string, or `None` (unset).

        Returns:
            The validated marker string.

        Raises:
            ValueError: If the value is empty, contains a newline, or has
                the shape of a default-bracket markup tag.
        """
        return _validate_kern_string_value(value, "kern_pos_string")

    @field_validator("kern_neg_string")
    @classmethod
    def _validate_kern_neg_string(cls, value: Optional[str]) -> Optional[str]:
        """Validate the parity `kern_neg_string` field like the cascading one.

        Args:
            value: The configured marker string, or `None` (unset).

        Returns:
            The validated marker string.

        Raises:
            ValueError: If the value is empty, contains a newline, or has
                the shape of a default-bracket markup tag.
        """
        return _validate_kern_string_value(value, "kern_neg_string")

    @model_validator(mode="after")
    def _reject_equal_kern_strings(self) -> PlateSpec:
        """Reject identical parity kern markers (same rule as TextAttributes).

        Returns:
            The validated model.

        Raises:
            ValueError: If both strings are set and equal.
        """
        if (
            self.kern_pos_string is not None
            and self.kern_neg_string is not None
            and self.kern_pos_string == self.kern_neg_string
        ):
            raise ValueError(
                "kern_pos_string and kern_neg_string must differ; both are "
                f"{self.kern_pos_string!r}"
            )
        return self

    @model_validator(mode="after")
    def _validate_list_marker_strings(self) -> PlateSpec:
        """Reject newline-carrying parity list marker strings (same rule).

        Returns:
            The validated model.

        Raises:
            ValueError: If any of the three strings contains a newline.
        """
        for name in ("bullet_string", "counter_prefix", "counter_suffix"):
            value = getattr(self, name)
            if value is not None and ("\n" in value or "\r" in value):
                raise ValueError(f"{name} cannot contain a newline character")
        return self

    @field_validator("font")
    @classmethod
    def _canonicalize_font_name(cls, value: Optional[str]) -> Optional[str]:
        """Canonicalize the parity `font` field like the cascading one.

        Args:
            value: The requested font name, or `None` (unset).

        Returns:
            The canonical font name, or `None` when unset.

        Raises:
            ValueError: If the name matches no known PLT or TrueType font.
        """
        if value is None:
            return None
        return normalize_font_name(value)

    @field_validator("material")
    @classmethod
    def _normalize_material(cls, value: Optional[str]) -> Optional[str]:
        """Normalize the plate `material` field like the cascading one.

        Args:
            value: The declared material name, or `None` (unset).

        Returns:
            The trimmed material name, or `None` when unset.

        Raises:
            ValueError: If the value is whitespace-only.
        """
        return normalize_material(value)

    @field_validator("tool_options", mode="before")
    @classmethod
    def _validate_tool_options(cls, value: Any) -> Any:
        """Validate the plate `tool_options` field shape.

        Args:
            value: The declared mapping, or `None` (unset).

        Returns:
            The mapping unchanged; range clamping happens at resolution.

        Raises:
            ValueError: A value is neither a scalar nor a cutter-class mapping,
                or a cutter-class mapping names an unknown class.
        """
        return validate_tool_options_shape(value, source="plates[].tool_options")

    @model_validator(mode="before")
    @classmethod
    def _drop_null_clearances(cls, data: Any) -> Any:
        """Treat an explicit `null` clearance as unset (inherit semantics).

        Mirrors the job-config convention that an explicit YAML `null`
        counts as unset: dropping the key lets the plate fall through to
        the job-level `left_clearance` / `top_clearance` cascade (see
        :meth:`JobSpec._apply_job_level_clearances`) or its own `0.0`
        default. The same rule applies to `material` (see
        :meth:`JobSpec._apply_job_level_materials`) and to
        `material_weight_per_square_inch` (see
        :meth:`JobSpec._apply_job_level_material_weights`): an explicit
        `null` falls through to the job-level cascade or stays unset.

        Args:
            data: Raw input mapping (or any other input, passed through).

        Returns:
            The mapping with null clearance/material/weight keys removed.
        """
        if isinstance(data, dict):
            for key in (
                "left_clearance",
                "top_clearance",
                "material",
                "material_weight_per_square_inch",
            ):
                if data.get(key) is None:
                    data = {k: v for k, v in data.items() if k != key}
        return data


class JobSpec(LabelAttributes):
    """Top-level specification for a batch label generation job.

    Inherits styling fields from LabelAttributes so they can be set at the
    job level and inherited down to labels and text lines. `width` and
    `height` must be defined at either the job level or on each label.

    A job may be specified in one of three forms:
    1. A list of explicit labels (`labels`), each with width/height defined.
    2. A single root-level label definition (`content` + optional `count`),
        with width/height defined at the job or root level.
    3. A job-level EngraveLab/Vision Pro-style replacement text file
        (`replacement_text_file`): each line of the file produces one
        label, generated from the job-level label attributes. `width`,
        `height` and `text_height` must be defined at the job level;
        `content` is an optional per-line attribute template (exactly
        like on :class:`LabelSpec`). This form is mutually exclusive with
        `labels` and `count`.

    The label source forms (1-3) are mutually exclusive; exactly one must
    be provided. The `width` and `height` cascade from label to job;
    they are no longer auto-sized from rendered content.

    Attributes:
        name: Human-readable job display name. It feeds the reports, the logs
            and the plot titles, and `_sanitize_job_id` derives the
            filesystem-safe `job_id` that names every generated file. Distinct
            from :attr:`JobSetSpec.name`, the batch's own display name.
    """

    name: str = Field(
        description=(
            "Human-readable name for this job. Reports, logs and plot titles "
            "print it verbatim, and `_sanitize_job_id` derives the "
            "filesystem-safe `job_id` from it that names every generated file. "
            "Distinct from `JobSetSpec.name`, the batch's own display name."
        )
    )
    plates: Optional[list[PlateSpec]] = Field(
        default=None,
        description=(
            "Plate (material sheet) definitions. Omit for unbounded mode: "
            "auto-allocated `default_plate_{i}` sheets (24x16 unless job-config "
            "`plate_width`/`plate_height` override)."
        ),
    )

    # Allow either a list of labels, or a root-level label definition
    labels: Optional[list[LabelSpec]] = Field(
        default=None,
        description=(
            "Explicit label list. Mutually exclusive with root-level content "
            "and a job-level `replacement_text_file`."
        ),
    )
    count: Optional[ExprInt] = Field(
        default=None,
        ge=1,
        description=(
            "Instance count for root-level single-label jobs; not allowed with replacement files."
        ),
    )
    proof_plot_padding: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        le=6.0,
        description=(
            "Empty inches between the ink and the edge of every proof plot (the "
            "per-cutter and per-plate PDFs and the collage panel), PER SIDE; 0.0 "
            "frames the ink exactly. Unset uses `job-config.json` "
            "`defaults.proof_plot_padding`."
        ),
    )
    content: Optional[list[ContentEntry]] = Field(
        default=None,
        description=(
            "Root-level content entries (single-label job) or the per-line "
            "attribute template when a replacement file is in play."
        ),
    )
    replacement_text_file: Optional[str] = Field(
        default=None,
        description=(
            "Job-level EngraveLab/Vision Pro-style replacement text file. "
            "Each line produces one label built from the job-level label "
            "attributes. Mutually exclusive with `labels` and `count`."
        ),
    )
    replacement_text_delimiter: Optional[str] = Field(
        default=None,
        description=_DELIMITER_CORE
        + " Requires a replacement file at some tier (job, plate, or label); "
        "cascades job -> plate -> label.",
    )
    replacement_text_file_comment_string: Optional[str] = Field(
        default=None,
        description=_COMMENT_HEAD
        + "Unset falls back to '# ' (`job-config.json` supplies the shop default)"
        + _COMMENT_TAIL
        + "Requires a replacement file at some tier (job, plate, or label); "
        "cascades job -> plate -> label.",
    )
    replacement_text_file_allow_blank_lines: Optional[bool] = Field(
        default=None,
        description=_BLANK_LINES_CORE
        + "Cascades job -> plate -> label; unset (`null`) falls back to "
        "`job-config.json` then `true`. Requires a replacement file at some "
        "tier (job, plate, or label).",
    )

    allow_rotation: bool = Field(
        default=True,
        description=(
            "Allow the bin packer to rotate labels 90 degrees (clockwise at "
            "assembly) for tighter layouts. Rotation also follows the "
            "`layout` fill order: at equal used material a label stands "
            "upright in 'columns' and lies along the width in 'rows'. Set "
            "false to keep every label horizontal."
        ),
    )
    text_chunk_mode: Literal["line", "word"] = Field(
        default="line",
        description=(
            "Plate-space text optimization granularity: 'line' routes each "
            "text line as one node (default); 'word' routes each "
            "whitespace-delimited word separately."
        ),
    )
    layout: LayoutMode = Field(
        default=DEFAULT_LAYOUT_MODE,
        description=(
            "Preferential plate fill order: 'columns' (default) fills the "
            "plate height before extending rightward; 'rows' fills width "
            "before extending downward. With bin packing the fill order also "
            "picks the orientation: at equal used material a label stands "
            "upright in 'columns' and lies along the width in 'rows' (see "
            "`allow_rotation`). 'columns-simple'/'rows-simple' "
            "bypass bin packing with a flush grid fill in content order "
            "(no rotation; incompatible with an explicit "
            "`allow_rotation: true`)."
        ),
    )
    packing_priority: list[PackingTerm] = Field(
        default_factory=lambda: list(DEFAULT_PACKING_PRIORITY),
        description=(
            "The ordered list of measures a packing is judged by, most "
            "important first; each term has a `<term>_band` slack so a "
            "preference only wins ties that are genuinely close. Default: "
            "['material', 'plate_fill', 'coverage', 'fill_axis', 'cross_axis', "
            "'ink_bbox', 'rotations'] -- least plate material, then the most "
            "saturated plate, then loose fill/extent tolerance, then upright. "
            "The list must be non-empty and free of duplicates; terms left out "
            "never decide. 'material' first is the safe default: the plate list "
            "is fixed and paid for, so no layout should be accepted for paying "
            "more plate. Cascades job -> plate -> layout plan, and the "
            "'rotations' term is inert on the simple grid layouts (they never "
            "rotate)."
        ),
    )
    rotation_arms: int = Field(
        default=DEFAULT_ROTATION_ARMS,
        ge=0,
        description=(
            "How many sizes of the rotation-arm ladder the packing ensemble tries "
            "(0 = off, the default; 4 = try arms of 1, 2, 3 and 5 labels). The "
            "ensemble's rotation candidates are all-or-nothing -- everything "
            "upright, or everything free to turn -- so a plan that stands a couple "
            "of specific labels upright has no candidate. An arm pre-rotates the "
            "largest labels and re-runs the ensemble; its plan only wins if this "
            "policy's ranking prefers it, so arms can add a plan and never remove "
            "one. Each arm costs roughly one extra ensemble sweep, so this is a "
            "packing-time-for-packing-quality dial, and raising it can only change "
            "a job's layout for the better. See the packing-priority-tuning skill."
        ),
    )
    packing_tail_arms: int = Field(
        default=DEFAULT_TAIL_ARMS,
        ge=0,
        le=2,
        description=(
            "How far the tail-plate rotation search goes (2 = the default; 0 = off). "
            "The rotation arm stands up a PREFIX of the area-sorted order, so it "
            "cannot express 'stand up the two widest labels and leave the bigger ones "
            "flat' -- the shape a tail plate with one wide label in it needs. 1 adds "
            "every single label among the tail's 19 largest, 2 also adds every pair of "
            "its 12 largest. Each candidate re-packs the tail and only wins if this "
            "policy's ranking prefers it, so the search can add a plan and never "
            "remove one. Measured on 62 specs: 28 accept such a plan and lose 80 "
            "rotations between them, at about 1.5x the packing time of the tail group. "
            "See the packing-priority-tuning skill."
        ),
    )
    material_band: ExprFloat = Field(
        default=DEFAULT_MATERIAL_BAND,
        ge=0.0,
        description=(
            "Slack on the 'material' term, as a fraction of one plate's area: "
            "two plans whose plate material differs by at most this tie, and "
            "the next term decides. 0.0 (default) is exact -- a plan never buys "
            "a preference with extra plate material."
        ),
    )
    head_fill_band: ExprFloat = Field(
        default=DEFAULT_HEAD_FILL_BAND,
        ge=0.0,
        description=(
            "Slack on the 'head_fill' term, as a fraction of the fill axis "
            "(0.1 default), measured on the FIRST plate: plans whose head plate "
            "fills within a tenth of the axis of each other tie, so the term gates "
            "on 'is plate 1 essentially full' instead of trading inches of head "
            "fill. Only decides when 'head_fill' is in `packing_priority`; 0.0 is "
            "exact."
        ),
    )
    head_coverage_band: ExprFloat = Field(
        default=DEFAULT_HEAD_COVERAGE_BAND,
        ge=0.0,
        description=(
            "Slack on the 'head_coverage' term, as a fraction of one plate's area "
            "(0.05 default), measured on the FIRST plate. Only decides when "
            "'head_coverage' is in `packing_priority`; 0.0 is exact."
        ),
    )
    plate_fill_band: ExprFloat = Field(
        default=DEFAULT_PLATE_FILL_BAND,
        ge=0.0,
        description=(
            "Slack on the 'plate_fill' term, as a fraction of the fill axis "
            "(0.25 default): plates filled to within a quarter of the axis of "
            "each other tie. 0.0 is exact."
        ),
    )
    coverage_band: ExprFloat = Field(
        default=DEFAULT_COVERAGE_BAND,
        ge=0.0,
        description=(
            "Slack on the 'coverage' term, as a fraction of one plate's area "
            "(0.15 default): plans covering within 15 points of one plate's "
            "area of each other tie. 0.0 is exact."
        ),
    )
    fill_axis_band: ExprFloat = Field(
        default=DEFAULT_FILL_AXIS_BAND,
        ge=0.0,
        description=(
            "Slack on the 'fill_axis' term, as a fraction of the fill axis "
            "(0.15 default). 0.0 is exact."
        ),
    )
    cross_axis_band: ExprFloat = Field(
        default=DEFAULT_CROSS_AXIS_BAND,
        ge=0.0,
        description=(
            "Slack on the 'cross_axis' term, as a fraction of the cross axis "
            "(0.30 default): a plan up to 30 % wider on the least-filled plate "
            "still ties, which is what lets an upright plan win a narrow plate "
            "savings. 0.0 is exact."
        ),
    )
    ink_bbox_band: ExprFloat = Field(
        default=DEFAULT_INK_BBOX_BAND,
        ge=0.0,
        description=(
            "Slack on the 'ink_bbox' term, as a fraction of one plate's area "
            "(0.05 default). 0.0 is exact."
        ),
    )
    rotations_band: ExprFloat = Field(
        default=DEFAULT_ROTATIONS_BAND,
        ge=0.0,
        description=(
            "Slack on the 'rotations' term, counted in labels (1.0 default): a "
            "plan using one more rotated label still ties, so rotation is a "
            "cosmetic tiebreak. Raise it (or move 'rotations' up the list) to "
            "prefer upright engraving. 0.0 is exact."
        ),
    )
    label_spacing: ExprFloat = Field(
        default=DEFAULT_LABEL_SPACING,
        ge=0.0,
        description=(
            "Air kept between neighbouring labels, and between the labels and "
            "the plate border, inches (default 0.0 = labels touch, the "
            "historical packing). Applies in both x and y, to every fill "
            "order, and to round labels (as a minimum edge gap: the ellipse "
            "packer separates borders by the width its cutters need and the "
            "declared spacing can only widen that). Neighbouring labels keep "
            "the full value edge-to-edge; the outermost labels sit half of it "
            "inside the plate's clearance rectangle, so the value also pushes "
            "the artwork away from the plate edge ON TOP OF the edge clearance "
            "(`plate_edge_clearance` / `left_clearance` / `top_clearance`), "
            "which it never shrinks. Air inside one label is its own `margin` "
            "/ `h_margin` / `v_margin`. Cascades "
            "job -> plate; one packing pass packs with exactly one spacing, "
            "so a pool of plates (and a jobset's shared sheets) uses the "
            "largest declared value."
        ),
    )
    left_clearance: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Job-level default plate left-edge clearance in inches "
            "(cascades job -> plate; an explicit plate value, including "
            "0.0, wins)."
        ),
    )
    top_clearance: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Job-level default plate top-edge clearance in inches "
            "(cascades job -> plate; an explicit plate value, including "
            "0.0, wins)."
        ),
    )
    material_weight_per_square_inch: Optional[ExprFloat] = Field(
        default=None,
        ge=0.0,
        description=(
            "Job-level default material weight per square inch in pounds "
            "(lb/in2), cascades job -> plate (an explicit plate value, "
            "including 0.0, wins) and is never label-level. Reports the "
            "estimated weight of engraved labels; unset means weight is not "
            "estimated. 0.00260417 is the shop's 16x24 sheet (approx. 1 lb)."
        ),
    )
    auto_line_spacing_interline_to_top_bottom_ratio: Optional[ExprFloat] = Field(
        default=None,
        gt=0.0,
        description=(
            "Ratio controlling inter-line spacing relative to top/bottom margins "
            "when auto line spacing is enabled. Default 1.0 makes all gaps equal. "
            "Values > 1.0 increase inter-line spacing at the expense of top/bottom margins."
        ),
    )
    tool_options: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Optional engraver tool options (header commands) for the whole "
            "job. Keys are underscored "
            "header names (e.g., `cutting_velocity`, `dwell_time`, `spindle_speed`). "
            "Values override job-config.json defaults for those parameters. "
            "Supported options and their ranges are defined in job-config.json "
            "`tool_options` metadata, which includes `command`, `type`, `units`, "
            "`default` (with dual text/borders_holes values), and for numeric types "
            "`min`/`max` bounds. A value may be a scalar, which applies to both "
            "cutter classes, or a mapping of cutter class (`text` and/or "
            "`borders_holes`) to value, so a job can slow down only its borders "
            "and holes; a class the mapping omits keeps cascading to the "
            "job-config `default`. The same field is accepted per `plates` and "
            "per label, where it also decides which plate a label packs onto. "
            "Omitted options use job-config defaults or are "
            "omitted from the PLT if the default is `null`. Out-of-bounds values are "
            "clamped to the configured range with a WARNING logged."
        ),
    )

    @field_validator("content", mode="before")
    @classmethod
    def _coerce_content_entries(cls, value: Any) -> Any:
        """Accept bare TextLine entries as plain content entries.

        Args:
            value: The raw `content` value.

        Returns:
            The value with every bare :class:`TextLine` coerced to a
            :class:`ContentEntry`.
        """
        return _coerce_content_entries(value)

    @field_validator("replacement_text_delimiter")
    @classmethod
    def _validate_replacement_delimiter(cls, v: Optional[str]) -> Optional[str]:
        """Validate the delimiter (shared rule with label/plate-level fields).

        Args:
            v: The configured delimiter, or None (unset).

        Returns:
            The validated delimiter.

        Raises:
            ValueError: If the delimiter is not exactly one character, is a
                newline, or is alphanumeric.
        """
        return _validate_replacement_delimiter_value(v)

    @field_validator("replacement_text_file_comment_string")
    @classmethod
    def _validate_replacement_comment(cls, v: Optional[str]) -> Optional[str]:
        """Validate the comment string (shared rule with label/plate-level fields).

        Args:
            v: The configured comment string, or None (unset).

        Returns:
            The validated comment string.

        Raises:
            ValueError: If the marker contains a newline character.
        """
        return _validate_replacement_comment_value(v)

    @model_validator(mode="after")
    def _apply_job_level_clearances(self) -> JobSpec:
        """Cascade job-level edge clearances onto plates that omit them.

        Mirrors the `layout` job -> plate cascade: an explicit plate
        value (including an explicit `0.0`) always wins; plates that
        omit a clearance inherit the job-level value when set. Without a
        job-level value, plates keep their own default (`0.0`), so
        existing specs are unaffected.

        Returns:
            Self for method chaining.
        """
        if self.plates is None:
            return self
        updated_plates: list[PlateSpec] = []
        for plate in self.plates:
            fill: dict[str, float] = {}
            if self.left_clearance is not None and "left_clearance" not in plate.model_fields_set:
                fill["left_clearance"] = self.left_clearance
            if self.top_clearance is not None and "top_clearance" not in plate.model_fields_set:
                fill["top_clearance"] = self.top_clearance
            updated_plates.append(plate.model_copy(update=fill) if fill else plate)
        self.plates = updated_plates
        return self

    @model_validator(mode="after")
    def _apply_job_level_materials(self) -> JobSpec:
        """Cascade the job-level `material` onto plates that omit it.

        Mirrors :meth:`_apply_job_level_clearances`: an explicit plate
        value always wins (an explicit `null` counts as unset, see
        :meth:`PlateSpec._drop_null_clearances`); plates that omit
        `material` inherit the job-level value when set. Without a
        job-level value, plates keep `None` (material-agnostic), so
        existing specs are unaffected.

        Returns:
            Self for method chaining.
        """
        if self.plates is None or self.material is None:
            return self
        updated_plates: list[PlateSpec] = []
        for plate in self.plates:
            if "material" not in plate.model_fields_set:
                updated_plates.append(plate.model_copy(update={"material": self.material}))
            else:
                updated_plates.append(plate)
        self.plates = updated_plates
        return self

    @model_validator(mode="after")
    def _apply_job_level_material_weights(self) -> JobSpec:
        """Cascade the job-level material weight onto plates that omit it.

        Mirrors :meth:`_apply_job_level_materials`: an explicit plate value
        always wins (an explicit `null` counts as unset, see
        :meth:`PlateSpec._drop_null_clearances`); plates that omit
        `material_weight_per_square_inch` inherit the job-level value when
        set. Without a job-level value, plates keep `None`, which the usage
        report renders as "weight not estimated" rather than 0 lb.

        Returns:
            Self for method chaining.
        """
        if self.plates is None or self.material_weight_per_square_inch is None:
            return self
        updated_plates: list[PlateSpec] = []
        for plate in self.plates:
            if "material_weight_per_square_inch" not in plate.model_fields_set:
                updated_plates.append(
                    plate.model_copy(
                        update={
                            "material_weight_per_square_inch": (
                                self.material_weight_per_square_inch
                            )
                        }
                    )
                )
            else:
                updated_plates.append(plate)
        self.plates = updated_plates
        return self

    @model_validator(mode="after")
    def _reject_rotation_with_simple_layout(self) -> JobSpec:
        """Reject an explicit `allow_rotation: true` with a simple layout.

        The simple grid-fill modes (`columns-simple` / `rows-simple`) place
        every label unrotated by definition (VisionPro "Multiples" parity),
        so declaring rotation alongside one is a contradiction. Only an
        *explicit* value counts (job layer, incl. a `job-config.json`
        injection, which lands as an explicit job-layer value): omitting
        `allow_rotation` is fine — the simple engine forces rotation off.
        A simple mode set on any plate triggers the rule too, since the job
        packs one rotation policy.

        Returns:
            Self for method chaining.

        Raises:
            ValueError: If a simple layout (job-level or any plate-level
                override) is combined with an explicit
                `allow_rotation: true`.
        """
        declared = [self.layout, *(plate.layout for plate in self.plates or [])]
        layouts = {mode for mode in declared if mode is not None and mode in SIMPLE_LAYOUT_MODES}
        if not layouts:
            return self
        if "allow_rotation" in self.model_fields_set and self.allow_rotation:
            simple = ", ".join(sorted(mode.value for mode in layouts))
            raise ValueError(
                f"layout '{simple}' never rotates labels (simple grid fill), "
                "so it cannot be combined with an explicit `allow_rotation: "
                "true`. Remove the `allow_rotation` declaration (the simple "
                "layout keeps every label horizontal) or set it to false."
            )
        return self

    @model_validator(mode="after")
    def _apply_job_level_packing_priority(self) -> JobSpec:
        """Cascade the job-level packing ranking onto plates that omit it.

        Mirrors :meth:`_apply_job_level_materials`: an explicit plate value
        always wins (an explicit `null` counts as unset, see
        :meth:`PlateSpec._drop_null_clearances`); plates that omit
        `packing_priority` (or any individual band) inherit the job-level
        value. The job packs one ranking policy per plate, so the packer reads
        the plate value and never has to look the job value up.

        Returns:
            Self for method chaining.
        """
        if self.plates is None:
            return self
        cascaded = PACKING_CONFIG_FIELDS
        updated_plates: list[PlateSpec] = []
        for plate in self.plates:
            updates = {
                field: getattr(self, field)
                for field in cascaded
                if field not in plate.model_fields_set
            }
            updated_plates.append(plate.model_copy(update=updates) if updates else plate)
        self.plates = updated_plates
        return self

    @model_validator(mode="after")
    def _apply_job_level_label_spacing(self) -> JobSpec:
        """Cascade the job-level inter-label spacing onto plates that omit it.

        Mirrors :meth:`_apply_job_level_packing_priority`: an explicit plate value
        always wins, plates that omit `label_spacing` inherit the job-level
        value, so a packing pass reads the plate value and never has to look
        the job value up (one pass packs with exactly one spacing).

        Returns:
            Self for method chaining.
        """
        if self.plates is None:
            return self
        updated_plates: list[PlateSpec] = []
        for plate in self.plates:
            if "label_spacing" not in plate.model_fields_set:
                updated_plates.append(
                    plate.model_copy(update={"label_spacing": self.label_spacing})
                )
            else:
                updated_plates.append(plate)
        self.plates = updated_plates
        return self

    @model_validator(mode="after")
    def _warn_rotation_term_with_simple_layout(self) -> JobSpec:
        """Warn (do not reject) a `packing_priority` a simple layout partly ignores.

        The simple grid-fill modes place every label unrotated by definition,
        so a `rotations` term is inert there -- nothing is asked for that cannot
        happen, the term simply has no effect. That is why this case only warns
        while its sibling :meth:`_reject_rotation_with_simple_layout` rejects:
        `allow_rotation: true` *contradicts* a simple layout, a ranking term
        does not.

        Warning instead of rejecting is also what makes a shop-wide default
        usable. `packing_priority` is a `job-config.json` default that every job
        inherits, so rejecting it here would fail every `*-simple` job in the
        shop for a ranking its author never declared for that job.

        Returns:
            Self for method chaining.
        """
        declared = [self.layout, *(plate.layout for plate in self.plates or [])]
        layouts = {mode for mode in declared if mode is not None and mode in SIMPLE_LAYOUT_MODES}
        if not layouts:
            return self
        if (
            "packing_priority" in self.model_fields_set
            and PackingTerm.ROTATIONS in self.packing_priority
        ):
            simple = ", ".join(sorted(mode.value for mode in layouts))
            logger.warning(
                "layout '%s' never rotates labels (simple grid fill), so the "
                "'rotations' term of `packing_priority` never decides anything "
                "for this job. The other terms still apply.",
                simple,
            )
        return self

    @model_validator(mode="after")
    def _ignore_label_order_without_simple_layout(self) -> JobSpec:
        """Drop (and warn about) an `order` a layout that bin packs will discard.

        `order` is a placement rank, and only the simple grid-fill engine
        places labels in a declared sequence. ``rectpack`` sorts rectangles by
        area and ranks the layouts it produces by used material (see
        :data:`~plt_optimizer.generate.packing.layout.PACK_CONFIGS`), so a rank
        handed to it is thrown away; the ellipse packer places round labels by
        adjacency and does the same. Nothing contradictory is being asked for:
        the labels all get placed, just ranked by material - so this warns and
        ignores instead of rejecting, exactly like its sibling
        :meth:`_warn_rotation_term_with_simple_layout` warns about a ranking
        term a simple layout ignores.

        Ignoring is also what makes the field usable as a parked preference.
        A spec author keeps `order` on the labels while experimenting with the
        layout and flips `layout: columns-simple` back on to switch the ranking
        in; rejecting here would make the two settings mutually exclusive and
        force the author to delete (and retype) a rank that is valid the moment
        the layout changes.

        Which layouts are in play is decided the same way the simple engine
        reads them: the job value (the default `columns` counts when unset)
        plus each plate's *effective* mode -- a plate that declares no layout
        inherits the job's, so only a plate that overrides with a bin-packing
        mode makes the job non-simple. A mixed job packs one pass per mode and
        a rank spanning two engines has no defined meaning, so a job that mixes
        a simple mode with a bin-packing one has its rank ignored whole rather
        than honoured on the simple plates only.

        A job-level `order` (the single-label shorthand, accepted only when no
        `labels` list is declared) ranks the job's one label just like a
        label-level rank, so it is dropped the same way. Clearing it is what
        makes the ignore real: the packer reads `order` only through
        :func:`~plt_optimizer.generate.packing.simple_grid._placement_rank`, so
        a cleared rank leaves the labels in content order everywhere. The rank
        is cleared in place (a top-level `mode="after"` validator may not
        return a replacement model), so every label of the parsed spec carries
        `order: None`, exactly as if it had never been declared.

        Returns:
            Self for method chaining (with the ignored `order` cleared).
        """
        ranked = [
            label.id
            for label in self.labels or []
            if "order" in label.model_fields_set and label.order is not None
        ]
        ranked_job_level = False
        if not ranked and "order" in self.model_fields_set and self.order is not None:
            # Single-label shorthand: the warning names the job-level field, the
            # one rank the job declares.
            ranked_job_level = True
        if not ranked and not ranked_job_level:
            return self
        job_mode = self.layout or DEFAULT_LAYOUT_MODE
        declared = [
            job_mode,
            # An unset plate layout inherits the job's; only an override to a
            # bin-packing mode counts against the rule.
            *(
                plate.layout if plate.layout is not None else job_mode
                for plate in self.plates or []
            ),
        ]
        bin_packed = sorted({mode.value for mode in declared if mode not in SIMPLE_LAYOUT_MODES})
        if not bin_packed:
            return self
        names = ", ".join(ranked)
        field = "the job-level 'order'" if ranked_job_level else f"the 'order' of label(s) {names}"
        layout_list = ", ".join(bin_packed)
        if len(bin_packed) == len(declared):
            reason = (
                f"this job packs with {layout_list}, which ranks placement by "
                "used material and discards a declared sequence"
            )
        else:
            reason = (
                f"{layout_list} packs by used material and discards a declared "
                "sequence, so a rank spanning this job's layouts has no "
                "defined meaning"
            )
        logger.warning(
            "Ignoring %s: only the simple grid-fill layouts ('columns-simple' "
            "/ 'rows-simple') place labels in a declared sequence, and %s. The "
            "labels are placed in declaration order instead; set the layout to "
            "a '*-simple' mode to have 'order' applied.",
            field,
            reason,
        )
        if ranked_job_level:
            self.order = None
            return self
        for label in self.labels or []:
            if "order" in label.model_fields_set and label.order is not None:
                label.order = None
        return self

    @model_validator(mode="after")
    def _reject_job_level_order_with_labels(self) -> JobSpec:
        """Reject a job-level `order` on a job that declares a `labels` list.

        A job-level label attribute is the single-label shorthand: root-level
        jobs (content, `replacement_text_file`, `count`) describe exactly one
        label, so the attribute is unambiguous. `order` is a placement rank,
        and a job that declares labels ranks *them* -- a job-wide rank would
        rank nothing, and letting it cascade would silently reorder a job whose
        author never asked for it (the same reasoning that rejects a job-level
        `text_color`, which the shorthand cannot mean either).

        Returns:
            Self for method chaining.

        Raises:
            ValueError: When the job declares `order` and a `labels` list.
        """
        if self.labels and "order" in self.model_fields_set and self.order is not None:
            raise ValueError(
                f"'order: {self.order}' cannot be set at the job level while a "
                "'labels' list is declared: 'order' ranks individual labels, so "
                "declare it on each label that needs a placement rank (labels "
                "that omit it keep declaration order and place last). The "
                "job-level form is the single-label shorthand and is accepted "
                "only when the job declares no 'labels'."
            )
        return self

    @model_validator(mode="after")
    def _reject_job_level_text_color(self) -> JobSpec:
        """Reject a job-level `text_color` declaration.

        `text_color` exists solely to distinguish otherwise-equivalent
        text within a label or between labels; a job-wide color would
        separate nothing (that is exactly what the implicit `none`
        default means), so the field is accepted on labels and text lines
        only -- including root-level single-label jobs, where every other
        label attribute is set at the job level.

        Raises:
            ValueError: Always, when `text_color` is set at the job level.

        Returns:
            Self for method chaining.
        """
        if self.text_color is not None:
            raise ValueError(
                "'text_color' cannot be set at the job level; declare it on "
                "a label or an individual text line to split otherwise-"
                "identical text into separate toolpaths"
            )
        return self

    @model_validator(mode="after")
    def _reject_max_lines_disabled_parity(self) -> JobSpec:
        """Reject a plate pairing a reflow line cap with reflow disabled.

        `optimize_line_content_max_lines` requires `optimize_line_content`
        to be enabled; the authoritative check runs at resolution time (where
        the full line -> label -> job cascade is visible, so a job-level cap
        with a label-level enable is valid). This validator covers only the
        self-contradictory plate-parity declaration: a plate that explicitly
        disables reflow while declaring its cap.

        Raises:
            ValueError: When a plate sets `optimize_line_content_max_lines`
                while its own `optimize_line_content` is `False`.

        Returns:
            Self for method chaining.
        """
        for plate in self.plates or []:
            if (
                plate.optimize_line_content_max_lines is not None
                and plate.optimize_line_content is False
            ):
                raise ValueError(
                    f"plate '{plate.id}': 'optimize_line_content_max_lines' "
                    "requires 'optimize_line_content' to be enabled"
                )
        return self

    @model_validator(mode="after")
    def validate_job_structure(self) -> JobSpec:
        """Ensure exactly one label source form is provided.

        The label-source forms are `labels`, root-level `content`, a
        job-level `replacement_text_file`, and plate-level replacement
        files (which synthesize their own labels). With a job-level
        replacement file, `content` is an optional per-line attribute
        template (not a second label source), mirroring :class:`LabelSpec`;
        the same holds for a plate-level file.

        Raises:
            ValueError: If no label source is defined, or an explicit
                `labels`/`content` list is combined with a job-level
                replacement file.

        Returns:
            Self for method chaining.
        """
        has_labels = self.labels is not None and len(self.labels) > 0
        has_replacement = self.replacement_text_file is not None
        has_plate_files = any(
            plate.replacement_text_file is not None for plate in self.plates or []
        )
        # Root-level content counts as a label source only when it is not
        # serving as a replacement-file attribute template (job- or
        # plate-level).
        is_template = has_replacement or (has_plate_files and self.labels is None)
        has_content = (not is_template) and self.content is not None and len(self.content) > 0

        forms = sum(
            1 for present in (has_labels, has_content, has_replacement, has_plate_files) if present
        )
        if forms == 0:
            raise ValueError(
                "Job must define 'labels', root-level 'content', or a "
                "'replacement_text_file' (job- or plate-level)."
            )
        if has_labels and (has_replacement or has_content):
            raise ValueError(
                "Job cannot define more than one of 'labels', root-level 'content' "
                "and 'replacement_text_file'."
            )

        return self

    @model_validator(mode="after")
    def _validate_replacement_structure(self) -> JobSpec:
        """Enforce the job-level and plate-level replacement-file contracts.

        A job-level replacement file synthesizes its labels from the
        job-level attributes, so it requires job-level `width`, `height`
        and `text_height` (and no `count`). Plate-level replacement
        files pin their generated labels to the declaring plate; the
        synthesized labels likewise carry no label-level dimensions, so the
        same job-level attributes are required.

        The job-level `replacement_text_delimiter` /
        `replacement_text_file_comment_string` cascade job -> plate ->
        label, so they are legal without a *job-level* file, but the job
        must contain a replacement file at some tier (job, plate, or label)
        for them to mean anything. A plate declaring them without its own
        file needs a label pinned to it (`LabelSpec.plate_id`) that
        declares a file.

        Raises:
            ValueError: If a delimiter or comment string is set with no
                replacement file at the required tier(s), `count` is
                combined with a job-level file (or with plate-level files
                in root-content mode), a job-level file is combined with
                plate-level files, or a replacement file (job- or
                plate-level) is declared without the required job-level
                label attributes.

        Returns:
            Self for method chaining.
        """
        label_file_ids = [
            label.id for label in self.labels or [] if label.replacement_text_file is not None
        ]
        has_any_file = (
            self.replacement_text_file is not None
            or any(plate.replacement_text_file is not None for plate in self.plates or [])
            or bool(label_file_ids)
        )
        for field_name in (
            "replacement_text_delimiter",
            "replacement_text_file_comment_string",
            "replacement_text_file_allow_blank_lines",
        ):
            if getattr(self, field_name) is None:
                continue
            if self.replacement_text_file is None and not has_any_file:
                raise ValueError(
                    f"'{field_name}' requires 'replacement_text_file' at the job, "
                    "plate, or label level"
                )

        for plate in self.plates or []:
            for field_name in (
                "replacement_text_delimiter",
                "replacement_text_file_comment_string",
                "replacement_text_file_allow_blank_lines",
            ):
                # Only a plate-DECLARED value needs a plate file; a value
                # the plate inherits from the job cascades further down.
                if field_name not in plate.model_fields_set:
                    continue
                if getattr(plate, field_name) is None or plate.replacement_text_file is not None:
                    continue
                pinned_files = [
                    label.id
                    for label in self.labels or []
                    if label.plate_id == plate.id and label.replacement_text_file is not None
                ]
                if not pinned_files:
                    raise ValueError(
                        f"plate '{plate.id}': '{field_name}' requires "
                        "'replacement_text_file' on the plate or on a label "
                        "pinned to it"
                    )

        if self.replacement_text_file is not None and "count" in self.model_fields_set:
            raise ValueError(
                "'count' cannot be combined with 'replacement_text_file' "
                "(the file's line count determines the label count)"
            )

        plate_replacement_ids = [
            plate.id for plate in self.plates or [] if plate.replacement_text_file is not None
        ]
        if self.replacement_text_file is not None and plate_replacement_ids:
            raise ValueError(
                "job-level 'replacement_text_file' cannot be combined with "
                f"plate-level replacement files (plate(s): {', '.join(plate_replacement_ids)})"
            )
        if plate_replacement_ids and "count" in self.model_fields_set and self.labels is None:
            raise ValueError(
                "'count' cannot be combined with plate-level 'replacement_text_file' "
                "(the file's line count determines each plate's label count)"
            )

        if self.replacement_text_file is not None or plate_replacement_ids:
            # A round job synthesizes circles/ellipses: one of width/height
            # suffices (the missing dimension is filled at resolution).
            required: tuple[str, ...] = ("width", "height", "text_height")
            if self.type is LabelShape.ROUND:
                if self.width is None and self.height is None:
                    required = ("width and/or height", "text_height")
                else:
                    required = ("text_height",)
            missing = [name for name in required if getattr(self, name, None) is None]
            if missing:
                scope = (
                    "job-level 'replacement_text_file'"
                    if self.replacement_text_file is not None
                    else "plate-level 'replacement_text_file' "
                    f"(plate(s): {', '.join(plate_replacement_ids)})"
                )
                raise ValueError(
                    f"{scope} synthesizes labels from the job-level attributes; "
                    f"job-level {', '.join(missing)} must be defined"
                )

        return self

    @model_validator(mode="after")
    def _apply_replacement_cascades(self) -> JobSpec:
        """Cascade the replacement delimiter/comment string job -> plate -> label.

        Mirrors :meth:`_apply_job_level_materials`: a value declared on the
        lower tier always wins, and an explicit `null` counts as unset
        (inherit), matching the job-config convention. Plates inherit the
        job-level values; labels inherit their pinned plate's value when
        present (`LabelSpec.plate_id`) and otherwise the job-level value.
        The cascade is inert for labels without a replacement file (they are
        never expanded), so existing specs are unaffected: without a
        job/plate-level value every tier keeps `None` and
        :mod:`plt_optimizer.generate.substitution` applies its own defaults.

        Returns:
            Self for method chaining.
        """
        fields = ("replacement_text_delimiter", "replacement_text_file_comment_string")
        if self.plates is not None:
            updated_plates: list[PlateSpec] = []
            for plate in self.plates:
                fill: dict[str, str] = {
                    name: getattr(self, name)
                    for name in fields
                    if getattr(self, name) is not None and getattr(plate, name) is None
                }
                updated_plates.append(plate.model_copy(update=fill) if fill else plate)
            self.plates = updated_plates

        if self.labels:
            # Post-plate-cascade values, so a label picks up a value its
            # plate inherited from the job.
            plate_values = {plate.id: plate for plate in self.plates or []}
            updated_labels: list[LabelSpec] = []
            for label in self.labels:
                # Only file-bearing labels are ever expanded, so only they
                # receive the cascade (keeps the label-tier invariant that a
                # declared delimiter/comment needs the label's own file).
                if label.replacement_text_file is None:
                    updated_labels.append(label)
                    continue
                source = plate_values.get(label.plate_id or "")
                fill = {}
                for name in fields:
                    inherited = getattr(source, name) if source is not None else None
                    if inherited is None:
                        inherited = getattr(self, name)
                    if inherited is not None and getattr(label, name) is None:
                        fill[name] = inherited
                updated_labels.append(label.model_copy(update=fill) if fill else label)
            self.labels = updated_labels

        return self

    @model_validator(mode="after")
    def _apply_relief_cascades(self) -> JobSpec:
        """Cascade the relief engraving fields job -> plate -> label.

        Mirrors :meth:`_apply_replacement_cascades`: a value declared on the
        lower tier always wins, and an explicit `null` counts as unset
        (inherit). Plates inherit the job-level values; labels inherit their
        pinned plate's value when present (`LabelSpec.plate_id`) and
        otherwise the job-level value. The relief tier is the one place a
        plate-level value applies to labels: the relief is a per-label
        engraving mode, so the plate it packs onto (declared by `plate_id`)
        supplies the inherited value; unpinned labels (unbounded mode) inherit
        the job tier directly.

        Returns:
            Self for method chaining.
        """
        fields = (
            "relief_engraving",
            "relief_engraving_quality",
            "relief_engraving_cutters",
            "relief_engraving_preserve_border",
            "relief_engraving_stroke_overlap_percent",
        )
        if self.plates is not None:
            updated_plates: list[PlateSpec] = []
            for plate in self.plates:
                fill: dict[str, Any] = {
                    name: getattr(self, name)
                    for name in fields
                    if getattr(self, name) is not None and getattr(plate, name) is None
                }
                updated_plates.append(plate.model_copy(update=fill) if fill else plate)
            self.plates = updated_plates

        if self.labels:
            plate_values = {plate.id: plate for plate in self.plates or []}
            updated_labels: list[LabelSpec] = []
            for label in self.labels:
                source = plate_values.get(label.plate_id or "")
                fill = {}
                for name in fields:
                    inherited = getattr(source, name) if source is not None else None
                    if inherited is None:
                        inherited = getattr(self, name)
                    if inherited is not None and getattr(label, name) is None:
                        fill[name] = inherited
                updated_labels.append(label.model_copy(update=fill) if fill else label)
            self.labels = updated_labels

        return self

    @model_validator(mode="after")
    def _reject_toolpath_translation_beyond_the_plate(self) -> JobSpec:
        """Reject an imported item's offset that no sheet could carry.

        ``translate_x`` / ``translate_y`` are physical shifts in inches. A shift
        past the job's largest plate dimension cannot be a layout decision -- the
        artwork is off every sheet the job can print, so the number is a typo
        (``150`` for ``1.5``) and it fails here rather than engraving on nothing.
        A job with no declared plates (`auto_fill`, which sizes its sheets from
        the labels) is bounded by its own label boxes instead; a label with no
        declared box is not bounded at all.

        Returns:
            Self for method chaining.

        Raises:
            ValueError: When an offset exceeds the largest plate (or label) size.
        """
        limits: list[float] = [max(plate.width, plate.height) for plate in (self.plates or [])]
        for label in [self, *(self.labels or [])]:
            width = getattr(label, "width", None)
            height = getattr(label, "height", None)
            if width is not None and height is not None:
                limits.append(max(float(width), float(height)))
        if not limits:
            return self  # Nothing declared to be measured against.
        limit = max(limits)
        entries: list[ContentEntry] = [
            entry
            for label in [self, *(self.labels or [])]
            for entry in (getattr(label, "content", None) or [])
        ]
        for entry in entries:
            for field in ("translate_x", "translate_y"):
                value = getattr(entry, field, None)
                if value is not None and abs(value) > limit:
                    raise ValueError(
                        f"`{field}: {value:g}` shifts a `toolpath` item "
                        f"{abs(value):g} in, past the largest size this job can "
                        f"engrave ({limit:g} in). An offset is a physical shift in "
                        "inches: a move off every sheet is a typo, not a layout. "
                        f"Keep it inside +/-{limit:g}."
                    )
        return self

    @model_validator(mode="after")
    def _reject_relief_label_without_room(self) -> JobSpec:
        """Reject a relief label that no declared plate has room to reserve.

        Relief rasterises the label's whole box -- edge to edge with
        `relief_engraving_preserve_border: false`, the default -- so a relief
        label's engraving is its nominal box wide and tall and the packer has
        to reserve that footprint. A plate smaller than the footprint cannot
        hold the label at all, and the packing pass omits rects it cannot
        place, so the job would export a plate that is silently missing labels.
        A label is a production instruction, not a hint, so it fails here.

        A label pinned to a plate (`plate_id`) must fit that plate; an unpinned
        label must fit at least one declared plate. A job that allows rotation
        may also fit with its axes swapped, which is what the packer does.
        Jobs with no declared plates are skipped: `auto_fill` sizes its sheets
        from the labels, so room is never a question there.

        Returns:
            Self for method chaining.

        Raises:
            ValueError: When a relief label's box fits no plate it could be
                placed on.
        """
        if not self.plates or not self.labels:
            return self
        by_id = {plate.id: plate for plate in self.plates}
        for label in self.labels:
            if not label.relief_engraving:
                continue
            pinned = by_id.get(label.plate_id or "")
            width = (
                label.width
                if label.width is not None
                else (pinned.width if pinned is not None else self.width)
            )
            height = (
                label.height
                if label.height is not None
                else (pinned.height if pinned is not None else self.height)
            )
            if width is None or height is None:
                continue  # No box declared: nothing to reserve, nothing to check.
            candidates = [pinned] if pinned is not None else list(self.plates)
            fits = False
            for plate in candidates:
                straight = width <= plate.width and height <= plate.height
                swapped = height <= plate.width and width <= plate.height
                if straight or (self.allow_rotation and swapped):
                    fits = True
                    break
            if not fits:
                rooms = ", ".join(f"{p.id}: {p.width:g}x{p.height:g}in" for p in candidates)
                raise ValueError(
                    f"Relief label '{label.id}' engraves a {width:g} x {height:g}in patch "
                    f"(relief rasterises the whole label box) and no plate can reserve room "
                    f"for it. Declared plates -- {rooms}. Enlarge a plate, shrink the label, "
                    "or allow rotation."
                )

        return self

    @model_validator(mode="after")
    def _validate_label_plate_references(self) -> JobSpec:
        """Validate `LabelSpec.plate_id` references against the plate list.

        Raises:
            ValueError: If a label pins itself to a plate id that is not
                declared (or no plates are declared at all).

        Returns:
            Self for method chaining.
        """
        if not self.labels:
            return self
        known_ids = {plate.id for plate in self.plates or []}
        for label in self.labels:
            if label.plate_id is not None and label.plate_id not in known_ids:
                raise ValueError(
                    f"label '{label.id}': plate_id '{label.plate_id}' does not "
                    "reference a declared plate"
                )
        return self

    @model_validator(mode="after")
    def _validate_width_height_defined(self) -> JobSpec:
        """Ensure width and height are defined at label or job level.

        Since auto-sizing from rendered content is no longer supported,
        every label (static or synthesized) must have width and height
        defined either explicitly at the label level or cascaded from
        the job level. This validator checks that requirement.

        `round` labels are the one exception to the both-required rule:
        declaring only one of the two dimensions produces a **circle** of
        that diameter (the TODO contract), so a round label needs at
        least one dimension at label or job level. The missing dimension
        is filled at resolution time (see
        :func:`plt_optimizer.generate.resolution.resolve_job_spec`).

        Raises:
            ValueError: If a rectangular label lacks both width and height
                and the job lacks width/height to cascade; if a round label
                lacks every dimension at both levels; if root-level labels
                lack dimensions and the job doesn't provide them; or if a
                job-level or plate-level replacement file doesn't have
                job-level width/height (already checked in
                _validate_replacement_structure, but enforced here too for
                consistency).

        Returns:
            Self for method chaining.
        """
        job_width = self.width
        job_height = self.height
        job_is_round = self.type is LabelShape.ROUND

        # Check explicit labels (if present)
        if self.labels:
            for label in self.labels:
                label_width = label.width or job_width
                label_height = label.height or job_height
                # A round label with only one declared dimension is a circle
                # of that diameter, so it needs at least one dimension.
                if (label.type or self.type) is LabelShape.ROUND:
                    if label_width is None and label_height is None:
                        raise ValueError(
                            f"label '{label.id}': round labels require width "
                            "and/or height at the label level or inherited "
                            "from the job level"
                        )
                    continue
                if label_width is None or label_height is None:
                    missing = []
                    if label_width is None:
                        missing.append("width")
                    if label_height is None:
                        missing.append("height")
                    raise ValueError(
                        f"label '{label.id}': {', '.join(missing)} must be defined "
                        f"at the label level or inherited from the job level"
                    )

        # Check root-level content (if present as a label source, not as a template)
        if self.content is not None and len(self.content) > 0:
            # Only check if content is a label source (not a replacement template)
            has_replacement = self.replacement_text_file is not None
            has_plate_files = any(
                plate.replacement_text_file is not None for plate in self.plates or []
            )
            is_template = has_replacement or (has_plate_files and self.labels is None)

            if not is_template:
                # Root-level content is a label source
                if job_is_round:
                    # A round root-level label with one dimension is a circle.
                    if job_width is None and job_height is None:
                        raise ValueError(
                            "Root-level job with 'content': round labels require "
                            "width and/or height at the job level"
                        )
                elif job_width is None or job_height is None:
                    missing = []
                    if job_width is None:
                        missing.append("width")
                    if job_height is None:
                        missing.append("height")
                    raise ValueError(
                        f"Root-level job with 'content': {', '.join(missing)} must be "
                        f"defined at the job level"
                    )

        return self

    def material_weight_for_plate(self, plate_id: Optional[str]) -> Optional[float]:
        """Resolve the material weight per square inch of one packed plate.

        Mirrors the packing layer's plate lookup: a declared plate matched on
        its exact id supplies its own (already cascaded, see
        :meth:`_apply_job_level_material_weights`) density. Any other id -
        the generated `default_plate_N` / material-prefixed ids of unbounded
        mode, and a jobset's merged-sheet ids, which are numbered from the
        batch and never match a member's declared plates - falls back to the
        job-level density. `None` (weight is not estimated) is reported as-is,
        never coerced to `0.0`.

        Args:
            plate_id: The packed plate's id (`PackedPlate.plate_id`), or
                `None` when the caller has no id for it.

        Returns:
            The density in lb/in2, or `None` when no tier configures it.
        """
        if plate_id is not None:
            for plate in self.plates or []:
                if plate.id == plate_id:
                    return plate.material_weight_per_square_inch
        return self.material_weight_per_square_inch


class JobSetEntry(BaseModel):
    """One member job of a :class:`JobSetSpec`.

    Attributes:
        job: Path to a job specification YAML file. Relative paths resolve
            against the directory of the jobset file that declares them.
    """

    model_config = ConfigDict(extra="forbid")

    job: Path = Field(
        description=(
            "Path to a job specification YAML file (a normal single-job "
            "spec with a `job:` root). Relative paths resolve against the "
            "jobset file's directory."
        )
    )


class JobSetSpec(BaseModel):
    """Top-level specification for a batch of job specs packed together.

    A jobset is a thin composite: it names existing per-job YAML files and
    nothing else. Every member job is resolved exactly as a standalone
    `generate` run resolves it, then all members' labels are packed as ONE
    pool onto the union of their plates (plus auto-allocated sheets), and each
    plate is engraved as one toolpath segment per tool - a shared plate yields
    one `bh` file per (boundary/hole cutter, kerf width, `tool_options`
    signature) and one `txt` file per (pen, signature), so jobs that run the
    same tool with the same engraver parameters share a run and a file. A
    layer's filename token is the owning job's id for a layer only it uses (so
    those names, and all cutting geometry, are what the job produces
    standalone) and the batch id for a layer the jobs share. Each job keeps its
    own `generation_report/`; the run also writes a jobset report and a
    `jobset.json` manifest naming the jobs on every plate.

    The layout, rotation and job-level packing defaults must agree across
    members (they are properties of the shared sheets); the gate that
    enforces it lives in :mod:`plt_optimizer.generate.jobset`.

    Attributes:
        name: Batch name used for the jobset id, the key of the files the set
            itself writes (the combined plate proofs, `jobset.json`, the batch
            report) and the plot titles. Per-cutter PLT files are named for
            their owning job, and for the set when a layer is shared by more
            than one job. Defaults to the jobset file's stem.
        jobs: Member job specs, packed as one pool, in file order.
    """

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(
        default=None,
        description=(
            "Batch name -> jobset id: the key of the files the set writes "
            "(combined plate proofs, jobset.json, the batch report) and the "
            "plot titles. Per-cutter PLT files are named for their owning job, "
            "and for the set when a layer is shared by more than one job. "
            "Default: the jobset file's stem."
        ),
    )
    jobs: list[JobSetEntry] = Field(
        min_length=1,
        description=(
            "Member job specs, packed as one pool. File order is the "
            "deterministic order used for plate concatenation, shared-file "
            "segment order and the plot legend."
        ),
    )


def parse_yaml(
    file_path: str | Path,
    job_config_path: str | Path | None = None,
) -> JobSpec:
    """Parse and validate a YAML job specification file.

    Args:
        file_path: Path to the YAML specification file.
        job_config_path: Optional path to a `job-config.json` file (see
            :mod:`plt_optimizer.generate.job_config`). When provided (and
            the file exists), its defaults are injected at the top-most
            (job/plate) layer before validation, and the
            required-when-unconfigured fields are enforced. `None`
            (the default) keeps the historical all-optional contract.

    Returns:
        A validated JobSpec instance with all nested models populated.

    Raises:
        FileNotFoundError: If the specified file does not exist.
        ValueError: If the YAML content is invalid or fails validation
            (including unknown keys, which every model forbids), or
            if a required field is missing from both the job config and
            the spec (`JobConfigError`, a `ValueError` subclass).
        yaml.YAMLError: For malformed YAML syntax.

    Example:
        >>> job = parse_yaml("tests_deps/sample_spec.yaml")
        >>> print(f"Loaded {job.name}")
    """
    # Imported lazily: job_config imports schema, so a module-level import
    # would be circular.
    from plt_optimizer.generate.job_config import (
        apply_job_config_defaults,
        assert_required_fields,
        load_job_config,
    )

    path = Path(file_path)

    if not path.exists():
        raise FileNotFoundError(f"Specification file not found: {path}")

    with open(path, encoding="utf-8") as f:
        raw_data = yaml.safe_load(f)

    # Validate top-level structure
    if raw_data is None:
        raise ValueError("Empty YAML document")

    job_data = raw_data.get("job")
    if job_data is None:
        if isinstance(raw_data, dict) and "jobset" in raw_data:
            raise ValueError(
                f"{path}: this is a jobset file (root key 'jobset'); run "
                f"`plt-optimizer generate {path}` (jobsets are auto-detected)"
            )
        raise ValueError("Missing 'job' root element")

    config = load_job_config(Path(job_config_path) if job_config_path is not None else None)
    job_data = apply_job_config_defaults(job_data, config)
    assert_required_fields(job_data, config)

    return JobSpec(**job_data)
