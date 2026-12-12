---
name: packing-priority-tuning
description: '`packing_priority` orders the measures a packing competes on; each term has a `<term>_band` of slack so a preference only wins ties that are close, and `rotation_arms` widens the field of layouts the ranking gets to judge. Use when: a packing is efficient but the wrong shape; labels rotate when they should stay upright; an equally full layout is preferred upright; a plate is left half empty; the right edge of a plate sticks out past its neighbours; comparing two rankings on one spec before committing. Keywords: packing_priority, material_band, head_fill_band, head_coverage_band, plate_fill_band, coverage_band, fill_axis_band, cross_axis_band, ink_bbox_band, rotations_band, rotation_arms, rotation, ranking, band, slack, overhang, rectangular, upright, utilisation, greedy, head sheet.'
version: 1.0.0
metadata:
  hermes:
    category: engraving-jobs
    tags: [plt, engraving, toolpath, generate]
---

# Tuning How Candidate Layouts Are Ranked

## When to use

- a packing is efficient but the wrong shape
- labels rotate when they should stay upright
- an equally full layout is preferred upright
- a plate is left half empty
- the right edge of a plate sticks out past its neighbours
- comparing two rankings on one spec before committing

## Fields

| Field | Type | Default | Constraints | Tiers | Description |
|---|---|---|---|---|---|
| `packing_priority` | list[PackingTerm] | null (unset) | — | job | The ordered list of measures a packing is judged by, most important first; each term has a `<term>_band` slack so a preference only wins ties that are genuinely close. Default: ['material', 'plate_fill', 'coverage', 'fill_axis', 'cross_axis', 'ink_bbox', 'rotations'] -- least plate material, then the most saturated plate, then loose fill/extent tolerance, then upright. The list must be non-empty and free of duplicates; terms left out never decide. 'material' first is the safe default: the plate list is fixed and paid for, so no layout should be accepted for paying more plate. Cascades job -> plate -> layout plan, and the 'rotations' term is inert on the simple grid layouts (they never rotate). |
| `rotation_arms` | ? | `0` | >=0 | job | How many sizes of the rotation-arm ladder the packing ensemble tries (0 = off, the default; 4 = try arms of 1, 2, 3 and 5 labels). The ensemble's rotation candidates are all-or-nothing -- everything upright, or everything free to turn -- so a plan that stands a couple of specific labels upright has no candidate. An arm pre-rotates the largest labels and re-runs the ensemble; its plan only wins if this policy's ranking prefers it, so arms can add a plan and never remove one. Each arm costs roughly one extra ensemble sweep, so this is a packing-time-for-packing-quality dial, and raising it can only change a job's layout for the better. See the packing-priority-tuning skill. |
| `packing_tail_arms` | ? | `2` | >=0 <=2 | job | How far the tail-plate rotation search goes (2 = the default; 0 = off). The rotation arm stands up a PREFIX of the area-sorted order, so it cannot express 'stand up the two widest labels and leave the bigger ones flat' -- the shape a tail plate with one wide label in it needs. 1 adds every single label among the tail's 19 largest, 2 also adds every pair of its 12 largest. Each candidate re-packs the tail and only wins if this policy's ranking prefers it, so the search can add a plan and never remove one. Measured on 62 specs: 28 accept such a plan and lose 80 rotations between them, at about 1.5x the packing time of the tail group. See the packing-priority-tuning skill. |
| `material_band` | ? | `0.0` | >=0 | job | Slack on the 'material' term, as a fraction of one plate's area: two plans whose plate material differs by at most this tie, and the next term decides. 0.0 (default) is exact -- a plan never buys a preference with extra plate material. |
| `head_fill_band` | ? | `0.1` | >=0 | job | Slack on the 'head_fill' term, as a fraction of the fill axis (0.1 default), measured on the FIRST plate: plans whose head plate fills within a tenth of the axis of each other tie, so the term gates on 'is plate 1 essentially full' instead of trading inches of head fill. Only decides when 'head_fill' is in `packing_priority`; 0.0 is exact. |
| `head_coverage_band` | ? | `0.05` | >=0 | job | Slack on the 'head_coverage' term, as a fraction of one plate's area (0.05 default), measured on the FIRST plate. Only decides when 'head_coverage' is in `packing_priority`; 0.0 is exact. |
| `plate_fill_band` | ? | `0.25` | >=0 | job | Slack on the 'plate_fill' term, as a fraction of the fill axis (0.25 default): plates filled to within a quarter of the axis of each other tie. 0.0 is exact. |
| `coverage_band` | ? | `0.15` | >=0 | job | Slack on the 'coverage' term, as a fraction of one plate's area (0.15 default): plans covering within 15 points of one plate's area of each other tie. 0.0 is exact. |
| `fill_axis_band` | ? | `0.15` | >=0 | job | Slack on the 'fill_axis' term, as a fraction of the fill axis (0.15 default). 0.0 is exact. |
| `cross_axis_band` | ? | `0.3` | >=0 | job | Slack on the 'cross_axis' term, as a fraction of the cross axis (0.30 default): a plan up to 30 % wider on the least-filled plate still ties, which is what lets an upright plan win a narrow plate savings. 0.0 is exact. |
| `ink_bbox_band` | ? | `0.05` | >=0 | job | Slack on the 'ink_bbox' term, as a fraction of one plate's area (0.05 default). 0.0 is exact. |
| `rotations_band` | ? | `1.0` | >=0 | job | Slack on the 'rotations' term, counted in labels (1.0 default): a plan using one more rotated label still ties, so rotation is a cosmetic tiebreak. Raise it (or move 'rotations' up the list) to prefer upright engraving. 0.0 is exact. |
| `packing_priority` | list[PackingTerm] \| null | null (unset) | — | plate | Per-plate packing-ranking override (None = inherit the job value): the ordered list of measures a packing is judged by, most important first. See the job-level `packing_priority`. One packing pass ranks by exactly one policy, so a pool of plates must agree. |
| `rotation_arms` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the job-level `rotation_arms`: how many rotation-arm sizes the ensemble tries for this plate's group. See the job-level `rotation_arms`. |
| `packing_tail_arms` | ? \| null | null (unset) | >=0 <=2 | plate | Per-plate override for the job-level `packing_tail_arms`: how far the tail-plate rotation search goes on this plate's group (0 = off, 1 = single-label arms, 2 = singles and pairs). See the job-level `packing_tail_arms`. |
| `material_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'material' band: plans within this fraction of one plate's area tie on material. See the job-level `material_band`. |
| `head_fill_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'head_fill' band (fraction of the fill axis, measured on the FIRST plate). See the job-level `head_fill_band`. |
| `head_coverage_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'head_coverage' band (fraction of one plate's area, measured on the FIRST plate). See the job-level `head_coverage_band`. |
| `plate_fill_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'plate_fill' band: plans whose fill extents differ by at most this fraction of the fill axis tie. See the job-level `plate_fill_band`. |
| `coverage_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'coverage' band: plans within this fraction of one plate's area tie on coverage. See the job-level `coverage_band`. |
| `fill_axis_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'fill_axis' band (fraction of the fill axis). See the job-level `fill_axis_band`. |
| `cross_axis_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'cross_axis' band (fraction of the cross axis). See the job-level `cross_axis_band`. |
| `ink_bbox_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'ink_bbox' band: plans within this fraction of one plate's area tie on ink envelope. See the job-level `ink_bbox_band`. |
| `rotations_band` | ? \| null | null (unset) | >=0 | plate | Per-plate override for the 'rotations' band, counted in labels: plans using at most this many more rotations tie. See the job-level `rotations_band`. |

## Enums

### `PackingTerm`

One measure a packing plan is ranked by, in `packing_priority` order.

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

| Value | Description |
|---|---|
| `material` | Nominal plate area consumed (plate area x plates used). The plate list is fixed and paid for, so this stays first by default. plate list is fixed and paid for, so this stays first by default. Band unit: fraction of one plate's area. Band unit: fraction of one plate's area. |
| `head_fill` | How far along the fill axis the *first* plate reaches - the greedy counterpart of `plate_fill`, which reads the least-filled plate. Use it at the head of the priority to fill plate 1 to the brim and spill onto the rest. Band unit: fraction of the fill axis. |
| `head_coverage` | Label area over plate area on the *first* plate - the greedy counterpart of `coverage`. Band unit: fraction of one plate's area. |
| `plate_fill` | How far along the fill axis the *least*-filled plate reaches (plate 1 saturates first -- the shop runs full sheets and one short one). Band unit: fraction of the fill axis. |
| `coverage` | Label area over plate area on the least-covered plate; the 'engrave a full sheet, keep the scrap' measure. It tolerates a 'engrave a full sheet, keep the scrap' measure. It tolerates a partly-filled last plate, which a raw extent measure punishes. partly-filled last plate, which a raw extent measure punishes. Band unit: fraction of one plate's area. Band unit: fraction of one plate's area. |
| `fill_axis` | Extent along the fill axis on the least-filled plate (the raw version of `plate_fill`, no area weighting). Band unit: fraction of the fill axis. |
| `cross_axis` | Extent along the *other* axis on the least-filled plate; laterally compact plates, the anti-overhang term. Band unit: fraction of the cross axis. |
| `ink_bbox` | Total ink envelope across plates (bounding box of everything that engraves). Band unit: fraction of one plate's area. |
| `rotations` | Number of rotated labels. A cosmetic tiebreak by default; raise its band, or move it up, to prefer upright engraving. raise its band, or move it up, to prefer upright engraving. Band unit: labels (1.0 = one rotation is a tie). Band unit: labels (1.0 = one rotation is a tie). |

## Example

Rotation only wins when it buys real plate material, at the job level.

```yaml
job:
  name: "Upright First"
  font: helv1
  packing_priority:
    - material
    - plate_fill
    - coverage
    - fill_axis
    - cross_axis
    - ink_bbox
    - rotations
  rotations_band: 0.0
  content:
    - text: "UPRIGHT FIRST"
```

## Pitfalls

- Nine measures, spelled out in the `PackingTerm` enum below and ranked best first by the default: plate material consumed, how full each plate is along the fill axis (plate 1 first), label coverage of the plate, how far the least-filled plate reaches on the fill axis, how far it reaches the other way, the ink envelope (what the plate really occupies) and the rotation count. Two more read the FIRST plate alone -- `head_fill` and `head_coverage` -- for shops that want plate 1 filled to the brim before anything spills; the defaults leave them out because the rest of the list rewards spreading labels onto the emptiest plate instead. Plain-English synonyms -- sheets, utilisation, waste, upright -- are NOT accepted: a job-level typo is a hard validation error, so copy the names.
- A term left out of `packing_priority` never decides anything. Dropping the rotation term is how a shop says rotation may win whenever it pays; keeping it last is the measured default, which keeps labels upright whenever the packing is equally good and rotates them when it clearly is not.
- A band is slack, not a target: plans whose difference on a term fits inside one band tie and the next term decides. Units are per term -- `material_band` and `ink_bbox_band` are a fraction of ONE plate's area, `plate_fill_band`, `head_fill_band`, `fill_axis_band` and `cross_axis_band` are a fraction of the plate's extent on that axis, `coverage_band` and `head_coverage_band` are a fraction of the plate and `rotations_band` is a label count. 0.0 compares exactly, which is how the ranking behaved before bands existed -- and a 0.1 inch difference then outranked a 6 inch one.
- A band can only make a term LAZIER, never invert a shipped difference: a packing that really uses less material, or leaves a plate a whole label row short, is still separated at the default bands. Widening slack trades measured efficiency for shape, so change one band at a time.
- The defaults are measured over the shop's real specs (71 of them, `docs/packing-ranking-defaults.md`): they keep every spec's plate count and plate material while preferring the squarer, less overhanging layout. The canonical order is also the shipped one, so a spec that declares nothing ranks material first and rotation last.
- Rotation is a hand operation: every turned label is a re-fixture on the plotter. That is why the rotation term is in the list at all, and why it is the cheapest term to move.
- The ranking can only choose among layouts it is SHOWN. The ensemble offers two rotation shapes -- every label free to turn, and every label locked upright -- so a job where standing exactly two labels up lets all the rest stay upright has no layout that says so. `rotation_arms: n` adds candidates that do: it pre-rotates the largest 1, 2, 3, 5, ... labels (the first `n` sizes) and re-runs the ensemble, and each arm competes against the same incumbent, so an arm can only ever ADD a layout, never remove one. The cost is packing time -- one extra ensemble sweep per arm, about 9x at `rotation_arms: 4` (0.05s -> 0.45s on a 434-label job), which is noise next to rendering. It is 0 (off) by default because the gain is shape, not material: measured over the shop's specs, `rotation_arms: 4` tightened the ink envelope on the jobs that needed it (a 23.1in plate edge down to 14.1in) and cut the rotation count, at no plate-count cost. Raise it on a job whose plate has a ragged right edge, and measure with the harness.
- Measure a change before shipping it: `uv run python scripts/packing_policy_report.py --policy <list> --all-specs` prints plates, material, ink envelope, coverage, the widest plate and its overhang for every spec, and a `--check-equivalence` pass pins that a policy reproduces a recorded plate map.

## Read next

- `references/semantics.md` — the full semantics for this topic: mechanisms, thresholds, tier interactions and worked examples the tables above cannot express. Read it before authoring anything non-trivial in this area.
- `references/snippets.yaml` — more YAML fragments for this topic.
- [`../engraving-job-complete-reference/references/JOB_SPEC.md`](../engraving-job-complete-reference/references/JOB_SPEC.md) — exhaustive field/enum/default reference for the whole spec.
- [`../engraving-job-complete-reference/references/JOB_CONFIG.md`](../engraving-job-complete-reference/references/JOB_CONFIG.md) — exhaustive reference for the `job-config.json` shop-default fields.
- [`../engraving-job-complete-reference/references/job_spec.schema.json`](../engraving-job-complete-reference/references/job_spec.schema.json) — machine-readable schema for structural validation.
- Related skills: [plates-layout-and-packing](../plates-layout-and-packing/SKILL.md); [cascade-and-config](../cascade-and-config/SKILL.md); [running-and-troubleshooting](../running-and-troubleshooting/SKILL.md).
