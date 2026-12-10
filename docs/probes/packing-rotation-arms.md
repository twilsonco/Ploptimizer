# Rotation search: measurements log

Probe results for `rotation_arms`, the ranking bands, and the tail-plate rotation
search. Every number below is reproducible with the scripts in
[`scripts/probes/`](../scripts/probes) against the shop `job-config.json`.
Raw logs: [`results/`](results).

Status legend: **shipped** = behaviour in the code · **probe** = measurement only,
no code change · **withdrawn** = a claim I made and later disproved.

---

## 1. What `rotation_arms` does (shipped, `packing/layout.py`)

- `ROTATION_ARM_LADDER = (1, 2, 3, 5, 8, 13, 21, 34)` — the whole module, no
  per-job knob. `rotation_arms: N` selects the first N rungs and skips a rung
  whose size covers the whole group.
- Each arm pre-rotates the N **largest-by-area** labels and packs the group with
  free rotation **off**, so each arm contributes one deterministic, size-scaled
  rotation fraction. `allow_rotation: false` forces the arm list to `[empty]`.
- Cost: the ensemble is `PACK_CONFIGS` (11 rows) / `PACK_CONFIGS_COLUMNS` (4)
  x orientations x (1 + arms). At arms 34 a rows group runs **132** packer passes.
- Guards, all at import: strictly increasing ladder,
  `max(ladder) < _ROTATION_ARM_MAX_RECTS`, every rung has a repr, the default
  ladder equals the module constant, and the ladder is **not** consecutive
  integers. Tests: `tests/test_packing_arms.py` (22 tests), corpus guard
  `test_default_packing_policy_matches_module_defaults` in
  `tests/test_packing_policy.py`.

## 2. `rotation_arms` is a quality knob, not a cost knob (probe)

Seer spec, shop config, only `rotation_arms` overridden
([`arm_ladder.py`](../scripts/probes/arm_ladder.py),
[log](results/arm_ladder.log)):

| arms | seconds | plates | rotations | ink sq_in |
|---|---|---|---|---|
| 0 | 1.28 | 2 | 139 | 576 |
| 1 | 1.60 | 2 | **1** | 576 |
| 2 | 1.80 | 2 | 1 | 576 |
| 3 | 2.15 | 2 | 1 | 576 |
| 5 | 2.62 | 2 | 1 | 576 |
| 8 | 3.34 | 2 | 1 | 576 |
| 13 | 4.35 | 2 | 1 | 576 |
| 21 | 5.67 | 2 | 1 | 576 |
| 34 | 7.17 | 2 | 1 | 576 |

Plate 1 is the identical 128-label tiling at every rung. **Arms 1 captures the
entire quality gain at 22% of the cost of arms 34.** Cost is linear-ish in rungs
and applies to every pack group; quality gain is situational.

## 3. The seer tail plate: the plan the shop prefers, ranked

Tail plate (plate 2) is 19 labels. Ink envelopes:

| plan | envelope | ink sq_in | rotations |
|---|---|---|---|
| incumbent (all upright) | 12x16 | 192 | 0 |
| **A** rotate the 2x10 only | 16x12 | 192 | 1 |
| B rotate all 19 | 16x18 | 288 | 19 |

Rank keys under the shop priority
`[material, head_coverage, ink_bbox, head_fill, fill_axis, cross_axis, rotations]`
with reference = incumbent:

```
incumbent       (384.0, -0.375, 192.0, -0.375, -1.0,  0.5,  0)
A  rotate 2x10  (384.0, -0.427, 192.0, -0.427, -1.0,  0.5,  0)
B  rotate all   (384.0, -0.427, 288.0, -0.427, -1.0, -1.0, 18)

A < incumbent ?  True     B < A ?  False
```

So the shipped ranking **does** take A and **does** reject B: A wins on
`head_coverage` (0.427 vs 0.375 - more label area in the same envelope), B dies
at `ink_bbox` (288 > 192). Production agrees: the seer's plate 2 is 19 labels
with 1 rotation. The remaining preference (narrower, more rectangular) is a
`fill_axis`/`cross_axis` shape question, not a rotation question.

## 4. The `plate_fill` / `coverage` "not being followed" report (probe)

User report: a priority putting `rotations` last never rotates (seer: 0). Measured
on the seer, plate 2 = 12x16, 0.427 coverage, 1 rotation, ink 192.

- `plate_fill` band 0.1 = **7.2 in** along the fill axis; the plan that rotates
  uses 12 of 16 in (fill ratio 0.75) vs 1.0 upright -> `int(0.25/0.10) = 2` steps
  -> the ranking is not "nearly tied", it is 2 full bands behind.
- `coverage` band 0.01 = 1% of plate area: the same rotation's +0.153 gain is
  **15 steps** in a term ranked 2nd. `coverage` is the most sensitive knob in the
  policy; 0.01 is effectively "exact" and rewards packing *more labels in*.
- `rotations_band: 1.0` did absorb 19 rotations, proven
  (`/tmp/rot_band_control.py`): with the band at 0.0 the layout flips
  `rot 19 -> 0` on every axis/priority combination tested.
- **Withdrawn claim:** "the winning plan's extra rotation was free". It was free
  in the *ranked* tuple, not in the emitted layout.

## 5. Tail-plate rotation subsets (the search the current ensemble cannot do)

> **STATUS: VOID.** This section's yield numbers came from the same
> `allow_rotation=True` generator proven blind in section 8, so the pre-rotated
> ids were returned to their original orientation. Treat "1 win in 5" and the
> per-job gains below as **unmeasured**, not as a small positive signal. The
> cost model (subset counts, ms per pack) is arithmetic over measured pack times
> and stands; the *yield* does not. See section 8 for what a valid measurement
> requires.

Question: the ensemble only rotates *whole-group* fractions (prefixes of the
area-sorted order), so there is no freedom to rotate an arbitrary 1-2 labels on
the tail plate. Probed on 3 jobsets + 11 shop specs
([`tail_probe.py`](../scripts/probes/tail_probe.py),
[log](results/tail_shop.log)).

- Claimed "1 win in 5 jobs" (seer-class tail 45 -> 38 sq_in at subset size 1;
  a second win 53 -> 52). **Void per the status note above.**
- Tail plates are small - 1 label in 4 of 5 jobsets, 6-20 on the shop specs -
  so subset counts are trivial (19 singletons + 171 pairs) and the whole search
  costs ~0.02 ms per candidate (a full tail-plate pack costs 2 ms).
- Cost model: per pack group, subset search adds `n + n(n-1)/2` full ensemble
  packs. n=20 -> +210 packs; n=68 -> +2278. At arms 34 (132 passes/pack) a
  68-label group is ~200 s. **K is a cost knob, and K=2 is already hot.**
- **Probe bug found and fixed:** enumerating subsets with `allow_rotation=True`
  is a **no-op** - `_transpose_entries` transposes *every* rect when a rotation
  config is on, so the pre-rotated ids come back upright (verified: byte-identical
  plate metrics with and without `_pre_rotate`). Subsets must be enumerated the
  way the arm does: `allow_rotation=False` + pre-rotated ids.

## 6. Band boundary is exclusive, not inclusive (probe)

17,899 pairs from 19 real layouts, quantised at
`int(round(band * plate_area / (|v| + |anchor|)))`:

| band | pairs absorbed at ratio 1.000000 | at ratio 1.000001 |
|---|---|---|
| 0.30 | 3,345 | 3,341 |
| 0.10 | 4,326 | 4,323 |
| 0.05 | 5,248 | 5,245 |
| 0.01 | 6,739 | 6,737 |

Roughly 19-20% of pairs die at an *exact* one-band ratio; a further 1.4-2.0% die
from float dust (a 1e-6-area gain, i.e. a 24x16 plate's 1e-6 in^2). Measured at
the boundary, the 1e-6 epsilon decides 0.000000% of pairs on real data - it is
pure float-dust insurance.

**Shipped behaviour is exclusive** (an exact one-band gain is noise, so it does
not win). An inclusive variant was implemented, measured, and **reverted**:
`tests/test_layout.py::test_layout_plate_fill_rows_beats_columns_for_mixed_widths`
asserts `max_y == 2.0` and inclusive yields `6.0` - a 3x taller layout, not a
tie-break - and `test_layout_plate_fill_prefers_the_deeper_row` degrades with
`fill_ratios (1.0, 0.25) -> (1.0, 0.125)`.

## 7. Probe audit: which numbers survive (2026-12-07)

Two sweeps were run and **both are void**. Recorded so nobody quotes them.

- **Void #1 - 0 accepts in 37,960 candidates** (`tail_sweep.py`). Subsets were
  enumerated with `allow_rotation=True`; `_transpose_entries` transposes *every*
  rect when a rotation config is active, so a pre-rotated id returns to its
  original orientation. Selective rotation was never applied. The generator is a
  provable no-op.
- **Void #2 - 100%-accepts run** (`control2.py`). Compared a single tail plate's
  metrics against a whole-job incumbent, so `material` (384 vs 768) and the
  coverage vectors decided every comparison. Trivially accepted garbage.
- **Probe bugs found on the way** (all in probe code, none in the package): 2-tuple
  entry payloads `(id, label)` where `_pack_best` requires the production 4-tuple
  `(id, label, pack_width, seq)` (`layout.py:961` unpacks four, so `columns` jobs
  raised `ValueError: not enough values to unpack (expected 4, got 2)` - the seer
  is `columns`, so its whole sweep silently produced nothing);
  `_extract_packed_plates(packer, *, transpose=...)` is keyword-only;
  `ResolvedLabel` has `.id`, `PackedLabel` has `.label_id`; `spec["plates"]` is
  `None` for plain specs (only jobsets carry merged plates); `PackingPolicy` bands
  are a `bands` tuple of `(term, value)` pairs, so `dataclasses.replace(policy,
  ink_bbox_band=...)` is a `TypeError`; the real config resolver is
  `policy_from_spec(spec)` (`layout.py:1850`, used by production at
  `vectorize.py:2131`), not a `JobSpec.packing_policy` method (no such thing).
- **Lesson for probes:** drive packing through the production entry points and
  build entries with `unroll_labels` + the 4-tuple payload, and keep the incumbent
  and the candidate on the same metric basis (same plate count, same plate area).
  Anything else measures the probe.

## 8. The seer tail plate, measured through production (probe)

`scripts/probes/tail_rank_control.py`
([log](results/tail_rank_control.log)) repacks the seer's most wasteful plate
three ways through `_pack_best` and prints the tuples `_plan_rank_key` compares.
Current spec (`aci labels` plate commented out at line 28) + shop config:

```
kw_default_plate_1: 128 labels  envelope 24.0x16.0 = 384.0   (kw)
kw_default_plate_2:  19 labels  envelope 12.0x16.0 = 192.0   (kw)

incumbent (all upright)   ink 192.0  rot 0  fill_ratios (1.0,)   area_fills (0.427,)
A (biggest label only)    ink 192.0  rot 0  fill_ratios (1.0,)   area_fills (0.427,)
B (free rotation)         ink 192.0  rot 0  fill_ratios (1.0,)   area_fills (0.427,)
```

Findings:

- The current spec's tail plate is **already 192 sq_in with zero rotations**, and
  the free-rotation ensemble returns the *identical* plan. On this plate there is
  nothing for selective rotation to win.
- Plan A as the shop draws it (16 wide x 12 tall) is **not in the ensemble and
  cannot be ranked in**: it fills 12/16 of the fill axis (0.75 vs the incumbent's
  1.0) and uses 16/24 of the cross axis (0.667 vs 0.5). It loses `fill_axis` AND
  `cross_axis` and ties `ink_bbox` (192 = 192), so **no priority ordering of the
  current vocabulary prefers it.** Preferring that shape needs a new term (a
  max-dimension / aspect term), not a priority change.
- Scope caveat: the shop's screenshots show a tail plate at 16x18 (288 sq_in) with
  the 2x10 overhanging the plate. That plate is **not reproducible from the
  current spec + config** - the same 19 labels pack to 12x16 with 0 rotations.
  The screenshot run used a different configuration (the `aci labels` plate,
  `layout`, `plate_fill` and the pool shape all feed this), so probes must be
  pinned to the config that produced the images before any yield claim is made.

## 8.1 "Plan A" plotted, and a correction to section 8

`scripts/probes/planA_plots.py` renders the comparison (output
`docs/probes/results/planA_comparison.png`). "Plan A" was the agent's label for the shape
implied by the shop's screenshots: the tail plate's labels packed into a **16 wide
x 12 tall** envelope (the 2x10 lying flat) instead of the production **12 wide x 16
tall** one. It was never a plan the shop named, and the plot is what settles it.

Packing the tail plate's 19 labels into three bins through `_pack_best`:

| tail bin | rotation | tail ink | job bbox | fill_axis | cross_axis |
|---|---|---|---|---|---|
| 24x16 upright | off | **192** (12x16) | 576 | 1.000 | 0.500 |
| 16x12 transposed | off | **240** (16x15) | 624 | 1.000 | 0.625 |
| 24x16 upright | free | **192** (12x16) | 576 | 1.000 | 0.500 |

Corrections to section 8, which asserted the transposed shape "ties `ink_bbox`
(192 = 192)":

- The **envelope** of plan A would tie at 192 only if the 19 labels tiled a 16x12
  box exactly. They do not: the best the 22-config ensemble produces in that bin is
  a 16x15 envelope, **240 sq in, +48 (25%) worse**, and it also loses `cross_axis`
  (0.625 vs 0.500). So plan A is worse on ink, not tied on it - the ranking
  discussion in section 8 was built on an envelope assumption, and the measurement
  overrides it.
- The 19 labels' total area is 164 sq in, so a 16x12 box has 28 sq in of slack.
  Whether an exact tiling exists at all is a **packer** question (MaxRects /
  Guillotine / Skyline are heuristics; none is exhaustive), not a ranking question.
- The production tail is 12 wide - already narrower than the 16-wide layout in the
  shop's screenshots, and free rotation reproduces the identical plan, so this
  plate has no ink headroom for any rotation policy to find.
- The 2x10 label's base orientation is 2 wide x 10 tall, so "non-rotated" means
  standing up. In production it stands inside the 12-wide envelope with nothing
  overhanging: the overhang in the screenshots comes from a wider tail, not from
  rotation.

## 9. Yield of an arbitrary forced rotation, measured

`scripts/probes/yield_sweep.py` asks the shipped ensemble the question directly:
monkeypatch `_rotation_arm_subsets` to offer `[unmodified, subset]` and see
whether the plan changes. The incumbent is `rotation_arms: 0` (free rotation on,
no selective arms), which is the plan the ensemble produces before selective
rotation exists.

Seer, the 6 largest labels as single-label arms
([log](results/yield_sweep_seer.log)), under the shop policy and under
`rotations_band: 0.0`: **0 of 6 accepted, 0 ink wins, 0 rotation wins**, every
candidate exactly tying the incumbent at ink 576 / 139 rotations.

That is the structural answer to "would more rotation degrees of freedom help?":
the incumbent is a **free-rotation** plan, so it is already at the ink floor the
ensemble can reach, and forcing an extra rotation on one label cannot beat a plan
where the packer was free to rotate everything. Selective arms earn their keep
where free rotation is *off* (`allow_rotation: false`) or where the rotation
penalty rejects the free-rotation plan - not on top of an accepted free-rotation
plan.

## 10. Corpus-wide tail sweep: do extra rotation subsets buy packing?

> **Superseded by section 10.1.** The tables below were produced with a probe bug
> (the incumbent plan was keyed on an absolute band basis while the candidates were
> keyed on the shared-reference basis, so the ink term was disarmed). Coverage,
> method and caps stand; the acceptance counts and ink totals do not.

`scripts/probes/tail_sweep2.py` sweeps the **least-filled plate** of every spec
in the corpus, trying every subset of its labels of size **1** plus pairs of the
12 largest labels (`AREA_TOP_K=12`, `MAX_TAIL=30`, `MAX_PAIRS=200`,
`TIMEOUT_PER_SPEC=120`), repacking that plate's own labels through `_pack_best`
at the incumbent bin, and asking each policy whether the candidate beats the
incumbent tail. `scripts/probes/tail_pairs_summary.py` rolls it up.
Artifacts: [`results/tail_pairs_corpus.log`](results/tail_pairs_corpus.log),
[`results/tail_pairs_corpus.json`](results/tail_pairs_corpus.json). Both scripts
live under [`scripts/probes/`](../../scripts/probes) - tracked, so every number
here stays reproducible (convention: `scripts/probes/README.md`).

Coverage: **76 inputs, 62 swept.** 10 skipped (tail larger than 30 labels - the
big coolsys / sunwest / CES sheets), 3 timed out in the *production* pack itself
(`rotation_arms: 34` on a 174-label pool exceeds 120 s), 1 spec legitimately
cannot pack (`jobset example B.yaml`: material `kw` needs a plate of its own).

Deltas are **tail-plate** numbers - the incumbent tail versus the policy's own
preferred winner:

| policy | specs accepting | tail-ink wins | ink saved | ink cost | rotation wins | rotations saved |
|---|---|---|---|---|---|---|
| shop priority (`shipped`) | 40 / 62 | 5 | 64 sq in | 209 sq in | 25 | 107 |
| `rotations_band: 0.0` (`rot_exact`) | 40 / 62 | 5 | 64 sq in | 209 sq in | 25 | 107 |
| `ink_exact` (ink first, exact) | 12 / 62 | 11 | 117 sq in | 0 | 6 | 18 |

Best single wins: `2026-11-09 coolsys walmart 3620 1827` tail 118.7 → **96.0**
(-19%), `2026-12-04 inline toolpath` 192.0 → 176.0, `2026-11-19 DC TJ 145 751`
84.0 → 70.0 (and 2 rotations → 0), `rounded_rect_demo` 97.6 → 87.1 (3 → 0).
The seer's tail stays at 192 sq in of ink; the sweep buys 1 rotation → 0.

What the corpus says:

- **Selective rotation is a rotation-count lever, not an ink lever.** Two thirds
  of swept specs accept at least one forced-rotation tail (40/62), and rotations
  fall on 25 of them (107 fewer). Ink improves on 5 specs, by 64 sq in in total -
  about 1 sq in per swept spec.
- **The ink the search finds is invisible to the shop priority.** With ink moved
  to the front (`ink_exact`), 11 specs improve ink for zero ink cost (117 sq in).
  Under the shop priority the same search *spends* 209 sq in of ink on specs where
  filling the fill axis and narrowing the cross axis outranks it. Ink sits sixth
  of seven; that is the configuration the shop chose, and the corpus shows what it
  costs.
- **Banding rotations is not the binding term on this corpus.** `rot_exact` gives
  identical numbers to `shipped` - the accepted winners already tie the incumbent
  on rotations, so a `rotations_band` of 0 changes no tail decision.
- **Consistent with section 9.** The incumbent is a free-rotation plan; forced
  subsets can rearrange a tail's shape and cut its rotation count, but they do not
  open an ink floor the ensemble had not already reached.
- Coverage caveat: 10 of 76 specs have tails larger than 30 labels and were never
  searched, so "the corpus" means the 62 swept ones.

## 10.1. Corrected corpus sweep (shared-reference keys)

`scripts/probes/tail_sweep2.py:294` keyed the incumbent tail with
`_plan_rank_key(ref, policy)` - a **reference-free** call. Banded slots encode
band steps *relative to the reference* passed in, so the incumbent's slot 3
(ink_bbox, band 0.05 x plate area) came out as a large absolute number while every
candidate's slot 3 was relative to `ref` and therefore near zero. Any candidate
within nine ink bands of the incumbent cleared the ink term outright, which is
where the "209 sq in of ink cost" in section 10 came from. Production never keys a
plan this way: every plan in an ensemble is compared against one shared reference
(`layout.py:1506` even passes the reference as its own). Fixed by keying the
incumbent against itself, `_plan_rank_key(ref, policy, reference=ref)`.

Same corpus, same caps (76 inputs, 62 swept, 10 tails over 30 labels skipped, 4
spec-level errors: three `LayoutFitError` coolsys sheets where no legal repack of
the tail exists, plus `jobset example B.yaml`'s `kw` material):

| policy | specs accepting | tail-ink wins | ink saved | ink cost | rotation wins | rotations saved |
|---|---|---|---|---|---|---|
| shop priority (`shipped`) | 28 / 62 | 2 | 37 sq in | 69 sq in | **26** | **80** |
| `rotations_band: 0.0` (`rot_exact`) | 28 / 62 | 2 | 37 sq in | 69 sq in | 26 | 80 |
| `ink_exact` (ink first, exact) | 32 / 62 | **11** | **117 sq in** | **0** | 26 | 52 |

Best tail wins: `2026-11-09 coolsys walmart 3620 1827` 118.7 → **96.0** (-19%),
`2026-11-19 DC TJ 145 751` 84.0 → 70.0 with 2 rotations → 0, and under ink-first
also `descender_adjust_demo` 90.0 → 72.0, `2026-12-04 inline toolpath` 192.0 →
176.0, `rounded_rect_demo` 97.6 → 87.1, `lists_demo` 79.8 → 69.8,
`2026-11-24 adk coolsys CES` 45.0 → 36.0.

Reading of the shop priority as configured
(`[material, head_coverage, ink_bbox, head_fill, fill_axis, cross_axis, rotations]`,
all bands 0.05/0.1):

- **Ink is not last, and it still does not bank the win.** `ink_bbox` is third, so
  the search no longer spends ink the way the buggy run reported; what it spends
  now (69 sq in) is bought by slot 2, `head_coverage`, whose greedy reading of the
  first plate moves as soon as the tail is repacked. Ink then only breaks ties
  inside its own 0.05 band.
- **The reliable yield is rotation count: 26 of 62 specs, 80 rotations.** That is
  the lever the tail search pulls under this priority.
- **The ink headroom is real, and the priority decides whether it is used.** With
  ink first the same candidates give 117 sq in across 11 specs with **zero** ink
  cost and 52 fewer rotations. The search is not the constraint.
- **Banding rotations changes nothing** (`rot_exact` is identical to `shipped`),
  consistent with section 5: the accepted winners already tie the incumbent on
  rotations.
- **Cost of the search**: pairs are quadratic in `AREA_TOP_K=12`, not in the tail,
  so a tail group gets 19 singles + 66 pairs ≈ 85 extra packs. Measured on the
  seer: 23.8 s at cap 0 vs 37.3 s at cap 2 for the whole spec (1.57x), all of it on
  the tail group.

**Is a <=2 tail scan worth shipping?** On this evidence it is worth shipping as a
tail-plate-only, budget-capped arm if the goal is fewer rotated labels - 26 of 62
specs, 80 rotations, ~1.5x on the tail group - while accepting a small ink spend
under the current priority. If the goal is ink, the cheaper lever is the priority
order (ink before the two greedy head terms), not a larger ensemble: ink-first
banked 117 sq in from candidates the ensemble already generates.

## 10.2. Shipping it: `packing_tail_arms` (0 | 1 | 2, default 2)

The search is shipped as a policy field rather than a probe flag, because the
shop's complaint (a fat tail plate) is a production complaint.

- `PackingPolicy.packing_tail_arms`, `JobSpec.packing_tail_arms`,
  `PlateSpec.packing_tail_arms` and `JobDefaults.packing_tail_arms`, cascaded
  through `PACKING_CONFIG_FIELDS` and read in `policy_from_spec` - the same path
  `rotation_arms` takes. `le=2` is enforced at the schema, so a typo cannot ask
  for an unbounded search.
- `_tail_rotation_arm_subsets(rects, count)`: ``1`` = every single label among the
  tail's `TAIL_SINGLES_TOP_K = 19` largest; ``2`` (default) = also every pair of
  `TAIL_PAIRS_TOP_K = 12` largest, so the pair count is quadratic in 12 and not in
  the tail. A subset that covers the whole group is dropped (that is the shipped
  all-rotated candidate), and the empty set stays first, so the incumbent plan is
  always in the running.
- Measured end to end on `2026-10-29 seer 1811.yaml` through
  `scripts/packing_benchmark.py` with the shop config: packing is **byte-identical
  at 0 and 2** (7.4 s -> 7.4 s, 1.01x) - `128lb/128rot/384.0` + `19lb/19rot/164.0`.
  The seer's plate-2 shape is not bought by the search under the shop priority
  (section 10.1: `head_coverage` at slot 2 spends ink to keep the tail wide); it is
  bought by putting `plate_fill`/`coverage` in the priority (section 8.2).

## 11. Open questions

- Tail-subset search: implement as a **plate-size-gated** search (cost is n^4)
  with `rotation_subset_max` (0 = off) as the shop knob, and a tail pass that
  relaxes `fill_axis`/`cross_axis` for the final plate.
- `ink_bbox` is **area**; the shop's complaint is **shape** (12 wide vs 16 wide
  on a 24-wide plate). Options: `ink_bbox` as a `max_aspect`, tighten
  `cross_axis_band` (0.3 = 7.2 in of width at 24 in), or rank `cross_axis`
  above `fill_axis`.
- A `rotations_band` of 0.0 makes rotations an exact final tie-break and is
  already expressive - the cheapest knob for "fewest rotations that costs
  nothing", and needs no new code.

## 8. Tail-subset control probe: **not trustworthy** (two failure modes, both diagnosed)

The same question, probed twice, produced two opposite nonsense answers. Both
root causes are probe bugs, not packing behaviour. Log:
[results/tail_control.log](results/tail_control.log); script:
[`scripts/probes/control2.py`](../scripts/probes/control2.py).

**Run 1 - 0 accepts in 37,960 candidates (blind).** Subsets were enumerated with
`allow_rotation=True`; `_transpose_entries` transposes every rect when a rotation
config is on, so the pre-rotated ids return to their original orientation. The
generator produced the incumbent, over and over, 37,960 times.

**Run 2 - 100% accepts (over-permissive).** Fixed generator, real timings
(0.2-0.8 s per job), and *every* candidate beat the incumbent:

| job | candidates | shipped accepts | best bbox | best rot |
|---|---|---|---|---|
| jobset example | 170 | 170 | 304.0 | **0** |
| jobset example A | 10 | 10 | 81.2 | **0** |
| 2026-11-24 adk coolsys CES | 36 | 36 | 36.0 | **0** |
| 2026-11-25 CES SEER SEER | 218 | 218 | 208.0 | **0** |
| 2026-10-29 seer 1811 | 169 | 169 | 192.0 | **0** |
| 2026-10-15 coolsys round tags target 2206 | 237 | 237 | 352.0 | **0** |

The tell is in the last column: a plan that **forcibly rotates a label** reports
`rot 0`. Candidate metrics come from a hand-built single-bin
`_pack_best(..., allow_rotation=False)` + `_plan_metrics_from_plates`, while the
incumbent's come from the production plate, so `rotations` (and likely the
fill/coverage denominators) are not measured on the same basis. 100% acceptance
is that asymmetry, not a property of the layouts.

**Probe API facts learned (cost several rounds):**
- `_RidPayload` is a 4-tuple `(rect_id, source_label, pack_width, seq)`
  (`layout.py:961`); `_pre_rotate` matches `str(rid[0])` and rotation detection
  compares the placement against `rid[2]`. A 2-tuple payload raises
  `ValueError: not enough values to unpack (expected 4, got 2)`.
- `_extract_packed_plates(packer, *, transpose=False, clearances=None,
  material=None, materials=None, tool_options=None, tool_options_map=None,
  label_spacing=0.0)` - `transpose` is **keyword-only**.
- `_plan_metrics_from_plates(plates, *, fill_is_height=False)`.
- `pool()["plates"]` is **None** for a spec with no declared plates - the plate
  geometry then comes from `pool()["plate_size"]`.
- `except Exception: return None` inside a probe converts every one of these into
  a silent "0 candidates accepted". Never swallow in a probe; count and print.

**Conclusion for the design question:** a probe that hand-builds packer calls
cannot answer "does the ranking accept plan X", because the ranking compares
metrics that only the production path computes consistently. The tail-subset
feature must therefore be prototyped **through** `generate_layout_with_bounds` /
`_pack_group` with a forced-rotation seed parameter - i.e. built the way the real
feature will be built, which is also the cheapest way to get a trustworthy yield
number.
