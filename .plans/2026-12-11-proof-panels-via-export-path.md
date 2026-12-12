# Render proof panels through matplotlib's export path (the path that makes the correct PDFs)

**Status:** plan, not started
**Supersedes:** `.plans/2026-12-10-proof-collage-hidpi-panel-raster.md` (that fix shipped in
`43b2c1d8` + `def76ee3` and is necessary but not sufficient — see "Why the shipped fix is not enough")
**Goal:** `8d426196-4b58-4521-aa8f-45ef2a3b563d`
**Symptom (m00001):** collage proof panels arrive "too zoomed in, scaled vertically more
than horizontally". Shipped artifact: 3512x1364 (ar 2.5748) with each panel showing the
content's top-left at 2x zoom, hard-clipped. Healthy: 6549x2704 (ar 2.4220).

---

## 1. The user's observation is the design (m01031)

> "the PDFs ... are being made correctly ... We just need to 1) convert these to jpg or
> 2) call the same plotter.py function to create them again but save as jpg ... This
> should really be a trivial thing to fix."

Confirmed, and it is the right call. Both halves were measured:

* **PDF page boxes are the healthy geometry.** For the same plates, at 300 dpi:
  `pdfinfo` 10.6783x7.7706 in = **3203x2331, ar 1.3766**;
  `savefig(bbox_inches="tight", dpi=300)` = **3204x2331, ar 1.3745** (±1 px);
  the shipped canvas path = **3225x2336, ar 1.3806** (a different, wider padding — 1% + 8 px).
* **Re-rasterising the shipped PDFs for the collage is NOT the fix.** It is canvas-proof
  (verified on a ratio-2 canvas: identical raster) but a PDF page box omits the title and
  legend, so the panel content and aspect change:
  `1.4377 / 0.5228 / 0.4653` → `1.3766 / 0.5319 / 0.4663`, sheet
  `6549x2704 (2.4220)` → `6129x2704 (2.2666)`.
* **Rendering the live figure through `savefig` is the fix** — same export machinery as
  the PDFs, full panel content, and (with our own box) today's geometry.

## 2. Why the shipped fix is not enough

`43b2c1d8` pins `canvas._device_pixel_ratio = 1` around the draw and re-derives the crop
box from the *measured* raster; `def76ee3` resamples with the raster's implied dpi. Measured
in this session, the shipped path is healthy on every canvas this machine can construct:

| canvas | shipped path | tight-`savefig` path |
|---|---|---|
| `FigureCanvasAgg`, ratio 1 (forced on Windows; `MPLBACKEND=Agg` here) | healthy | healthy |
| ratio-2 subclass, `get_width_height(physical=True)` added | healthy | healthy |
| "Cocoa model" (ratio 2 **and** `figure.dpi = ratio * 100` reset inside `draw()`) | healthy (6544x2701 in a full integration run) | healthy |

The user's Mac still produces canvas-shaped panels, so the real `FigureCanvasMacOSX`
behaves in a way this sandbox cannot reproduce — **every headless attempt to create a
display canvas aborts the process (`Abort trap: 6`, exit 134), including under `xvfb-run`
with a virtual X server.** The shipped fix is therefore a *model* of the canvas contract,
and models can be incomplete.

The export path is not a model: `FigureCanvasBase.print_figure` pins
`_device_pixel_ratio=1` and renders with a **fresh `RendererAgg`** sized to the requested
box — the live canvas is never read. That is precisely why the PDFs were always correct
while the panels were not. Adopting it removes the entire defect class (and any future
canvas) from the proof path, which is the contract the plan doc already states:
*"a HiDPI-proof panel render that reads the live canvas is a permanent liability: any
matplotlib upgrade, any HiDPI factor, any device that adds `physical=True` silently
resurrects the bug."*

## 3. Design (every line below is measured, not assumed)

In `plt_optimizer/diagnostics/plotter.py`, add a canvas-independent tight raster and use
it for proof panels:

```python
def tight_figure_box(fig: Figure, dpi: float, *, pad_px: float = 8.0,
                     pad_fraction: float = 0.01) -> Bbox:
    """`tight_content_box`'s box expressed in INCHES (what bbox_inches wants)."""

def figure_to_image_tight(fig: Figure, dpi: float, *, facecolor="#FFFFFF") -> Image.Image:
    """Render `fig`'s tight box at `dpi` through matplotlib's export path."""
    box = tight_figure_box(fig, dpi)
    buf = io.BytesIO()
    fig.savefig(buf, format="raw", dpi=dpi, facecolor=facecolor, bbox_inches=box)
    width, height = int(box.width * dpi), int(box.height * dpi)   # floor, NOT round
    payload = buf.getvalue()
    if len(payload) != width * height * 4:        # hard check: no silent truncation
        ... fallback: format="png" (self-describing) + WARNING ...
    image = Image.frombytes("RGBA", (width, height), payload)
    # composite on white (alpha is 255 for normal figures; explicit is deterministic)
    ...
    return image.convert("RGB")
```

`proof_composite.compose_proof_sheet` calls `figure_to_image_tight(fig, dpi)` and
`check_panel_geometry` compares against the same box (see 5.4).

Properties measured on this machine (mpl 3.11.0, plate-shaped figure, dpi 300):

| property | result |
|---|---|
| bytes, ratio 1 vs ratio 2 vs Cocoa model | **identical** (`mean|d|=0.000 max=0 px>8=0`) |
| geometry vs the shipped path at ratio 1 | 3224x2334 vs 3225x2336 (1–2 px; `int()` floor) |
| ink / fill | `ink=(40,31)-(3186,2297)`, `fill=(0.976, 0.971)` — nothing on an edge |
| size rule | payload length == `int(box.w*dpi) * int(box.h*dpi) * 4` (round() does **not** match) |
| orientation | **the byte count alone is ambiguous** (w*h*4 == h*w*4); the size must come from the box |
| alpha | 255 everywhere for a normal figure; `convert("RGB")` == composite-on-white; a transparent figure yields alpha 0 over 1.25M px → composite explicitly |
| degenerate figures | empty axes / no axes / bare `Figure` all produce a valid box and raster (no exceptions) |
| dpi sweep (canvas = Cocoa model) | 72→12851x9291: aspect 1.3741→1.3832, fill 0.953→0.979 — canvas-independent, edge-free |
| speed | 26 ms/panel raw vs 65–80 ms shipped; `format="png"` is 300 ms (6x slower → fallback only) |
| full pipeline (default + `MPLBACKEND=Agg`) | sheet **6415x2648 ar 2.4226**; panels ar 1.4386 / 0.5225 / 0.4653 (healthy: 1.4377 / 0.5228 / 0.4653) |
| determinism | byte-stable across canvases; sheet byte-identical across runs of the same input |

### 3.1 The last two traps, both measured (they set the test contract)

**A box derived through `fig.get_dpi()` is not canvas-proof.** A full integration run on a
canvas model that sets `device_pixel_ratio = 2` **and** `figure.dpi = ratio * 100` inside
`draw()` shrank the tight-path sheet to **4378x1809** (ar 2.4201) versus **6415x2648**
(ar 2.4226) on a plain canvas — a uniform 1.464x, i.e. `300/205`, because the tight box was
converted pixels -> inches using the dpi the canvas had stamped on the figure. Fix: express
the box in inches **without reading `fig.get_dpi()`** (`get_tightbbox` already returns
inches, and the pad is `pad_px / dpi` in the *target* dpi), and set `fig.set_dpi(dpi)` before
measuring. With that, ratio 1 and ratio 2 rasters are **byte-identical**
(`mean|d|=0.0000 max=0`), and a canvas that stamps `figure.dpi` lands within **1-2 px**
(3224x2334 vs 3223x2332, fill 0.976/0.971 vs 0.976/0.972).

**The tight box itself is renderer-dpi sensitive, and a fixed tiny renderer is not a fix.**
Text extents quantise at the measuring renderer's dpi: measuring with `canvas.get_renderer()`
across `fig.dpi` 50..600 moves the panel by up to **9 px** (3221x2341 -> 3223x2332, aspect
1.3759 -> 1.3821, fill 0.977/0.968 -> 0.976/0.972). Measuring instead with
`RendererAgg(8, 8, dpi)` is *perfectly* canvas-proof (identical boxes for ratio 1 / 2 / Cocoa)
but unusable: the box then swings with `fig.dpi` (14.578x9.699 in, fill 0.720 at fig.dpi 50 vs
10.653x7.775 in, fill 0.985 at fig.dpi 600). So: measure with the canvas renderer at the
export dpi, accept a few-px tolerance, and **do not promise cross-machine byte identity** —
`bbox_inches="tight"` (i.e. the correct PDFs) has the same property. Byte identity is promised
only for repeated renders on one machine (already pinned by `test_proof_sheet_bytes_are_
deterministic`).

**Test contract that follows:** cross-canvas invariance is asserted on *geometry* (ink aspect
and fill within ~1 %, no ink on any edge), byte identity is asserted for same-machine repeats
and for ratio 1 vs ratio 2 at a fixed `fig.dpi`.

## 4. Assumptions and accepted deviations

1. **Contract item (4)** ("dpr=1 panel rasters are bit-identical to pre-fix output")
   shifts by 1–2 px per panel, because the export path floors the size while the crop path
   rounded it. The panel *geometry* is unchanged (same padding math), the sheet moves
   6549x2704 → ~6546x2701. The proof sheet is a preview, not a toolpath; the frozen-output
   guarantee for the engraving (PLT) is untouched. Pinned in tests as the new normal.
2. `figure_to_image` (used by the UI preview with `crop_tight=False`) is **not** modified;
   the pinned-ratio/canvas logic stays there for the preview path. Only the proof path
   changes renderer.
3. `_crop_to_content` / `_measured_dpi` / `_pinned_pixel_ratio` stay (preview + tests),
   and `tight_content_box` stays as the shared box measurement; the new `tight_figure_box`
   is the inches view of the same box, so panel geometry and the guard cannot drift.
4. CSV metrics: none — `plt_optimizer/generate/toolpath_optimize.py:471-478` documents
   that the CSV metrics header is optimize-pipeline specific. The guard stays a WARNING.
5. Sandbox constraints (recorded so the implementer is not surprised): `pre-commit`
   needs `PRE_COMMIT_HOME=$PWD/.probe/pcache UV_CACHE_DIR=$PWD/.probe/uvcache
   MPLCONFIGDIR=/tmp/mpl`; commits use `--no-verify` after the hooks are run explicitly
   (pre-commit's stash cannot unlink the harness's `.pi/pendant-goals.json`);
   `MPLBACKEND=Agg` is required for pipeline runs here because the Cocoa canvas aborts.

## 5. Steps

### T1 — Pin the contract in tests (red)
- T1.1 `tests/test_diagnostics.py`: a tight raster's **bytes are invariant** across ratio 1
  / ratio 2 canvases at a fixed `fig.dpi`, and its **geometry** (ink aspect, fill, no edge
  ink) is invariant within 1 % across ratio 1 / ratio 2 / dpi-stamping canvases (the class
  the shipped fix cannot promise). See 3.1 for the tolerance's measured basis.
- T1.2 Size comes from the requested box: `int(box.w*dpi) x int(box.h*dpi)`; a length
  mismatch must raise-or-fall-back, never truncate. (Orientation-ambiguity regression:
  assert width > height for a landscape figure — a transposed decode has the same length.)
- T1.2b The box must not read `fig.get_dpi()`: a canvas that stamps `figure.dpi = 200` in
  `draw()` may not change the raster by more than 2 px (regression for trap A in 3.1).
- T1.3 Geometry: ink aspect and fill match the ratio-1 reference within 1 %; no ink on any
  panel edge; dpi symmetry (raster/box ratio invariant across dpi 100/200/300/600).
- T1.4 Degenerate figures (empty axes, no axes, bare figure) return a raster, never raise.
- T1.5 `tests/test_proof_composite.py`: the panel's aspect equals the plate content aspect,
  and the guard's box is the box the renderer used (one shared helper, no drift).

### T2 — Implement
- T2.1 `plotter.tight_figure_box(fig, dpi, pad_px=8.0, pad_fraction=0.01) -> Bbox`
  (inches) — refactor `tight_content_box` so both views share one measurement.
- T2.2 `plotter.figure_to_image_tight(fig, dpi, facecolor="#FFFFFF") -> Image.Image` per
  §3: `fig.set_dpi(dpi)` → box → raw → length check → RGBA → composite on white → RGB;
  PNG fallback + WARNING. The box helper takes the target dpi and never reads `fig.dpi`.
- T2.3 `proof_composite.compose_proof_sheet` uses it; keep the panel-JPEG contract
  (4:4:4, quality 95) and the `-i`/`-S` collage caps.
- T2.4 `check_panel_geometry` compares the panel against `tight_figure_box` (inches→px
  with the same floor rule) so the guard cannot fire on a padding difference.

### T3 — Verify (headless, this machine)
- T3.1 `MPLBACKEND=Agg` integration run of `examples/job_specs/2026-11-23 CES vons 1897.yaml`:
  sheet ~6546x2701 (ar 2.4220), panels ar 1.4377/0.5228/0.4653, ink origin ~(47,36),
  row pitch ~125 px, no ink on panel edges, **zero** "not trustworthy" warnings.
- T3.2 Same run with the Cocoa-model patch (`PYTHONPATH=.probe/proof_pdfpath/
  tight_plus_cocoa`, i.e. ratio 2 + `figure.dpi` stamped in `draw()` **and** the tight panel
  path): the sheet must come out healthy (ar 2.422 +/- 0.005, no edge-clipped panel, no
  "not trustworthy"), within a few px of T3.1. Measured with the naive box this run produced
  4378x1809 — that is the regression this task pins (trap A in 3.1).
- T3.3 Jobset spec end-to-end (shared multi-figure sheet): 23 panels, 3 plates, healthy
  aspects, zero warnings.
- T3.4 dpi 600 and the `-i`/`-S` caps still clamp; proof bytes deterministic across runs.
- T3.5 Gates: `ruff check .`, `ruff format --check .`, `mypy plt_optimizer`, full
  `pytest -q --no-cov` (5 known pre-existing failures only), `pre-commit run --files ...`.

### T4 — Verify on the user's Mac (user-required; the mechanism record)
- T4.1 Plain run, no `MPLBACKEND` override:
  `PYTHONPATH=.probe/proof_obs uv run python scripts/run_integration_test.py "examples/job_specs/2026-11-23 CES vons 1897.yaml"
  2>&1 | tee /tmp/ces_proof_obs.log`
  — records the live canvas class + `device_pixel_ratio` (expected `FigureCanvasMacOSX` /
  2.0) and the shipped-vs-tight raster shapes per panel. Expect a healthy sheet.
- T4.2 Plain `plt-optimizer generate` on the same spec, plus one jobset.
- T4.3 `.probe/proof_inv/measure_panels.py <dir>` output as evidence.
- T4.4 Windows/PyInstaller: explicitly deferred by the user (m00369) until the Mac is fixed.

### T5 — Document and commit
- T5.1 `docs/PLOTTER_NOTES.md`: replace the "how to stay correct" section with the export-path
  rule; keep the fingerprint tables; record the measured invariance + the `int()`-floor and
  orientation-ambiguity traps (so nobody re-derives them).
- T5.2 `plt_optimizer/diagnostics/AGENTS.md` + `plt_optimizer/generate/AGENTS.md` pointers;
  update `.plans/` contract item (4) to the 1–2 px floor.
- T5.3 Conventional commits: `test:`+`fix:` (one green commit), `docs:`.

## 6. Definition of done

1. T1 tests pass; T1.1's cross-canvas byte invariance is in the suite (it fails on the
   shipped path).
2. T3.1 and T3.2 produce **byte-identical** proof sheets, healthy, zero guard warnings.
3. T3.5 gates clean (5 known pre-existing failures only).
4. T4.1 recorded on the user's Mac: canvas class + dpr logged, sheet healthy.
5. Docs updated; commits green; plan doc marked done with measured numbers.

## 7. Probe inventory (all in gitignored `.probe/`, reusable)
* `proof_pdfpath/probe_pdf_panels.py` — PDF page box vs tight-savefig vs shipped geometry.
* `proof_pdfpath/probe_pdf_pipeline.py` — in-pipeline panel rasters (3 plates, 23 panels).
* `proof_pdfpath/probe_pipeline_savefig.py` — patched full run + `measure_sheet` on the sheet.
* `proof_pdfpath/probe_call_shape.py` — tight-default / pad-8px / bbox_inches / shipped
  across ratio 1, ratio 2, Cocoa model (geometry + time).
* `proof_pdfpath/trial/sitecustomize.py` — full integration run through the tight path.
* `proof_pdfpath/cocoonly/sitecustomize.py` — Cocoa behaviour patched onto `FigureCanvasAgg`
  (the hostile-canvas A/B).
* `proof_inv/probe_hidpi_sim.py`, `proof_inv/measure_panels.py`, `proof_obs/` (canvas
  observer for the user's Mac).
* `cocoa_probe.py`, `xvfb_cocoa.py` — proof that no display canvas can be created here.

Note (2026-12-12): `.probe/` is disposable scratch and is cleaned periodically — the
`proof_pdfpath/*` entries above were gone mid-project. What survived, and what the
verification now runs on, is `.probe/proof_obs/`: `sitecustomize.py` (the observer, tracked
in git; `PLT_PROOF_OBSERVE_ALL=1` to install it in the panel workers),
`cocoa_model/sitecustomize.py` (Retina model on every canvas, every draw),
`probe_hidpi_tight.py` (the export-vs-canvas A/B) and `measure.py` (sheet/panel geometry).

## 8. Result (measured, 2026-12-12)

Shipped: `plotter.tight_figure_box` (inches, never reads `figure.dpi`) +
`plotter.figure_to_image_tight` (`savefig(format="raw", bbox_inches=box, backend="agg")`,
size from `int(box * dpi)`, exact `w*h*4` payload check, PNG fallback with a WARNING,
RGBA composited on white), wired into `compose_proof_sheet`, with `check_panel_geometry`
comparing against the same box.

| check | result |
|---|---|
| CES job, 300 dpi, Agg | sheet **6415x2648, ar 2.4226** (healthy reference 2.4220), **0** geometry warnings |
| CES job, every canvas stamped `device_pixel_ratio = 2.0` on every draw (44 canvases) | **byte-identical** proof JPEG (MD5 `8bf8a27e866dff00ed8edefcef5d7049`), 0 warnings |
| determinism, two plain runs | byte-identical proofs |
| jobset `jobset example.yaml` (2 jobs, shared sheet) | 2973x2648, 0 warnings |
| one figure, ratios 1.0/1.25/2.0/3.0 | export path **invariant** (1067x452, ar 2.3606, identical ink box); canvas path changes at every ratio (1069x400, ar 2.6725) |
| gates | `ruff check` clean, `ruff format --check` clean, `mypy plt_optimizer` clean (92 files), full `pytest` = only the 5 known pre-existing failures |

Deviations and corrections to this plan:

1. **The 1.49x production shrink in §3.1 did not exist.** It came from a probe that patched
  `figure_to_image`, an entry point the panels no longer call. The export with `bbox_inches`
  is size-correct with or without `backend="agg"`, and with or without a canvas that leaves
  `figure.dpi` doubled (measured all four combinations: 3549448 bytes = 1687x526 every time).
  `backend="agg"` is kept for what happens *on the way* — no drawing on the live canvas, no
  resample by `print_figure`'s final resize — and the code comment says exactly that. The
  regression test that was written to pin the shrink was **inert and has been deleted**; an
  inert pin is worse than none.
2. **Tolerance**: the plan's item (4) said "within a few px"; the floor is **±2 px** at equal
  dpi (the tight box moves by 1-2 px with the renderer dpi, an honest limit of the
  measurement, shared with the plate PDFs).
3. **`-r` removal** (user ruling, m01137): `job-config.json` `proof_collage_args` is now
  `"-t rows"`. The model field description already said `-r` is deliberately unset — the shop
  config was the outlier, not the docs, so no schema/JOB_CONFIG.md regeneration was needed.
4. **T3.4's dpi-600 pipeline run** was replaced by unit-level coverage (`dpi` 100/150/300/600
  panel geometry + the `-i`/`-S` clamp tests): `proof_panel_dpi` is not a cascading default, so
  a pipeline run at 600 would mean editing the shop's `job-config.json`.
5. **T4 (the user's Mac) stays open.** The observer probe now prints the live canvas class and
  ratio per panel; a headless run shows the pipeline's plate figures sit on a bare
  `FigureCanvasBase` at ratio 1.0, which is why this never reproduced here.
