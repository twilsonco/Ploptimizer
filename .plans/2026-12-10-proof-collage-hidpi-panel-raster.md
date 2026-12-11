# Fix: proof-collage panels render zoomed/clipped on Retina (HiDPI) displays

Status: plan, approved-for-review. Date: 2026-12-10. Author: pi (investigation + plan).

## 1. Symptom

The photo-collage proof sheet (`<job_id>_proof.jpeg`) produced for **jobs and
jobsets** renders each plate panel zoomed in and hard-clipped, making the labels
look vertically stretched (lower aspect ratio) compared with the correct proof.
Reproduces from `scripts/run_integration_test.py` **and** `plt-optimizer
generate`, on this Mac dev machine (the Windows/PyInstaller path is untested and
deliberately out of scope).

Reference pair supplied by the user, and the deterministic reproduction:

| file | size | aspect | verdict |
|---|---|---|---|
| `..._proof copy.jpeg` (Dec 7) | 6549x2704 | 2.4220 | correct |
| `..._proof correct.jpeg` (1200px preview) | 1200x495 | 2.4242 | correct |
| `..._proof incorrect.jpeg` (1200px preview) | 1200x466 | 2.5751 | bad |
| `..._proof.jpeg` (Dec 10 12:04) | 3512x1364 | 2.5748 | bad |
| `..._proof.jpeg` (Dec 10 **19:01**, current tree) | 3512x1364 | 2.5748 | bad — reproduces |

## 2. Root cause (established, measured — not a hypothesis any more)

`plt_optimizer/diagnostics/plotter.py` → `figure_to_image()` rasterises a panel
figure by reading matplotlib's Agg buffer at the canvas's **logical** size:

```python
canvas.draw()
width, height = canvas.get_width_height()
image = Image.frombytes("RGBA", (width, height), bytes(canvas.buffer_rgba()))
return _crop_to_content(fig, image, dpi=dpi)   # box measured in inches * dpi
```

matplotlib's HiDPI bookkeeping (matplotlib 3.11.0, `backend_bases.py`) makes
that combination invalid on a Retina display:

* `_set_device_pixel_ratio(ratio)` (line 2037-2039) rewrites the figure:
  `dpi = ratio * figure._original_dpi` — so with dpr 2, `fig.set_dpi(150)`
  measures as `fig.get_dpi() == 200` (observed).
* `get_width_height(physical=False)` (line 2042-2063) divides by the ratio: it
  returns **logical** px, while `buffer_rgba()` is **physical** —
  `dpr² × logical × 4` bytes.
* `Image.frombytes` **silently ignores trailing bytes**, so a dpr-2 buffer is
  re-laid as logical-sized rows: each output row takes the *left half* of one
  physical row, the next row the *right half*. The result is a dpr× zoom of the
  plate's top-left, with the axes' left/bottom spines pushed off the end of the
  buffer. The tight crop (nominal-dpi px) then chops the rest.

matplotlib itself sidesteps exactly this when rasterising offscreen —
`print_figure` pins the ratio (line 2224-2226):

```python
cbook._setattr_cm(self.figure, dpi=dpi),
cbook._setattr_cm(self.figure.canvas, _device_pixel_ratio=1),
cbook._setattr_cm(self.figure.canvas, _is_saving=True),
```

The proof-panel path never pins it. Windows/headless canvases report dpr 1
(logical == physical) and are unaffected; a Retina Mac reports 2.

### Fingerprint match, plate 1 of `examples/job_specs/2026-11-23 CES vons 1897.yaml`

The plate's tight content box is **12.8467 x 8.9367 in**.

| measurement | correct sheet | bad sheet | reading |
|---|---|---|---|
| panel 1 raster | 3853x2680 | 1998x1340 | 2680 = 8.933in x **300dpi**; 1340 = 8.933in x **150dpi** |
| label row pitch (ink) | 125 px = 0.4167 in | 251 px = 0.4167 in | same ink, **dpr 2** px/inch |
| ink origin in panel | (46, 48) | (47, 37) | the crop origin at the *nominal* dpi |
| ink vs panel edge | 44 px margin | **flush at right + bottom** | hard clip, not a margin |
| panel aspects (3 plates) | 1.4377 / 0.5228 / 0.4653 | 1.4910 / 0.5754 / 0.5187 | each ~62 px too wide, same height |

The ink is intact and identical in inches; only the raster/crop resolution
spaces disagree.

### Trials (all in gitignored `.probe/proof_inv/`, matplotlib 3.11.0)

* `simulate_crop_bug.py` — feeding the good panels through the real collage
  engine with a raster/crop dpi desync yields **3512x1364, aspect 2.5748**: the
  bad sheet's exact dimensions.
* `probe_dpr.py` — `canvas.device_pixel_ratio = 2` reproduces it with **no other
  change**: buffer 4x the logical size, `frombytes` succeeds by truncation,
  cropped panel 2002x1353 (bad sheet: 1998x1340), ink origin (24,37) vs (47,37),
  ink clipped right **and** bottom, row pitch 240 px vs 251 px.
* `trial_fix5.py` — the fix: pin `_device_pixel_ratio = 1` around draw + buffer
  read + crop, and assert the buffer length matches `w*h*4`.

  | canvas dpr | shipped code | fixed code |
  |---|---|---|
  | 1 | 1962x1433, ink 1907x1385, no clip | **identical, pixel diff mean 0.000 max 0** |
  | 2 | 996x744, ink clipped left+right+bottom, ink aspect 2.567 (true 1.377) | **identical to baseline** |
  | 3 | 596x463, ink unrenderable ("no ink") | **identical to baseline** |

* `trial_fix3.py` — the alternative (rasterise via `fig.savefig(format="png")`,
  which matplotlib implements dpr-safe) also reproduces the baseline geometry
  exactly (1962x1433, ink 1907x1385, no clipping) at dpr 1 **and** 2.
* dpr 1 / 2 / 3 with the fix produce bit-identical panels (mean diff 0.000), so
  the Windows plotter PC's output does not change.

## 3. Ruled out (each with evidence, so nobody re-walks them)

* **The vendored collage engine** (`plt_optimizer/vendor/pyphotocollage.py`) —
  zero `crop()` calls, every resize aspect-preserving; the bad sheet's geometry
  (2043+686+602 + gutters = 3512 at common height 1340) is exactly what
  `makeCollage` must return for the panels it was handed. It faithfully tiled
  already-corrupted panels.
* **Collage args** — `job-config.json:101` `proof_collage_args: "-t rows -r
  1.5"`; `-r` is a row-count heuristic, never a stretch; `-S 5000` clamps the
  sheet (`makeCollage` correctly received `max_collage_size=7178` at 300 dpi).
* **`tight_content_box` unit math** — `Figure.get_tightbbox` returns **inches**
  in mpl 3.11 (docstring + dpi-invariance test), so
  `transformed(fig.dpi_scale_trans) * dpi/fig.get_dpi()` == inches x dpi. An
  early "100x inflation" theory of mine was an artifact of testing at
  fig.dpi=100 (px == inches numerically) — retracted.
* **Legend/colorbar inflating a tight box** — no colorbar in the proof-panel
  renderer (`plot_physical_strokes`), `ax.legend(loc="upper right")` is inside
  the axes, no `bbox_to_anchor` anywhere in the file's history.
* **`job-config.json` drift** — the working copy differs from HEAD only in
  `kerning_window_fraction` (0.2 -> 0.3) and `packing_priority` order; HEAD's
  config yields the identical 6549x2704 proof.
* **A 1016-units/inch device-scale bug** — ink geometry is identical in inches
  between the two sheets; nothing in `core/units.py` is involved. My interim
  "8x ink-vs-axes" reading was a mis-measured row pitch (real pitch 0.417 in,
  not 0.239 in) — retracted.
* **Environment drift** — matplotlib 3.11.0, `dist-info` mtime Oct 28 2026,
  identical across the good (Dec 7) and bad (Dec 10) files.

## 4. Assumptions

1. **The failing canvas reports dpr > 1.** The bad file's ink is at 2x the px
   per inch of the crop box, which is the dpr=2 fingerprint, and setting dpr=2
   on an otherwise untouched canvas reproduces the panel geometry within 0.2%.
   This shell cannot create a GUI canvas (`Abort trap: 6` in
   `plt.subplots()`), so the value is not read off the user's live canvas.
   Task 4.3 prints `fig.canvas.device_pixel_ratio` in the real run to close
   this out; the fix is dpr-agnostic, so a value other than 2 does not change
   the design.
2. The fix must not change dpr=1 (Windows) output. Verified bit-identical above;
   pinned by a test.
3. Diagnostics/generate code is not on the Python 3.8 / Windows 7 watch-path
   constraint, and `pyproject.toml` already requires `matplotlib>=3.9`, so
   `device_pixel_ratio` (mpl >= 3.6) is safe to use. Style, typing, Ruff/Black,
   mypy-strict on `plt_optimizer/`, dual text+CSV logging and Conventional
   Commits still apply.

## 5. Plan

### Task 1 — Pin the bug with failing regression tests first
* `tests/test_diagnostics.py`: HiDPI dpr-invariance. Build a figure with a known
  content box (asymmetric, so a zoom is detectable), rasterise via
  `figure_to_image(..., crop_tight=True)` with the canvas at dpr 1, 2, 3. Assert
  identical raster size, identical ink bbox (within 2 px), and no ink touching
  the right/bottom edge.
* dpi-symmetry test: `figure_to_image(dpi=300)` size == 2x
  `figure_to_image(dpi=150)` size (±1 px) and equal aspect — the invariant whose
  violation produced 1.4910 vs 1.4377.
* guard test: a monkeypatched desync (crop box at dpi/2 on a dpi raster) must
  emit the new warning/CSV metric.
* Acceptance: the dpr-2/3 tests **fail on HEAD** with exactly the shipped
  symptom (clipped ink), the guard test fails for absence.

### Task 2 — Put raster and crop in one resolution space (`plotter.py`)
* In `figure_to_image`: pin the canvas to device pixel ratio 1 for the whole
  draw + buffer read + crop (matplotlib's own `print_figure` pattern), restore
  in `finally`. Use a `hasattr` guard on `_set_device_pixel_ratio` and a local
  try/finally context manager rather than depending on private
  `cbook._setattr_cm`.
* Assert `len(buffer) == width * height * 4` before `Image.frombytes`; on
  mismatch fall back to the module's existing dpr-safe
  `fig.savefig(format="png", dpi=dpi)` path (validated in `trial_fix3.py`)
  instead of letting PIL silently truncate.
* Measure the tight box **inside** the same pinned context, so
  `tight_content_box`'s `dpi / fig.get_dpi()` can never see a dpr-scaled
  `fig.dpi`.
* Make `_crop_to_content` derive px-per-inch from the raster it is given
  (`image.width / fig.get_size_inches()[0]`) and use it as the ground truth;
  keep the `dpi` parameter for API/test stability and log (dual logging) when
  the derived scale deviates from it by more than 0.5%.
* Acceptance: Task 1 green; dpr=1 panels bit-identical to HEAD.

### Task 3 — Make a recurrence self-reporting (`proof_composite.py`, metrics)
* Per panel, DEBUG-log plate id, `fig.get_size_inches()`, requested dpi, canvas
  dpr, raster size, tight box, `panel_aspect_inches(box)`.
* Emit a CSV metric + WARNING when the raster aspect deviates from
  `panel_aspect_inches(box)` by >1% **or** ink touches the panel's right/bottom
  edge — the two fingerprints of this defect. Never raise: a proof sheet is a
  diagnostic and the headless watch daemon must keep producing PLT files.
* Acceptance: the guard fires on the monkeypatched desync, silent on the fixed
  path.

### Task 4 — Verify end to end on this Mac
* Retina simulation harness `.probe/proof_inv/sim_retina.py` (a `sitecustomize`
  on `PYTHONPATH` that forces every canvas to dpr 2 and can apply the candidate
  fix): integration run of the CES spec **before** the fix must yield
  ~3512x1364 aspect 2.5748 (the artifact), **after** the fix 6549x2704 aspect
  2.4220. This proves the Retina path on this machine without a GUI session.
* Plain runs (no backend forcing): `scripts/run_integration_test.py
  "examples/job_specs/2026-11-23 CES vons 1897.yaml"` and
  `plt-optimizer generate` on the same spec, plus a jobset spec
  (`examples/job_specs/jobset example.yaml`) since jobsets share the path.
  Measure with `.probe/proof_inv/measure_panels.py`: panels 3853x2680 /
  1401x2680 / 1247x2680, ink origin (47,36), label pitch 125 px, no edge
  clipping, sheet 6549x2704 aspect 2.4220 (== `..._proof copy.jpeg`).
* Print `fig.canvas.device_pixel_ratio` in the live run to record the failing
  environment's actual ratio (closes assumption 1).
* Full gate: `pytest` (with coverage on the touched modules), `mypy
  plt_optimizer/`, `ruff check .`, `ruff format --check .`, pre-commit.

### Task 5 — Record the invariant, commit granularly
* Add the HiDPI contract to `plt_optimizer/diagnostics/AGENTS.md` (raster and
  crop must share one resolution space; offscreen rasterisation pins
  device_pixel_ratio; `Image.frombytes` never validates buffer length) and a
  pointer from `plt_optimizer/generate/AGENTS.md`'s proof section.
* Conventional commits: `test:` (red tests) -> `fix:` (plotter) -> `feat:`
  (panel metrics/guard) -> `docs:`. Only green, type-clean states committed.

## 6. Definition of done

1. CES vons 1897 proof sheet is 6549x2704 (aspect 2.4220) from a plain CLI run
   on this Mac, and its panels match the correct reference panel-for-panel
   (3853x2680 / 1401x2680 / 1247x2680, ink origin (47,36), 125 px pitch, no
   clipped edge).
2. The same geometry under `PLT_SIM_DPR=2`, and identical panels at dpr 1/2/3 in
   the unit test.
3. A jobset proof regenerates with the same invariants.
4. dpr=1 output is bit-identical to pre-fix output (Windows behaviour frozen).
5. The panel/crop mismatch guard is proven to fire on a synthetic desync, and a
   DEBUG/CSV record of per-panel dpi, dpr, raster and box exists for future
   field diagnosis.
6. Full suite + mypy + ruff + pre-commit green; commits are Conventional.
7. User confirms visually on the Mac. Windows/PyInstaller validation explicitly
   deferred by the user.

## 7. Non-goals

* No changes to `plt_optimizer/vendor/pyphotocollage.py` (exonerated; vendored).
* No change to the 1016 device scale, `job-config.json` defaults, or the collage
  args.
* No PyInstaller/Windows 7 validation in this goal.
* No new dependencies.

## 8. Results as implemented (deviations from the plan, with evidence)

**Root cause, refined.** Section 2 described one dpi desync. There are three,
and all three are live at once on a Retina canvas:

1. `canvas.get_width_height()` returns **logical** pixels
   (`int(bbox.max / device_pixel_ratio)`) while `buffer_rgba()` is **physical**,
   so the raster read consumed the first `1/r²` of the buffer — the raster *is*
   the content's top-left corner at `r`× zoom.
2. `figure.dpi` is scaled by the ratio (`_set_device_pixel_ratio`'s own
   docstring), so `tight_content_box`'s documented `dpi / fig.get_dpi()` rescale
   shrank the crop box by the same `r`.
3. A canvas that re-asserts the OS ratio inside `draw()` (Cocoa does) overrides a
   call-scoped pin, so pinning alone is not sufficient — the raster also has to
   be normalised to the promised size.

**New finding during implementation.** `_set_device_pixel_ratio()` (the setter)
is not a plain assignment: it rescales `figure.dpi` and asks the backend to
resize/repaint, and on the Cocoa backend that resize **aborts the process** for
an offscreen figure. The first implementation used the setter and the
integration run died with `Abort trap: 6`; the pin now assigns
`canvas._device_pixel_ratio` directly, which is exactly what matplotlib's own
`FigureCanvasBase.print_figure` does. Recorded in `docs/PLOTTER_NOTES.md`.

**Task 4's Retina harness, replaced.** `.probe/proof_inv/sim_retina.py` is
unusable here: the default (Cocoa) backend aborts in a non-GUI shell, which is
also why `scripts/run_integration_test.py` cannot be run headlessly on this
machine. `.probe/proof_inv/probe_hidpi_sim.py` replaces it with a deterministic
in-process simulation of the same contract — a real `FigureCanvasAgg` with
`_set_device_pixel_ratio(r)` for r = 1/1.25/2/3, plus a canvas that re-asserts
the ratio inside `draw()` (the Cocoa pattern). Measured, same figure (6×2 in at
200 dpi):

| | HEAD | fixed |
|---|---|---|
| ratio 1 | raster (1200,400), panel (1088,400) | raster (1200,400), panel (1089,400) |
| ratio 2 | **raster (600,200)**, panel (590,200), ink clipped right+bottom | (1200,400) / (1089,400), no clipping |
| ratio 3 | raster (400,133) | (1200,400) / (1089,400) |
| ratio re-applied in `draw()` | panel (589,200), clipped | (1089,400), no clipping |

**Definition of done #4, amended.** Byte-identical dpr=1 output is unattainable
given desync 2: the fix necessarily measures the content box with a renderer at
the **export** dpi instead of the screen dpi, whose text metrics differ in the
last pixel. Measured across six figure shapes at 100/150/300 dpi: crop bounds,
aspect and ink geometry are unchanged, and the output is byte-identical (see
"Ratio-1 byte identity" below). Windows (ratio 1) behaviour is frozen.

**Pre-existing failures (not from this work).** Five tests fail on clean HEAD in
a throw-away worktree, the identical set as with this change:
`test_generate_determinism.py::TestTravelNumbersArePinned::
test_travel_numbers_match_the_recorded_golden` (every number matches the golden
— `own_cutting=44.35472`, `travel_normalized_in=66.646568` — and only the
`row_id` hash differs, `label_1090a20a` vs `label_067de9ab`) plus four
`test_job_spec_docs.py` / `test_job_spec_skills.py` registry tests. Both groups
track `job-config.json`, which carries uncommitted local edits
(`kerning_window_fraction` 0.2→0.3, `packing_priority` order); the goldens pin
label-id hashes derived from it. Left untouched — regenerating goldens is a
separate decision.

**Deferred to the user.** Definitions of done #1, #3 and #7 (the live GUI run
of the CES job and a jobset on this Mac, and the visual confirmation). The
Windows/PyInstaller side stays deferred by the user's instruction.

## Verification results (measured, final)

**Ratio-1 byte identity (definition of done #4).** `.probe/proof_inv/render_battery.py`
renders 36 panels — 6 figure shapes (incl. the plate 1 content box 12.8467 × 8.9367 in)
× dpi 100/150/300 × tight and full — and writes a SHA-256 per panel. Run against a
throw-away `git worktree` of the pre-fix commit `533ec960` and against this tree:
**36/36 digests identical**, so the ratio-1 (Windows / PyInstaller) panel output is
frozen bit for bit. Run it from a worktree, never a checkout of the main tree — see
the stash lesson above.

This required one follow-up commit. `def76ee3` — the normalisation added in
`43b2c1d8` resampled on *any* size difference, and a canvas truncates
`size_inches * dpi`, so a fractional plate (12.8467 in at 100 dpi is 1284 px, not
1285) triggered a 1 px LANCZOS upscale of finished plate artwork: a visible blur on
the path that was already correct, and a break in this byte identity. It now
resamples only when the deviation exceeds a pixel, pinned by
`test_ratio_one_raster_keeps_the_canvas_size`.

**Retina simulation (definition of done #2).** `.probe/proof_inv/probe_hidpi_sim.py`
drives a real `FigureCanvasAgg` at device pixel ratio 1, 1.25, 2 and 3, plus a canvas
that re-asserts ratio 2 inside `draw()` (the Cocoa behaviour a pin cannot hold).
Pre-fix at ratio 2: a 6 × 2 in figure at 200 dpi returns a **600 × 200** raster with
the ink fused to the right and bottom edges — the shipped symptom. Fixed: **1200 × 400**
full raster and a **1089 × 400** panel with the ink box `(25, 8)-(1070, 396)` identical
to the ratio-1 baseline at every ratio, no edge contact.

**End-to-end on this Mac (headless `MPLBACKEND=Agg`).**

| run | sheet | panels | ink margins | guard |
|---|---|---|---|---|
| CES, dpi 300 (`job-config.json`) | 6549 × 2704, ar 2.4220 | 3853 × 2680 / 1401 × 2680 / 1247 × 2680 | (47, 36) inset, pitch 125 px | silent |
| CES, dpi 150 | 3324 × 1372, ar 2.4227 | 1935 × 1348 | (29, 22) inset | silent |
| CES, dpi 600 | 12000 × 4955, ar 2.4218 | 7688 × 5342 / 2784 × 5342 / 2478 × 5342 = exactly 2 × dpi 300 | (89, 63) inset | silent |
| jobset `examples/job_specs/job_sets/jobset example.yaml` | 3033 × 2704, ar 1.1217 | axes spines present (2273 v / 1934 h long lines) | (50, 48)-(2985, 2650) inset | silent |

The dpi-300 row is the geometry of the user's `..._proof copy.jpeg` reference, and no
panel touches its right or bottom edge at any dpi. `proof_panel_dpi` was restored to
300 after the 600 dpi run.

**Guard proven in a production run, not only in a unit test.**
`.probe/proof_inv_inject/sitecustomize.py` wraps `proof_composite.figure_to_image` to
hand back the pre-fix ratio-2 panel (the top-left quarter of the content, so the raster
no longer matches the box) during a full `run_integration_test.py` run; the sheet still
builds and `compose_proof_sheet` logs the geometry complaint, which is the point — the
recurrence reports itself. On the fixed path the guard logs nothing.

**Quality gate.** `ruff check .` all checks passed; `ruff format --check .` 259 files
already formatted; `mypy plt_optimizer/` success, 92 source files; the three
`.pre-commit-config.yaml` hooks (ruff-check, ruff-format, mypy) pass on every touched
file. `pytest` is green apart from the pre-existing `job-config.json` failures listed
above. Commits `43b2c1d8`, `227737cb`, `def76ee3`.

**Sandbox limits, stated plainly.** This shell cannot create a Cocoa canvas — the
default macOS backend aborts the process (exit 134, `Abort trap: 6`) on the first
figure — so the "plain run, backend unforced" leg and the recording of the live
canvas class and `device_pixel_ratio` must be run by the user in a GUI session.

## 2026-12-11 follow-up: the second symptom (canvas-shaped panels), and the instrument that decides it

The user's next unforced Mac run produced a *different* artifact: sheet 1205x1280
(aspect 0.9414) against the healthy 6549x2704 (2.4220), panels with white padding
beside the plot, the title cut at its midline and the x-axis label missing.

Back-solved from the rows layout (1 + 2 rows, sheet 1205x1280) the panel aspects are
1.60 / 1.14 / 1.14, against the healthy 1.4377 / 0.5228 / 0.4653. All three drift
toward 16/9, which is the plate figure's canvas aspect (the plate is 26 x 18 in, and
the observation probe prints `size=16.000x9.000in` for plate 1). A panel the shape of
the *canvas* rather than of the *content* is the signature of a crop box that overshot
the raster and was clamped on every side.

Facts pinned by probes (all in `.probe/proof_inv/` and `.probe/proof_obs/`):

- `tight_content_box` is **dpi-invariant**: the panel box of a plate-shaped figure is
  identical at screen dpi 100 / 125 / 150 / 200 / 300 (`probe_screendpi.py`). The box
  is always `content_inches x requested_dpi`, so the crop can only desync when the
  raster's own pixels-per-inch differs from `requested_dpi`.
- Healthy fingerprint, printed by `.probe/proof_obs/sitecustomize.py` (a `PYTHONPATH`
  hook; the integration test through it still yields the 6549x2704 sheet):
  `canvas=FigureCanvasAgg dpr=1 orig=100.0 f.dpi=100 size=16.000x9.000in` and
  `requested=300 full_raster=4800x2700 panel=3853x2680 box=3852x2678 fill=(0.976,0.971)
  touch=-`. The probe renders the full export raster a second time to measure it -
  `figure_to_image` restores the figure's screen dpi in a `finally`, so reading the
  canvas after it returns reports the restored 1600x900 canvas, not the 4800x2700
  raster the panel was cut from.
- `probe_cocoa_contract.py` models the two rules a GUI canvas enforces and a headless
  Agg canvas does not - `backend_macosx.py:100-106` `resize()` derives the figure's
  inch size from the window (`scale = figure.dpi / device_pixel_ratio`), and
  `backend_bases.py:2004-2040` `_set_device_pixel_ratio` sets
  `figure.dpi = ratio * figure._original_dpi` (which `set_dpi` never updates). With the
  window owning the size, the shipped code yields `panel 1181x899 ... touch=B` and the
  crop's own warning fires; re-applying the ratio alone stays healthy. A ratio of 2.0 by
  itself does not reproduce the user's aspects - a box/raster dpi ratio of ~1.1-1.25 does.

Next run on the Mac (`PYTHONPATH=.probe/proof_obs`, backend unforced) decides between
the two survivors: `implied=` not equal to `requested=` is a resolution-space desync
(T7/T8); `implied == requested` with a canvas-shaped `data_in`/`size` pair is plate
figure geometry (a new task, in figure sizing, not the crop).
