# Packing priority exploration (Phase 1 measurement)

Record of the measurement work behind the packing-ranking redesign: what was
measured, with what instrument, and the defaults the data supports. Operator-
facing knob documentation lives in the skill tree
(`docs/skills/engraving-jobs/`, generated with the rest of the docs); this file
is the developer-facing evidence and the tooling reference.

Everything here was measured with `scripts/packing_policy_report.py` driving the
production packing path (through `scripts/packing_benchmark.py`'s pre-passes) on
the shop's real specs in `examples/job_specs/`. Nothing in `plt_optimizer/` was
changed to produce these numbers: the prototype ranking is injected by
`scripts/packing_policy.py`, which monkeypatches
`plt_optimizer.generate.packing.layout._plate_fill_rank_key` /
`._fill_rank_key` for the duration of a block.

## Vocabulary

The ranking compares candidate packings on measurable terms. These are the names
the knobs use, chosen so the YAML reads in shop English.

| Term | Measure | Unit | Want |
|---|---|---|---|
| `material` | total nominal plate area consumed | fraction of one plate's area | less |
| `plate_fill` | per plate, fill ratio **along the layout's fill axis**, plate 1 first | fraction of that axis | more |
| `coverage` | per plate, engraved label area / plate area, plate 1 first | fraction of the plate | more |
| `fill_axis` | least-filled plate's ratio on the fill axis | fraction of that axis | more |
| `cross_axis` | that plate's ratio on the other axis | fraction of that axis | less |
| `ink_bbox` | total used ink envelope across the plates | fraction of one plate's area | less |
| `rotations` | labels placed turned 90° | labels | fewer |

`plate_fill` and `coverage` are per-plate vectors ordered by plate, so plate 1
(full-first) dominates and a later plate only matters once the earlier ones tie.
The current code already compares exactly these terms: `plate_fill` in units of
`PLATE_FILL_BAND` (0.10), `coverage` as `area_fills`, then the `fill_axis` /
`cross_axis` scalars, then `bbox_area` (`ink_bbox`), then `rotations`. The
current plate-major key is therefore the canonical ordering with these bands:

```
material 0 · plate_fill 0.1 · coverage 0 · fill_axis 0.1 · cross_axis 0.1 · ink_bbox 0 · rotations 0
```

## Instrument

* `scripts/packing_policy.py` — `Term`, `BandSet`, `RankingPolicy`,
  `policy_scope(policy)` (replaces both shipped rank keys), `arms_scope(policy,
  spec)` (selective-rotation ensemble arms), `ARM_LOG` (every plan an arm
  measured, for the ensemble histogram).
* `scripts/packing_policy_report.py` — the sweep driver: every spec × every
  candidate policy, the shipped baseline packed unpatched for comparison, and
  the extra reporting metrics. Flags: `--policies`, `--bands`,
  `--band-override TERM=VALUE`, `--set key.path=value` (spec override),
  `--arms`/`--arm-sizes`, `--plate-fill global`, `--equivalence`,
  `--dump-plates`, `--band-probe`, `--self-test`, `--ensemble-spec MATCH`,
  `--json`/`--markdown`.

Extra metrics beyond `packing_benchmark.py`'s (which measure material, plates,
ink envelope and coverage):

| Metric | Definition | Why |
|---|---|---|
| `widest_in` | widest plate ink envelope in the job | the plate that forces plate count |
| `sticker_in` | per plate, the gap between its furthest and second-furthest label right edge; the job metric is the worst plate. 0.0 = rectangular to the right edge | the "one label sticks out" complaint, measured |
| `rotations` | labels placed rotated | rotation cost |

## Band semantics

A term compares in steps of its **band**, measured relative to the group's
reference plan: any difference *smaller than the band* is a tie and the rest of
the priority gets to speak. Two properties are pinned by tests:

* **Monotone.** A band can absorb a shipped difference (turn a win into a tie);
  it can never invert one. Implemented by truncating the reference-relative
  difference toward zero — rounding absorbs only half a band and puts the tie
  boundary wherever the reference happened to land.
* **Band 0 = exact.** Every term at band 0 reproduces today's comparisons.
  `--self-test` checks the shim's ranking against the shipped key on every
  prefix of every candidate priority over ~40 000 random plan pairs, for both
  shipped presets: 0 mismatches.

Band units: `material` and `ink_bbox` are fractions of one plate's area (the
only reading that behaves the same on an 8x10 offcut and a 24x16 sheet),
`plate_fill` / `coverage` / `fill_axis` / `cross_axis` are fractions of the
plate's axis / area, `rotations` is in labels.

## Findings

### 1. Both shipped presets are corner cases of one key

`_plate_fill_rank_key` is a fixed lexicographic tuple, and
`rotation_preference` only picks a *slot* for `rotations`:

* `fill_axis` — `rotations` last. Any fill gain, at any size, vetoes rotation.
  The shop's "16x24 plate of 1x3 labels" case: 8 upright columns and 5 rotated
  rows + 1 upright row both fill the plate, and coverage/plate_fill decide on
  millimetres of margin, so the machine rotates everything for nothing.
* `minimize` — `rotations` promoted to slot 2, above *every* fill term.
  Rotation count becomes a hard constraint: a packing with one fewer rotated
  label wins no matter how much material it wastes.

Neither is "rotate when it clearly pays". The measured consequence on the case
that motivated this work (`examples/job_specs/2026-10-29 seer 1811.yaml`, `kw`
material, plate 2 = 19 labels on a 24x16 plate):

| Policy | Plate 2 ink envelope | Sticker overhang | Rotations (job) | Job ink envelope |
|---|---|---|---|---|
| `minimize` (the spec's own setting) | 18.00 x 16.00 in | **6.00 in** | **0** | 6.221 ft² |
| `fill_axis` | 12.00 x 16.00 in | 2.00 in | 139 | 5.555 ft² |
| canonical order, `proposed` bands | 12.00 x 16.00 in | 2.00 in | 139 | 5.555 ft² |
| **canonical order, `fill_tolerant` bands** | **12.00 x 16.00 in** | **0.00 in** | **0** | **5.555 ft²** |

`minimize` rotates nothing in this job and pays 0.67 ft² of ink envelope and a
6-inch tab sticking out past the right edge of plate 2. `fill_axis` gets the
tight packing at 139 rotations. The last row — the recommended default — gets
the tight packing *and* keeps every label upright, with no tab: plate 1 takes
the 10x2 label upright (24.00 x 16.00 in, 121 labels) and plate 2 packs 26
labels into 12.00 x 16.00 in.

### 2. Rotation placement is a cliff, not a dial

The full slot sweep on the same spec (`--policies rot-slots`, every slot from 1
to 6, each at both band sets, 19 runs) — `sticker` is the worst-plate overhang in
inches, `env` the job ink envelope:

| Where `rotations` sits in the priority | env ft² | sticker in | rotations |
|---|---|---|---|
| slot 1 (before material) | 6.221 | 6.00 | 0 |
| slot 2 (**shipped `minimize`**) | 6.221 | 6.00 | 0 |
| slot 3 (after plate_fill) | 6.221 | 6.00 | 0 |
| slot 4 (after coverage) | 6.221 | 6.00 | 0 |
| slot 5 (after fill_axis) | 6.221 | 6.00 | 0 |
| slot 6 (**shipped `fill_axis`**) | 5.555 | 2.00 | 139 |

With lexicographic comparison, any position ahead of the last fill term turns
rotation into a hard constraint, and every one of those positions produces the
identical wide packing: there is no "rotate a bit" reachable by moving the term.
The bands are what create an intermediate, and the bands that make this pair tie
are measurable, because the two plans' term-by-term metrics are known:

| Term | upright plan (the 6 in tab) | rotated plan (tight) | gap | band needed to tie |
|---|---|---|---|---|
| `plate_fill` (bands of 0.1) | 10 | 8 | 0.20 | > 0.20 |
| `coverage` | 0.729 | 0.625 | 0.104 | > 0.104 |
| `fill_axis` | 0.750 | 0.625 | 0.125 | > 0.125 |
| `cross_axis` | 1.000 | 0.750 | 0.250 | > 0.250 |
| `ink_bbox` (plate-area fraction) | 0.225 | 0.180 | **-0.045** (tight wins) | < 0.045 |
| `rotations` | 0 | 1 | -1 | — |

So a banded ranking reaches the tight packing only if `plate_fill`, `coverage`,
`fill_axis` and `cross_axis` all tie — tolerance of 0.25 / 0.15 / 0.15 / 0.30.
That is a lot of blindness to fill, for a job where the *only* term that prefers
the tight packing is the ink envelope. Which points at the cheaper lever: the
ordering. Putting `ink_bbox` above `fill_axis`/`cross_axis` at the **shipped**
bands gives this spec its best result of all — 5.443 ft² envelope, sticker 0.00
(a plate that is rectangular to its right edge), at 133 rotations.

### 3. The minimum relaxation that fixes the case is one band

`--band-probe` grid-searches the bands on the isolated seer plate-2 pair (equal
plates, equal material, plate 1 full in both plans; the pair is the upright
packing at 22.56 x 15.31 in versus the rotated packing at 24.00 x 16.00 in):

* From the shipped bands, the **only** single-knob relaxation that flips the
  pair to the rotated, tighter plan is `plate_fill_band` in `[0.25, 0.3]`.
* No relaxation of `coverage_band`, `fill_axis_band`, `cross_axis_band`,
  `ink_bbox_band` or `rotations_band` alone flips it — with a 0.1
  `plate_fill_band` in front of them, `plate_fill` vetoes before they are ever
  compared.
* 36 two-knob combinations flip it, all of them with `plate_fill` at 0.25+.

That is the "clearly pays" threshold in the vocabulary: a plate may be up to
~25 % less full on the fill axis before the ranking is willing to look past it.
The terms below `plate_fill` need their own slack too, because the pair differs
on every one of them — the measured requirement is the `fill_tolerant` set in
*Recommended defaults* below, and section 6 prices it on the whole suite.

### 4. Selective-rotation arms (prototype)

`arms_scope` adds arms to a group's ensemble: for each configured size N, one
extra sweep of the shipped 22-config ensemble with the N largest labels of the
group pre-transposed (`rotate_top1/2/3/5`). Pre-transposing is legal because
`_pack_best`'s `allow_rotation` gate only controls rectpack's *internal*
rotation; the rid mapping is preserved, and the arm's rotation count is
corrected by the labels it pre-swapped.

Measured on the seer's plate-2 group (19 labels, 1 plate):

| Arm | plates | plate_fill | coverage | fill axis | cross axis | ink bbox in² | rotations |
|---|---|---|---|---|---|---|---|
| `shipped` (ensemble as shipped) | 1 | 10 bands | 0.729 | 0.750 | 1.000 | 432.0 | 0 |
| `rotate_top1` | 1 | 8 bands | 0.625 | 0.625 | 0.750 | 345.6 | 1 |
| `rotate_top2` | 1 | 8 | 0.625 | 0.625 | 0.750 | 345.6 | 2 |
| `rotate_top3` | 1 | 8 | 0.625 | 0.625 | 0.750 | 345.6 | 3 |
| `rotate_top5` | 1 | 8 | 0.625 | 0.625 | 0.750 | 345.6 | 5 |

The arms find a packing with the same plate count and the same coverage that is
86 in² (20%) tighter on the ink envelope, using one rotation — a plan the
shipped ensemble can only reach by rotating *everything*. Under the bands the
ranking must be tolerant of (0.25 plate_fill) the arm's plan is reachable from
the ranking side too, which is why the arms and the bands are the same feature.

Ensemble histogram across the suite: TBD — filled from the sweep JSON.

### 5. Harness fidelity fix (shipped behaviour unaffected)

`scripts/packing_benchmark.py`'s `pack()` called
`generate_layout_with_bounds()` without `rotation_preference`, `plate_fill` or
`label_spacing`. Production (`vectorize.export_per_cutter_plts`) forwards the
job-level values, and the packer's per-plate cascade
(`_group_rotation_preference`) only sees them when the spec declares its own
`plates:` block. A spec that sets `rotation_preference` at the **job** level with
generated default plates was therefore measured as `fill_axis` — by this
harness only. Fixed: `pack()` forwards all three, mirroring `vectorize`.
2 of the 71 sample specs are affected (`2026-10-29 seer 1811.yaml` sets
`rotation_preference: minimize`; `2026-11-27 coolsys lift tags.yaml` sets
`label_spacing: 0.1`). No shipped code changed, so no engraving output changes.

### 6. Suite-wide cost (66 real specs, baseline = each spec's own shipped setting)

`--policies all --bands legacy,proposed` and a second run `--policies proposed
--bands fill_tolerant,proposed`, `--workers 8`, over every spec in
`examples/job_specs/`. Baseline totals over the suite: 85 plates, 224.8 in²
nominal material, 93.7 in² ink envelope, 314 rotations. Deltas are sums over the
suite; `envW`/`envB` count specs whose envelope got worse/better, `stkW`/`stkB`
the same for the right-edge tab, `ident` specs whose plate map is identical to
the baseline:

| Policy | Δplates | Δmaterial | Δenvelope | Δrotations | Δsticker | envW | envB | stkW | stkB | ident |
|---|---|---|---|---|---|---|---|---|---|---|
| shipped `fill_axis` | 0 | 0.0 in² | −0.7 in² | +138 | −4.0 in | 0 | 1 | 0 | 1 | 64/66 |
| shipped `minimize` | 0 | 0.0 in² | +1.0 in² | −197 | **+7.9 in** | **7** | 4 | **4** | 1 | 40/66 |
| canonical order, legacy bands | 0 | 0.0 in² | −0.7 in² | +138 | −4.0 in | 0 | 1 | 0 | 1 | 64/66 |
| canonical order, proposed bands | 0 | 0.0 in² | −1.3 in² | +58 | −7.5 in | 3 | 4 | 1 | 4 | 57/66 |
| **canonical order, `fill_tolerant` bands** | **0** | **0.0 in²** | **−1.3 in²** | **−86** | **−9.5 in** | 3 | 4 | 1 | 4 | 52/66 |

What the suite says:

* **The bands never cost material or plates** — 0 material regressions, 0 extra
  plates across 66 specs. `material_band = 0` is doing its job.
* **The canonical order at legacy bands *is* `fill_axis`** (64/66 identical; the
  2 differences are the specs whose job-level `minimize` the shim overrides by
  design). An ordering knob alone changes nothing — the behaviour lives in the
  bands.
* **`minimize` costs envelope and sticker everywhere**: 7 envelope regressions,
  4 plates with a worse right-edge tab, +7.9 in of sticker in total, bought with
  197 fewer rotations. That is the complaint, quantified.
* **`fill_tolerant` is the sweet spot**: the same envelope gain as `proposed`
  (−1.3 in², 4 specs tighter) with 86 *fewer* rotations than the shipped
  baselines (where `proposed` pays 58 more and `fill_axis` 138 more), and the
  best right-edge tab of any policy (−9.5 in). Same 4 wins / 3 losses, so the
  looser fill bands cost nothing — they buy rotations.

Per-spec detail under the banded ranking (only the specs that move; the envelope
percentages are what matter, the suite is mostly one-plate jobs):

| Spec | envelope ft² | sticker in | rotations | plates |
|---|---|---|---|---|
| `2026-10-29 seer 1811.yaml` | 6.22 → 5.55 (−10.7%) | 6.00 → 2.00 | 0 → 139 | 3 → 3 |
| `2026-09-30 coolsys.yaml` | 2.00 → 1.56 (−21.9%) | 3.00 → 0.00 | 0 → 0 | 1 → 1 |
| `rounded_rect_demo.yaml` | 0.86 → 0.68 (−21.3%) | 2.00 → 0.50 | 0 → 3 | 1 → 1 |
| `2026-10-23 coolsys walmart 2315.yaml` | 1.00 → 0.83 (−16.7%) | 0.00 → 0.00 | 0 → 20 | 1 → 1 |
| `2026-11-17 ADK CPR 111261.yaml` | 5.11 → 5.17 (+1.1%) | 1.00 → 0.00 | 105 → 24 | 4 → 4 |
| `replacement_job.yaml` | 0.67 → 0.70 (+4.9%) | 0.00 → 0.00 | 13 → 0 | 1 → 1 |
| `2026-11-11 coolsys C12580073.yaml` | 0.44 → 0.56 (**+25.0%**) | 0.00 → 2.00 | 8 → 0 | 1 → 1 |

The last row is the price of the relaxation and the only clear regression in the
suite: a one-plate job where the loosened fill bands buy an upright packing 25 %
looser in ink envelope and put a 2 in tab on the plate. A tighter
`cross_axis_band` is the first thing to try against it — the band that let this
pair through is the one absorbing the tab.

The seer row is measured at the `proposed` bands; at `fill_tolerant` the same job
comes out at **5.55 ft² envelope, sticker 0.00 in, 0 rotations** — the tight
packing, upright, with no tab, which is the behaviour this whole investigation
was chasing.

### 7. Where the arms fit (the measured verdict)

With the bands relaxed the ranking stops needing rotation, so the selective
rotation arms are *redundant on the specs measured*: on the seer, `--arms` with
the `fill_tolerant` overrides reproduces the same job metrics with the arms off
(5.555 ft², sticker 0.00, 0 rotations), and at the tighter `proposed` bands the
arms never displace the incumbent plan in any group. They cost ~1.6× packing
time at `sizes=(1, 2, 3, 5)` (seer: 13.4 s → 21.7 s). Measured evidence for
shipping them is therefore **negative on this suite**: the value of the arms
prototype was proving the ensemble can reach upright-tight plans at all (20 %
tighter ink envelope on the seer's plate-2 group, at 1 rotation), which is what
showed the tight-and-upright packing is reachable — the bands are what make the
ranking accept it. Recommendation for Phase 3: ship the arms only behind an
opt-in (they buy nothing measurable at the shipped defaults), and keep the
ensemble histogram in the harness to re-check that claim after Phase 2 lands.



## Recommended defaults

Priority — the shipped `fill_axis` order. An ordering knob alone is a no-op at
the shop's current settings (measured: 64/66 specs identical to `fill_axis`); it
ships so the shop *can* reorder, and the behaviour change comes from the bands:

```
material > plate_fill > coverage > fill_axis > cross_axis > ink_bbox > rotations
```

Bands — the `fill_tolerant` set, the measured winner: tightest envelope and best
right-edge tab of every policy tried, at 86 *fewer* rotations than the shipped
baselines and zero material cost:

| Knob | Default | Reading |
|---|---|---|
| `material_band` | 0.0 | never trade material for anything |
| `plate_fill_band` | 0.25 | a plate may be up to 25 % less full on the fill axis before the ranking looks past it |
| `coverage_band` | 0.15 | 15 points of engraved-area coverage is a tie |
| `fill_axis_band` | 0.15 | the least-filled plate may be 15 points shorter on the fill axis and still tie |
| `cross_axis_band` | 0.30 | the tie band on the other axis — the widest band, because this is where a rotated packing wins and where a tab is paid for |
| `ink_bbox_band` | 0.05 | 5 % of a plate's area of ink envelope is a tie |
| `rotations_band` | 1.0 | one rotation is a tie: rotation breaks ties, it does not buy fill |

The `proposed` set (plate_fill 0.25 with 0.10 fill bands) stays available as a
named set: it buys the same envelope at 58 extra rotations, so it is the
reasonable "tolerate less slack, keep rotation cheaper" alternative — not the
default.

## Post-ship: the two greedy terms (added after the seer job)

The shipped vocabulary reads four of its terms (`plate_fill`, `coverage`,
`fill_axis`, `cross_axis`) as the **minimum across plates**, which is a balanced
objective: raise the emptiest sheet. A shop that runs full sheets and one short
one wants the opposite for the head sheet, and the seer job (147 `kw` labels + 5
`kwuv` labels, 24x16 sheets, `layout: columns`) is the case that showed it. The
all-rotation plan fills plate 1 to 0.997 and plate 2 to 0.430; the shipped plan
gives 0.974 / 0.453 and *wins*, because the min-plate terms read plate 2. The
ranking was anti-greedy, not mis-tuned.

Two terms now read the FIRST plate: `head_fill` (its fill-axis ratio) and
`head_coverage` (its label-area coverage), with `head_fill_band: 0.1` and
`head_coverage_band: 0.05`. They are opt-in — the default priority is unchanged —
and the shop default bands are deliberately loose, because the term gates on "is
plate 1 essentially full": the measured head-fill gap between the greedy and the
shipped plan is 0.023 (0.37in of a 16in axis), far below a tenth of the axis. The
decision is made by what is *in* the priority list, not by its bands:

| Priority (head terms first) | Winner | Plate fills | Rotations |
|---|---|---|---|
| `material, plate_fill, coverage, …` (default) | shipped plan | 0.974 / 0.453 | 0 |
| `material, head_fill, head_coverage, …` | greedy plan | 0.997 / 0.430 | 133 |

Both plans pay the same plate material, so `material` cannot choose; the head
terms are the only measure that scores "fill plate 1 before spilling". Measured
behaviour is pinned in `tests/test_packing_policy.py` (`TestHeadTerms`,
`test_head_bands_cascade_and_a_plate_can_override_them`).

### Band boundary, settled

Making a band mean "slack a preference must fit inside to tie" at the boundary (a
difference of exactly one band ties) was implemented and backed out. It is monotone,
it matches the wording of the field descriptions, and on integer terms it is the
reading that makes `rotations_band: 1.0` mean "one rotation is free" — but it flips
two fixtures that pin opposite sides of the same near-tie: `tests/test_layout.py
::TestFillOrderRotation::test_lone_label_turns_only_for_a_fill_gain_over_one_band`
(wants one rotation to LOSE a tie) and `tests/test_layout_ink_containment.py`
(wants one rotation to WIN a near-tie on a relief fixture). The shipped reading is
the exclusive one — a difference below one band ties, a whole band separates — and
`_truncate` now says so. Changing it is a shop decision with a fixture cost, not a
bug fix.

## Phase 2 hand-off

The knobs to ship, with the names agreed for this work:

* `packing_priority`: the term order (list of the seven vocabulary terms,
  default the canonical order above), job-level with the usual cascade.
* `<term>_band`: the seven band knobs, defaults as above.
* `rotation_preference` (`fill_axis` / `minimize`) and `plate_fill`
  (`plate_major` / `global`) are **deleted**, not aliased — the branch is
  unshipped, so `extra="forbid"` rejection is the migration.
* Selective-rotation arms shipped in `_pack_best`'s ensemble with a cost guard.
