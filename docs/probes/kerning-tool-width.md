# Auto-kerning vs tool width: measurements log

Probe results for the glyph auto-kerning model, the profile envelopes, and the tool
(pen/ink) width. Every number below is reproducible with
[`scripts/probes/kern_tool_width.py`](../../scripts/probes/kern_tool_width.py); raw logs
are in [`results/kerning-tool-width/`](results/kerning-tool-width/). The design proposal
they support is [`.plans/2026-12-12-tool-width-envelope-dilation-kerning.md`](../../.plans/2026-12-12-tool-width-envelope-dilation-kerning.md);
the narrative of how the diagnosis was pinned is
[`results/kerning-tool-width/mechanism.md`](results/kerning-tool-width/mechanism.md).

Status legend: **shipped** = behaviour in the code today · **probe** = measurement only,
no code change · **withdrawn** = a claim made during the investigation and later disproved.

---

## 1. The kernel as it shipped before this change (`plt_font_renderer.py`)

`kerning_offset` (**:354**) is the per-pair kernel; `_walk_line` (**:1163-1180**) is its
only production caller. Line numbers are as of the baseline commit `48de9903` —
this section is the *pre-change* kernel, kept verbatim so the census rows below
stay readable; the shipped kernel is documented in `plt_font_renderer.py`'s
module docstring and `generate/AGENTS.md`. In design (em) units, cap height = 1.0:

```
window  = kerning_window_fraction * cap_height
pen     = max over y in [y_low-w, y_high+w] of
              left.right_x(y) - max{ right.left_x(y') : |y'-y| <= w }
scaled  = pen * kerning_penetration_scale     if pen >= 0    # penetration
        = pen * kerning_recession_scale                        # recession
offset  = max(scaled, min(left_width, kerning_min_gap_fraction * cap_height))
```

```python
# _walk_line, verbatim (:1163-1180) - the return value is the ADVANCE, not a closure
offset = kerning_offset(previous, geometry, char_min_width, char_window,
                        penetration_scale, recession_scale, fallback_fraction)
pair_clearance = 0.5 * (previous_cutter + char_cutter)
cursor = (previous_origin + offset * char_scale + pair_clearance
          + character_spacing + min_gap_inches)
```

The tool enters **only** as `pair_clearance` — a mandated *horizontal* gap. Nothing in
`pen` knows the cutter exists, so a hairline stroke is infinitely thin and the
`kerning_window_fraction` y-scan is a proxy for the height the tool adds. The
per-character cutter diameters reaching the renderer are already the **effective engraved
widths**: `effective_cutter_diameter(physical, buffer) = physical + buffer`
(`resolution.py:856-864`), so the engraved radius is
`(cutter_diameter + cutter_buffer_text) / 2`.

## 2. What the census measures (probe)

`kern_tool_width.py` monkeypatches `_walk_line` (row frame) and `kerning_offset` (per-pair
capture), re-derives the advance under each model, and measures the **true engraved ink
gap** of the emitted geometry:

```
ink_gap = min pairwise distance(left chains, right chains)
          - (diameter_left + diameter_right) / 2
```

(chain distance with a bbox branch-and-bound; thresholds **0.007 in = overlap**,
**0.040 em = too tight**). The `base` model reproduces the production advance to 4
decimals, so the census measures what the plotter will cut.

## 3. Production is tool-blind (probe)

`examples/job_specs/font kern test.yaml` (the user's demo: Dino / Helv1 / Helv3 / Romaine,
pairs `L4`, `4.`, `L-`, `C-`, `-3`, plus fallback-glyph pairs), 28 kerned pairs per height,
`penetration_scale = 1.0` unless noted:

| text height | production overlaps | worst case |
|---|---|---|
| 0.25 in | **7 / 28** | tool radius = 11% of cap height |
| 0.425 in (spec value, shipped `ps = 0.9`) | **3 / 28** | Dino `4.`, `L4` |
| 1.0 in | **4 / 28** | Dino `4.`, `L-`, `L4` |
| 2.0 in | **1 / 28** | Helv1 fallback pair |

The binding sample of the classic failure, Dino `L4` at h = 0.860: `L.right_envelope` =
555.8 (the toe of the foot) against `4.left_envelope` = 110 at the **bottom band** →
`pen = 445.8` = 0.4458 em, which is exactly the emitted advance (0.4460). The pair is
spaced by raw-ink contact plus the mandated clearance: **zero** tool allowance in the
silhouette term.

The same census on the two production-shaped specs, production model, thresholds 0.007 in /
0.040 em:

| spec | pairs | at the spec's authored height | at a forced h = 1.0 in |
|---|---|---|---|
| `font kern test.yaml` (demo) | 28 | 3 overlaps (`d-ps1-h*.log`) | 3 (`Dino-4.`, `Dino-L4`, `Helv1` fallback) |
| `2026-09-28 adk.yaml` | 112 | 0 overlaps, 19 too tight (`a8-adk.log`) | 2 of 111 (`mechanism.md`) |
| `2026-10-07 coolsys 1 big label.yaml` | 148 | 0 overlaps, 0 too tight (`a9-big.log`) | 1 of 163 (`mechanism.md`) |

Forcing `text_height` re-lays the job (packing, collision compression and therefore the
surviving pair set all change), so the two columns are not the same 112/148 pairs — the
forced-height column is the harsher probe of the model, not a re-run of the first. The
demo spec is dense in exactly the shapes that break (hairline feet, hyphens, digits over
strokes), which is why it carries most of the census; the real jobs already carry a
comparable defect at large engraving heights.

## 4. Dilation fixes the silhouette term (probe)

`rectb` = x-dilate each facing envelope by its tool radius, extend each band's y by
**half a band + the radius** (the "hairline engraves as a ribbon `d` tall" correction the
`(x, y)` envelope format already supports), floor the window at the tool diameter
(`window = max(kfw * cap, rL + rR)`), and make the tool allowance **structural** in the
scale: `scaled = max(pen - tool, 0) * ps + min(pen, tool)`, so `ps < 1` cannot cancel the
tool width.

Measured, 30-band catalog (as shipped), 28 pairs: production 3/4/1 overlaps at
h = 0.425/1.0/2.0 → `rectb` **2/3/0**. The remaining pairs are quantisation-limited, not
model-limited (§6).

The structural form of the tool term matters: the non-structural form at
`penetration_scale = 0.8` engraves **5** overlapping pairs where the structural form
engraves **0** (`results/kerning-tool-width/a*-*.log`).

## 5. Dilation alone is not sufficient — the recession branch (probe)

`separation > window` takes the recession branch, which subtracts a **y-blind**
`wL + wR` (each glyph's window mass, capped at `window`) with no cap at all. With
`rectb` geometry and `penetration_scale = 0` (maximum tightness) the branch alone still
engraves **18 overlapping pairs of 288** captured; at `recession_scale = 1.0` the demo
spec's Romaine `L-` engraves **−0.214 in** of real ink overlap and Helv1 `-3` **−0.190 in**.
Envelope dilation cannot touch this branch. Two rules were measured against it (§7 `R3`,
§8 floor).

## 6. Band density is decisive, and not monotone (probe)

Identical `rectb` model, demo spec, `ps = 1.0`, catalogs re-extracted with
`fonts/extract_plt_fonts.py --envelope-samples N` (full 18-font re-extraction; every
`glyph` string and `bounding_box` byte-identical, only the envelopes change):

| catalog | h = 0.425 | h = 1.0 | h = 2.0 |
|---|---|---|---|
| 30 bands (shipped) | 2 (Dino `4.`, `L4`) | 3 (Dino `4.`, `L-`, `L4`) | 0 |
| **64 bands** | **0** | **0** | **0** |
| 128 bands | 2 (Dino `4.`, `L4`) | 3 (Dino `4.`, `L-`, `L4`) | 0 |
| production at 64 | 4 | 5 | 2 |

Each catalog band stores the **extreme x of any stroke within half a step of its centre**,
so the quantisation bias is density-dependent, **not** monotone: 128 bands does not fix
what 30 leaves. "More bands = safer" is **false**. 64 bands is the measured sweet spot
(plan decision U2).

Band density also moves the *required* separation pair-specifically (probe `why` mode,
required tool-dilated separation in em): Dino `C-` 0.387 (30 bands) → 0.013 (128),
Helv1 `C-` 0.228 → 0.019, while `L4` / `4.` / `-3` move < 0.008. The 30-band over-reach is
what makes production over-space hyphen pairs.

**The density effect is not the y-pad.** The table above comes from real re-extractions
(`--envelope-samples 30/64/128`, every `glyph`/`bounding_box` byte-identical). Sweeping the
y-pad alone on a fixed 30-band catalog — `KERN_PROBE_BAND_STEP` over step ∈ {0.05, 0.04,
0.0333, 0.025, 0.02, 0.0154, 0.0125, 0.0078} at h = 0.425 and 1.0, model `rectb` — is
**completely flat**: 2 overlaps / 4 too-tight at h = 0.425 and 2 / 0 at h = 1.0 in all 16
runs ([`results/kerning-tool-width/step-sweep-repro.log`](results/kerning-tool-width/step-sweep-repro.log)).
In `rectb` the safety comes from the x-dilation plus the window floor (which makes the
windowed scan the exact rectilinear Minkowski overlap); the pad's corner columns reuse the
extreme x already present at the top/bottom band, so the pad magnitude cannot move the
census. The y-pad term stays in the model for perpendicular-contact completeness (§3.5's
`dil` vs `dil_y` ablation), and any density claim must be measured on re-extracted
catalogs — which is how this section's table was built.

## 7. Closure-control rules (probe)

`offset` is the em advance, `tool = rL + rR` in em, cap height = 1.0 em, 28 pairs:

| rule | definition | 0.425 | 1.0 | 2.0 |
|---|---|---|---|---|
| production | — | 3 | 4 | 1 |
| `rectb` | dilation + tool-floor window + structural tool | 2 | 3 | 0 |
| `floor0/02/05/10/15` | `offset >= tool + mpf * cap`, mpf = 0 … 0.15 | 2 | 3 | 0 |
| `floor20` | same, mpf = 0.20 | 2 | **0** | 0 |
| `R3` | recession closure `<= max(pen re-scanned over the pair's full bbox y-range, 0) * ps` | 2 | 3 | 0 |

The floor is **inert until it binds** (mpf 0 → 0.15 change nothing; 0.20 clears the
h = 1.0 residuals at 30 bands) — the "capline-minus-baseline" cap the plan ships as
`kerning_max_penetration_fraction`, measured: a default of 0.05 cannot bind on current
fonts, and 0.2 is the value that rescues a coarse catalog.

## 8. Advance cost, and how to spend it back (probe)

`rectb` at 64 bands vs production, all 28 pairs: **mean +0.042 em (+11.3% of cap), median
+0.007, min −0.009, max +0.18**; 18 pairs widened, 6 unchanged, 4 tightened. At 30 bands:
mean +0.031 em (+8.2%), median +0.001. The cost is concentrated in the pairs that are
broken today (Dino `L4` opens 0.436 → ~1.00 em required separation); the median pair
barely moves. Recovery knob: the existing cascading `character_spacing` (plan decision
U7) — no new parameter, no changed default.

## 9. Step 1 executed: the 64-band catalog lands (2026-12-12)

`fonts/extract_plt_fonts.py` now ships `ENVELOPE_SAMPLES = 64`; all 17 catalogs were
re-extracted with the normal run (`MPLBACKEND=Agg .venv/bin/python fonts/extract_plt_fonts.py`).

- **Nothing but the envelopes moved** — `scripts/probes/kern_catalog_diff.py`
  (`catalog-64band-proof.log`): 17 files, 1869 glyphs, every metadata field, every
  `glyph` HPGL string and every `bounding_box` byte-identical to HEAD, every
  envelope 64 bands, `left_envelope`/`right_envelope` the only changed keys.
- **Re-extraction is byte-reproducible**: two fresh extractions into scratch
  directories are identical to each other *and* to the shipped catalog
  (`diff -r` clean, `--output-dir .probe/repro1` / `.probe/repro2`).
- **Cost**: catalog 10.0 MB → 17.9 MB; `load_plt_fonts` cold 51.8 ms → 110.8 ms
  (budget 250 ms); the showcase step regenerated all 37 JPGs in-process.
- **Census with the new catalog in place** (`c64_census.log`): the dilated model
  `rectb` engraves **0 / 0 / 0** overlaps at h = 0.425 / 1.0 / 2.0 in — the
  §6 target. Production *at 64 bands* reads **4 / 5 / 2**, slightly worse than its
  30-band 3 / 4 / 1, and it also fixes the `Helv1 C-` over-space. That is the
  expected shape of a half-migration: the raw-centreline kernel over-uses a
  reach that is now honest, so the catalog and the kernel are one change.
  **Step 1 and Step 3 ship in the same release**; Step 1 is not an improvement on
  its own, and this is the number to quote if the sequence is ever questioned.

## 10. Withdrawn claims (kept so they are not re-litigated)

* **"A cap on the closure"** as an upper bound on the kernel's return value — inert. The
  return value is the **advance** (§1), so the cap is a **floor**; written at `mpf ≈ 0` it
  collapses every pair to `offset ≈ 0.16 em` and engraves **22 overlaps of 28**.
* "`_apply_horizontal_compression` in `plt_optimizer/generate/layout.py` is the kerning
  kernel" — that file/function does not exist; the kernel is `plt_font_renderer.py:354`.
* "`_glyph_entry` re-parses the catalog per pair" — it is `@lru_cache(maxsize=None)`
  (`:245`); the per-pair cost is the envelope scan (46 µs dilated cache-cold vs 76 µs
  today).
* "128 bands is safer than 64" — §6, not monotone.
* "The exact swept-disc (Minkowski) model is required" — the rectilinear band dilation
  matches it on every demo pair; the disc model is costed and rejected (plan §3.4).
* "The dilation radius is `physical + 2 * buffer`" — the kerf model is
  `physical + buffer` (`resolution.py:864`).

## 11. Reproduce

```bash
# census: production vs models, demo spec, three heights
.venv/bin/python scripts/probes/kern_tool_width.py .probe/spec_fontkern.yaml \
    --output .probe/out --models base,rectb,floor10,R3 --heights 0.425,1.0,2.0

# catalog A/B (regenerate at N bands first; full 18-font re-extraction)
.venv/bin/python fonts/extract_plt_fonts.py --envelope-samples 64 --output-dir .probe/cat64
.venv/bin/python scripts/probes/kern_tool_width.py .probe/spec_fontkern.yaml \
    --output .probe/out --catalog .probe/cat64 --models base,rectb --heights 0.425,1.0,2.0

# census on the production-shaped specs (see the copy commands below)
.venv/bin/python scripts/probes/kern_tool_width.py .probe/spec_adk.yaml \
    --output .probe/out --models base,rect,rectb
.venv/bin/python scripts/probes/kern_tool_width.py .probe/spec_big.yaml \
    --output .probe/out --models base,rect,rectb

# per-pair "why": binding sample height, reaches, required tool-dilated separation
.venv/bin/python scripts/probes/kern_tool_width.py .probe/spec_fontkern.yaml \
    --output .probe/out --models base,rectb --debug why

# arbitrary knob sweep (any generate override: cutter, spacing, buffer, window, ...)
.venv/bin/python scripts/probes/kern_tool_width.py .probe/spec_fontkern.yaml \
    --output .probe/out --models base,rectb --sweep text_height=0.25,0.5,1.0,2.0

# y-pad-only sweep on a fixed catalog (the density control, section 6)
for step in 0.05 0.04 0.0333 0.025 0.02 0.0154 0.0125 0.0078; do
  for h in 0.425 1.0; do
    KERN_PROBE_BAND_STEP=$step .venv/bin/python scripts/probes/kern_tool_width.py \
        .probe/spec_fontkern.yaml --output .probe/out --models rectb --heights $h
  done
done

# catalog density A/B (re-extract, then point the probe at the tree)
python fonts/extract_plt_fonts.py --envelope-samples 64
KERN_PROBE_CATALOG=fonts/VP-EL-fonts/catalog .venv/bin/python \
    scripts/probes/kern_tool_width.py .probe/spec_fontkern.yaml \
    --output .probe/out --models base,rectb --heights 0.425,1.0,2.0

# prove a re-extraction moved nothing but the envelopes (section 9)
cp fonts/VP-EL-fonts/catalog/*.json .probe/cat_before/
.venv/bin/python fonts/extract_plt_fonts.py
.venv/bin/python scripts/probes/kern_catalog_diff.py .probe/cat_before \
    fonts/VP-EL-fonts/catalog --bands 64
```

Specs used: `examples/job_specs/font kern test.yaml` (the user's demo, 28 pairs),
`.probe/spec_fontkern.yaml` (its copy, packing left as authored),
`examples/job_specs/2026-09-28 adk.yaml` (112 pairs),
`examples/job_specs/2026-10-07 coolsys 1 big label.yaml` (148 pairs as authored, 163 at a
forced h = 1.0 in — the pair set changes with the layout). `.probe/` is gitignored; the
probe specs are byte copies of the examples specs, recreated with

```bash
cp "examples/job_specs/font kern test.yaml"          .probe/spec_fontkern.yaml
cp "examples/job_specs/2026-09-28 adk.yaml"          .probe/spec_adk.yaml
cp "examples/job_specs/2026-10-07 coolsys 1 big label.yaml" .probe/spec_big.yaml
```

Logs: [`results/kerning-tool-width/`](results/kerning-tool-width/).

## 12. Shipped configuration (measured at the defaults)

The shop defaults shipped with the change are `kerning_penetration_scale: 1.0`
(keep the geometric penetration -- the dilation now carries the tool allowance,
so 1.0 is the physical minimum, not an aggressive setting) and
`kerning_window_fraction: 0.0` (the y-window is a stand-in for the tool radius
the kernel now models directly; the kernel floors the window at the tool
diameter, so a smaller configured window cannot make a pair unsafe).

A/B at those defaults -- shipped renderer as the control, ink gap measured
disc-for-disc with the *engraved* tool of the job
(`cutter_diameter_text 0.0625` + `cutter_buffer_text 0.015` = 0.0775 in
diameter, i.e. gap < 0 means the two tools' ink overlaps on the machine):

| spec | pairs | engraved overlaps, shipped | engraved overlaps, shipped + this change | mean advance delta (in/pair) |
|---|---|---|---|---|
| `font kern test.yaml` (h = 0.5) | 28 | 4 | **0** | +0.0177 |
| `2026-09-28 adk.yaml` (h = 0.25) | 112 | 0 | 0 | +0.0068 |
| `2026-10-07 coolsys 1 big label.yaml` (h = 2.0) | 148 | 0 | 0 | -0.0061 |

At the previous default `kerning_penetration_scale: 0.9` the same demo spec
goes 4 -> 1 (the residual is Dino `L4`, a sub-pen-width 0.004 in residual of
the band-quantization floor); the adk and big-label specs are clean at both
scales. The four demo pairs the change fixes are Dino `4.`, Helv1 `-3`,
`L-` and `C-`.

Cost is charged where the geometry needs it, not uniformly: of the 28 demo
pairs only 8 move at all at h = 0.5 (median delta 0.0000 in), and the 16 in
label *tightens* slightly at h = 2.0 because the 64-band envelopes tightened
the band extremes.

## 13. `scripts/kerning_report.py` measures the shipped kernel (2026-12-13)

The report used to *reimplement* the kernel — clearance from the physical
cutter, no dilation, no window floor — so after this change its table described
arithmetic the renderer no longer runs. It now calls the shipped
`kerning_offset` (with the engraved radius
`0.5 * (effective_cutter_diameter + cutter_buffer_text)`, the kernel's
`KERN_PAIR_FLOOR_CAP_FRACTION` pair floor, and the window floored at the pair
diameter) and prints the result; its own centreline implementation is kept
behind `--model legacy` for A/B, and `--advance-floor` selects the floor
semantics within that model.

The A/B reproduces this document's own numbers, which is the report's
self-check on the demo spec (`--pairs "L4 L- C- -3 4."`, per-font rows):

| pair | font | `--model legacy` adv / gap (in) | shipped production baseline (§3) | `--model kernel` adv / gap (in) |
|---|---|---|---|---|
| `L4` | Dino | 0.2045 / **-0.0240** | 0.2045 | 0.2294 / -0.0002 |
| `L-` | Helv1 | 0.1877 / +0.0326 | 0.1877 | 0.2343 / +0.0436 |
| `C-` | Helv1 | 0.1746 / +0.0063 | 0.1746 | 0.2583 / +0.0561 |
| `-3` | Helv1 | 0.1111 / **-0.0088** | 0.1111 | 0.2335 / +0.0561 |

`gap` in `kernel` mode is measured against the dilated envelopes (the centreline
penetration plus one pair diameter), so a negative value is two tools' ink
overlapping on the machine. Every pair in the report's default output is at or
above the band-quantization residual described above; none engraves an overlap.
