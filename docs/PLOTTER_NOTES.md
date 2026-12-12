# Plotter Notes — resolution space of a rasterised figure

Contract for `plt_optimizer/diagnostics/plotter.py`'s raster path
(`figure_to_image_tight`, `tight_figure_box`, `figure_to_image`,
`tight_content_box`, `save_figure`). Parent contract:
[`../plt_optimizer/diagnostics/AGENTS.md`](../plt_optimizer/diagnostics/AGENTS.md).

## The proof panels use the export path, not the canvas

`figure_to_image_tight(fig, dpi=N)` renders a proof panel by asking matplotlib
for the same export it uses for the plate PDFs:

```
box = tight_figure_box(fig, N)                      # INCHES, never reads figure.dpi
fig.savefig(payload, format="raw", dpi=N, bbox_inches=box, backend="agg")
size = int(box.width * N), int(box.height * N)      # matplotlib floors, it does not round
```

then checks the payload is exactly `width * height * 4` bytes (a mismatch logs a
WARNING and re-renders through `_png_raster`, which decodes its own dimensions),
and composites the RGBA export onto the requested facecolor.

`backend="agg"` makes matplotlib build a private `FigureCanvasAgg`, pin its
device pixel ratio to 1 and stamp `figure.dpi` for the export. The exported
*size* is correct with or without it; it is passed so the export never draws on
the figure's live canvas, which on a Retina display means rasterising at
`N * ratio` and letting `print_figure`'s final resize resample the artwork, and
on a window-system canvas means the export can be resized mid-draw.

Measured invariance (this is the property the whole bug class turns on):

| measurement | export path | canvas path (`figure_to_image`) |
|---|---|---|
| one figure, device pixel ratios 1.0 / 1.25 / 2.0 / 3.0 | 1067×452, ar 2.3606, identical ink box at every ratio | 1069×400, ar 2.6725 — changes at every ratio |
| full CES job, every canvas stamped `ratio = 2.0` on every draw | proof JPEG **byte-identical** to the unstamped run (MD5 `8bf8a27e…`) | the shipped defect (fingerprint below) |
| full CES job, 300 dpi | sheet 6415×2648, ar 2.4226, zero geometry warnings | sheet 3512×1364, ar 2.5748 |
| jobset shared sheet, 2 jobs | 2973×2648, zero warnings | — |

`tight_content_box` keeps its pixel view for existing callers, and both views
come from one measurement: `figure_to_image`'s crop and `check_panel_geometry`
scale `tight_figure_box` by `dpi`, so the panel, its aspect and the guard cannot
drift apart. The canvas path stays in service for the plain PNG/JPEG exports;
the panels no longer touch it.

One collage rule belongs here because it is the same geometry: leave the target
aspect ratio `-r` out of `proof_collage_args`. The layout is computed from the
plates' own content aspects; a fixed `-r` makes the engine resample the panels
(shrunken gutters, plates running into each other). `job-config.json` carried
`-t rows -r 1.5` against that rule and now carries `-t rows`.

## Traps, measured

- **Byte counts do not identify a raster.** `width * height * 4` equals
  `height * width * 4`, and `Image.frombytes` accepts any factorisation, so a
  transposed decode is undetectable from the payload. The size must come from
  the requested box; a landscape figure decoded from a swapped pair is taller
  than wide, which is what `test_panel_size_comes_from_the_requested_box` pins.
- **matplotlib floors the export size**: `int(bbox.width * dpi)`, not `round()`.
  Rounding here is a 1 px disagreement with the raster on the common box, which
  trips the length check on every panel.
- **The tight box is renderer-dpi sensitive by a few pixels** (the plate PDFs
  share this). So the cross-canvas assertions are geometry — aspect and fill
  within 1 %, no ink on an edge — and byte identity is asserted only for repeats
  on the same machine. `abs(±2 px)` is the floor for same-dpi comparisons.
- **Never derive the crop box through `figure.dpi`.**
  `tight_content_box`'s `dpi / fig.get_dpi()` rescale is only valid while
  `fig.get_dpi()` is the dpi the raster was made at; a canvas at device pixel
  ratio `r` leaves `figure.dpi = r * dpi`, and the box shrinks by `r`. That is
  the arithmetic behind the Retina fingerprint below, and the reason the inches
  view exists.
- **A probe that patches an entry point production no longer calls measures the
  probe.** A 1.49× sheet shrink attributed to "the export honoured the stamped
  dpi" came from a `sitecustomize` that replaced `figure_to_image`; the panels
  had moved to the export path, and the export with `bbox_inches` is size-correct
  with or without `backend="agg"` and with or without a canvas that leaves
  `figure.dpi` doubled. Do not pin behaviour to a number that cannot be
  reproduced through the shipped call path.

## The invariant: one raster, one resolution space

`figure_to_image(fig, dpi=N, crop_tight=True)` promises exactly two things, and
they are only true together:

1. the **full** raster is `fig.get_size_inches() * N` pixels, and
2. the **crop box** is measured in that same pixel grid, so the panel shows the
   figure's drawn content at 1:1 — never zoomed, never clipped.

Every proof panel in `generate/proof_composite.py` (jobs *and* jobsets) is built
from that promise: `collage_layout` takes each panel's aspect from
`tight_content_box`, and the vendored `vendor/pyphotocollage.py` engine never
crops and never scales anisotropically. So when the promise breaks, the collage
layout is *arithmetically correct* and the sheet is unreadable — the failure
lands on the panels, not on the tiling, which is what makes it easy to
misdiagnose.

## Why a Retina display breaks it

matplotlib's High-DPI canvases (Cocoa on macOS, GTK/Qt under a compositor;
Windows is normally ratio 1) split logical from physical pixels, and three
separate numbers then disagree:

| quantity | at `dpi = N`, device pixel ratio `r` |
|---|---|
| `figure.dpi` | `r * N` — `_set_device_pixel_ratio` documents "the DPI of the Figure will be scaled by this ratio" |
| `canvas.get_width_height()` | **logical**: `int(bbox.max / r)` |
| `canvas.get_width_height(physical=True)` / `buffer_rgba()` | **physical**: `N * r` per inch |

Read the buffer at the logical size and you consume the first `r²` fraction of
it: the raster *is* the content's top-left corner at `r`× zoom. Measured on
matplotlib 3.11.0, a 6×2 in figure at 200 dpi came back **600×200** instead of
1200×400. Scale the crop box by `dpi / figure.dpi` (which is
`tight_content_box`'s documented rescale, correct at `r = 1`) and the box
shrinks by the same `r`, so the panel is the tight box at `N` dpi filled with
`N·r` dpi ink: a `r`× zoom, hard-clipped at the right and bottom edges.

The shipped fingerprint of exactly this (job `2026-11-23 CES vons 1897`, proof
panel 1) — compare against a healthy render of the same job:

| | healthy | Retina-truncated |
|---|---|---|
| panel px | 3853×2680 | 1998×1340 |
| panel height ÷ dpi | 2680 ÷ 300 = **8.93 in** | 1340 ÷ 150 = **8.93 in** |
| label row pitch | 125 px = 0.4167 in @300 dpi | 251 px = 0.4167 in @**600** dpi |
| ink origin in panel | (46, 48) | (47, 37) = the box origin at half scale |
| ink at the right/bottom edge | 44 px margin | **flush — clipped** |

The ink is intact in both columns (same pitch *in inches*); it is simply drawn
at 600 dpi inside a box sized for 150. Because the crop keeps the full 8.94 in
of plate height while cutting the 12.85 in of width to about a third, panel
aspects collapse (1.4377 → 1.4910, 0.5228 → 0.5754, 0.4653 → 0.5187) and the
labels read as "zoomed in and stretched vertically" — a **horizontal
contraction**, not a vertical stretch.

## The contract, in code

- `figure_to_image` pins the canvas's `_device_pixel_ratio` to 1 for the render,
  by **assigning the attribute** — the way `FigureCanvasBase.print_figure` does
  it. Calling `_set_device_pixel_ratio()` instead treats the change as a display
  change: it rescales `figure.dpi` and asks the backend to resize/repaint, and
  on the Cocoa backend that resize **aborts the process** for an offscreen
  figure (observed as `Abort trap: 6`).
- The raster is read at `canvas.get_width_height(physical=True)`, which is what
  matplotlib documents as matching `buffer_rgba()`, with an exact-length check in
  `_canvas_pixels` and the PNG path (`_png_raster`) as the fallback.
- The raster is then resampled to `fig.get_size_inches() * dpi` when the canvas
  hands back anything *at a different resolution* — a backend that re-asserts
  the OS ratio inside `draw()` (Cocoa does) overrides the pin. Without this the
  panel is `r`× the promised size, and the `-i`/`-S` caps tuned around
  `proof_panel_dpi` resample the plate artwork away at the sheet stage. A
  **sub-pixel** difference is deliberately NOT resampled: a canvas truncates
  `size_inches * dpi`, so on a fractional plate (12.8467 in at 100 dpi is 1284
  px, not 1285) resampling the remainder would blur the artwork and break the
  ratio-1 byte-identity below.
- `_crop_to_content` verifies the box against the raster it is about to cut:
  if the raster's implied dpi deviates from the requested dpi by more than 0.5 %
  it re-measures the box with a renderer built at the raster's own dpi.
  `tight_content_box`'s `dpi / fig.get_dpi()` rescale is only valid when
  `fig.get_dpi()` is the dpi the raster was made at, and this is the check that
  makes that true unconditionally.

`proof_composite.check_panel_geometry` re-checks each panel on the way into the
collage (raster aspect vs content-box aspect, raster smaller than its box, ink
fused to the right/bottom edge) and logs a WARNING naming the plate. It never
raises: the proof is a diagnostic and the headless watch daemon must keep
emitting PLTs.

## Regression pins

- `tests/test_proof_composite.py::TestPanelExportPath` — the export path: the
  inches box and its agreement with the pixel view, the size coming from the
  requested box (including the orientation-ambiguity trap), byte-identical
  rasters across device pixel ratios 1.0/2.0/3.0, immunity to a canvas that
  stamps `figure.dpi` from inside `draw()`, geometry scaling across dpi
  100/150/300/600, and degenerate figures (no axes, empty axes) never raising.
- `tests/test_proof_composite.py::TestPanelGeometry` — the guard fires on the
  shipped numbers and stays quiet on a healthy panel.
- `tests/test_diagnostics.py::TestHighDpiCanvasRaster` — the canvas path: raster
  size, ink geometry and edge-clipping across device pixel ratios
  1.0/1.25/2.0/3.0, the Cocoa "ratio re-applied inside `draw()`" pattern, and
  restoration of `figure.dpi` / `device_pixel_ratio`. Every ratio-1 case passes
  with and without the fix, so the Windows/headless path is frozen.
- Measured effect at ratio 1 (Windows): **none** — a battery of 36 panels (6
  figure shapes × dpi 100/150/300 × tight and full) rendered from the pre-fix
  tree and the fixed tree is byte-identical (`.probe/proof_inv/render_battery.py
  <repo_root> <out>` compares SHA-256 per panel; run it from a `git worktree` of
  the pre-fix commit, never a checkout of the main tree). The ratio-1 crop takes
  the same box the pre-fix code took because `tight_content_box` is called while
  `fig.get_dpi()` equals the export dpi, and the deviation check in
  `_crop_to_content` is therefore false.
- `tests/test_proof_composite.py::TestPanelResolutionSpace::\
test_ratio_one_raster_keeps_the_canvas_size` — the no-resample rule for the
  sub-pixel remainder, on the fractional sizes the battery exposed.

## The margin inside a proof plot is configured, in inches

Both proof plotters (`plot_plt_document`, `plot_physical_strokes`) used to pad
the axis limits by **10% of the content range on EACH side** — 20% per axis, not
the 5% the code comment claimed. Because the range is the plate size, the waste
was proportional to the job: the CES job's 24x16in plate proofed with 2.4 x 1.6
inches of empty band between the labels and the plot edge, and every proof page
in the job showed the same ink/envelope ratio (24·16 / 28.8·19.2 = **69.4%**) no
matter what it depicted. That 30.6% dead area is a plot artifact, not the packing
margin, and it is what `proof_plot_padding` (job level, `job-config.json`
`defaults`, default **0.0**) replaces.

`_axis_padding(lo, hi, pad_inches)` returns a fixed number of inches per side.
Two rules keep it honest:

- **It is inches, never a fraction.** A fraction of the range is exactly what
  made every page 1.2x the ink, and it cannot be read off a proof.
- **A degenerate extent keeps the `_safe_range` floor.** A zero-width stroke
  (a vertical line) frames nothing, so `_axis_padding` falls back to
  `_safe_range(lo, hi) * 0.1` rather than producing a zero-width axis. A
  zero-span axis is an unusable plot; a wide one is only ugly.

The knob frames the ink; it does not resize the page. The proof figure is a
fixed 16x9 canvas (`DEFAULT_FIGURE_SIZE`) with `set_aspect("equal",
adjustable="box")`, so the plot box is fitted to the *aspect* of the data and
more padding shrinks the ink's share of the box rather than growing the page —
measured on the CES plate-1 cutter, a 2.4in pad made the page 11.81in wide and
0.0 made it 12.79in. Judge the knob by the band inside the plot, not by the page
size. Measured at the shipped default, the emitted per-cutter PDFs now have
0.08–0.11in page margins (matplotlib's own `savefig.pad_inches`) and 93–96% of
the page is drawn content; the collage sheet went 6726x2648 (ar 2.5400) at
pad 2.4 to 6452x2648 (ar 2.4366) at pad 0.0.

## Regression pins (padding)

- `tests/test_plotter.py::TestAxisPadding` — 0.0 frames the ink exactly, a set
  value adds those inches per side on both axes, the pad does not scale with the
  content range (the 10%-of-range regression), the physical-stroke preview
  measures the pad from the half-cutter ink envelope, and degenerate extents keep
  a positive span.
- `tests/test_phase3_export.py` — the resolver precedence (spec value, including
  an explicit `0.0`, then the shop config, then 0.0) and every proof-plot call
  site receiving the resolved value (a call site that drops the argument shows up
  as `MISSING`).
