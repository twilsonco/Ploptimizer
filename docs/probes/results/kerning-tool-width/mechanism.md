# Mechanism: why tool width is missing from auto-kerning (goal Step 0, evidence)

Probe: `scripts/probes/kern_tool_width.py` (usage in `docs/probes/kerning-tool-width.md`).
Specs: `examples/job_specs/font kern test.yaml` (the user's demo) and the
`.probe/spec_fontkern.yaml` copy used for sweeps; catalog variants `.probe/cat30`,
`.probe/cat64`, `.probe/cat128` (regenerated with
`.venv/bin/python fonts/extract_plt_fonts.py --envelope-samples N --output-dir DIR`,
full re-extraction of all 18 fonts from `fonts/data/envelopes`, `envelope_samples: N`
recorded in every `catalog/<Font>.json`, which `_resolve_plt_font` propagates to the
renderer). Raw logs in this directory; the machine-readable status line is
`.probe/evidence.status`.

## 1. The live kernel and its arithmetic (production, `git`-clean tree)

`plt_optimizer/generate/plt_font_renderer.py::kerning_offset` (:354) is the per-pair
kernel; the only production caller is `_walk_line` (:1163). In design/em units
(cap height = 1.0):

```
window  = kerning_window_fraction * cap_height
pen     = max over y in [y_low-w, y_high+w] of
              left.right_x(y)  -  max{ right.left_x(y') : |y'-y| <= w }
scaled  = pen * kerning_penetration_scale   if pen >= 0     # penetration branch
        = pen * kerning_recession_scale                      # recession branch
offset  = max(scaled, min(left_width, kerning_min_gap_fraction * cap_height))
```

`_walk_line` adds the mandated clearance in the inch frame — caller, verbatim
(:1163-1180):

```python
offset = kerning_offset(previous, geometry, char_min_width, char_window,
                        penetration_scale, recession_scale, fallback_fraction)
pair_clearance = 0.5 * (previous_cutter + char_cutter)
cursor = (previous_origin + offset * char_scale + pair_clearance
          + character_spacing + min_gap_inches)
```

so the kernel's returned `offset` is an **advance in design (em) units** (cap height =
1.0), *not* a closure — measured, and the probe reproduces the emitted advance from it
exactly. `_scale_geometry` divides by `_DESIGN_UNITS_PER_INCH = 1000` (the *design* frame,
not the 1016 device scale). The per-character cutter diameters reaching the renderer are
already the **effective engraved widths**: `resolution.py::effective_cutter_diameter
(physical, buffer)` returns `physical + buffer` (:856-864, the kerf model), so the
dilation radius is `(cutter_diameter + cutter_buffer_text) / 2` (U8) — no new plumbing.

There is **no tool radius in the silhouette term at all** — the cutter enters only
through the additive clearance, i.e. as a mandated *horizontal* gap. Two consequences,
both measured:

* a hairline stroke is infinitely thin, so a pair can close until the *centrelines*
  touch, leaving the two engraved ribbons merged;
* the scan range `[y_low - w, y_high + w]` is the `kerning_window_fraction`
  workaround, a proxy for the vertical extent the tool adds.

`_glyph_entry` (:245) is `@lru_cache(maxsize=None)`, so the catalog parse + envelope
build is once per `(font, char)` per process; the dilation must be cached alongside it
(keyed font, char, side, radius) to keep the kernel O(1) per pair (measured: 46 µs/pair
cache-cold dilated vs 76 µs/pair for today's kernel, pure Python).

## 2. Measured defect (production `base`, real ink gap of the emitted geometry)

The census measures the true ink gap as
`min pairwise distance between the emitted stroke chains − (diameter_left + diameter_right) / 2`
(chain distance with a bbox branch-and-bound), thresholded at 0.007 in = overlap and
0.04 em = too tight.

| run | result |
|---|---|
| demo spec, 28 pairs, h = 0.425, shipped `ps = 0.9` | `base` **3 overlap** (Dino `4.`, Dino `L4`, Helv1 fallback pair), 11 too tight |
| demo spec, 28 pairs, h = 1.0, `ps = 1.0` | `base` **4 overlap** (Dino `4.`, `L-`, `L4`, Helv1 fallback pair) |
| demo spec, 28 pairs, h = 2.0, `ps = 1.0` | `base` **1 overlap** (Helv1 fallback pair), 4 too tight |
| demo spec, h = 0.25, `ps = 1.0` | `base` **7 overlap** of 28 — small text is worst (tool radius ~11% of cap) |

Worst-case penetration-branch example, Dino `L4` at h = 0.860: the binding sample is
the **bottom band** — `L.right_envelope` = 555.8 (the toe of the foot, 0.5558 em) minus
`4.left_envelope` = 110 at that band → `pen = 445.8` = **0.4458 em**, which is exactly
the advance the pipeline emits (0.4460). The pair is spaced by the raw-ink contact plus
the mandated clearance, with **zero allowance for the tool** in the silhouette term.

## 3. The proposed model, measured

`rectb` = x-dilate each envelope by the tool radius (sign = facing side), **extend each
band's y by half a band + the radius** (this is the "hairline becomes a ribbon d tall"
correction the envelope format already supports), floor the window at the tool diameter,
and make the tool allowance **structural** in the scale
(`scaled = max(pen - tool, 0) * scale + min(pen, tool)`, so `ps < 1` cannot cancel the
tool width).

| model | demo spec, 28 pairs | overlaps |
|---|---|---|
| `base` (production, ps = 1.0, h = 0.5) | | 3 |
| `rectb` (x + y dilation, tool-floor window, structural tool) | | **0** |
| `rectb` + geometric recession bound (`R3`) | | **0** |
| `rectb` + cap-height guard rail at mpf = 0 (`R1`) | | **0** |

Dilation alone is **not** sufficient: with the y-extension missing (`rect`, x only) the
`L-` / `C-` pairs stay broken, and the recession branch
(`separation > window`) subtracts a **y-blind** amount (up to `2 x window`) regardless of
vertical alignment. At `kerning_recession_scale = 1.0` that branch alone engraves real
overlaps — `ps = 0` with `rectb` geometry still leaves **18-20 overlapping pairs** of 288
captured (e.g. Romaine `L-` -0.214 in, Helv1 `-3` -0.190 in). Dilation cannot fix that
branch; a cap on the closure can.

Closure-control rules measured on the demo spec (28 pairs, `ps = 1.0` = the worst case),
where `offset` is the em advance and `tool = rL + rR` in em:

| rule | definition | h = 0.425 | h = 1.0 | h = 2.0 |
|---|---|---|---|---|
| `base` (production) | — | 3 | 4 | 1 |
| `rectb` (dilation + tool-floor window + structural tool) | — | 2 | 3 | 0 |
| `floor0/02/05/10/15` | `offset >= tool + mpf * cap`, mpf = 0 … 0.15 | 2 | 3 | 0 |
| `floor20` | same, mpf = 0.20 | 2 | **0** | 0 |
| `R3` | recession closure `<= max(pen_full_bbox_window, 0) * ps` (geometric) | 2 | 3 | 0 |

Two findings:

1. The floor is **inert until it binds** — mpf 0 → 0.15 changes nothing, mpf = 0.20 clears
   the h = 1.0 residuals. Exactly the guard the user proposed; the measurement says where
   it has to sit to matter (~0.2 cap heights).
2. An implementation trap, found by measurement: the kernel's return is the **advance**,
   so "a cap on how far two characters may be moved towards one another" must be a
   **floor on the advance**. Written as an upper bound it is inert; written at the tool
   diameter (mpf ≈ 0) it collapses every pair to `advance ≈ 0.16 em` and engraves **22
   overlaps of 28**. Recorded so the implementation does not repeat it.

**Band density is decisive for the residual** (identical `rectb` model, 28 pairs):

| catalog | h = 0.425 | h = 1.0 | h = 2.0 |
|---|---|---|---|
| 30 bands (shipped) | 2 overlap (Dino `4.`, `L4`) | 3 (Dino `4.`, `L-`, `L4`) | 0 |
| **64 bands** | **0** | **0** | **0** |
| 128 bands | 2 (Dino `4.`, `L4`) | 3 (Dino `4.`, `L-`, `L4`) | 0 |

The 30-band quantisation *understates* a glyph's reach at the binding band, so the model
under-spaces Dino `4.` / `L4` / `L-` even after dilation — and 128 bands does **not** help
(the band-extreme semantics make the bias density-dependent, not monotone). The user's U2
choice of **64 bands is the measured sweet spot**: `rectb` at 64 bands engraves **zero**
overlapping pairs at every demo height, costing mean +0.042 em (+11.3% of cap), median
+0.007, max +0.18 (18 pairs widened, 6 unchanged, 4 tightened). At 64 bands the advance
floor is inert at mpf ≤ 0.10, so it ships as a documented guard rail rather than a crutch.

## 4. Catalog band density (30 -> 64 / 128 bands)

Band density changes the *required* tool-dilated separation pair-specifically, not
uniformly (probe `why`, required separation in em): Dino `C-` 0.387 (30 bands) -> 0.013
(128 bands), Helv1 `C-` 0.228 -> 0.019, while `L4`, `4.`, `-3` move by < 0.008 em. The
30-band quantisation over-states a glyph's reach inside a band, which is what makes
production over-space hyphen pairs; it is also the residual floor for Dino `4.` at
h = 1.0. The user's decision (U2) is **64 bands**, with the 30/64/128 comparison recorded
so the shop can move the knob.

## 5. Reading

1. Dilate x **and** y at glyph-load, from the effective engraved radius
   `(cutter_diameter + 2 * cutter_buffer_text) / 2` (U8), so the tool enters the
   silhouette term, not just the mandated gap.
2. Floor the window at the tool diameter (U3) and make the tool allowance structural in
   the scale, so `kerning_penetration_scale` stays an aesthetic knob (U5).
3. Bound the recession branch (`R3`, geometric, no new parameter) and ship
   `kerning_max_penetration_fraction` as the **floor on the advance** that the user asked
   for (`offset >= tool + mpf * cap_height`): inert at mpf ≤ 0.10 with the 64-band
   catalog, and the only rule measured to clear the residuals when the catalog is coarser.
4. Re-extract the catalog at 64 bands (U2) — measured zero overlaps at every demo height;
   30 and 128 both leave the Dino residuals.
5. Net width increase (U7): mean advance +0.034..+0.042 em (+9% of cap at h = 0.425,
   +2.8% at h = 1.0), median ~0, max +0.30 em; Dino `L4` opens 0.436 -> ~1.00 em. Accept
   the correct geometry, retune `character_spacing`.
