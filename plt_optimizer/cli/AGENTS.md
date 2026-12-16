# AGENTS.md - CLI Surface (`plt_optimizer/cli/`)

Parent contract: [`../../AGENTS.md`](../../AGENTS.md). This file moved verbatim
from the old root AGENTS.md section 7. `main.py` (repo root) is the single entry
point (`[project.scripts]` in `pyproject.toml` points at `main:main`); the
subcommands live in `optimize.py`, `generate.py`, `watch.py` (+ `benchmark.py`).

## 7. CLI Surface (`optimize` / `generate` / `watch`)

The console script `plt-optimizer` is routed by `main.py` into three
subcommands (`plt_optimizer/cli/optimize.py`, `generate.py`, `watch.py`).
`main.py` must stay the single entry point (`[project.scripts]` in
`pyproject.toml` points at `main:main`).

### `optimize <input.plt>`
Single-file parse → profile (text vs. structural) → chunk → optimize →
reassemble → write. Flags: `-o/--output` (default `<sanitized-stem>_optimized.plt`
beside the input, capped at 39 characters; an explicit `-o` is used verbatim),
`--fast-mode` (NearestNeighbor2Opt only; default is
ParallelEnsemble with per-strategy benchmark logging), `-v/--verbose`,
`--log-dir` (default `./logs_optimize/`; writes `optimizer.log` +
`job_metrics.csv`). Prints one summary line to stdout unless `-v`.
Stage timers (`plt_optimizer/utils/stage_timing.py`, INFO) wrap each stage:
`parse`, `profile`, `preprocess`, `chunk`, `optimize` (the whole
`optimize_and_reassemble` call, with `stage_timers=True` for the inner
`optimize_tsp`/`direction_sweep`/`intra_sweep`/`reassemble`/`merge` lines
from `core/pipeline.py`), `write` — the contract
`scripts/profile_optimize.py` measures (see
[`../../docs/PROFILING.md`](../../docs/PROFILING.md)).

### `generate <spec.yaml>`
Three-phase pipeline: `parse_yaml` → `expand_job_spec` → `resolve_job_spec` →
`export_per_cutter_plts` (bounds-aware packing + per-label rendering + plate-space
per-cutter optimization + split by cutter). Flags: `-o/--output` (default: spec's
parent dir; receives `plt/` and `pdf/`), `-v/--verbose`, `--no-plots` (skip
simple-outline PDF previews), `--default-plots` (opt-in color-coded `*_default.pdf`
rapid-travel plots), `--keep-old-plt-dir` (keep the previous run's sheets: by default the
`plt/` directory is **removed and recreated** once this run's render, packing and relief have
succeeded, so `plt/` holds exactly this run's output; the removal is best-effort - an
`OSError` such as a sheet the plotter controller still holds open is a WARNING and the run
continues), `--keep-old-pdf-dir` (same rule for the proofs in `pdf/`: wiped after the sheets
are on disk, and skipped by a `--no-plots` run, which writes none and must not empty the proofs
it cannot replace), `--keep-old-report-dir` (same rule for `generation_report/`, cleared at the
**start** of the run because the report is written last - so the report surface is this run's,
including a failure report, and never a stale success; a batch clears every member's
`<job_id>/generation_report/` with it). The three switches are independent; every clearing is
best-effort and reaches `report.json` `warnings[]`, all three are mirrored into `job.options`
(`keep_old_plt_dir` / `keep_old_pdf_dir` / `keep_old_report_dir`). The housekeeping lives in
`plt_optimizer/generate/output_dirs.py` (`reset_output_dir(..., tree="plt" | "pdf" | "report")`,
with `reset_plt_dir` / `reset_pdf_dir` / `reset_report_dir` wrappers - import it, do not
re-implement a wipe), `--tools` (default `tools.json`; missing file → ideal
cutters), `--job-config` (default `job-config.json`; top-layer job defaults and
the required-when-unconfigured gate, see
[`../generate/AGENTS.md`](../generate/AGENTS.md)), `--fast-mode` (plate-space
routing via `NearestNeighbor2Opt` instead of the default `ParallelEnsemble`). File names:
`[<material>_][p<2-digit plate>_]<cutter>[_<color>]_{txt|bh}_<job_id>.<plt|pdf>`
plus combined `[<material>_][p<2-digit plate>_]all_<job_id>.pdf`, whose title names
the plate's stock beside the plate number (`My Job (plate 2, wk(uv))`; a plate with
no `material` names none) so the sheet a human signs records the stock it proves. Plots on also
tiles those whole-sheet proofs into one composite proof sheet
`<output_dir>/<job_id>_proof.jpeg` (`PerCutterExport.proof_jpeg`, reported as
`outputs.proof_jpeg` and the summary's `Proof:` line; see
[`../generate/AGENTS.md`](../generate/AGENTS.md) "Composite Proof Sheet"). A jobset run also
writes each member's standalone `<member>_proof.jpeg` beside it (files-only, on
`PerCutterExport.proof_jpegs_by_job`; the batch report's PDF list correspondingly gains each
solo plate's `all_<member>.pdf`). The material
tag leads (so every sheet of one stock sorts together) and appears only for
material-declared output; the plate number follows it, marked with a `p` so it
cannot read as a second number beside the integer-mils cutter, and appears only
when a material spans more than one plate (its presence
signals that *this material* needs multiple sheets; material-less plates form
one group, so multi-sheet material-less jobs always keep their numbers, leading
the name on their own). Every component (job id,
plate number, material tag) is sanitized by `core/filenames.sanitize_filename_component`
— ASCII letters/digits/underscores only, international characters transliterated,
punctuation collapsed to a single underscore — and PLT names are capped at 39
characters (the mirrored PDF previews inherit the shortened stem).
Simple-outline PDFs style strokes by toolpath kind:
purely structural (`bh`) plots use `linewidth=2.0`/`alpha=0.3`; text and mixed
combined (`all`) plots use `linewidth=1.0`/`alpha=1.0` (via
`plot_plt_document(..., is_structural=...)`). Logs go to `./logs_generate/generate.log`.
Collision aborts (`LabelRenderError`) and fit failures (`LayoutFitError`) exit
non-zero after full ERROR diagnostics.

#### `generate` output contract (the agent-facing surface)

The `generate` CLI's **stdout is deliberately minimal**: exactly one summary
line, naming the report. Everything else the pipeline learned about the job
lives in the report files, so an agent driving the CLI is not flooded with
progress chatter it has to sift through.

| Stream | Content |
|---|---|
| stdout | ONE line: `Generated '<job>': N PLT file(s), M PDF(s) in <out> (report: <out>/generation_report/report.json)`. Under `-v`, the full layout report is appended (the only verbose affordance). |
| stderr | WARNING and ERROR records only (the console handler is retuned to stderr at WARNING; `-v` raises it to DEBUG). The fatal-error line (`Generation FAILED (<ErrorType>): <msg> (report: ...)`) also goes here. |
| `logs_generate/generate.log` | The text log at the **same** level as the run: WARNING by default (so the INFO chatter never reaches the file either), DEBUG under `-v`. |
| `<out>/generation_report/report.json` | The machine-readable report (see below). |
| `<out>/generation_report/summary.txt` | The human-readable digest of the same data. |

**The generate pipeline runs at WARNING, not INFO.** The operational
chatter is INFO (stage timers, per-plate optimization summaries, the
per-strategy benchmark tables, the font-catalog and substitution notes) and
the report already carries everything worth knowing, so the default run
keeps it out of the log entirely. `-v` escalates the whole pipeline (the
logger, the console handler and the file handler) to DEBUG for a deep-dive
run.

> **The spawned ensemble workers need an explicit handoff.** The
> optimizer's `ParallelEnsembleStrategy` runs its strategies in a spawned
> `ProcessPoolExecutor` pool. A worker starts with a clean interpreter and
> builds its OWN logger, so it knows nothing about the parent's handler
> configuration: left alone it logs at the default INFO level to stdout,
> and its `Running <strategy> on N blocks` chatter lands on stdout even
> though the parent runs at WARNING with the console on stderr. The CLI
> therefore calls `utils.logging.publish_log_policy(...)` right after
> `apply_log_levels(...)`; the policy travels to the child through the
> environment (`PLT_LOG_LEVEL` / `PLT_LOG_CONSOLE` / `PLT_LOG_FILE`), which
> the `spawn` start method copies. See
> [`../utils/AGENTS.md`](../utils/AGENTS.md).

> The per-stage wall clock therefore CANNOT be read back from the log at
> the default level -- the stage timing *records* are INFO and never
> exist. The report's `timings` section gets them from the explicit
> `utils.stage_timing.StageTimings` collector instead (see
> [`../generate/AGENTS.md`](../generate/AGENTS.md)).

The report directory is a **sibling of `plt/` and `pdf/`** — the same
`<out>` the PLT/PDF files land in (`<out>/generation_report/`). It is
created on demand and is written **on success AND on failure**: a failed
job leaves `job.status = "failed"` with `job.error = {type, message, stage}`,
plus every warning logged before the failure, so the reason is available
without re-reading stdout.

`report.json` sections: `schema_version`, `job` (name, id, status, error,
paths, timestamps, duration, tools, options), `summary` (counts), `timings`
(per-stage wall clock), `outputs` (written files + plate placements),
`labels[]` → `lines[]` → `findings[]` (the typed per-line render-time
effects), `warnings[]`, `errors[]`. The findings come from
`layout_report.collect_line_findings`, so the JSON and the text report
describe the same effects.

Implementation: [`../generate/generation_report.py`](../generate/generation_report.py)
(the report builder), `utils.logging.apply_log_levels` (the console/stream
retuning), and the CLI's own `run()`.

### `generate <batch.yaml>` - jobset batch mode
The batch form of the same command. A positional YAML whose root element is
`jobset` is auto-detected (the `generate/jobset.py::is_jobset_file` root-key
probe) and batched - `plt-optimizer generate batch.yaml [-o OUT] [--no-plots] …`
takes every
other `generate` flag. There is no batch flag: the root element alone selects
the pipeline. All members are prepared through the single-job path
(`generate/job_prep.py`), packed as one pool, and exported as one run; the
shared plates' PLT names keep naming the **owning job** (the table above is
unchanged) and only the plate-level `all_<job_id>.pdf` proof is keyed by the
run. Output: `plt/` + `pdf/` over `-o`, one full report pair per member under
`OUT/<job_id>/generation_report/`, the batch's own `report.json`/`summary.txt`
in `OUT/generation_report/`, and `OUT/generation_report/jobset.json` (the
manifest: jobs, plates, files + sha256, gate findings). The one shared `plt/`
and the one shared `pdf/` follow the single-job rule: recreated once per batch
run, unless `--keep-old-plt-dir` / `--keep-old-pdf-dir`. The report surface is
cleared at the start of the batch run (the run's own directory plus every
member's), unless `--keep-old-report-dir` - `write_job_reports` clears each
member's directory as it writes them, and never the batch's own (which is
cleared at the start, so the per-job failure reports survive to be read). The run's summary line
reads `Generated jobset '<name>': N PLT file(s), M PDF(s) … (reports: …)`.
Failures: `JobSetError` (the gate — every member's conflict listed at once),
`JobPreparationError` with the member in the stage tag
(`resolve[seer_2963]`), plus the single-job `LabelRenderError` /
`LayoutFitError` paths; all exit non-zero after writing the failure report.
Contract + design rationale: [`../../docs/plans/jobset.md`](../../../docs/plans/jobset.md).

### `watch --watch-dir <dir>`
Hot-folder daemon. Flags: `--watch-dir` (required), `--output-dir` (default
`./optimized`), `--log-dir` (default `./logs`), `--processed-dir` (archive
originals; without it originals are **deleted**), `--fast-mode`,
`--debug-save-files` (before/after PLTs + PNG plots under `<log-dir>/debug/`;
only with an explicit `--log-dir`), `--debounce-seconds` (default 2.0).
Behavioural invariants:
- Files are processed only after `debounce_seconds` of quiescence **and** after
  the OS file lock is released (`_is_file_locked` probe).
- Outputs are staged in `<output-dir>/.incomplete/` and moved into place with
  `os.replace` (fallback `shutil.move`) — consumers never see partial files.
- Output names come from the **sanitized** input stem
  (`core/filenames.sanitize_filename_component`: ASCII letters/digits/underscores
  only — international characters transliterate, punctuation collapses to one
  underscore) plus the 39-character controller cap; the sanitization is logged at
  INFO when it changes the name. The `--processed-dir` archive keeps the original
  file's own name (it is the user's input, not output we prepare).
- On failure, the input is copied to the output dir as `<sanitized-stem>_unprocessed.plt`
  and removed from the watch dir; the job is logged with `status=failed`.
- `setup_parser()` is the single source of truth for watch flags (shared by the
  `main.py` router and `python -m plt_optimizer.cli.watch`); the tray app calls
  `run_watcher_from_config()` instead of the CLI layer.

### Python 3.8 / Windows 7 import constraint
Per section 5, Windows 7 support is **CLI-only**: the pre-built
`Ploptimizer.exe` installer and the system tray GUI are Windows 10+ only
(dropped for Win7). On Windows 7 the supported workflow is the headless
`watch`/`optimize` CLI on Python 3.8 without matplotlib (not installable on
3.8). Therefore `watch` (and the tray's watcher path) must remain importable
and runnable on Python 3.8 without matplotlib. The `generate` pipeline and its
modules (`plt_optimizer/generate/*`, which import numpy/matplotlib/vpype text
rendering) require Python 3.9+. Keep heavy generation imports out of any code
path the watch/optimize commands execute at startup:
- `main.py` builds all three subparsers at startup, so
  `plt_optimizer/cli/generate.py` stays import-light at module scope: pure
  Python imports (`schema`, `resolution`, `substitution`) are top-level, while
  the matplotlib-transitive ones (`layout`, `label_renderer`, `vectorize`) are
  imported lazily inside `run()`. Tests monkeypatch
  `plt_optimizer.generate.vectorize.export_per_cutter_plts` (the source module),
  not the CLI module attribute.
- Verify with a matplotlib import-blocker that `import main` and
  `plt-optimizer watch --help` succeed without matplotlib before changing CLI
  import structure.
