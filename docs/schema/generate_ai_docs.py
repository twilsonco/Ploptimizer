#!/usr/bin/env python3
"""Generate AI-friendly reference artifacts for the YAML job specification.

The single source of truth is the Pydantic contract itself
(:class:`plt_optimizer.generate.schema.JobSpec` and
:class:`plt_optimizer.generate.job_config.JobDefaults`); this script renders
that contract into three artifacts written into the ``references/`` directory
of the ``engraving-job-complete-reference`` skill (under
``docs/skills/engraving-jobs/``) so the documentation can never drift from
the code and a production agent gets the full reference by installing one
skill:

- `job_spec.schema.json`   JSON Schema for a job YAML's `job:` mapping
  (directly usable by `jsonschema.validate` or any JSON-Schema-aware AI).
- `jobset.schema.json`     JSON Schema for a jobset YAML's `jobset:` mapping
  (a batch of complete job files packed onto shared plates).
- `job_config.schema.json` JSON Schema for `job-config.json` shop defaults.
- `JOB_SPEC.md`            Dense markdown reference: per-model field
  tables, enum value tables, resolved fallback defaults, and the
  required-when-unconfigured set.
- `JOBSET.md`              The batch spec: its models, the gate rules, and
  what a jobset shares versus what stays per job.
- `JOB_CONFIG.md`          Dense markdown reference for the shop config:
  field audit (type / code fallback / set-in-config by key presence),
  per-topic field tables, config enums, the required gate, and the live
  tool-options table.

Hand-written semantics (job forms, cascade rules, expansion behavior,
examples) live in the sibling sub-skill `references/semantics.md` files of
the Hermes category.

Regenerate after any change to `schema.py` / `job_config.py`::

    uv run python docs/schema/generate_ai_docs.py

The committed artifacts are pinned against drift by
`tests/test_job_spec_docs.py`. Output is deterministic (no timestamps).

Keep this script import-light (no matplotlib-transitive modules such as
`layout`/`label_renderer`); the plate-size constants are scraped from
`layout.py` source text instead of imported.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # allow running as a plain script
    sys.path.insert(0, str(REPO_ROOT))

from plt_optimizer.core.expression import (  # noqa: E402
    widen_numeric_schema,
)
from plt_optimizer.generate import resolution  # noqa: E402
from plt_optimizer.generate.job_config import (  # noqa: E402
    REQUIRED_WHEN_UNCONFIGURED,
    JobDefaults,
)
from plt_optimizer.generate.schema import (  # noqa: E402
    DEFAULT_HOLE_DIAMETER,
    JobSetSpec,
    JobSpec,
)

OUTPUT_DIR = Path(__file__).resolve().parent
# Generated artifacts land inside the `engraving-job-complete-reference`
# skill of the Hermes category, so a production agent installs the full
# reference by installing one skill (Hermes copies files referenced by name
# from a SKILL.md).
REF_SKILL_REFERENCES = (
    REPO_ROOT
    / "docs"
    / "skills"
    / "engraving-jobs"
    / "engraving-job-complete-reference"
    / "references"
)
# The parent skill directory (`engraving-job-complete-reference`), whose
# SKILL.md routes an agent between the job and jobset references.
MAIN_SKILL_DIR = REF_SKILL_REFERENCES.parent
JOB_SPEC_JSON = REF_SKILL_REFERENCES / "job_spec.schema.json"
JOBSET_JSON = REF_SKILL_REFERENCES / "jobset.schema.json"
JOB_CONFIG_JSON = REF_SKILL_REFERENCES / "job_config.schema.json"
JOB_SPEC_MD = REF_SKILL_REFERENCES / "JOB_SPEC.md"
JOBSET_MD = REF_SKILL_REFERENCES / "JOBSET.md"
JOB_CONFIG_MD = REF_SKILL_REFERENCES / "JOB_CONFIG.md"

# Rendering order for the markdown model sections (root model first).
_MODEL_ORDER = ("JobSpec", "PlateSpec", "LabelSpec", "ContentEntry", "TextLine", "HoleSpec")
_ENUM_ORDER = ("HoleLocation", "TextHAlignment", "LayoutMode", "TextColor", "CounterStyle")

# Rendering order for the `JOB_CONFIG.md` field sections: the thematic groups
# of the `generate_skills.py` theme registry, in registry order, so the shop
# config reference and the sub-skill tree group fields identically. Kept as
# plain names (not imported) because `generate_skills.py` imports THIS module;
# `tests/test_job_spec_docs.py` pins this tuple against the live registry.
_CONFIG_THEME_ORDER = (
    "job-forms",
    "replacement-text",
    "cascade-and-config",
    "label-geometry",
    "fonts-and-capline",
    "glyph-spacing-and-kerning",
    "line-stacking-and-reflow",
    "centering-and-descender-relief",
    "inline-markup",
    "lists",
    "imported-toolpaths",
    "cutters",
    "bold-multistroke",
    "compression-and-cutter-downsize",
    "holes-and-collision",
    "plates-layout-and-packing",
    "packing-priority-tuning",
    "tool-options",
    "running-and-troubleshooting",
)

#: Section title for each group (the theme registry's own titles, duplicated
#: here for the same import-direction reason; pinned by the docs tests).
_CONFIG_GROUP_TITLES = {
    "job-forms": "Job Forms",
    "replacement-text": "Replacement Text",
    "cascade-and-config": "Cascade, Config Tier and tools.json",
    "label-geometry": "Label Size, Margins and Shape",
    "fonts-and-capline": "Fonts and Cap Line",
    "glyph-spacing-and-kerning": "Glyph Spacing and Kerning",
    "line-stacking-and-reflow": "Line Stacking and Reflow",
    "centering-and-descender-relief": "Centering and Descender Relief",
    "inline-markup": "Inline Markup",
    "lists": "Lists",
    "cutters": "Cutters",
    "bold-multistroke": "Bold and Multistroke",
    "compression-and-cutter-downsize": "Compression and Cutter Downsize",
    "holes-and-collision": "Holes and Collision",
    "imported-toolpaths": "Imported Toolpaths",
    "plates-layout-and-packing": "Plates, Layout and Packing",
    "packing-priority-tuning": "Packing Priority Tuning",
    "tool-options": "Tool Options",
    "running-and-troubleshooting": "Running and Troubleshooting",
}

#: Config-only fields with no job-spec counterpart, mapped to the group that
#: documents them (`description` and the stripped `$schema` are the Meta
#: section, handled outside the group loop).
_CONFIG_EXTRA_GROUPS = {
    "hole_diameter": "holes-and-collision",
    "plate_width": "plates-layout-and-packing",
    "plate_height": "plates-layout-and-packing",
    "preview_background_color": "cascade-and-config",
    # Config-only (no theme owns it, no job spec can declare it), documented
    # beside the preview knob it sits next to: both tune the previews, not the
    # engraved toolpath.
    "proof_collage_args": "cascade-and-config",
    # Config-only, like the layout string above: it is the resolution of the
    # panels that string lays out.
    "proof_panel_dpi": "cascade-and-config",
    # Cascading (job level) proof-plot margin: the config value is the shop
    # default the job layer injects, so it is documented beside the proof knobs.
    "proof_plot_padding": "cascade-and-config",
    # Config-only (no theme owns it, no job spec can declare it), documented
    # beside the registry its values are read from.
    "rapid_velocity": "tool-options",
}

#: Fields rendered in the leading `Meta` section (not pipeline defaults).
_CONFIG_META_FIELDS = ("description",)

#: `JobDefaults` properties excluded from every rendered section. `$schema` is
#: the editor-only hover pointer (`JobDefaults.schema_ref`); it is stripped
#: from the generated schema by :func:`build_job_config_schema` and must not
#: appear in the field tables either.
_CONFIG_HIDDEN_FIELDS = ("$schema",)

#: Group -> config fields, mirroring the `generate_skills.py` theme registry
#: (intersected with the `JobDefaults` properties) plus `_CONFIG_EXTRA_GROUPS`.
#: Duplicated as plain data because `generate_skills.py` imports THIS module;
#: `tests/test_job_spec_docs.py` pins it against the live registry, so a theme
#: field move surfaces as a failing test instead of a silently stale section.
_CONFIG_GROUP_FIELDS: dict[str, tuple[str, ...]] = {
    "imported-toolpaths": ("toolpath_overflow_policy",),
    "replacement-text": (
        "replacement_text_delimiter",
        "replacement_text_file_comment_string",
        "replacement_text_file_allow_blank_lines",
    ),
    "cascade-and-config": (
        "preview_background_color",
        "proof_collage_args",
        "proof_panel_dpi",
        "proof_plot_padding",
    ),
    "label-geometry": (
        "margin",
        "h_margin",
        "v_margin",
        "type",
        "rounded_rectangle_fraction",
        "rounded_rectangle_proportional",
        "relief_engraving",
        "relief_engraving_quality",
        "relief_engraving_preserve_border",
        "relief_engraving_stroke_overlap_percent",
    ),
    "fonts-and-capline": ("text_height", "font", "sc_scale", "enforce_cap_line"),
    "glyph-spacing-and-kerning": (
        "character_spacing",
        "space_width_fraction",
        "min_glyph_width_fraction",
        "kerning_window_fraction",
        "kerning_penetration_scale",
        "kerning_recession_scale",
        "kerning_max_recession_fraction",
        "kerning_min_gap_fraction",
        "fallback_advance_fraction",
        "kern_pos_string",
        "kern_neg_string",
        "kern_width_fraction",
    ),
    "line-stacking-and-reflow": (
        "line_spacing",
        "optimize_line_content",
        "use_baseline_spacing",
        "optimize_line_content_max_lines",
        "auto_line_spacing_interline_to_top_bottom_ratio",
    ),
    "centering-and-descender-relief": (
        "text_h_alignment",
        "v_center_chars",
        "v_center_by_content",
        "auto_descending_character_adjustment",
        "descending_character_v_scale",
        "descending_character_raise",
        "descending_character_clearance",
        "descending_character_reciprocal_scale",
        "adjust_h_center_for_single_side_hole",
    ),
    "inline-markup": (
        "supersubscript_downscale",
        "html_brackets",
        "italic_angle",
        "underline_offset_fraction",
        "underline_break_clearance_fraction",
        "underline_break_spaces",
        "strikethrough_offset_fraction",
        "strikethrough_break_spaces",
    ),
    "lists": (
        "bullet_string",
        "counter_start_index",
        "counter_style",
        "counter_prefix",
        "counter_suffix",
        "list_marker_gap_fraction",
    ),
    "cutters": ("cutter_buffer_text", "cutter_buffer_routing"),
    "bold-multistroke": (
        "target_boldness_factor",
        "multistroke_overlap_ratio",
        "bold_boldness_multiplier",
    ),
    "compression-and-cutter-downsize": (
        "max_h_compress",
        "cutter_downsize",
        "max_cutter_downsizes",
        "cutter_downsize_global",
        "cutter_downsize_global_job_wide",
        "h_compress_global",
        "h_compress_global_same_height_only",
        "arc_preserve_compression",
    ),
    "holes-and-collision": (
        "hole_margin",
        "min_hole_margin",
        "min_line_spacing",
        "hole_text_collision_distance",
        "holes",
        "hole_diameter",
        "hole_adjust_for_cutter",
        "balanced_centering",
        "balanced_centering_hole_text_mode",
        "balanced_centering_hole_border_factor",
        "align_margin_adjust_global",
    ),
    "plates-layout-and-packing": (
        "allow_rotation",
        "label_spacing",
        "borders_holes_output",
        "text_chunk_mode",
        "layout",
        "plate_width",
        "plate_height",
        "left_clearance",
        "top_clearance",
        "material_weight_per_square_inch",
    ),
    "packing-priority-tuning": (
        "packing_priority",
        "rotation_arms",
        "material_band",
        "head_fill_band",
        "head_coverage_band",
        "plate_fill_band",
        "coverage_band",
        "fill_axis_band",
        "cross_axis_band",
        "ink_bbox_band",
        "rotations_band",
        # Config-layer twin of `rotation_arms`: the shop default for the tail
        # plate's rotation search depth (0 = off, 1 = singles, 2 = pairs too).
        "packing_tail_arms",
    ),
    "tool-options": ("tool_options", "rapid_velocity"),
}

# JSON-Schema primitive -> Python-flavoured name (AI-consumer friendly).
_TYPE_NAMES = {
    "number": "float",
    "integer": "int",
    "string": "str",
    "boolean": "bool",
    "object": "dict",
}

# Curation notes for the resolved fallback constants scraped from
# `resolution.py` / `schema.py` / `layout.py` (the *values* always come
# from source; only the explanation is curated here).
_FALLBACK_NOTES: dict[str, str] = {
    "DEFAULT_TEXT_HEIGHT": "Font height when unset at line/label/job level.",
    "DEFAULT_TOOLPATH_SCALE": "Size multiplier applied to an imported `toolpath` file when the "
    "item sets no `scale` (1.0 = engrave the file at its natural size).",
    "DEFAULT_TOOLPATH_ROTATION": "Rotation of an imported `toolpath` item when it sets no "
    "`rotation` (0.0 = as authored); the angle is clockwise positive and is applied about the "
    "geometry's own bounding-box center.",
    "DEFAULT_TOOLPATH_TRANSLATE": "Offset applied to an imported `toolpath` item when it sets no "
    "`translate_x`/`translate_y` (0.0 = engraved exactly where the alignment and the baseline "
    "stack place it). An offset is inches in the label's axes: +x right, +y down.",
    "DEFAULT_TOOLPATH_OPTIMIZE": "Whether an imported `toolpath` item's strokes are optimized "
    "before the item is placed (true = every stroke becomes one routing node with no chunking, "
    "the strokes are re-ordered and re-oriented to shorten the rapid travel between them, and "
    "tip-to-tail junctions are stitched into one continuous cut). Reorders and re-orients only: "
    "no point moves and the engraved bounds are unchanged, and a pass that cannot beat the "
    "file's own order is declined. Set false to engrave the file's stroke order verbatim.",
    "DEFAULT_MARGIN": "Label margin when unset at label/job level.",
    "DEFAULT_LINE_SPACING": "Extra line spacing when unset at line/label/job level.",
    "DEFAULT_HOLE_MARGIN": "Hole margin when unset everywhere. Required from config-or-spec when "
    "a job-config is in play.",
    "DEFAULT_MIN_HOLE_MARGIN": "None = collision avoidance may shrink `hole_margin` all the way "
    "to 0.0. Required from config-or-spec when a job-config is in play.",
    "DEFAULT_MIN_LINE_SPACING": "None = collision avoidance may pack a multi-line text block's "
    "inter-line gaps all the way to 0.0 when a top/bottom hole leaves no other vertical room. "
    "Optional (not in the job-config gate): the shop default comes from the `line_spacing` "
    "cascade, and a job that wants a floor declares it at job or label level.",
    "DEFAULT_HOLE_TEXT_COLLISION_DISTANCE": "Engraved-stroke air gap on top of the stroke floor "
    "`0.5 * (hole_cutter + text_cutter)`. Required from config-or-spec when a job-config is in "
    "play (the shop `job-config.json` currently sets 0.1).",
    "DEFAULT_BOUNDARY_HOLE_CUTTER": "Boundary/hole cutter diameter feeding the collision stroke "
    "floor; `tools.json` `boundary_hole_cutter_size` overrides it.",
    "DEFAULT_BORDERS_HOLES_OUTPUT": "`combined` = a label's border and drill holes engrave "
    "together in the one `<cutter>_bh_*` file (the shipped behavior). Set in `job-config.json` "
    "or at job/label level to split that run into `separate` borders/holes files, or to engrave "
    "one layer alone (`borders_only` / `holes_only`; the omitted layer logs a warning).",
    "DEFAULT_BALANCED_CENTERING": "`False` = a label with a lone `top` (or lone `bottom`) drill "
    "hole keeps the legacy centering: the hole-aware shift centers the text block between the lone "
    "hole and the OPPOSITE vertical margin, about a quarter of a hole diameter off true center. "
    "`True` equalizes the two gaps instead - the block's gap to the lone hole equals its gap to the "
    "opposite label BORDER, swept-edge to swept-edge, clamped to the alignment content band and "
    "never inside the collision threshold. Off by default so every shipped job centers the legacy "
    "way until it opts in; cascades label/job (accepted on plates for schema parity only, never text "
    "lines); `job-config.json` supplies the shop default.",
    "DEFAULT_BALANCED_CENTERING_HOLE_TEXT_MODE": "`closest_ink` = the hole-side gap `A` of "
    "gap-balanced centering is the minimum distance from any engraved stroke of the hole-side text "
    "line to the hole's emitted circle, so the glyph that reaches furthest toward the hole decides "
    "(a capital's top edge is not special). `top_line` measures the vertical face-to-face gap between "
    "the lone hole's engraved edge and the facing edge of the text box - the reading a designer "
    "reasons about, and what `job-config.json` supplies as the shop default. The border-side gap stays "
    "ink-to-ink either way, and the metric is inert unless `balanced_centering` is true. Cascades "
    "label/job (accepted on plates for schema parity only, never text lines).",
    "DEFAULT_BALANCED_CENTERING_HOLE_BORDER_FACTOR": "`0.5` = gap-balanced centering solves "
    "`f * A = (1 - f) * B` at equal weights, so the block lands where the hole-text gap `A` equals the "
    "text-border gap `B` - the shipped rule, unchanged. Raising `f` toward `1.0` moves the block toward "
    "the hole, lowering it toward `0.0` moves it toward the border; the travel stays inside the same "
    "caps (alignment content band, collision threshold, the legacy centering move), so an extreme "
    "factor clamps to the best placement the caps allow and logs PARTIAL rather than engraving a "
    "collision. Valid range [0.0, 1.0]; inert unless `balanced_centering` is true. Cascades label/job "
    "(accepted on plates for schema parity only, never text lines); `job-config.json` supplies the shop "
    "default.",
    "DEFAULT_HOLE_ADJUST_FOR_CUTTER": "`True` = the emitted drill-hole circle shrinks by the "
    "boundary/hole cutter diameter (the cutter radius on each side of the hole's path) so the "
    "engraved hole measures the specified diameter: a 0.1in hole cut by a 0.015in cutter emits "
    "a 0.085in circle. The hole centre is placed from the specified diameter and never moves; a "
    "hole at or below the cutter diameter clamps to the smallest emittable circle (one plotter "
    "unit radius) with a WARNING. Cascades label/job (accepted on plates for schema parity only, "
    "never text lines); job-config supplies the shop default.",
    "DEFAULT_ALIGN_MARGIN_ADJUST_GLOBAL": "`False` = the collision-avoidance edge-margin slide "
    "moves only the colliding `left`/`right`-aligned line. `True` = every other line of the label "
    "sharing that exact `text_h_alignment` matches the increased margin, so the group's anchored "
    "edges stay flush (the shared shift is capped by the tightest slack in the group). Only the "
    "automatic slide is shared - declared margins are never touched, and the phase never fires "
    "when `max_h_compress` is 0.0. Cascades label/job (accepted on plates for schema parity only, "
    "never text lines); job-config supplies the shop default.",
    "DEFAULT_CUTTER_SIZE": "None = the text cutter is auto-selected from `text_height` "
    "(IDEAL_CUTTER_MAP + inventory snapping). An explicit `cutter_size` (line/label/job, no "
    "job-config tier) overrides the lookup: it snaps to the inventory (next size down, else "
    "up) and the toolpath height becomes `text_height - (cutter_size + cutter_buffer_text)` "
    "(the buffer applies to an explicit tool exactly like an automatic one).",
    "DEFAULT_CUTTER_BUFFER_TEXT": "0.0 = a text cutter engraves exactly its nominal diameter "
    "(the legacy behaviour, and the code fallback so an unconfigured job is bit-identical). "
    "Added to the physical diameter to get the width it engraves: a roughly 45-degree-flank "
    "V-bit cuts wider than nominal. The effective width drives the toolpath height, kerning "
    "clearance, collision floors, compression margins and the PDF proof strokes; the tool, the "
    "pen map and the PLT file names stay physical. job-config.json supplies the shop default; "
    "the inline `<cb:D>` markup tag overrides it per character.",
    "DEFAULT_CUTTER_BUFFER_ROUTING": "0.0 = the boundary/hole cutter engraves exactly its "
    "nominal diameter (the legacy behaviour and the code fallback). The structural sibling of "
    "DEFAULT_CUTTER_BUFFER_TEXT: added to the physical boundary/hole tool to get the engraved "
    "width used by the cutter-compensated hole radius, the hole-margin offset, the collision "
    "stroke floor, the round-label packing kerf and the PDF proof strokes. job-config.json "
    "supplies the shop default; there is no inline markup override for it (hole geometry is "
    "per label).",
    "DEFAULT_TARGET_BOLDNESS_FACTOR": "0.14 = the target engraved stroke width (as a fraction "
    "of text height) for multi-stroke (bold) PLT fonts (`stroke_count` > 1 in the font's "
    "catalog file). "
    "The automatic cutter is sized so the N engraved passes total this width, then snapped to "
    "the inventory (stepping up when the snap-down breaks the gap-free floor). Inert on "
    "single-stroke fonts, TTF fonts, and lines with an explicit `cutter_size`. Cascades "
    "line/label/job; job-config supplies the shop default.",
    "DEFAULT_MULTISTROKE_OVERLAP_RATIO": "0.25 = the minimum overlap fraction between adjacent "
    "cutter passes of a multi-stroke (bold) PLT font: the derived cutter is never smaller than "
    "`pass_spacing / (1 - ratio)`, so engraved passes always overlap and no unengraved stripe "
    "appears. The actual overlap is derived from the chosen cutter and logged. Inert on "
    "single-stroke fonts, TTF fonts, and lines with an explicit `cutter_size`. Cascades "
    "line/label/job; job-config supplies the shop default.",
    "DEFAULT_BOLD_BOLDNESS_MULTIPLIER": "1.5 = the multiplier inline `<b>` markup applies to "
    "`target_boldness_factor` on a multi-stroke (bold) PLT font (the bold runs re-run the cutter "
    "ladder at factor * multiplier, clamped to 0.30 with a WARNING). On single-stroke PLT and "
    "TTF fonts `<b>` instead steps to the next larger inventory cutter and this multiplier is "
    "inert. Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_KERN_POS_STRING": "`None` = the manual-kern positive marker is disabled (no "
    "occurrence is stripped). When set (`kern_pos_string`, cascades line/label/job; job-config "
    "supplies the shop default), every occurrence of the string in a text line is stripped - "
    "it never engraves - and the following character's cursor advances by `kern_width_fraction` "
    "of the cap height. Multi-character markers are legal ('<->'); the value must be non-empty, "
    "newline-free, and not markup-shaped (a letters-only body like `<s>` is consumed by the "
    "tag scan, so the schema rejects it; the resolution-time check validates against the "
    "effective `html_brackets`). Works on PLT and TTF fonts.",
    "DEFAULT_KERN_NEG_STRING": "`None` = the manual-kern negative marker is disabled. When set "
    "(`kern_neg_string`), every occurrence is stripped and the following character's cursor "
    "retreats by `kern_width_fraction` of the cap height (no clamp, so a large value lets glyphs "
    "overlap). Same validation as `kern_pos_string`; the two strings must differ.",
    "DEFAULT_KERN_WIDTH_FRACTION": "0.1 = the manual-kern width as a fraction of the rendered "
    "cap height (capline - baseline): one marker shifts the cursor by this fraction of the cap "
    "height (positive string forward, negative backward; adjacent markers accumulate). "
    "Cascades line/label/job; job-config supplies the shop default. Explicit 0.0 is honored "
    "(markers consume their characters, shift nothing).",
    "DEFAULT_CUTTER_LADDER_TOLERANCE": "3.0 = the narrower/wider snap tolerance the ladder "
    "applies when a `<scale:N>` run's effective height `(N * text_height)` has no exact "
    "`tools.json` rung: it prefers the narrower tool unless that is more than "
    "tolerance x the distance to the wider tool away. The same tolerance the "
    "automatic line cutter uses; stored on the resolved line (with the inventory) "
    "as a ladder *input* so the per-run cutters re-derive identically in every "
    "pre-pass. Not a cascading schema field - the `<scale:N>` value rides the tag "
    "argument.",
    "DEFAULT_CUTTER_DOWNSIZE": "`True` = the automatic cutter may be reduced one rung per "
    "allowed step when a text line is horizontally compressed past the midpoint between the "
    "current cutter and the next smaller inventory cutter (requires `tools.json` inventory; an "
    "explicit `cutter_size` disables it).",
    "DEFAULT_MAX_CUTTER_DOWNSIZES": "Maximum number of cutter downsizings per text line "
    "(0 = disabled). Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_CUTTER_DOWNSIZE_GLOBAL": "`True` = a compression-driven cutter downsize is shared "
    "across the label: every other eligible line of the same `text_height` in the same label "
    "receives the trigger's final cutter (then each continues its own one-way loop; the group "
    "converges to the smallest). Explicit `cutter_size` / `cutter_downsize` false / "
    "`max_cutter_downsizes` 0 / `max_h_compress` 0.0 lines are never touched. Cascades "
    "line/label/job; job-config supplies the shop default.",
    "DEFAULT_CUTTER_DOWNSIZE_GLOBAL_JOB_WIDE": "`False` = the shared cutter downsize stays "
    "per-label. True = the sharing group widens from the label to the whole job: every "
    "eligible line of the same `text_height` in ANY label receives the trigger's final cutter, "
    "so one text size engraves with one tool job-wide. Requires `cutter_downsize_global` `true`; "
    "a line with this flag false keeps exactly the per-label behavior. Cascades "
    "line/label/job; job-config supplies the shop default.",
    "DEFAULT_H_COMPRESS_GLOBAL": "`False` = horizontal compression stays per-line. `True` = a "
    "compressed line's scale is shared across the label: every other eligible line of the same "
    "`text_height` in the same label is compressed to the group's most-compressed (minimum) "
    "scale, clamped to each line's own 1 - `max_h_compress` budget floor. `max_h_compress` 0.0 "
    "lines are never touched. Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_H_COMPRESS_GLOBAL_SAME_HEIGHT_ONLY": "`True` = the shared compression is scoped to "
    "the lines of the same `text_height` (one text size, one glyph density). `False` = the "
    "compression is shared across EVERY eligible line of the label, whatever its `text_height`, "
    "so one label engraves at one glyph density throughout. Cascades line/label/job; job-config "
    "supplies the shop default.",
    "DEFAULT_ARC_PRESERVE_COMPRESSION": "True = the non-uniform PLT glyph transforms (horizontal "
    "compression, the cap-line clamp, the descender relief, the italic shear) keep native AA arcs: "
    "each arc's ellipse image is refit with a short chain of circular arcs (bounded deviation, "
    "plt_optimizer/generate/arc_fit.py), so a compressed line emits ~1.05 arcs per source arc "
    "instead of ~2.8 polygonized line segments and engraves faster. False restores the historical "
    "polygonized output. Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_MAX_H_COMPRESS": "0.0 = horizontal compression disabled. Required from config-or-"
    "spec when a job-config is in play.",
    "DEFAULT_OPTIMIZE_LINE_CONTENT": "`False` = every text line keeps its authored words. `True` = "
    "consecutive enabled lines exchange whole words (word order kept, only the line breaks move) "
    "so the group's natural rendered widths equalize, minimizing the compression the label needs. "
    "A disabled line breaks the group; runs of one line, blank lines and groups with fewer words "
    "than lines are left alone. Runs as an export pre-pass before the cutter-reduction and "
    "shared-compression pre-passes. Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_ENFORCE_CAP_LINE": "`True` = every ASCII alphanumeric [0-9a-zA-Z] glyph whose ink "
    "extends above the per-font capline is downscaled top-down (a vertical scale about the "
    "glyph's own bottom, X untouched - the aspect ratio changes) so its top lands exactly on the "
    "capline. Strictly pre-markup: applied before the small-caps, bold, scale, italic and "
    "superscript/subscript transforms. Non-alphanumerics (punctuation, derived Unicode symbols) "
    "are never clamped. Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_TEXT_H_ALIGNMENT": "Horizontal alignment fallback when unset everywhere.",
    "DEFAULT_USE_BASELINE_SPACING": "`True` = a label's text lines stack by baseline pitch "
    "(cap height + `line_spacing`), so descenders hang into the gap below their line and every "
    "gap reads as one uniform visual spacing; auto `line_spacing` and the margin clamp measure "
    "each line's real descender extent. `False` = lines stack by rendered ink box (historical), "
    "where a descender inflates the gap under its own line. Cascades label/job (accepted on "
    "plates for schema parity only, never text lines); job-config supplies the shop default.",
    "DEFAULT_AUTO_DESCENDING_CHARACTER_ADJUSTMENT": "`True` = a descending glyph is vertically "
    "downscaled and raised when a glyph on the FOLLOWING line comes within the required "
    "clearance (the engraved-stroke floor `0.5*(cutter_upper+cutter_lower)` scaled by "
    "1 + `descending_character_clearance`) of it. The "
    "relief is per triggering glyph (never a blanket adjustment) and runs at render time; when "
    "the allowances are exhausted the gap below the line grows, and a collision that neither "
    "the allowances nor the admissible spacing can clear aborts the job. False = descenders "
    "engrave exactly as rendered. Cascades label/job (accepted on plates for schema parity "
    "only, never text lines); job-config supplies the shop default.",
    "DEFAULT_DESCENDING_CHARACTER_V_SCALE": "0.5 = a triggering descending glyph may be "
    "vertically squeezed to 50% of its height about its own baseline (1.0 forbids downscaling, "
    "0.2 is the deepest squeeze). Cascades label/job; job-config supplies the shop default.",
    "DEFAULT_DESCENDING_CHARACTER_RAISE": "0.7 = a triggering descending glyph may be lifted by "
    "up to 70% of its own descender depth (1.0 lifts until its lowest point sits exactly at the "
    "baseline, 0.0 forbids raising). Cascades label/job; job-config supplies the shop default.",
    "DEFAULT_DESCENDING_CHARACTER_CLEARANCE": "0.0 = the relief triggers only when the two "
    "engraved strokes would touch (the stroke floor); a unitless factor of that floor, so 0.3 "
    "demands 30% extra air and the requirement scales with the cutter width (reads the same at "
    "every text size). Cascades label/job; job-config supplies the shop default.",
    "DEFAULT_TEXT_COLOR": "Implicit stroke-color layer of text that omits `text_color` "
    "(never cascades; a job-level `text_color` is rejected). 'none' cannot be specified "
    "explicitly.",
    "DEFAULT_FONT": "Font fallback when unset at line/label/job level (and when job-config "
    "font is unset). Must be a valid font_registry name: a PLT-extracted catalog `font_name` key "
    "(arc-native) or a fonts/ TTF basename; run `generate_schema_docs.py --show-fonts`.",
    "DEFAULT_FONT_NAME": "Registry-level default font name (font_registry.DEFAULT_FONT_NAME); "
    "resolution.DEFAULT_FONT mirrors it.",
    "DEFAULT_SC_SCALE": "0.7 = a small-caps font (a font name ending in ' SC', a synthetic "
    "variant of the base font) renders ASCII lowercase a-z as the base font's uppercase glyph "
    "uniformly shrunk to 70% of the cap height, top-down (the glyph's own bottom stays in "
    "place, its top descends). Uppercase and caseless characters engrave at full size and the "
    "nominal `text_height` is untouched (no cutter change). 1.0 renders the variant identically "
    "to its base font; the field is inert on a non-SC font. Cascades line/label/job; job-config "
    "supplies the shop default.",
    "DEFAULT_HOLE_DIAMETER": "Drill-hole diameter when a hole entry omits 'diameter' (a "
    "job-config `hole_diameter` fills hole entries too).",
    "DEFAULT_PLATE_WIDTH": "Auto-allocated (unbounded mode) default plate width when job-config "
    "`plate_width` is unset. Required from config when a job-config is in play and plates are "
    "undeclared.",
    "DEFAULT_PLATE_HEIGHT": "Auto-allocated (unbounded mode) default plate height when job-config "
    "`plate_height` is unset. Required from config when a job-config is in play and plates are "
    "undeclared.",
    "DEFAULT_SUPERSUBSCRIPT_DOWNSCALE": "0.5 = a bare `<sup>`/`<sub>` markup run engraves its glyphs "
    "uniformly shrunk to 50% of the line's size, and the baseline shift derives from the same "
    "number, centering the shrunken glyph on the line it belongs to: a superscript rises "
    "$1 - d/2 = 0.75$ cap heights (its centre lands exactly on the capline) and a subscript drops "
    "$d/2 = 0.25$ cap heights (its centre lands on the baseline). The argumented forms "
    "`<sup:0.3>`/`<sub:-0.2>` set the shift explicitly in cap-height units (bound [-1.0, 1.0]) and "
    "apply no scaling, so this field is inert on them. A downscaled run engraves with the cutter "
    "for its downscaled height (the `<scale:N>` ladder), so it lands on its own per-cutter layer. "
    "Bound [0.2, 1.0]. Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_STRIKETHROUGH_OFFSET_FRACTION": "`None` = an inline `<s>` strikethrough centres its "
    "centerline stroke on the cap-band midline (half the rendered cap height), the "
    "classic mid-height strike. An explicit value is the stroke's height as a "
    "fraction of the rendered cap height (`capline - baseline`) ABOVE the baseline "
    "(0.0 = the stroke sits on the baseline, 1.0 = on the capline). The stroke spans each "
    "struck run's ink width and is cut with the run's own text cutter; unlike the "
    "underline it is NEVER broken, so a descender punches through it (no clearance, no "
    "break test). Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_STRIKETHROUGH_BREAK_SPACES": "False = an inline `<s>` strikethrough draws "
    "one continuous stroke across the whole struck run, inter-word spaces included. "
    "True ends the stroke at each space, so every word gets its own strike spanning its "
    "own ink and the space stays bare. Cascades line/label/job; job-config supplies the "
    "shop default.",
    "DEFAULT_V_CENTER_CHARS": "'' = the auto-apply is OFF by default (every "
    "pre-feature line renders bit-identically); job-config.json ships the shop set "
    "'-:–—=<>' = the characters auto-centred vertically between the baseline and "
    "the capline: every text character occurring in this string is raised "
    "or lowered (a pure vertical translate) so its own ink is centred on the cap-band "
    "midline (half the rendered cap height above the baseline) -- the characters a font "
    "typically draws too high (hyphen, colon, en/em dash, '=', '<', '>'). The inline "
    "`<vc>...</vc>` markup tag applies the same centering to any other characters it wraps. "
    "An empty string disables the auto-apply (the `<vc>` tag keeps working on its own). "
    "Cascades line/label/job; job-config supplies the shop default.",
    "DEFAULT_BULLET_STRING": "Bullet-list marker used when `bullet_string` is unset at every tier. The "
    "derived bullet glyph (`fonts/glyph_transforms.py`), engraved by every PLT "
    "catalog font except the symbol fonts. Cascades item -> list block -> label "
    "-> job -> `job-config.json`; an explicit empty string engraves no marker.",
    "DEFAULT_COUNTER_PREFIX": "String prepended to each enumerate counter when `counter_prefix` is unset "
    "at every tier (empty = no prefix).",
    "DEFAULT_COUNTER_START_INDEX": "First counter value of an enumerate list when `counter_start_index` is "
    "unset at every tier.",
    "DEFAULT_COUNTER_STYLE": "Counter style of an enumerate list when `counter_style` is unset at every "
    "tier (the `decimal` value of `schema.CounterStyle`). One of `decimal`, `lower_alpha`, `upper_alpha`, `lower_roman`, `upper_roman`.",
    "DEFAULT_COUNTER_SUFFIX": "String appended to each enumerate counter when `counter_suffix` is unset "
    "at every tier (empty = no suffix).",
    "DEFAULT_DESCENDING_CHARACTER_RECIPROCAL_SCALE": "Deepest top-down downscale permitted for the would-be-colliding glyphs on "
    "the FOLLOWING line (`1.0` = reciprocal downscaling forbidden, the "
    "historical behavior; `0.5` = squeezed to half height). The lower glyphs "
    "are scaled about their own lowest ink point, so their lowest point never "
    "moves; they share the relief with the descending glyph through the same "
    "ramp driving its downscale/raise. Bound to `[0.2, 1.0]` by the schema.",
    "DEFAULT_FALLBACK_ADVANCE_FRACTION": "Multiplier on the bounding-box-width fallback advance (no y-overlap or "
    "missing envelopes). 1.0 = the left glyph's own width.",
    "DEFAULT_HTML_BRACKETS": "Delimiter pair for the inline markup syntax (`<i>` italic and future "
    "tags): an even-length string whose first half is the left delimiter and "
    'second half the right (`"<>"` -> `<` / `>`). Text that legitimately '
    "contains chevrons opts out by declaring a pair absent from its data; a "
    "bracketed body that is not a registered tag engraves verbatim. The forward "
    "slash is only special inside the delimiters (`</i>`), never elsewhere. "
    "See `plt_optimizer.generate.markup`.",
    "DEFAULT_H_MARGIN": "Horizontal margin fall back to margin, then the default. "
    'Both are None to indicate "unset"; resolution logic fills them in.',
    "DEFAULT_V_MARGIN": "Vertical margin fall back to margin, then the default. "
    'Both are None to indicate "unset"; resolution logic fills them in.',
    "DEFAULT_ITALIC_ANGLE": "Slant angle (degrees) for italic markup: PLT-extracted glyphs (and TTF "
    "glyphs with no native italic face) are sheared about the baseline, "
    "$x' = x + y * tan(angle)$, so the baseline stays fixed and the glyph "
    "leans right. Bound to [0, 45] by the schema; 0 = upright (shear skipped).",
    "DEFAULT_KERNING_MIN_GAP_FRACTION": "Extra air added to every kerned pair advance on top of the "
    "cutter + character-spacing clearance, as a fraction of the rendered cap "
    "height (capline - baseline). 0.0 = no extra gap.",
    "DEFAULT_KERNING_PENETRATION_SCALE": "Multiplier on the detected windowed penetration (PLT-extracted fonts). "
    "1.0 keeps the geometric penetration; >1.0 over-kerns tight pairs.",
    "DEFAULT_KERNING_MAX_RECESSION_FRACTION": "Cap on how far a kerned pair may recede below its un-kerned "
    "advance, as a fraction of the cap-to-baseline distance (PLT-extracted "
    "fonts). The un-kerned advance is the leading glyph's real ink width - "
    "bounding box AND envelope extremes, so a negative side bearing counts - "
    "plus one engraved pair diameter. 1.0 imposes no cap (the dilated "
    "silhouette term alone decides how far a pair closes); 0.0 switches "
    "recession off, so no pair advances by less than its un-kerned ink advance. "
    "Pairs whose contact is vertical stacking (the `4`'s diagonal over the `L` "
    "foot, a hyphen under a bowl) get no engraved air from the advance until the "
    "trailing glyph clears the leading glyph's ink extent, above which air grows "
    "1:1; the cap moves such a pair over that knee and leaves a pair that never "
    "receded that far untouched.",
    "DEFAULT_KERNING_RECESSION_SCALE": "Multiplier on a *recessed* (negative) detected penetration (PLT-extracted "
    "fonts). 1.0 keeps the geometric recession (the historical linear "
    "behavior); 0.0 makes a recessed pair advance by nothing beyond the "
    "`min_glyph_width_fraction` floor, so the penetration dial only tightens "
    "pairs whose silhouettes overlap.",
    "DEFAULT_KERNING_WINDOW_FRACTION": "Kerning window (fraction of the rendered text height, in [0.0, 1.0]). "
    "For PLT-extracted fonts. Each envelope sample compares against the "
    "opposite silhouette within +/- (half of this fraction) of the text "
    "height and the effective penetration is the worst windowed "
    "penetration, so staggered pokes widen the advance; "
    "0.0 reproduces the historical same-height maximum-penetration kerning.",
    "DEFAULT_LABEL_SHAPE": "Fallback label boundary shape when the `type` cascade resolves to unset. "
    "See :attr:`plt_optimizer.generate.schema.LabelAttributes.type`.",
    "DEFAULT_LIST_MARKER_GAP_FRACTION": "Gap between a list marker and its text, as a fraction of the line's "
    "rendered cap height, when `list_marker_gap_fraction` is unset at every "
    "tier. The marker column is the widest marker of the list plus this gap.",
    "DEFAULT_MIN_GLYPH_WIDTH_FRACTION": "Global minimum glyph advance width (as a fraction of the rendered cap "
    "height, capline - baseline) for PLT-extracted fonts. "
    "The profile-envelope kerning floors each pair's advance at this fraction "
    "of the cap height, capped by the left glyph's own width; 0.0 means pure "
    "envelope kerning.",
    "DEFAULT_OPTIMIZE_LINE_CONTENT_MAX_LINES": "Ceiling on the consecutive lines one reflow group may use. `None` (the "
    "default) is *unset*: the group reflows across its existing lines and never "
    "gains one. The option is growth-only -- a numeric value may ADD lines to a "
    "label (the group starts at its existing line count and grows while its lines "
    "still need horizontal compression) and never removes any. Consumed by "
    ":mod:`plt_optimizer.generate.line_content`.",
    "DEFAULT_ROUNDED_RECTANGLE_FRACTION": "Fallback rectangular-border corner rounding fraction when the "
    "`rounded_rectangle_fraction` cascade resolves to unset (see "
    ":attr:`plt_optimizer.generate.schema.LabelAttributes.rounded_rectangle_fraction`). "
    "`0.0` is the sharp rectangle, bit-identical to the historical border.",
    "DEFAULT_RELIEF_ENGRAVING": "Fallback relief-engraving permission when the "
    "`relief_engraving` cascade resolves to unset at every tier (see "
    ":attr:`plt_optimizer.generate.schema.LabelAttributes.relief_engraving`). "
    "`False` = the label engraves normally (text strokes as grooves).",
    "DEFAULT_RELIEF_ENGRAVING_QUALITY": "Fallback relief detail preset when the "
    "`relief_engraving_quality` cascade resolves to unset at every tier (see "
    ":attr:`plt_optimizer.generate.schema.LabelAttributes.relief_engraving_quality`). "
    "`'medium'` = a two-cutter ladder (largest background cutter + the finest "
    "tool for counters and corners). Inert when `relief_engraving_cutters` is "
    "specified.",
    "DEFAULT_RELIEF_ENGRAVING_PRESERVE_BORDER": "Fallback relief border mode when "
    "the `relief_engraving_preserve_border` cascade resolves to unset at every "
    "tier (see "
    ":attr:`plt_optimizer.generate.schema.LabelAttributes.relief_engraving_preserve_border`). "
    "`False` = the relief fills the label edge to edge and the coarsest relief "
    "cutter engraves the border outline inset by its own radius (the EngraveLab "
    "reference behavior).",
    "DEFAULT_RELIEF_ENGRAVING_STROKE_OVERLAP_PERCENT": "Fallback relief raster "
    "row overlap percent when the `relief_engraving_stroke_overlap_percent` "
    "cascade resolves to unset at every tier (see "
    ":attr:`plt_optimizer.generate.schema.LabelAttributes.relief_engraving_stroke_overlap_percent`). "
    "`60.0` = the EngraveLab reference grid (row pitch $d \\cdot (1 - "
    "overlap/100)$ = $0.4d$).",
    "DEFAULT_ROUNDED_RECTANGLE_PROPORTIONAL": "Fallback proportional-rounding flag when the "
    "`rounded_rectangle_proportional` cascade resolves to unset (see "
    ":attr:`plt_optimizer.generate.schema.LabelAttributes.rounded_rectangle_proportional`). "
    "`False` uses one identical rounding distance on every side (the shorter "
    "edge determines it).",
    "DEFAULT_SPACE_WIDTH_FRACTION": "Space advance (PLT-extracted fonts) as a fraction of the rendered text "
    "height: a space advances `DEFAULT_SPACE_WIDTH_FRACTION * text_height + "
    "character_spacing`.",
    "DEFAULT_UNDERLINE_BREAK_CLEARANCE_FRACTION": "Extra air at each underline break, as a fraction of the rendered cap "
    "height (capline - baseline). Each cut is padded horizontally by `0.5 * cutter + fraction * cap height` "
    "(the half cutter is the glyph stroke's own half-width -- the ink is a centerline), so the engraved air "
    "between a descending glyph's stroke and the underline's cut edge is exactly this clearance (0.0 = the cut "
    "sits at the ink). Independent of the offset (which decides which glyphs break); this adds air at the break "
    "itself. The code fallback is 0.0 (the historical cut); job-config.json supplies the shop default. See "
    "`plt_optimizer.generate.underline`.",
    "DEFAULT_UNDERLINE_BREAK_SPACES": "Whether an underline (`<u>`) breaks at the spaces between words. `False` "
    "(the default) draws one continuous underline across the whole underlined run "
    "(spaces included, broken only by descending glyphs); `True` ends the "
    "underline at each space, so every word gets its own underline spanning its "
    "own ink and the inter-word space stays bare. The code fallback is `False` "
    "(the historical continuous underline); job-config.json supplies the shop "
    "default. See `plt_optimizer.generate.label_renderer._underline_render_gate`.",
    "DEFAULT_UNDERLINE_OFFSET_FRACTION": "Extra air for underline markup (`<u>`) as a fraction of the rendered "
    "cap height (capline - baseline). The underline is a centerline stroke cut with the line's own text cutter, "
    "positioned `cutter diameter + fraction * cap height` below the baseline, so the engraved underline's top "
    "edge floats exactly `fraction * cap height` below the engraved baseline stroke. The break test is strictly "
    "horizontal: a glyph breaks the underline where its ink crosses the underline's centerline (dipping past "
    "`cutter diameter + fraction * cap height` below the baseline), so the offset alone decides which glyphs break. "
    "0.0 = the underline's top edge touches the baseline stroke and gaps only where strokes truly cross. See "
    "`plt_optimizer.generate.underline`.",
    "DEFAULT_V_CENTER_BY_CONTENT": "Vertical centering mode for a label's text block. `False` (the default) "
    "centers the block by its **baseline-to-capline band** -- the band spans the"
    " lowest baseline to the highest capline, so the visible text is optically"
    " centered and descenders hang into the bottom margin, where the descending-"
    " character relief handles them against the bottom border. `True` centers by"
    " the block's **rendered ink** (the historical behavior): the deepest"
    " descender is charged to the block, so a line carrying descenders rides high"
    " in the label. Band centering is active only when the descending-character"
    " relief is enabled (see `center_text_by_band`); with the relief off nothing"
    " would adjust the descenders, so ink centering is kept. Label-level only --"
    " centering is a property of the stacked block, never of one line, so the"
    " field is deliberately absent from `TextLine`/`TextAttributes`.",
}


# ---------------------------------------------------------------------------
# Schema builders (pure functions of the Pydantic models -> drift-testable)
# ---------------------------------------------------------------------------


def _model_schema(model: Any) -> dict[str, Any]:
    """Render a model's JSON Schema as published to editors and docs.

    Every numeric field of the job input models also accepts a math
    expression string (``width: 5/16``, ``text_height: "sqrt(2)/2"`` — see
    :mod:`plt_optimizer.generate.expr_fields`), so the published type is
    widened to include ``string``. Without this the editor flags a valid
    expression red, and the generated schema tables advertise a narrower
    contract than the pipeline enforces. Constraints, defaults and
    descriptions are preserved; see :func:`widen_numeric_schema`.

    Args:
        model: A pydantic model class (``JobSpec``, ``JobSetSpec``,
            ``JobDefaults``, ...).

    Returns:
        The widened JSON Schema document (a fresh copy; the model is
        untouched).
    """
    return widen_numeric_schema(model.model_json_schema())


def build_job_spec_schema() -> str:
    """Render the `job:` mapping JSON Schema as deterministic pretty JSON.

    Returns:
        Pretty-printed JSON Schema text for :class:`JobSpec` (trailing
        newline included).
    """
    return json.dumps(_model_schema(JobSpec), indent=2) + "\n"


def build_jobset_schema() -> str:
    """Build the JSON Schema for a jobset YAML's root ``jobset:`` mapping.

    Returns:
        Pretty-printed JSON Schema text for :class:`JobSetSpec` (trailing
        newline included).
    """
    return json.dumps(_model_schema(JobSetSpec), indent=2) + "\n"


def build_job_config_schema() -> str:
    """Render the `job-config.json` JSON Schema as deterministic pretty JSON.

    The editor-only `$schema` property (the `JobDefaults.schema_ref` alias)
    is stripped: `$schema` is a reserved JSON Schema keyword, and this
    document is the hover source editors consult, so it must describe the
    config's real fields only.

    Returns:
        Pretty-printed JSON Schema text for :class:`JobDefaults` (trailing
        newline included).
    """
    schema = _model_schema(JobDefaults)
    schema.get("properties", {}).pop("$schema", None)
    return json.dumps(schema, indent=2) + "\n"


# ---------------------------------------------------------------------------
# Markdown rendering helpers
# ---------------------------------------------------------------------------


def _ref_name(ref: str) -> str:
    """Return the bare definition name of a `$ref` pointer.

    Args:
        ref: A JSON Schema `$ref` such as `"#/$defs/HoleSpec"`.

    Returns:
        The trailing name (`"HoleSpec"`).
    """
    return ref.rsplit("/", 1)[-1]


def _type_label(node: dict[str, Any]) -> str:
    """Render a compact, AI-readable type label for a schema node.

    Args:
        node: A JSON Schema fragment (property or item position).

    Returns:
        A markdown-table-safe type string, e.g. `float \\| null`,
        `list[HoleSpec]` or `line \\| word` (pipes escaped).
    """
    return _pipe_escape(_type_label_raw(node))


def _type_label_raw(node: dict[str, Any]) -> str:
    """Build the unescaped type label for a schema node (see `_type_label`).

    Args:
        node: A JSON Schema fragment (property or item position).

    Returns:
        The raw type string, possibly containing `|` separators.
    """
    if "$ref" in node:
        return _ref_name(node["$ref"])
    if "anyOf" in node:
        parts = [_type_label_raw(sub) for sub in node["anyOf"] if sub.get("type") != "null"]
        nullable = any(sub.get("type") == "null" for sub in node["anyOf"])
        label = " | ".join(parts)
        return f"{label} | null" if nullable else label
    if "enum" in node:
        return " | ".join(f"`{value}`" for value in node["enum"])
    if node.get("type") == "array":
        return f"list[{_type_label_raw(node.get('items', {}))}]"
    return _TYPE_NAMES.get(str(node.get("type")), "?")


def _pipe_escape(text: str) -> str:
    """Escape `|` characters so a string survives a markdown table cell.

    Args:
        text: Raw text possibly containing pipes.

    Returns:
        The text with every `|` replaced by `\\|`.
    """
    return text.replace("|", "\\|")


def _constraints_label(node: dict[str, Any]) -> str:
    """Render numeric constraints (`ge`/`le`/`gt`/`lt`) as `>=0` etc.

    Args:
        node: A JSON Schema fragment (constraints may sit directly on it or
            inside its sole non-null `anyOf` branch).

    Returns:
        A space-joined constraint string, or an em dash when unconstrained.
    """
    if "anyOf" in node:
        branches = [sub for sub in node["anyOf"] if sub.get("type") != "null"]
        if len(branches) == 1:
            node = branches[0]
    parts: list[str] = []
    if "minimum" in node:
        parts.append(f">={node['minimum']:g}")
    if "maximum" in node:
        parts.append(f"<={node['maximum']:g}")
    if "exclusiveMinimum" in node:
        parts.append(f">{node['exclusiveMinimum']:g}")
    if "exclusiveMaximum" in node:
        parts.append(f"<{node['exclusiveMaximum']:g}")
    return " ".join(parts) if parts else "—"


def _default_label(node: dict[str, Any], required: bool) -> str:
    """Render a property's default value for the markdown table.

    Args:
        node: The property schema node.
        required: Whether the property is required (no default shown then).

    Returns:
        `required` for required fields, `null (unset)` for unsettable
        optional fields, otherwise the JSON literal.
    """
    if required:
        return "**required**"
    default = node.get("default", None)
    if "default" not in node or default is None:
        return "null (unset)"
    return f"`{json.dumps(default)}`"


def _md_cell(text: str) -> str:
    """Escape a string for use inside a markdown table cell.

    Args:
        text: Raw text (may contain newlines or pipes).

    Returns:
        Single-line, pipe-escaped text.
    """
    return text.replace("\n", " ").replace("|", "\\|").strip()


def _model_description(node: dict[str, Any]) -> str:
    """Return a model description with the docstring `Attributes:` block cut.

    The field tables already document every attribute, so the docstring
    attribute list is dropped; everything before `Attributes:` (and any
    `Example:` section) is kept.

    Args:
        node: A `$defs` model schema node.

    Returns:
        The trimmed single-paragraph-friendly description (may be empty).
    """
    description: str = node.get("description", "")
    for marker in ("\nAttributes:", "\nAttributes :"):
        if marker in description:
            description = description.split(marker, 1)[0]
    return description.strip()


def _enum_value_descriptions(node: dict[str, Any]) -> dict[str, str]:
    """Map enum values to their docstring descriptions.

    Pydantic puts the `Attributes:` docstring block of the Enum class into
    the schema `description`; member names are normalised to values by
    lowercasing and swapping underscores for hyphens (`TOP_LEFT` ->
    `top-left`).

    Args:
        node: An enum schema node.

    Returns:
        Mapping of enum value -> description (empty when unparseable).
    """
    description = node.get("description", "")
    if "Attributes:" not in description:
        return {}
    block = description.split("Attributes:", 1)[1]
    result: dict[str, str] = {}
    current: Optional[str] = None
    # Member names are matched against enum VALUES, and the two conventions
    # differ: `TOP_LEFT` is spelled `top-left` by some enums and `top_left` by
    # others (the packing terms). Register both spellings so neither renders as
    # a blank table row.
    aliases: list[str] = []
    for line in block.splitlines():
        match = re.match(r"^    (\w+): (.+)$", line)
        if match:
            # Local `key`: `current` is declared Optional[str] for the
            # continuation branch below, and a loop-carried Optional is not a
            # dict key as far as the type checker is concerned.
            base = match.group(1).lower()
            aliases = [base, base.replace("_", "-")]
            current = base
            for alias in aliases:
                result[alias] = match.group(2)
        elif current and re.match(r"^        \S", line):
            for alias in aliases:
                result[alias] += " " + line.strip()
    return result


def _render_model(name: str, node: dict[str, Any], *, heading: bool = True) -> str:
    """Render one model section (description + field table).

    Args:
        name: The model name (`$defs` key or root).
        node: The model schema node.
        heading: When True (default), prefix the section with an `###`
            heading; the root model renders without one.

    Returns:
        A markdown section (heading optional).
    """
    required = set(node.get("required", []))
    lines = [f"### `{name}`", ""] if heading else []
    description = _model_description(node)
    if description:
        lines += [description, ""]
    lines += [
        "| Field | Type | Default | Constraints | Description |",
        "|---|---|---|---|---|",
    ]
    for field_name, field_node in node.get("properties", {}).items():
        lines.append(
            f"| `{field_name}` | {_type_label(field_node)} | "
            f"{_default_label(field_node, field_name in required)} | "
            f"{_constraints_label(field_node)} | {_md_cell(field_node.get('description', ''))} |"
        )
    return "\n".join(lines)


def _render_enum(name: str, node: dict[str, Any]) -> str:
    """Render one enum section (description + value table).

    Args:
        name: The enum name (`$defs` key).
        node: The enum schema node.

    Returns:
        A markdown section starting with an `###` heading.
    """
    lines = [f"### `{name}`", ""]
    description = _model_description(node)
    if description:
        lines += [description, ""]
    value_docs = _enum_value_descriptions(node)
    lines += ["| Value | Description |", "|---|---|"]
    for value in node.get("enum", []):
        lines.append(f"| `{value}` | {_md_cell(value_docs.get(value, ''))} |")
    return "\n".join(lines)


def _scrape_constants() -> dict[str, str]:
    """Collect the resolved fallback constants from pipeline source files.

    Values are read from source (`resolution.py`, `schema.py` directly;
    `layout.py` by regex to avoid importing its matplotlib-transitive
    chain), so the rendered table can never show stale numbers.

    Returns:
        Mapping of constant name -> literal value as source text.
    """
    constants: dict[str, str] = {
        name: repr(getattr(resolution, name))
        for name in dir(resolution)
        if name.startswith("DEFAULT_")
    }
    constants["DEFAULT_HOLE_DIAMETER"] = repr(DEFAULT_HOLE_DIAMETER)
    layout_source = (REPO_ROOT / "plt_optimizer" / "generate" / "packing" / "layout.py").read_text(
        encoding="utf-8"
    )
    for match in re.finditer(r"^(DEFAULT_PLATE_\w+): [^=]+= (.+)$", layout_source, re.MULTILINE):
        constants[match.group(1)] = match.group(2).strip()
    return constants


#: Heading of the tool-options section -- the ONLY part of `JOB_SPEC.md`
#: rendered from `job-config.json` values. The docs drift test compares
#: everything before this heading byte-exact and excludes the table, so
#: retuning `job-config.json` can never break the pin (config-value
#: immunity -- see tests/AGENTS.md).
TOOL_OPTIONS_HEADING = "## Available Tool Options"

#: Start of the `JOB_CONFIG.md` sections rendered from the live
#: `job-config.json` (the field audit's key-presence column + the tool-options
#: table). Everything before this heading is byte-pinned; everything from it
#: onward is excluded, so retuning OR adding/removing keys in the shop config
#: can never break the pin (config-value immunity -- see tests/AGENTS.md).
CONFIG_DYNAMIC_HEADING = "## Field audit (live shop config)"


def split_tool_options(markdown: str) -> tuple[str, str]:
    """Split rendered markdown into the model part and the tool-options part.

    The model part (everything before :data:`TOOL_OPTIONS_HEADING`) is derived
    from the Pydantic models, the enums and the code fallback constants; the
    tool-options part is derived from `job-config.json`. The drift test
    pins the first byte-exact and ignores the second.

    Args:
        markdown: A `JOB_SPEC.md` render (the committed file or a fresh build).

    Returns:
        `(model_part, options_part)`; `options_part` is `""` when the
        document carries no tool-options section.
    """
    index = markdown.find(TOOL_OPTIONS_HEADING)
    if index < 0:
        return markdown, ""
    return markdown[:index], markdown[index:]


def split_config_tool_options(markdown: str) -> tuple[str, str]:
    """Split a `JOB_CONFIG.md` render into pinned and live-config parts.

    The pinned part (everything before :data:`CONFIG_DYNAMIC_HEADING`) is
    derived purely from the model, the enums and the code fallback
    constants. The live part (the field audit's key-presence column + the
    tool-options table) is derived from `job-config.json` and excluded from
    the byte-pin (config-value immunity).

    Args:
        markdown: A `JOB_CONFIG.md` render (committed file or fresh build).

    Returns:
        `(pinned_part, live_part)`; `live_part` is `""` when the document
        carries no audit heading.
    """
    index = markdown.find(CONFIG_DYNAMIC_HEADING)
    if index < 0:
        return markdown, ""
    return markdown[:index], markdown[index:]


def _load_tool_options() -> dict[str, Any]:
    """Load tool_options metadata from job-config.json.

    Returns:
        Dict of tool_options from job-config.json, or empty dict if
        job-config.json is not found or has no tool_options.
    """
    config_path = REPO_ROOT / "job-config.json"
    if not config_path.exists():
        return {}
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        tool_options: dict[str, Any] = config.get("tool_options", {})
        return tool_options
    except (OSError, json.JSONDecodeError):
        return {}


def _format_tool_options_markdown(tool_options: dict[str, Any]) -> list[str]:
    """Format tool_options as markdown table rows for the reference.

    Args:
        tool_options: Dict of tool_options from job-config.json.

    Returns:
        List of markdown lines for the tool_options reference section.
    """
    if not tool_options:
        return []

    lines = [
        TOOL_OPTIONS_HEADING,
        "",
        "These options control HPGL header commands prepended to PLT files.",
        "Each can be set at the job level via `tool_options` dict in the job YAML;",
        "defaults come from `job-config.json` with separate values for text vs",
        "borders/holes layers. All numeric options are clamped to their configured",
        "bounds with a WARNING logged if clamped.",
        "",
        "| Key | Command | Type | Units | Text Default | Borders/Holes Default |",
        "|---|---|---|---|---|---|",
    ]

    for key in sorted(tool_options.keys()):
        option = tool_options[key]
        command = option.get("command", "?")
        param_type = option.get("type", "?")
        units = option.get("units", "")

        default = option.get("default", {})
        if isinstance(default, dict):
            text_default = str(default.get("text", "—"))
            bh_default = str(default.get("borders_holes", "—"))
        else:
            text_default = str(default) if default is not None else "—"
            bh_default = text_default

        # Add range if available
        range_suffix = ""
        if param_type in ("int", "float"):
            min_val = option.get("min")
            max_val = option.get("max")
            if min_val is not None and max_val is not None:
                range_suffix = f" [{min_val}–{max_val}]"

        units_cell = f"{units}{range_suffix}" if range_suffix else units
        row = f"| `{key}` | `{command}` | {param_type} | {units_cell} | {text_default} | {bh_default} |"
        lines.append(row)

    lines.append("")
    return lines


def build_job_spec_markdown() -> str:
    """Render the complete generated markdown reference.

    Returns:
        The full `JOB_SPEC.md` text (deterministic; trailing newline
        included).
    """
    schema = _model_schema(JobSpec)
    defs: dict[str, Any] = schema.get("$defs", {})
    enum_names = [name for name in _ENUM_ORDER if name in defs] + sorted(
        name for name in defs if "enum" in defs[name] and name not in _ENUM_ORDER
    )
    model_names = [name for name in _MODEL_ORDER if name in defs] + sorted(
        name for name in defs if "enum" not in defs[name] and name not in _MODEL_ORDER
    )

    lines: list[str] = [
        "# YAML Job Specification — Generated Reference",
        "",
        "<!--",
        "AUTO-GENERATED by docs/schema/generate_ai_docs.py — DO NOT EDIT.",
        "Regenerate:  uv run python docs/schema/generate_ai_docs.py",
        "Pinned by:   tests/test_job_spec_docs.py",
        "Semantics that a schema cannot express (job forms, cascade rules,",
        "replacement-file expansion, examples) live in the thematic sub-skills",
        "of this category: ../../`<theme>`/references/semantics.md.",
        "-->",
        "",
        "A job YAML file is a single top-level `job:` mapping; its value validates",
        "against the `JobSpec` model below. The machine-readable contract is",
        "[`job_spec.schema.json`](job_spec.schema.json) (this file's source of truth);",
        "`job-config.json` shop defaults validate against",
        "[`job_config.schema.json`](job_config.schema.json).",
        "",
        "Validation entry point: `plt_optimizer.generate.schema.parse_yaml(path)`",
        "(raises `ValueError`; `JobConfigError` for job-config violations). Every",
        "numeric field is in **inches**. Every model rejects unknown keys",
        "(`additionalProperties: false`): a misspelled field fails loudly with",
        "its exact path (e.g. `labels.0.content.0.tex_height`) instead of being",
        "silently ignored.",
        "",
        "## Root model: `job:` mapping",
        "",
        _render_model("JobSpec", schema, heading=False),
        "",
        "## Models",
        "",
    ]
    for name in model_names:
        lines += [_render_model(name, defs[name]), ""]

    lines += ["## Enums", ""]
    for name in enum_names:
        lines += [_render_enum(name, defs[name]), ""]

    lines += [
        "## Resolved fallback defaults",
        "",
        "When a cascading attribute is unset everywhere in its cascade (and no",
        "`job-config.json` supplies it), these hard-coded fallbacks apply",
        "(scraped from `resolution.py` / `schema.py` / `layout.py`). A value in",
        "`job-config.json` always takes precedence over a fallback; the YAML spec",
        "always beats the config.",
        "",
        "| Constant | Value | Note |",
        "|---|---|---|",
    ]
    for name, value in sorted(_scrape_constants().items()):
        lines.append(f"| `{name}` | `{value}` | {_md_cell(_FALLBACK_NOTES.get(name, '—'))} |")

    required_fields = sorted(REQUIRED_WHEN_UNCONFIGURED)
    lines += [
        "",
        "## Required-when-unconfigured (job-config gate)",
        "",
        "When a `--job-config` path is in play, these fields must be supplied by",
        "the config **or** the job spec (job level, or on every label); missing",
        "everywhere aborts parsing with `JobConfigError`:",
        "",
    ]
    lines += [f"- `{name}`" for name in required_fields]
    lines += [
        "- `plate_width` / `plate_height` (enforced separately: needed whenever",
        "  plates are undeclared, i.e. unbounded auto-allocation)",
        "",
        "Without a config path (direct API / test callers), every field keeps its",
        "fallback above and nothing is required.",
        "",
    ]

    # Add tool_options reference section if available in job-config.json
    tool_options = _load_tool_options()
    if tool_options:
        lines += _format_tool_options_markdown(tool_options)

    return "\n".join(lines)


def build_jobset_markdown() -> str:
    """Render the generated `JOBSET.md` reference for the batch spec.

    Returns:
        The full markdown text (deterministic; trailing newline included).
    """
    schema = _model_schema(JobSetSpec)
    defs: dict[str, Any] = schema.get("$defs", {})
    lines: list[str] = [
        "# YAML Jobset Specification — Generated Reference",
        "",
        "<!--",
        "AUTO-GENERATED by docs/schema/generate_ai_docs.py — DO NOT EDIT.",
        "Regenerate:  uv run python docs/schema/generate_ai_docs.py",
        "Pinned by:   tests/test_job_spec_docs.py",
        "Semantics that a schema cannot express (the merge plan, the gate",
        "rules, the output tree, the per-job reports) live in",
        "../../../../../docs/plans/jobset.md (the shipped jobset contract) and",
        "the module docstrings of plt_optimizer/generate/jobset.py.",
        "-->",
        "",
        "A jobset YAML file is a single top-level `jobset:` mapping: a list of",
        "**complete job files** (each a normal `job:` spec) packed as one batch.",
        "The machine-readable contract is",
        "[`jobset.schema.json`](jobset.schema.json); every member validates",
        "against [`job_spec.schema.json`](job_spec.schema.json) on its own.",
        "",
        "```yaml",
        "# batch.yaml - paths are relative to this file; order is the layout order",
        "jobset:",
        '  - job: "job-a.yaml"',
        '  - job: "job-b.yaml"',
        "```",
        "",
        "Run it with `plt-optimizer generate batch.yaml`: the `jobset:` root",
        "is auto-detected and runs the batch pipeline.",
        "Pre-flight it with `python scripts/validate_job_spec.py batch.yaml`",
        "(exit 0 on warnings, 1 on a gate error).",
        "",
        "Validation entry point: `plt_optimizer.generate.jobset.parse_jobset_yaml",
        "(path)` (raises `ValueError`; a `job:` root is refused by `parse_yaml`, a",
        "`jobset:` root is refused by `parse_jobset_yaml` — the two spec kinds are",
        "never interchangeable). Both models reject unknown keys",
        "(`additionalProperties: false`), and a jobset cannot nest a jobset.",
        "",
        "Emission is per **tool**, not per job: a shared plate writes one",
        "borders/holes file per cutter and one text file per pen and colour, and",
        "jobs that share a tool and its `tool_options` are engraved in one run",
        "(the `tool_options` header block is prepended per segment, so every job's",
        "strokes keep their own parameters inside the shared file). Jobs that give",
        "the same cutter *different* `tool_options` cannot share a run: the layer",
        "splits per signature and the batch warns that the cutter engraves the",
        "sheet once per signature. A layer's filename token is the lone owner's",
        "job id, or the batch id when the layer is shared.",
        "",
        "## What a jobset shares, and what stays per job",
        "",
        "| Per job (unchanged) | Shared by the batch |",
        "|---|---|",
        "| cascade, fonts, markup, cutter sizes, hole placement, relief | the pool of plates (one packing pass) |",
        "| `generation_report/` + `summary.txt` (its own `usage`) | the plate proofs `pdf/*_all_*` (every label outlined in its job's colour) |",
        "| its own label/plate ids (plain in its own files) | a shared sheet: each plate is engraved as one toolpath segment per tool |",
        "",
        "The composite ids (`<job_key>::<label_id>`, `plate:<n>::<job_key>`) are",
        "internal only — the schema accepts plain ids. `plt_optimizer.generate.",
        "jobset.build_jobset_plan` produces the namespaced specs plus a",
        "`JobProvenance` side table mapping every composite id back to its job.",
        "",
        "## Gate (checked before the batch packs)",
        "",
        "`evaluate_jobset_gate` fails the batch (**hard errors**, all listed in one",
        "message) when members declare a different `layout` — the fill order of a",
        "shared sheet is one setting for the whole pool, so `columns` and `rows`,",
        "or a rectpack mode and a `*-simple` grid fill, cannot mix — or when a",
        "member declares one plate id twice (namespacing makes that ambiguous).",
        "`build_jobset_plan` fails the batch the same way when a member file is",
        "missing, is itself a jobset (jobsets do not nest), is listed twice, or",
        "fails to parse, expand, validate or resolve (the stage names the member).",
        "",
        "The batch **warns** and continues when a pool-wide setting disagrees:",
        "`allow_rotation` and the job-level plate clearance take the first member",
        "in file order for the whole pool. Members declaring the same",
        "`(width, height, material)` sheet geometry get an informational line —",
        "those sheets are pooled and packed as one. A `plate_id` pin the pool",
        "cannot honour (its plate is not in the merged list, or the batch runs",
        "unbounded with no declared plates at all) is named in a warning and",
        "dropped, so the label packs in the pool instead of reserving a sheet",
        "nothing packs onto.",
        "",
        "## Root model: `jobset:` mapping",
        "",
        _render_model("JobSetSpec", schema, heading=False),
        "",
        "## Models",
        "",
    ]
    for name in sorted(defs):
        if "enum" in defs[name]:
            continue
        lines += [_render_model(name, defs[name]), ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# JOB_CONFIG.md builder (shop-config human reference)
# ---------------------------------------------------------------------------


def _config_schema() -> dict[str, Any]:
    """Return the `JobDefaults` JSON Schema with `$schema` stripped.

    Returns:
        The schema document used for every `JOB_CONFIG.md` render.
    """
    schema = _model_schema(JobDefaults)
    schema.get("properties", {}).pop("$schema", None)
    return schema


def _load_config_keys() -> set[str]:
    """Load the top-level key set of the repo `job-config.json`.

    Only KEY PRESENCE is ever rendered (config-value immunity: the shop
    retunes values freely; a pinned artifact must never embed one).

    Returns:
        Set of top-level keys, empty when the file is missing/unreadable.
    """
    config_path = REPO_ROOT / "job-config.json"
    if not config_path.exists():
        return set()
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return set()
    return set(data) if isinstance(data, dict) else set()


def config_group_problems() -> list[str]:
    """Verify the config field grouping is an exact partition.

    Every rendered `JobDefaults` property must appear in exactly one section
    (Meta, `_CONFIG_META_FIELDS`, or one `_CONFIG_GROUP_FIELDS` group), and
    every grouped name must be a real property. A new field with no group
    must fail a test, not silently vanish from the docs (the same failure
    mode `_FALLBACK_NOTES` guards for constants).

    Returns:
        Human-readable problems (empty when the partition is sound).
    """
    properties = _config_schema().get("properties", {})
    problems: list[str] = []
    counts: dict[str, int] = {}
    for name in _CONFIG_META_FIELDS:
        counts[name] = counts.get(name, 0) + 1
    for group, fields in _CONFIG_GROUP_FIELDS.items():
        if group not in _CONFIG_THEME_ORDER:
            problems.append(f"unknown config group: {group}")
        if group not in _CONFIG_GROUP_TITLES:
            problems.append(f"config group has no title: {group}")
        for name in fields:
            counts[name] = counts.get(name, 0) + 1
    for name, count in sorted(counts.items()):
        if count > 1:
            problems.append(f"config field in {count} groups: {name}")
        if name not in properties:
            problems.append(f"grouped field is not a JobDefaults property: {name}")
    for name in sorted(properties):
        if name in _CONFIG_HIDDEN_FIELDS:
            continue
        if name not in counts:
            problems.append(f"JobDefaults property in no config group: {name}")
    return problems


def build_job_config_markdown() -> str:
    """Render the complete generated `job-config.json` reference.

    Pinned sections (model-derived only): intro (shop-tier semantics), a Meta
    table, one field table per thematic group (rows byte-identical to
    `JOB_SPEC.md` because both render through :func:`_render_model`), the
    enums the config references, and the required-when-unconfigured gate.

    Live sections (below :data:`CONFIG_DYNAMIC_HEADING`, excluded from the
    byte-pin): the field audit table (every field, its type, its code
    fallback, and whether the repo `job-config.json` sets it -- key presence
    only, never a value) and the tool-options table.

    Returns:
        The full `JOB_CONFIG.md` text (deterministic; trailing newline
        included).
    """
    schema = _config_schema()
    properties: dict[str, Any] = schema.get("properties", {})
    defs: dict[str, Any] = schema.get("$defs", {})
    configured = _load_config_keys()
    constants = _scrape_constants()

    def fallback_label(field_name: str) -> str:
        constant = f"DEFAULT_{field_name.upper()}"
        return f"`{constants[constant]}`" if constant in constants else "—"

    def set_label(field_name: str) -> str:
        return "**set**" if field_name in configured else "unset"

    def table_for(fields: list[str]) -> str:
        node = {
            "properties": {name: properties[name] for name in fields if name in properties},
            "required": [],
        }
        return _render_model("JobDefaults", node, heading=False)

    lines: list[str] = [
        "# `job-config.json` Shop Defaults — Generated Reference",
        "",
        "<!--",
        "AUTO-GENERATED by docs/schema/generate_ai_docs.py — DO NOT EDIT.",
        "Regenerate:  uv run python docs/schema/generate_ai_docs.py",
        "Pinned by:   tests/test_job_spec_docs.py",
        "Semantics that a schema cannot express (cascade mechanics, tool",
        "option usage, troubleshooting) live in the thematic sub-skills of",
        "this category: ../../`<theme>`/references/semantics.md.",
        "-->",
        "",
        "`job-config.json` is the shop tier of the generate pipeline: its",
        "values are injected as the top-most (job/plate) layer of the cascade,",
        "so every label may still override them, and a field set to `null` (or",
        'omitted) means "no configured default" — the code fallback applies.',
        "Precedence: job YAML > `job-config.json` > code fallback. All units",
        "are **inches**. Every key is validated at load against",
        "[`job_config.schema.json`](job_config.schema.json) (this file's source",
        "of truth): unknown keys and out-of-range values fail the run with",
        "every problem listed at once.",
        "",
        'Add `"$schema": "./docs/skills/engraving-jobs/engraving-job-complete-reference/references/job_config.schema.json"`',
        "to a config file to get per-field hover documentation in a JSON-aware",
        "editor (the path is relative to the config file; for a config kept",
        "outside the repo, copy the schema beside it or use a `file:` URI).",
        "",
        "Sections below the `Field audit` heading are rendered from the live",
        "`job-config.json` (key presence and tool options) and are excluded from",
        "the docs byte-pin; everything above is derived purely from the model.",
        "",
        "## Meta",
        "",
        table_for(list(_CONFIG_META_FIELDS)),
        "",
        "## Fields by topic",
        "",
    ]
    for group in _CONFIG_THEME_ORDER:
        fields = _CONFIG_GROUP_FIELDS.get(group)
        if not fields:
            continue
        lines += [f"### {_CONFIG_GROUP_TITLES[group]}", "", table_for(list(fields)), ""]

    enum_names = [name for name in _ENUM_ORDER if name in defs and "enum" in defs[name]]
    enum_names += sorted(name for name in defs if "enum" in defs[name] and name not in enum_names)
    lines += [
        "## Enums",
        "",
        "Enumerations accepted by the config's fields (shared with the job",
        "spec — see `JOB_SPEC.md` for the full set).",
        "",
    ]
    for name in enum_names:
        lines += [_render_enum(name, defs[name]), ""]

    required_fields = sorted(REQUIRED_WHEN_UNCONFIGURED)
    lines += [
        "## Required-when-unconfigured (job-config gate)",
        "",
        "When a `--job-config` path is in play, these fields must be supplied by",
        "the config **or** the job spec (job level, or on every label); missing",
        "everywhere aborts parsing with `JobConfigError`:",
        "",
    ]
    lines += [f"- `{name}`" for name in required_fields]
    lines += [
        "- `plate_width` / `plate_height` (enforced separately: needed whenever",
        "  plates are undeclared, i.e. unbounded auto-allocation)",
        "",
        "Without a config path (direct API / test callers), every field keeps its",
        "code fallback and nothing is required.",
        "",
        CONFIG_DYNAMIC_HEADING,
        "",
        "Every configurable field, its code fallback (the value used when the",
        "field is unset everywhere), and whether the repo `job-config.json`",
        "currently sets it (key presence only — the shop retunes values freely,",
        "so no value from that file is embedded in this document). This section",
        "and the tool-options table below are rendered from the live config and",
        "excluded from the docs byte-pin.",
        "",
        "| Field | Type | Code fallback | In shop config | Group |",
        "|---|---|---|---|---|",
    ]
    group_of: dict[str, str] = dict.fromkeys(_CONFIG_META_FIELDS, "Meta")
    for group, fields in _CONFIG_GROUP_FIELDS.items():
        for name in fields:
            group_of[name] = group
    for field_name, node in properties.items():
        lines.append(
            f"| `{field_name}` | {_type_label(node)} | {fallback_label(field_name)} | "
            f"{set_label(field_name)} | {group_of.get(field_name, '—')} |"
        )
    lines.append("")

    tool_options = _load_tool_options()
    if tool_options:
        lines += _format_tool_options_markdown(tool_options)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Write all generated artifacts into the reference skill's references/."""
    REF_SKILL_REFERENCES.mkdir(parents=True, exist_ok=True)
    artifacts = {
        JOB_SPEC_JSON: build_job_spec_schema(),
        JOBSET_JSON: build_jobset_schema(),
        JOB_CONFIG_JSON: build_job_config_schema(),
        JOB_SPEC_MD: build_job_spec_markdown(),
        JOBSET_MD: build_jobset_markdown(),
        JOB_CONFIG_MD: build_job_config_markdown(),
    }
    for path, content in artifacts.items():
        path.write_text(content, encoding="utf-8")
        print(f"wrote {path.relative_to(REPO_ROOT)} ({len(content.splitlines())} lines)")


if __name__ == "__main__":
    main()
