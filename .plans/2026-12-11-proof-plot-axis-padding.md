# Make proof-plot padding a job-level knob (default 0.0 in)

**Status:** DONE (2026-12-12) — result + deviations at the end
**Goal:** (proposed; id filled in on confirmation)
**Predecessor:** `.plans/2026-12-11-proof-panels-via-export-path.md` (shipped: panels now crop
to their ink through the export path). That work is why this padding is now the only margin left.

---

## 1. The ask

* (m01495) "Can we use a 'tight' layout for all proof PDFs/images so that everything is more
  compact?"
* (m01525, clarifying) "when we make a pdf/image for a full plate (24x16), there's a full **2
  inches of horizontal padding and 1.5 inches of vertical padding** around the labels,
  *inside the plot*, between the labels and the boundary of the plot area. That could be
  decreased."
* (m01539, decision) "**Let's make this a new parameter that can be defined at job level and
  has a job-config.json default of 0.0.**" — config surface: "job and job-config.json".

## 2. Root cause (measured, not inferred)

Two sites, both **10% of the content range added on EACH side** (20% per axis, +44% page area).
The comment in `plot_plt_document` says "5% on each side"; the code does not.

* `plt_optimizer/diagnostics/plotter.py:484-493` (`plot_plt_document` — every proof PDF, and
  the figure the collage panel is rasterised from):
  `padding_x = x_range * 0.1` / `padding_y = y_range * 0.1`, then
  `ax.set_xlim(x_min - padding_x, x_max + padding_x)` / `ax.set_ylim(y_max + padding_y, y_min - padding_y)`.
* `plt_optimizer/diagnostics/plotter.py:905-925` (`plot_physical_strokes` — the per-cutter
  physical-width previews, the default `_write_simple_plots` path): identical
  `_safe_range(...) * 0.1` on both axes.

Content extents read back from the CES job's emitted PLTs (`units_to_inches`, 1016/in):

| file | content (in) | pad/side @0.10 | page @0.10 | @0.05 | @0.02 | @0.00 |
|---|---|---|---|---|---|---|
| `kw_p01_15_bh` (plate 1 = the 24x16 plate) | 24.00 x 16.00 | **2.40 / 1.60** | 28.80x19.20 | 26.40x17.60 | 24.96x16.64 | 24.00x16.00 |
| `kw_p01_60_txt` (plate 1 text ink) | 22.83 x 15.69 | **2.28 / 1.57** | 27.39x18.83 | 25.11x17.26 | 23.74x16.32 | 22.83x15.69 |
| `kw_p02_90_txt` | 5.93 x 15.16 | 0.59 / 1.52 | 7.12x18.20 | 6.52x16.68 | 6.17x15.77 | 5.93x15.16 |

**2.28in / 1.57in = the user's "2 inches / 1.5 inches".** Every one of the 7 files shows the
identical 69.4% ink/page area ratio — the signature of a range-proportional pad, i.e. a fixed
30.6% of every proof page is empty. Nothing in the packing, the crop, or the plate size adds it.

Ruled out before asking (so this is not a re-litigation): the proof PDFs already save with
`bbox_inches="tight"` (`save_figure`, `plotter.py:1032`), the whole-sheet `all_*.pdf` pages are
already flush (measured margins 0.00pt), and the collage gutters are ~25px (~1%).

## 3. Design

**The value is inches, fixed per side** (not a fraction): the user's unit of thought is inches,
and a fraction is exactly what produced this. Job-level, `ExprFloat` (so `"24*0.02"` works).

1. **`job_config.py`** — `JobDefaults.proof_plot_padding: ExprFloat = Field(default=0.0, ge=0.0,
   le=6.0, ...)`: inches of empty space between the ink and the plot edge on every proof plot
   (PDFs + collage panels). Description must record the old behaviour (10% of range per side =
   2.4in on a 24in plate, 30.6% dead area) and that `0.0` is the shipped default.
   Add `"proof_plot_padding"` to `_JOB_LAYER_FIELDS` (~line 1541) so config fills an unset
   job-level key (`apply_job_config_defaults`, job_config.py:1830). Unlike its neighbours
   `proof_panel_dpi` / `proof_collage_args` — both "Not a cascading default (job specs cannot
   declare it)" — this one IS spec-declarable, per m01539.
2. **`schema.py`** — `JobSpec.proof_plot_padding: Optional[ExprFloat] = None` (job level only;
   NOT `PlateSpec`, NOT label level).
3. **`plotter.py`** — `plot_plt_document(..., axis_padding_inches: float = 0.0)` and
   `plot_physical_strokes(..., axis_padding_inches: float = 0.0)`, applied on both axes.
   Degenerate extents keep a floor: `_safe_range` already floors a zero span (span -> magnitude
   * 0.1 -> 1.0in), so a zero-extent drawing must NOT collapse to a 0-pad axis. New helper
   `_axis_padding(lo, hi, pad_inches) -> float`: fixed pad, falling back to
   `_safe_range(lo, hi) * 0.1` when `hi - lo` is within 1e-9 of zero (extract `_ZERO_TOL = 1e-9`
   as a module constant, shared with `_safe_range`). Function default 0.0 = the shop default,
   so the CLI diagnostics (`cli/watch.py:393,402`, `cli/benchmark.py:267`,
   `plot_stroke_path` -> `plotter.py:708`) get tight plots too — one look for every plot.
4. **`vectorize.py`** — resolve once where the other proof knobs are read (~2586, next to
   `proof_panel_dpi`): `job_spec.proof_plot_padding` when not None (config injection has already
   filled it), else `job_config.defaults.proof_plot_padding`, else `0.0` (a spec built in tests
   bypasses injection). Thread through `_write_simple_plots` (2642) -> `plot_physical_strokes`
   (2960) / `plot_plt_document` (2960 branch) / `_combined_proof` -> `plot_plt_document` (3092)
   and `write_default_plots` (3240) -> `plot_plt_document` (3289, 3314).
5. **Clipping safety at 0.0** (no new code needed, must be *proven* by tests): the panel raster
   adds `pad_px=8 + 1%` in `tight_figure_box`; the PDF/SVG/PNG path adds matplotlib's
   `savefig.pad_inches` (0.1in, measured as the 7.20pt margin on every per-cutter PDF). The
   plate border in `all_*.pdf` becomes flush with the page edge, as it effectively already is
   (measured -0.09pt).

## 4. Non-goals / risks

* Not touching the packing margins (`margin`/`h_margin`/`v_margin`) — that is the gap between
  labels *inside* the plate, and a real engraving constraint, not a plot artifact.
* Not touching `tight_figure_box`'s `pad_px`/`pad_fraction` or the collage `-w`/`-g` gutters.
* `set_aspect("equal", adjustable="box")` + `plt.tight_layout()` (`plotter.py:647,674`) keep the
  axes aspect true; with a fixed figsize the *box* shrinks, so the crop follows the ink. Measure,
  don't assume, the achieved ratio.
* Non-simple plots (`*_default.pdf`) draw the frame, ticks and colorbar: at 0.0 the content
  touches the frame. Acceptable (labels sit outside the frame, inside the tight box); confirm by
  looking at a rendered page.

## 5. Tasks

* **T1 Pin the contract in tests (red first).**
  * T1.1 `plot_plt_document` / `plot_physical_strokes` limits: at 0.0 the limits equal the ink
    extents exactly; at a set value they equal `extents +/- pad`; y stays inverted.
  * T1.2 Degenerate extents (zero-width / zero-height / point-only drawing) keep the
    `_safe_range` floor and never produce a zero-span axis.
  * T1.3 Config/schema: the job-level field parses (plain + expression), the config default
    injects only when the spec leaves it unset, a spec value wins, negatives rejected.
  * T1.4 Plumbing: a `render_export_previews` run with a set value produces a PDF whose MediaBox
    is `ink + 2*pad` (parse `/MediaBox`, the method used for the measurement above); with the
    default the page hugs the ink (+ matplotlib's own 0.1in pad).
  * T1.5 Regression pin for the reported symptom: a 24x16 plate at the default pads by <0.01in,
    not 2.4in (guards a silent revert to the range-proportional pad).
* **T2 Implement** `plotter.py` (`_axis_padding`, `_ZERO_TOL`, the two parameters) + the schema,
  job-config field and `_JOB_LAYER_FIELDS` entry + the `vectorize.py` resolution/threading.
* **T3 Verify headless.** `MPLBACKEND=Agg` CES integration run: per-plate pages 24.00x16.00-class
  (not 28.80x19.20), the collage sheet smaller than the 6415x2648 baseline with the SAME panel
  aspects and ZERO "Proof panel is not trustworthy" warnings; a jobset run; a spec-level override
  run; `*_default.pdf` pages inspected; proofs byte-identical across two runs; gates
  (`ruff check .`, `ruff format --check .`, `mypy plt_optimizer`, full `pytest -q --no-cov` = only
  the 5 known pre-existing failures, `pre-commit run --files`).
* **T4 Docs.** Regenerate the generated references (`generate_ai_docs.py` then
  `generate_skills.py` — drift-pinned per `docs/AGENTS.md`) so `JOB_SPEC.md` / `JOB_CONFIG.md`
  carry the field; a short section in `docs/PLOTTER_NOTES.md` (the 10%-per-side history, the
  69.4% fingerprint, the degenerate floor).
* **T5 Commit.** Conventional commits: `test:`+`feat:` in one green commit, `docs:` second
  (sandbox: hooks run explicitly, `git commit --no-verify` — pre-commit's stash cannot unlink
  `.pi/pendant-goals.json` here). `.plans/` is gitignored -> `git add -f`.

## 6. Environment notes (measured, reuse verbatim)

* `MPLBACKEND=Agg MPLCONFIGDIR=/tmp/mpl .venv/bin/python` — a display (Cocoa) canvas aborts any
  process started from this shell (SIGABRT/134); `uv run` fails on `~/.cache/uv/sdists-v9/.git`.
* `pre-commit` needs `PRE_COMMIT_HOME=$PWD/.probe/pcache UV_CACHE_DIR=$PWD/.probe/uvcache`.
* 5 known pre-existing failures track the user's uncommitted `job-config.json` edits
  (`kerning_window_fraction` 0.2->0.3, `packing_priority` order): 1 travel golden + 4 registry
  docs/skills tests.
* PDF page boxes: parse `/MediaBox` from the bytes; rasterise with `gs -sDEVICE=pgm` (no
  poppler/mutool on this machine) to measure the ink box inside a page.
* Measurement probes live in `.probe/` (gitignored).

---

## Result (measured, this machine, `MPLBACKEND=Agg`)

| surface | before (10% of range per side) | after (default 0.0) |
|---|---|---|
| axis limits, 24x16 plate | ink + 2.4in x 1.6in per side (pinned red, then green) | exactly the ink extents |
| per-cutter PDF page margins (CES plate 1 / plate 2 portrait) | 2.4 x 1.6 in band inside the plot (user-reported) | 0.08-0.11 in page margin = matplotlib's own `savefig.pad_inches`; 93-96% of the page is drawn content |
| plate-1 cutter page | 12.81x8.89 in at the probe pad 2.4 (page = 11.81x8.90) | 12.79x8.90 in |
| collage sheet (CES) | 6726x2648, ar 2.5400 (pad 2.4 probe) | 6452x2648, ar 2.4366; zero geometry warnings, no ink on any panel edge |
| jobset (`examples/job_specs/job_sets/jobset example.yaml`) | - | exit 0, zero warnings |
| determinism | - | proof JPEG byte-identical across two runs (MD5 9c96d0f5d5f6...) |
| gates | - | `ruff check .` clean, `ruff format` clean, `mypy plt_optimizer` clean (92 files); full `pytest -q --no-cov` = **1** failure (the travel-number golden, tracking the user's uncommitted `job-config.json` edits) |

## Deviations from the plan

1. **"page grows by ink + 2*pad" is false, and so was the plan's `page @0.10` column.** The proof
   figure is a fixed 16x9 canvas (`DEFAULT_FIGURE_SIZE`) with `set_aspect("equal",
   adjustable="box")`, so the plot box fits the data's *aspect*: adding padding shrinks the ink's
   share of the box instead of growing the page (measured: pad 2.4 -> page 11.81in wide, pad 0.0 ->
   12.79in). The plan's page column was arithmetic on the ink envelope, not a measurement. The
   knob is therefore pinned by axis limits (the band's source of truth) and by the call sites that
   receive it, and the `/MediaBox` test was dropped (it also proved unreliable: matplotlib writes
   some PDFs with compressed object streams, where the MediaBox is not plain text).
2. **Collage sheet did not shrink and the panel aspects did change.** The contract said "smaller
   with the SAME panel aspects"; the aspects are *supposed* to move (they used to include the pad —
   that was the request). Measured 6452x2648 (ar 2.4366) vs the 6415x2648 (ar 2.4226) baseline,
   0.6% wider, with zero warnings and no edge-clipped panel.
3. **Side fix, required to write the generated docs at all:** `packing_tail_arms` was in no skill
   theme and no config group (a pre-existing registry gap), and `generate_skills.py` refuses to
   write any file while the registry reports problems — so my own drift pin could not be satisfied.
   Registering it under `packing-priority-tuning` / `packing-priority-tuning` config group fixed 4
   of the 5 previously known failures (the docs/skills registry tests).
4. **`job-config.json` carries the key explicitly** (`"proof_plot_padding": 0.0`) for discoverability
   via the `$schema` hover, even though the Pydantic default is also 0.0.
5. Probe artifacts for this task live in `.probe/proof_pad/` (gitignored): the pad 2.4 / pad 0.0 CES
   runs, the jobset run, and the page/ink measurement snippets (rasterise with
   `gs -sDEVICE=pgm` and take the dark bbox; `/MediaBox` parsing is not reliable here).
