# Tuning How Candidate Layouts Are Ranked — semantics

This is the contract behind `packing_priority`. The tables in `../SKILL.md` list
the fields; this file is what you need to change a ranking on purpose and predict
what it will do to a plate.

## What the ranker actually does

Packing does not search for one layout. For every group of labels it builds an
**ensemble** of complete layouts — every packing algorithm/sort combination in
`PACK_CONFIGS` (and `PACK_CONFIGS_COLUMNS` for the `columns` frame), each run in
both axis orientations, plus the flush grids and the selective-rotation arms — and
keeps the best. `packing_priority` is the definition of *best*.

Three steps, in `plt_optimizer/generate/packing/layout.py`:

1. **Measure** each plan into `_PlanMetrics`: plate area consumed, per-plate fill
   ratio along the fill axis, per-plate label-area coverage, the least-filled
   plate's extent on each axis, the ink envelope, the rotated-label count.
2. **Read** the priority list, most important term first, and quantize each term
   to its band (see below).
3. **Compare** the resulting tuples lexicographically. The first term whose
   quantized value differs decides; everything below it is a tiebreak that nobody
   sees.

The layout's `layout` mode fixes the frame: in `columns` the fill axis is the
plate **height** (plates fill top-to-bottom), in `rows` it is the plate
**width**. `fill_axis` / `plate_fill` and `cross_axis` follow that frame, so the
same priority list means "fill down, keep it narrow" in one job and "fill across,
keep it short" in the other.

## Band semantics

A band is slack. Two plans whose quantized term values land in the same band are
equal on that term, and the next term gets to decide. The boundary is exclusive: a
difference *below* one band ties, a difference of a whole band separates — read a
band as "how much of this term I give away for free", one step short of a full band.
That is what makes the list read the way it does: `rotations_band: 1.0` means one
rotation is already a point, so a plan that ties on every measure above it loses to
the upright plan. Concretely, a term is
quantized in steps of

```
band × (one plate's area   for material, ink_bbox and head_coverage
        the plate's fill-axis extent for plate_fill, head_fill and fill_axis
        the plate's cross-axis extent for cross_axis
        1.0                 for coverage (the value is already a ratio)
        1 label             for rotations)
```

Read the units, they are the whole trick: `plate_fill_band: 0.25` is *a quarter of
the plate's height* on a 16" plate — four inches — and `ink_bbox_band: 0.05` is
*a twentieth of one plate* — 1.9 sq ft on a 24×16 sheet. `0.0` is not "ignore the
term": it compares exactly, at the resolution floor the ranking has always used
(1e-4 sq in, 1e-6 ratio, one label). To drop a term from the ranking, leave it out
of `packing_priority`.

Two properties make this safe to tune:

- **A band can only make a term lazier.** Quantization is monotone, so widening a
  band absorbs shipped differences; it can never invert one. A plan that really
  uses less plate material is still the winner at any band on any other term —
  which is why `material_band` defaults to `0.0` and the plate list stays
  untouched.
- **A structural gap is wider than a band.** The defaults were measured so that
  "one plate is a full label row short" separates, while "this plan fills the axis
  three-tenths of an inch better" does not. That is the line between *inefficient*
  and *equally optimal*.

Behind the banded prefix sits an **exact tail** — the plate-fill vector, the
coverage vector, the two axis ratios, the ink envelope, compared at float
resolution. Plans that tie on every declared term are still ordered
deterministically, so a spec keeps producing byte-identical output run after run.
Never treat the tail as a tuning surface: it exists for reproducibility, and any
term you want to matter belongs in the priority list.

## The nine terms, in shop English

| Term | What it measures | Direction | Band unit | Shop reading |
|---|---|---|---|---|
| `material` | plate area consumed (plates used × plate area) | less | one plate's area | "How many sheets did I buy?" Fixed, paid-for inventory — first by default. |
| `head_fill` | how far the **first** plate reaches along the fill axis | more | the fill axis | "Is plate 1 engraved full before anything spills?" The saturate-plate-1 goal, and the only term that scores it. Off the default list — see the note below. |
| `head_coverage` | label area over plate area on the **first** plate | more | one plate's area | "Is plate 1 packed with ink?" The area version of `head_fill`: it prefers dense over merely tall. |
| `plate_fill` | how far the *least*-filled plate reaches along the fill axis | more | the fill axis | "Is any plate left short?" A **minimum** across plates, so it rewards spreading labels onto the emptiest sheet — the opposite of filling plate 1 first. |
| `coverage` | label area over plate area on the least-covered plate | more | one plate's area | "Is there ink on it, or is it stretched thin?" Also a minimum: it tolerates a partly-filled last plate, which a raw extent punishes. |
| `fill_axis` | the least-filled plate's reach on the fill axis | more | the fill axis | The raw, area-blind version of `plate_fill`. |
| `cross_axis` | that plate's reach the other way | less | the cross axis | "Does this plate's right edge stick out past its neighbours?" The anti-overhang term. |
| `ink_bbox` | total ink envelope across plates | less | one plate's area | What the plate really occupies, gaps included. |
| `rotations` | labels turned 90° | less | labels | Hand setup. Every turned label is a re-fixture on the plotter. |

Four of the nine (`plate_fill`, `coverage`, `fill_axis`, `cross_axis`) read the
**worst** plate, which is what a balanced, no-plate-left-short packing wants. Two
(`head_fill`, `head_coverage`) read the **first** plate, which is what a shop that
runs full sheets and one short one wants. They are not the same objective and the
difference is not small: on a job that fills two plates to 0.974 / 0.453, the plan
that fills plate 1 harder (0.997 / 0.430) *loses* to `plate_fill` and `coverage`
and *wins* on `head_fill` / `head_coverage`. The default list keeps the worst-plate
reading; put the head terms ahead of `plate_fill` to ask for full sheets first:

```yaml
packing_priority: [material, head_fill, head_coverage, plate_fill, coverage, fill_axis, cross_axis, ink_bbox, rotations]
```

A term left out of the list never decides anything. Dropping `rotations` is how a
shop says *rotation may win whenever it pays*; keeping it last — the default — says
*keep labels upright when the packing is equally good, rotate when it clearly is
not*.

## Where the policy comes from

`packing_priority` and the seven bands cascade **job → plate**. One packing pass
ranks by exactly one policy, so the plates in a pool must agree: the first plate's
declaration wins and a pool that declares different policies logs a warning.
Job-level values are what you will normally set; the plate-level fields exist for
a plate that genuinely wants a different ranking (a scrap sheet packed for
leftover width, say) and are inherited by every plate when unset.

`job-config.json` carries the shop-level defaults for all eight fields, so a spec
that declares nothing packs with the shop's agreed ranking. The shipped code
defaults and the shop defaults are the same numbers today:

| Field | Default | Why |
|---|---|---|
| `packing_priority` | `material, plate_fill, coverage, fill_axis, cross_axis, ink_bbox, rotations` | The order the packer has always effectively used, with rotation promoted from "first, at every cost" to last-but-present. |
| `material_band` | `0.0` | Exact. No layout is ever accepted for paying more plate. |
| `head_fill_band` | `0.1` | A tenth of the fill axis of head fill is noise — the term gates on "is plate 1 essentially full", not on trading inches. |
| `head_coverage_band` | `0.05` | A twentieth of a sheet of head ink is noise. |
| `plate_fill_band` | `0.25` | A quarter of the fill axis is noise. |
| `coverage_band` | `0.15` | Fifteen points of one plate's ink is noise. |
| `fill_axis_band` | `0.15` | Same slack on the area-blind extent. |
| `cross_axis_band` | `0.3` | Thirty percent wider still ties — this is what lets an upright plan win a narrow plate saving. |
| `ink_bbox_band` | `0.05` | A twentieth of a sheet of envelope is noise. |
| `rotations_band` | `1.0` | One more rotated label is a tie. Raise it, or move the term up, to prefer upright engraving harder. |

Provenance: measured over the 71 specs in `examples/job_specs/` —
`docs/packing-ranking-defaults.md`, produced by `scripts/packing_policy_report.py`.
The chosen band set keeps every spec's plate count and plate material, removes
22.7 sq ft of ink envelope and 86 rotations versus the historical exact-tie
ranking, and the two policies' layout maps are identical on 69 of 71 specs.

## Worked examples

**The overhang.** Plate 2 of `examples/job_specs/2026-10-29 seer 1811.yaml` (24×16,
185 labels). The old exact-tie ranking filled that plate's height to 24.00" by
standing six labels up; the plate's ink ran to **20.54"** wide while its neighbours
ended at 14.10". Ranked as measured, both plans are "full" on the fill axis, so
`cross_axis` and `ink_bbox` speak: the upright plan runs **13.94"** wide, in line
with the rest of the job, and the whole job loses 1.99 sq ft of envelope at the
same plate count, material and coverage.

**"Equally optimal" is a band, not a feeling.** A 16×24 plate of 1×3 labels tiles
fully eight columns upright or five rows rotated plus one row upright. Both fill
the sheet, so `plate_fill`, `coverage` and `fill_axis` tie inside their bands and
`cross_axis` / `ink_bbox` / `rotations` pick the upright grid. Compare two plans
yourself with the harness before you change a band:

```bash
.venv/bin/python scripts/packing_policy_report.py examples/job_specs/ \
    --policy material,plate_fill,coverage,fill_axis,cross_axis,ink_bbox,rotations \
    --band cross_axis=0.3 --check-equivalence
```

**One label on a sheet** shows the band rule at its cleanest, because a lone label
costs the same material in either orientation (24×16 plate):

| Label | Layout | What rotation gains on the fill axis | Result |
|---|---|---|---|
| 6×4 | `columns` | −0.083 (turning loses the axis) | upright |
| 6×4 | `rows` | +0.083 — inside `fill_axis_band` 0.15 | upright |
| 2×10 | `rows` | +0.333 — over two bands | rotated |
| 2×16 | `rows` | +0.583 | rotated |

Pinned by `tests/test_layout.py::TestFillOrderRotation::test_lone_label_turns_only_for_a_fill_gain_over_one_band`.

## Tuning procedure

1. Reproduce the current answer: `--policy shipped` (the historical order, exact
   bands) on the spec in question.
2. State the goal in vocabulary terms and run one policy: e.g.
   `--policy material,rotations,plate_fill,coverage,fill_axis,cross_axis,ink_bbox`
   to reproduce the old "rotation is a hard preference" behaviour, which is what
   the seer overhang came from.
3. Read the per-plate table, not just the totals: `widest in`, `overhang in` (how
   far the widest plate's ink runs past the widest single label), `bbox ft²`,
   `cov%`, `rot`. The failure the shop complains about is a *shape* failure.
4. Confirm you did not buy the shape with material: `--check-equivalence` compares
   plate count, plate material, plates used and ink envelope against the recorded
   baseline for every spec.
5. Only then touch a band, one at a time, and re-run. `--order-sweep` ranks every
   priority ordering, `--band-sweep` ranks band widths at fixed order, and `--arms`
   measures ensemble changes (selective rotation) on top.

`--json` emits the same rows machine-readably; `--spec` filters; the run is quiet
unless you ask, so it is safe beside a `watch` daemon.

## Interaction and limits

- The simple grid layouts (`grid`, `grid-ordered`, `grid-simple`) never rotate and
  never consult the ensemble, so `rotations` is inert there and the rest of the
  policy only decides the flush-grid-versus-rectpack comparison. Declaring
  `rotations` in the priority alongside a simple layout logs a warning.
- The policy ranks *complete* layouts. It cannot place a label, so a spec whose
  labels do not fit is a `LayoutFitError`, not a ranking problem — add a plate or
  shrink the labels.
- Rotation candidates come from the ensemble, so `allow_rotation: false` removes
  the term's subject entirely; the ranking will not turn anything.
- Determinism: the rank key is a pure function of the metrics and the policy — no
  time, locale, filesystem, or dictionary order — so a spec keeps producing the
  identical layout, and a band change is a reproducible change to output.
