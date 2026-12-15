# 2D distance kerning: measurements log

Probe results for the `distance` kerning metric -- the straight-line
(disc-sweep) check that replaced the rectilinear profile-envelope scan as the
production default `kerning_metric` (2026-12-14). Every number below is
reproducible with
[`scripts/probes/kerning_2d_distance.py`](../../scripts/probes/kerning_2d_distance.py)
(`--out DIR` writes `pair_metrics.csv` + `run.log`; copy the run you cite into
`results/kerning-2d-distance/`); the design proposal is
[`.plans/2026-12-13-kerning-2d-distance-check.md`](../../.plans/2026-12-13-kerning-2d-distance-check.md).
The rectilinear model this kernel replaces -- and whose §14 addendum previews
this one -- is [`kerning-tool-width.md`](kerning-tool-width.md).

Status legend: **shipped** = behaviour in the code today · **probe** =
measurement only, no code change.

---

## 1. The kernel as it ships (shipped, 2026-12-14)

`kerning_offset` (`plt_optimizer/generate/plt_font_renderer.py:710`) takes
`metric: KerningMetric` (`:240`, `Literal["flat", "distance"]`) and
`target_gap_design` -- the air the job mandates,
`G = character_spacing + kerning_min_gap_fraction * text_height` (design
units). Under `distance` (`:1222`'s default; `resolution.py:388`'s
`DEFAULT_KERNING_METRIC`, the resolver's fallback) the pair is measured by
`_kerning_distance_penetration` (`:584`):

```
target = G + tool                      # tool = r_left + r_right (engraved radii)
pen    = max_y ( max_{|t-y| <= reach} (left_x(t) + sqrt(target^2 - (t-y)^2))
                 - right_x(y) ) - G
reach  = min(max(window, target), target)
```

The model: ink is the glyph centreline silhouette dilated by the engraved
disc, so requiring `dist(ink_L, ink_R) >= G` is exactly "slide a disc of
radius `D = G + r_left + r_right` along the left facing silhouette and
measure how far past the right facing silhouette it reaches". The kernel
returns the excess `S - G`; the text cursor adds `G` (plus the structural
pair floor). `character_spacing` + `kerning_min_gap_fraction` therefore
**literally are the target straight-line distance** between the closest points
of the facing envelopes -- the `docs/TODO.md` request.

- **Equal-height contacts reduce bit-for-bit to the old charge**
  (`S - G = L - R + tool` at `dy = 0`), so the dominant case is unchanged;
  oblique pairs get the hypotenuse.
- **Sampling: both curves on the overlap of their envelope y supports**
  (`_kerning_curve_samples`, widened by half a band step). A curve is sampled
  only where its glyph has ink, which kills the phantom silhouette a
  bbox-domain scan gives a narrow glyph (a hyphen's full-height wall, measured
  at +0.109 em on `T-`), and the grid is independent of the tool: sampling
  each curve over its own reach-extended domain re-aligns the sample heights
  as the engraved diameter grows and the windowed max can *dip*, which broke
  the shop-facing property that a wider cutter never narrows a rendered string
  (`L-4`, Dino: 0.746 → 0.598 in before the grid fix, monotone after).
- **A height with no opposing sample within reach charges nothing.** The
  sliding window skips it (`continue`); charging it the bare
  `left_x - right_x` -- what a degenerate one-sample window does, its `sqrt`
  term clamped to `0` -- re-flattens the vertical dimension for exactly the
  pairs this metric exists to release (a pair 850 apart in x and 797 in y is
  1165 in a straight line and needs nothing; the leak charged it 650).
- **No envelope dilation under `distance`** -- the disc radius carries the
  tool allowance exactly (`:608`: "no envelope dilation on this path -- the
  disc radius *is* the tool allowance"). The `flat` path (`:721`'s keyword
  default, the config-only rollback for the Windows 7 plotter PC) keeps the
  dilation and every floor/scale/structural rule unchanged.
- **The window is floored at the target and saturates there** (`:652`): a
  disc of radius `target` cannot touch a contact further away in y than
  `target`, so `reach = min(max(window, target), target)` -- the knob can
  widen the look, never blind it. Unfloored at
  `kerning_window_fraction = 0.0` the 42-pair Dino census under-separates by
  1.914 em (the kernel's own comment).

## 2. What the census measures (shipped harness)

The probe lays out a real two-character line through the shipped renderer
(`_walk_line`, the only caller of `kerning_offset`) twice -- baseline kernel
and disc kernel -- and measures, per pair, the **advance** (the kernel offset,
design units) and the **air delta**: the true engraved ink-to-ink distance of
the placed pair (every stroke flattened to ~0.0005 in samples, minimum
Euclidean centreline distance, minus the engraved diameter) minus the target
air, in inches. Positive = over-separated (wasted advance); negative = the ink
closer than the job asked for. Production configuration of the runs below:
the 23-pair census `L- L4 T- F- E- OX Y4 AV VA TO Te Pa Fa YA C- -3 V4 71 k-
Z- 2- WA xY`, window 0.9, cutter 0.06 in + 0.015 buffer = **0.075 in
engraved**, target air **0.120 in**. `--metric distance` is the referee:
nothing in it knows about envelopes, bands or windows.

## 3. The rectilinear charge, per pair (probe)

At h = 0.5 in, 64-band catalog, window 0.9; advance in design units, air
delta in inches:

| pair | flat adv | distance adv | flat air delta | distance air delta |
|---|---|---|---|---|
| `L-` | 0.706 | 0.706 | +0.062 | +0.062 (floor-bound) |
| `E-` | 0.817 | 0.817 | -- | -- |
| `T-` | 0.484 | 0.702 | 0.000 | 0.000 |
| `OX` | 0.825 | 0.755 | +0.034 | +0.003 |
| `Y4` | 0.666 | 0.518 | +0.071 | +0.002 |
| `AV` | 0.754 | 0.626 | +0.063 | +0.002 |
| `AT` | 0.720 | 0.600 | +0.060 | -0.000 |
| `WA` | 1.112 | 1.002 | +0.054 | +0.002 |
| `xY` | 0.706 | 0.571 | +0.060 | +0.004 |

The oblique rows carry the finding: the rectilinear scan charged `Y4` 0.071 in
of air beyond the mandate, and the disc kernel closes the ink to +0.002 in
with a *smaller* advance (0.666 -> 0.518). `T-` is the same finding in the
opposite direction -- the hyphen under the `T` stem is an oblique contact
whose straight line is **longer** than the scan's rectilinear charge, so the
advance grows (0.484 -> 0.702) and lands the ink at the target. `L-` is
floor-bound (the hyphen's envelope is a single degenerate band and the
bbox-width floor governs the pair, §8); `E-` is a flat-to-identical vertical
facing edge.

## 4. The census sums (probe)

Sum of positive air deltas over the 23-pair census, em per font, mean over
fonts, window 0.9 (flat arm -> distance arm):

| catalog | h = 0.425 | h = 0.5 | h = 1.0 | h = 2.0 |
|---|---|---|---|---|
| 64 bands | 2.025 -> 0.065 | 1.969 -> 0.087 | 2.721 -> 0.071 | 3.135 -> 0.091 |
| 128 bands | 2.020 -> 0.033 | 1.955 -> 0.055 | 2.716 -> 0.038 | 3.131 -> 0.058 |

The 2D metric removes **96-98%** of the over-separation the wide window used
to cause. 128 bands removes roughly half of what the 64-band catalog leaves,
and the residue is envelope band quantization, not the algorithm: sub-sampling
the disc sweep 2x/4x changes nothing (the probe's accuracy ceiling: worst
pair 0.009 em at 64 bands, 0.004 em at 128).

Worst-case per pair: over-separation at most **+0.009 em** (h = 0.425 / 1.0,
128 bands) with one floor-bound outlier, `Stylus V,` at +0.42 em -- the
bbox-width floor, identical under both metrics and both catalogs, so not a
`distance` artefact. Worst under-separation at most **0.006 em** across 1360
measured rows: no pair engraves into its neighbour.

## 5. Identity, monotonicity, cost (probe)

- **Equal-height identity:** 224 of 684 catalogue pairs are bit-identical to
  the flat kernel at window 0 (the equal-height class), and the metric is
  monotone non-decreasing in the window -- widening the look can widen the
  charge, never shrink it.
- **Tool monotonicity (shop-facing):** a wider engraved diameter never
  narrows a rendered string. This is what the tool-independent sampling grid
  (§1) restored -- with per-curve reach-extended grids the charge dipped
  between 0.0 in and 0.0625 in on `L-4` (Dino) because the sample heights
  re-aligned as the target grew. Measured on the current kernel, strict at
  the diameters the shop runs: `L-4` 0.4685 → 0.5935 → 0.6235 in at 0 /
  0.0625 / 0.0775 in; `T-4`, `OX`, `Y4`, `L4` strict throughout; `C-3` shows
  the documented floors' plateau at the tiniest diameters (0.0 = 0.03125 =
  0.3194) then rises strictly.
- **Cost:** 286 us/pair (disc) vs 469 us/pair (the shipped flat kernel) on the
  64-band catalog. Full line layouts measure 0.54-1.48x; a 129-character
  paragraph is 30.6 ms both ways at h = 0.5 in, where everything but the
  kernel dominates. The metric is not a cost argument; it just is not a cost
  problem.

## 6. The catalog moves 64 -> 128 envelope bands (gated, not shipped)

128 envelope bands (`ENVELOPE_SAMPLES`, [`fonts/extract_plt_fonts.py`](../../fonts/extract_plt_fonts.py))
halve the band-quantization residual (§4) where the old kernel needed the
bands to *hide* the rectilinear error. **The shipped `fonts.json` is NOT
re-extracted in this change.** The band count is a measured constant, not a
knob: [`kerning-tool-width.md`](kerning-tool-width.md) §6/§9 measured
rectilinear-kernel ink overlaps at h = 0.425/1.0/2.0 in as 30 → 2/3/0 at 32
bands, 0/0/0 at 64, 2/3/0 at 128 -- density-dependent and *not* monotone --
so raising the density is gated on the disc metric showing **zero hard ink
overlaps at every height where the old kernel's regression appears**
(h = 0.425/1.0/2.0 in, the production kernel, both metrics, 17 fonts x 42
pairs, [`.probe/k2d/matrix.py`](../../.probe/k2d/matrix.py)). The probe
catalogs at 128 bands live under `.probe/cat128b`, and the 128-band catalog
reproduces the same advances to <0.005 design (`L-` 0.706 -> 0.707, `E-` 0.817
-> 0.821, `T-` 0.484 -> 0.702, `OX` 0.825 -> 0.755, `Y4` 0.666 -> 0.518) --
the gains come from the model, not from finer envelopes.
`tests/test_catalog_envelope_density.py` pins the band count the shipped
catalog carries and **skips on an un-extracted catalog**.

## 7. Reference behaviour that did not change

`L-` at h = 0.5 in, 0.091 in cutter, window 0.5, advance **0.4392 design**
under `flat` -- the pinned reference of the 2026-12-12 change -- is unchanged,
and unchanged under `distance`: the hyphen's envelope is a single degenerate
band, so the bbox-width floor governs the pair under both metrics
(`tests/test_kerning_tool_radius.py::test_hyphen_pair_uses_the_pair_diameter_floor`).
The disc sweep does not invent a phantom sample from the band pitch when a
silhouette has no extent to sweep (the kernel's sampling-domain tests, §9).

The same floor, not the disc, owns `Stylus` `V,` (h = 0.5 in): there the
`flat` and `distance` advances differ from each other by exactly the same
amount (+0.2106 design), i.e. the metric-agnostic bbox fallback governs the
pair under both metrics and the residual over-separation (0.42 em, the worst
in the 42-pair census) is a property of the swash font's fallback, not of the
disc model. Pairs the fallback owns respond to `min_glyph_width_fraction`,
not to `kerning_metric`.

## 8. Reading

The exact-reduction argument is two lines. A dilation's closest points realize
their distance on the original sets, so `dist(ink_L, ink_R) >= G` *is* the disc
sweep, and at `dy = 0` the hypotenuse is the leg: `S - G = L - R + tool`, the
2026-12-12 charge, bit for bit. Everything the model changes is therefore
oblique by construction -- `Y4`, `AV`, `WA`, `xY` pay less, `T-` pays the
straight line it actually needs, the census's 2.0-em over-separation at the
wide window collapses to the band-quantization residue.

The floors, not the metric, carry the typographic margin: the structural pair
floor `min(character_spacing, 0.05 * pair clearance)` is load-bearing --
**9 pairs of 1368 want to go below it** (a period under a `W` diagonal is the
canonical case) -- and the no-contact cap at
`character_spacing + bbox-width floor` and the bbox-width floor govern `L-`
and the `Stylus V,` outlier exactly as under `flat`.

`kerning_metric` cascades line -> label -> job (default `distance`); `flat` is
the config-only rollback -- the plotter PC is Windows 7, so rolling back the
metric is a `job-config.json` edit, not a code deploy. The shop sets
`"kerning_metric": "distance"` explicitly in `job-config.json` next to
`"kerning_window_fraction": 0.9`. The travel ledger is effectively
metric-neutral, as a kerning change should be: the golden fixtures' total
`usage.distance.by_design_travel` (normalized inches, `record_golden()`
harness) measures **67.0009 -> 66.7812 (twin, -0.33%)** and
**1158.1149 -> 1159.2137 (seer, +0.09%)** `flat` -> `distance`. The gain is
in advance quality (§3-§4), not in rapid travel; an earlier draft of this
probe quoted -6.1% travel, measured on a pre-release kernel that leaked the
flattened charge on far pairs (§1) and thereby *shrank* advances it should
not have -- the leak is exactly what the -6.1% was buying.

**Pinned by:** `tests/test_kerning_distance_metric.py` (the metric's default,
equal-height identity, the oblique straight-line target, the degenerate
sampling domain, the window floor + monotonicity, disc <= flat, the floors
unchanged, determinism, end-to-end `L-` tighter than `OX`, and the plumbing
through `_walk_line` / `render_text_line_plt_font` / `ResolvedTextLine`),
`tests/test_catalog_envelope_density.py` (128-band pins, skip-guarded),
`tests/test_plt_font_renderer.py::test_kerning_window_fraction_threads_through`
(pinned on `flat`, with the window-floor note),
`tests/test_kerning_envelope_dilation.py` (the five window-floor tests carry
the `flat` model), `tests/test_generate_determinism.py` (`GOLDEN_TRAVEL`
re-recorded), `tests/test_resolution.py::test_defaults_align_schema_and_job_config`
(pins the shop's `kerning_metric`).

## 9. Reproduce

```bash
# the census behind sections 3-4 (128-band catalog; the shipped catalog is the
# default when --catalog is omitted)
.venv/bin/python scripts/probes/kerning_2d_distance.py \
    --fonts Dino,Helv1 --catalog .probe/cat128b \
    --out docs/probes/results/kerning-2d-distance

# per-pair rows, single heights/windows (cells print advance_old->advance_new
# air_old/air_new; air in inches, signed)
.venv/bin/python scripts/probes/kerning_2d_distance.py \
    --fonts Dino --h 0.5 --windows 0.9 --pairs "L- OX"

# knob sweep: window 0 with and without the target floor (the 1.914 em note)
.venv/bin/python scripts/probes/kerning_2d_distance.py \
    --fonts Dino --windows 0.0,0.1,0.3,0.6,0.9 --no-floor

# kernel timing (the 286/469 us/pair pair)
.venv/bin/python scripts/probes/kerning_2d_distance.py --timing
```

The harness flags: `--fonts --all-fonts --h --cutter --windows --catalog
--pairs --metric {flat,distance} --subdiv --floor-clearance --timing
--no-floor --no-ext --out`. `--out DIR` writes `DIR/pair_metrics.csv` (one row
per pair per kernel) + `DIR/run.log` (the stdout prefixed by every resolved
input: font list, h, cutter, engraved diameter, target air, catalog, window,
subdiv, metric); default is stdout-only, so a disposable run leaves no git
dirt. The census runs above use the production configuration of §2 (23-pair
census, window 0.9, cutter 0.06 in + 0.015 buffer, target air 0.120 in);
`--baseline-dir`/`--out-dir` are not flags of this script -- there is no
baseline directory, the baseline is whatever `kerning_offset` the module
carries at run time.
