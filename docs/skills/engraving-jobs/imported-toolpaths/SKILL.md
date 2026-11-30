---
name: imported-toolpaths
description: 'Engrave a pre-existing PLT file as one content item, scaled and rotated. Use when: including authored artwork (a logo, a symbol, a graphic) in a label; reusing a toolpath that is not text; sizing or rotating an imported graphic on a label; shifting an imported graphic off its line; cutting the rapid travel inside a many-contour imported graphic; engraving a file whose own stroke order is deliberate. Keywords: toolpath, import, plt, hpgl, artwork, logo, graphic, scale, rotation, translate, offset, pre-existing, optimize, optimization, reorder, stroke-order, rapid-travel, pre-pass, stitch.'
version: 1.0.0
metadata:
  hermes:
    category: engraving-jobs
    tags: [plt, engraving, toolpath, generate]
---

# Imported Toolpaths

## When to use

- including authored artwork (a logo, a symbol, a graphic) in a label
- reusing a toolpath that is not text
- sizing or rotating an imported graphic on a label
- shifting an imported graphic off its line
- cutting the rapid travel inside a many-contour imported graphic
- engraving a file whose own stroke order is deliberate

## Fields

| Field | Type | Default | Constraints | Tiers | Description |
|---|---|---|---|---|---|
| `toolpath_overflow_policy` | ToolpathOverflowPolicy \| null | null (unset) | — | job / label | How a `toolpath` content item that overflows the label's content area (the label inside its margins) fails: `warn` records the overflow on the job's warnings and engraves the item as authored, so the proof image decides; `error` aborts the job at resolve time. An item whose ink overflows the label's OUTLINE fails under both policies. Cascades job -> plate -> label; unset (`null`) falls back to `job-config.json` then `warn`. See `toolpath`. |
| `toolpath` | str \| null | null (unset) | — | content entry | Path to a PLT/HPGL file whose geometry engraves as this content item (e.g. `art/logo.plt`), for artwork that is authored rather than typed. A relative path resolves against the job specification's directory first, then the current working directory (a jobset folder resolves each member against that member's own file, and separators authored on Windows — `art\logo.plt` — are accepted). Mutually exclusive with `text`, `itemize` and `enumerate`. The file is read at its device scale (1016 plotter units per inch) in the device frame (`+y` downward, the convention of the files this pipeline engraves), mirrored upright, and stacked on its own line below the item above it, aligned by `text_h_alignment`. Its native arcs are preserved and its size is never compressed: it engraves with the label's text cutter unless `cutter_size` is declared, `scale`/`rotation` and `translate_x`/`translate_y` are the only size/pose knobs, an item larger than the label's content area is checked at resolve time and, per `toolpath_overflow_policy`, warns (the default) or fails the job; ink that overflows the label's outline always fails the job, and relief-engraved labels reject `toolpath` items. Every pen of the source file merges into this item's single cutter/color layer. |
| `scale` | float \| null | null (unset) | >=0.01 | content entry | Uniform size multiplier of a `toolpath` item: `1.0` (the default when unset) engraves the file at its natural size, `0.5` halves it, `2.0` doubles it. Accepted on a `toolpath` item only -- text lines are sized by `text_height`, never by this field. Must be at least 0.01. |
| `rotation` | float \| null | null (unset) | >-360 <360 | content entry | Rotation of a `toolpath` item in degrees, clockwise positive as viewed, about the geometry's bounding-box center; the default when unset is `0.0` (no rotation) and the value must lie inside `(-360.0, 360.0)`. Accepted on a `toolpath` item only. The ROTATED bounding box is what stacks on the line and what the label's content area must contain, so turning a wide logo 90 degrees makes it a tall item. |
| `translate_x` | float \| null | null (unset) | — | content entry | Horizontal offset of a `toolpath` item in inches: positive moves the engraved ink RIGHT, negative LEFT, the default when unset being `0.0` (no offset). Accepted on a `toolpath` item only. Applied AFTER `scale` and `rotation`, in the LABEL's axes (a rotated item still shifts right, not along its own axis), on top of the position `text_h_alignment` gives it. The magnitude must not exceed the job's largest plate dimension (the bound of a physical sheet); the shifted ink is what the fit gate measures and what the next line is spaced from. |
| `translate_y` | float \| null | null (unset) | — | content entry | Vertical offset of a `toolpath` item in inches: positive moves the engraved ink DOWN the label, negative UP, the default when unset being `0.0` (no offset). Accepted on a `toolpath` item only. Applied AFTER `scale` and `rotation`, in the LABEL's axes, from the baseline the item is stacked on -- the item still owns its own line, so a downward offset spends room in the gap BELOW it and the next line is pushed down to keep the requested `line_spacing`. The magnitude must not exceed the job's largest plate dimension. |
| `optimize_toolpath` | bool \| null | null (unset) | — | content entry | Run the full stroke-level optimization pre-pass on a `toolpath` item: every stroke of the imported file becomes one routing node (no chunking), the strokes are re-ordered and re-oriented to shorten the rapid travel between them, and tip-to-tail junctions are stitched into one continuous cut. The default when unset is `true`; set it to `false` to engrave the file's own stroke order verbatim — the escape hatch for artwork whose order is authored on purpose. Accepted on a `toolpath` item only. It reorders and reverses strokes and removes redundant pen-ups; it never breaks, fractures, merges overlapping ink, or moves a point, so the item's bounding box (and therefore its placement) is unchanged. The run log and `generation_report/report.json` report the rapid travel before and after. |

## Enums

### `ToolpathOverflowPolicy`

How an imported `toolpath` item that overflows the label's margins fails.

`warn` (the default) records the overflow on the job's warning stream and
engraves the item as authored, leaving the call to the proof image: the
check can only ever be conservative about artwork it does not model, and a
shop that knows the art fits should not have its job aborted. `error` keeps
the historic behaviour -- the job fails at resolve time. An item whose ink
overflows the label's OUTLINE (not merely its margin box) fails the job
under both policies: that engraves off the label.

| Value | Description |
|---|---|
| `warn` |  |
| `error` |  |

## Example

A typed line above a scaled, rotated imported graphic.

```yaml
job:
  name: "Imported artwork"
  width: 4.0
  height: 3.0
  margin: 0.25
  text_height: 0.5
  content:
    - text: "SERVICED"
    - toolpath: "art/logo.plt"
      scale: 0.5
      rotation: 90
      text_h_alignment: center
```

## Pitfalls

- A `toolpath` item engraves the file's geometry as-authored: it is never font-rendered, never horizontally compressed and never resized to fit, so every text knob (`font`, `text_height` sizing, markup, kerning, the bold ladder, `max_h_compress`, `cutter_downsize`, `placeholder`) is rejected on the entry.
- A relative path resolves against the job specification's directory first, then the current working directory — the same rule a replacement-text file uses. A missing, unparseable, or pen-up-only file fails the job naming the label, the content index and the path.
- The file is read at the plotter's device scale (1016 units per inch, so a 3048-unit-wide rectangle is 3.0 inches) in the device frame (`+y` downward, the convention of the files this pipeline engraves) and mirrored upright; a file authored `+y` upward imports upside-down, and its native arcs are preserved rather than flattened.
- `rotation` turns the item clockwise as viewed about its own center, and the ROTATED bounding box is what stacks on the line and what the content area must contain — turning a 3.0 x 2.0 item 90 degrees makes it a 2.0 x 3.0 item. An item larger than the label's content area fails the job (reduce `scale`, rotate it, enlarge the label, or reduce its margins).
- The item is its own line, stacked below the entry above it and aligned by `text_h_alignment`; its bottom edge sits on the line's baseline, so it behaves like a descender-free line. There is no `x`/`y` translation slot.
- A relief-engraved label rejects a `toolpath` item, and every pen of the source file merges into the single cutter/color layer the item engraves with (the label's text cutter unless `cutter_size` says otherwise).
- By default (`optimize_toolpath: true`) the imported strokes are optimized before the item is placed: every stroke becomes one routing node with no chunking, the nodes are re-ordered and re-oriented to shorten the rapid travel between them, and tip-to-tail junctions are stitched into one continuous cut. It reorders and re-orients only - no point moves, no curve is flattened, the engraved bounds are bit-for-bit unchanged - and a pass that cannot beat the file's own order is declined, so the import never engraves a slower path than the one it authored.
- Set `optimize_toolpath: false` to engrave the file's stroke order verbatim. That is the escape hatch for artwork whose order is deliberate (an authored engraving sequence, a fill laid in a designed direction, a cut list a downstream process expects) and it is also what makes a many-stroke import cost nothing to pre-process. A label-level `optimize_toolpath` is the default for its items; an item-level value wins.

## Read next

- `references/semantics.md` — the full semantics for this topic: mechanisms, thresholds, tier interactions and worked examples the tables above cannot express. Read it before authoring anything non-trivial in this area.
- `references/snippets.yaml` — more YAML fragments for this topic.
- [`../engraving-job-complete-reference/references/JOB_SPEC.md`](../engraving-job-complete-reference/references/JOB_SPEC.md) — exhaustive field/enum/default reference for the whole spec.
- [`../engraving-job-complete-reference/references/JOB_CONFIG.md`](../engraving-job-complete-reference/references/JOB_CONFIG.md) — exhaustive reference for the `job-config.json` shop-default fields.
- [`../engraving-job-complete-reference/references/job_spec.schema.json`](../engraving-job-complete-reference/references/job_spec.schema.json) — machine-readable schema for structural validation.
- Related skills: [line-stacking-and-reflow](../line-stacking-and-reflow/SKILL.md); [cutters](../cutters/SKILL.md); [job-forms](../job-forms/SKILL.md).
