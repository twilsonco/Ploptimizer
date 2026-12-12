# AGENTS.md - Diagnostic Visualization (`plt_optimizer/diagnostics/`)

Parent contract: [`../../AGENTS.md`](../../AGENTS.md). Matplotlib-based
toolpath plotting. This package is **not part of the Windows 7 runtime**: the
plotting/benchmarking side may use modern Python/matplotlib (root §5), while
the Win7 watch/optimize path must import cleanly WITHOUT matplotlib.

## The import guard (the critical contract)

`__init__.py` wraps the `plotter` import in `try: import matplotlib ...
except ImportError: __all__ = []` - importing `plt_optimizer.diagnostics`
never raises on matplotlib-free machines. Therefore:

- **Never import `plotter` (or this package's names) at module scope from the
  CLI/core import path.** Consumers import lazily inside functions:
  `cli/watch.py` (optional plots), `generate/vectorize.py` (the opt-in
  `*_default.pdf` rapid-travel previews), `cli/benchmark.py`.
- The matplotlib-import-blocker guard in `tests/test_cli.py`
  (`TestNoMatplotlibImportPath`) pins this - see
  [`../cli/AGENTS.md`](../cli/AGENTS.md).

## `plotter.py`

- `plot_plt_document(document, ...)` - the main entry: colors cutting segments
  by cumulative distance traveled (cool -> hot), rapid air travel as gray
  dashed lines, summary text box (accepts a pre-calculated
  `rapid_travel_inches` so the plot matches the caller's metric).
  `simple_mode` = tool-down strokes only (thick black, no rapids);
  `is_structural` styles borders/holes as faint underlays;
  `gridlines=False` suppresses both grid layers (ticks kept);
  `show_axes=False` hides all axis chrome (ticks, tick/axis labels, legend,
  spines) and `show_title=False` drops the title - the pair the font
  showcases (`fonts/font_showcase.py`) use for chrome-free JPGs.
  `plot_stroke_path` / `create_path_diagram` are the smaller helpers;
  `save_figure` infers format from the extension (.pdf, .svg/.svgz, .jpg/
  .jpeg flattened onto white, everything else PNG); `PlotterError` wraps bad
  input.
- **Legend guard**: the axis legend is drawn only when the axes carry labeled
  artists (`get_legend_handles_labels()`). `simple_mode` suppresses every
  label, so it draws NO legend - calling `legend()` with nothing to show emits
  a `UserWarning` and paints an empty frame; keep it guarded.
- **`show_plot` / `_show_figure(fig)`**: `plt.show()` runs only when the active
  canvas reports an interactive framework
  (`fig.canvas.required_interactive_framework is not None`). Headless backends
  (Agg/pdf/svg/ps - every CI run, the watch/optimize plots, the generate
  previews) skip the show silently; a bare `plt.show()` there warns on
  macOS/Windows. Both `plot_plt_document` and `plot_physical_strokes` route
  `show_plot` through this helper.
- **Inch display**: `PLT_UNITS_TO_INCHES = 1 / HPGL_UNITS_PER_INCH` - the
  device scale comes from `core/units.py` (root §4, 1016 units/inch), axes and
  ticks are laid out in inches (`TICK_INTERVAL_INCHES`).
- `_arc_to_points` flattens `ArcSeg`s (32 segments) for rendering only - it
  never touches emitted toolpaths.
- `_safe_range` keeps degenerate spans from collapsing axes, using
  `math.isclose` per root §1.
- **Proof-plot margin is configured inches, never a fraction of the range.**
  `plot_plt_document` / `plot_physical_strokes` take `axis_padding_inches` and
  route it through `_axis_padding(lo, hi, pad_inches)`; the plotters used to pad
  by 10% of the content range per side, so a 24in plate lost 2.4in per side and
  30.6% of every proof page. The value resolves from
  `JobSpec.proof_plot_padding` -> `job-config.json` `defaults.proof_plot_padding`
  -> 0.0 (`vectorize._resolve_proof_axis_padding`); a degenerate extent keeps the
  `_safe_range` floor. Why: [`../../docs/PLOTTER_NOTES.md`](../../docs/PLOTTER_NOTES.md).
- **Raster paths, two of them, and only one touches the display.**
  `figure_to_image_tight(fig, dpi)` + `tight_figure_box(fig, dpi)` render the
  proof panels through matplotlib's own export (`savefig(format="raw",
  bbox_inches=<inches box>, backend="agg")`), so the panel is the same render as
  the plate PDF and cannot inherit a display's device pixel ratio;
  `tight_figure_box` returns INCHES and must never read `fig.get_dpi()`, and the
  raster size comes from the box with matplotlib's own floor
  (`int(box.width * dpi)`) plus an exact `w*h*4` payload check. `figure_to_image`
  (canvas buffer, ratio pinned, `_crop_to_content`) stays for the plain PNG/JPEG
  exports. Full contract, the measured Retina fingerprint and the traps:
  [`../../docs/PLOTTER_NOTES.md`](../../docs/PLOTTER_NOTES.md).

## `stroke_geometry.py` + `plot_physical_strokes` (true cutter widths)

`plot_physical_strokes(layers, ...)` renders the **physical ink** of a
toolpath: every cutting stroke is expanded into a constant-width polygon
(the cutter's corridor) and filled, so each stroke measures its real cutter
diameter on the inch axes at any zoom/export scale - unlike `simple_mode`
centerline strokes whose linewidth in points is display-only. This is the
`pdf/` preview renderer of the generate pipeline
(`generate/vectorize.py::_write_simple_plots`); `simple_mode` stays for the
font showcases (`fonts/font_showcase.py`) and thin-line fallbacks.

The module is width-agnostic: it draws exactly the `width_inches` it is handed.
The generate pipeline supplies the **engraved** width (the physical cutter plus
its `cutter_buffer_text` / `cutter_buffer_routing` kerf buffer - a roughly
45-degree-flank V-bit cuts wider than its nominal diameter), not the nominal
tool, so a proof matches the material the machine removes even though the
per-cutter PLT file name in the same view quotes the nominal tool. See
`generate/AGENTS.md` "Physical vs. effective cutter diameter".

- **Per-job overlay (`overlay_boxes`) - the jobset plate proof.** A jobset plate
  proof passes `overlay_boxes=job_overlay_boxes(...)` (computed upstream in
  `generate/jobset.py`, pure and matplotlib-free): one dashed rectangle per job
  drawn over the ink, one legend row per box, and the boxes widen the axis
  limits so a job running to the sheet edge stays visible. The boxes satisfy the
  local `JobOverlayBoxLike` protocol - this module never imports the generate
  layer (the import guard). `()` (the default) draws no box, adds no legend and
  changes no axis, which is what keeps a single-job proof identical to the
  pre-jobset render.
- `PhysicalStrokeLayer(segments, width_inches, alpha=1.0, label="", facecolor="black")` -
  one width-tagged layer (plotter-unit segments, cutter diameter in inches).
  Text ink: `alpha=1.0`; per-file border/hole underlays:
  `PHYSICAL_STRUCTURAL_ALPHA` (= `SIMPLE_STRUCTURAL_ALPHA`, 0.3) keeps them
  visually distinct (the colored combined proof renders every pen opaque
  with contrast outlines). `facecolor` colors the engraved ink (the colored
  `all_*.pdf` proof previews pass the resolved text/material color - see
  [`../generate/AGENTS.md`](../generate/AGENTS.md) "Colored Combined PDF
  Previews"); the default keeps every other render black.
- `PhysicalFillLayer(polygons, color, alpha=1.0, label="")` + the
  `plot_physical_strokes(..., fills=...)` parameter - enclosed-area
  background fills drawn *beneath* every stroke layer (the material
  background and the drill-hole "see-through" disc under the proof ink).
  Fills also widen the axis envelope; fills without ink render (the
  empty-plot placeholder needs both empty).
- `plot_physical_strokes(..., background_color=None)` - optional figure +
  axes facecolor for the proof page (the combined previews pass the
  configured `preview_background_color`); `None` keeps matplotlib's white.
- `figure_to_image(fig, dpi=...)` rasterizes a figure to an in-memory
  `PIL.Image.Image` - Agg's `buffer_rgba` when the canvas can rasterize, a
  `savefig("png")` round-trip for the PDF-only canvas. The generate pipeline's
  composite proof sheet builds its panels with it (see
  [`../generate/AGENTS.md`](../generate/AGENTS.md) "Composite Proof Sheet").
  `close_figure(fig)` disposes of a figure pyplot would otherwise keep alive
  for the life of the process - a loop rendering one figure per plate must
  close them.
- `stroke_geometry.expand_cutting_polygons(segments, width_inches)` is the
  pure-geometry core (shapely `buffer`, round caps/joins, `unary_union`):
  contiguous pen-down runs join into ribbons, arcs flatten via the same
  32-segment sampling, lone points engrave round dots, rapids/zero-width
  yield nothing. It converts plotter units -> inches itself and imports NO
  matplotlib (Win7-safe module; usable from headless code).
- `stroke_geometry.closed_path_polygons(segments)` is the companion for the
  proof fills: contiguous *closed* pen-down runs (first point = last point)
  become enclosed-area polygons (no cutter-width buffering; `make_valid`
  repairs self-intersecting runs; nested rings union, they do not punch
  holes). Open runs, rapids, and zero-area collapses yield nothing.
- Stroke-width provenance lives OUTSIDE this package: per-cutter file names
  carry the cutter (`_parse_plt_stem(...).cutter`), the assembled plate
  splits by pen, and `export_per_cutter_plts` builds the pen -> cutter
  `pen_widths` map. `PLTDocument` itself carries no pen/tool metadata.
- No rapids, colorbar, markers, legend, or summary box - just the filled
  ink over the fixed inch drafting grid (`gridlines`/`show_axes`/
  `show_title` behave as in `plot_plt_document`).

## `stroke_compare.py` (strict stroke-level PLT comparison)

The relief equivalence contract has two layers: the **coverage** tests
(material removed, loose) and the **stroke** comparison (this module,
strict). `parse_strokes(path)` -> sampled pen-down runs (arcs flattened,
inches, parsed device frame); `compare_files(ours, ref, tol, sample)` ->
`ComparisonReport` with bidirectional chamfer: a reference stroke whose mean
sample distance exceeds `tol` is MISSING, an our-side stroke exceeding it is
EXTRA (matched pairs report mean/max error). Stroke order/chaining/pen
routing are irrelevant (the TSP routes differently). Default `tol` =
`PLOTTER_UNIT` (1/1016 in). Pure stdlib + core parser (NO matplotlib,
NO shapely) - import-safe on the Win7 runtime; the plotting wrapper is
`scripts/compare_relief_strokes.py` (dev-only, lazy matplotlib). The frame
convention matches `tests/relief_coverage.py`: compare as parsed, no
mirroring (established: the plate transform maps label geometry into the
reference plotter frame).

## Tests

`tests/test_diagnostics.py` (re-export surface), `tests/test_plotter.py`
(`TestPlotPhysicalStrokes`), `tests/test_stroke_geometry.py` (expansion
geometry), `tests/test_stroke_compare.py` (chamfer classification + the
script CLI). Output examples land in `examples_diag_output/`
via `examples/run_diagnostics.py` (user-facing demo).
