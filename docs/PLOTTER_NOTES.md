# Plotter Notes — resolution space of a rasterised figure

Contract for `plt_optimizer/diagnostics/plotter.py`'s raster path
(`figure_to_image`, `tight_content_box`, `save_figure`). Parent contract:
[`../plt_optimizer/diagnostics/AGENTS.md`](../plt_optimizer/diagnostics/AGENTS.md).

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
  hands back anything else — a backend that re-asserts the OS ratio inside
  `draw()` (Cocoa does) overrides the pin. Without this the panel is `r`× the
  promised size, and the `-i`/`-S` caps tuned around `proof_panel_dpi` resample
  the plate artwork away at the sheet stage.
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

- `tests/test_diagnostics.py::TestHighDpiCanvasRaster` — raster size, ink
  geometry and edge-clipping across device pixel ratios 1.0/1.25/2.0/3.0, the
  Cocoa "ratio re-applied inside `draw()`" pattern, and restoration of
  `figure.dpi` / `device_pixel_ratio`. Every ratio-1 case passes with and
  without the fix, so the Windows/headless path is frozen.
- `tests/test_proof_composite.py::TestPanelGeometry` — the guard fires on the
  shipped numbers and stays quiet on a healthy panel.
- Measured effect at ratio 1 (Windows): the panel's crop bounds move by ≤3 px
  and its aspect by <0.1 %, because the content box is now measured with a
  renderer at the **export** dpi instead of the screen dpi. That is a
  sub-pixel text-metric improvement, not a geometry change; the fix is not
  byte-identical at ratio 1 and no test claims it is.
