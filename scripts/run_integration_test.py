#!/usr/bin/env python3
"""End-to-End Integration Test Runner.

This script executes the full pipeline from YAML ingestion to PLT export,
with intermediate state dumps for verification. Validates:

- Hierarchical resolution and inheritance cascade
- Cutter compensation and 3x tolerance logic
- Bin packing and multi-plate allocation
- Vectorization and PLT export
- The ``generate`` pipeline's report surface (``generation_report/report.json``
  + ``summary.txt``), written on success **and** on failure like the CLI
- **Jobsets** (auto-detected by the ``jobset`` root element): a batch of job
  files packed onto shared plates, with the per-job reports, the
  ``generation_report/jobset.json`` manifest and the batch ``report.json``
  the ``generate`` CLI's batch mode writes

Run with: python scripts/run_integration_test.py
Or target a specific spec / every spec in a directory:
    python scripts/run_integration_test.py tests_deps/complex_test_job.yaml
    python scripts/run_integration_test.py tests_deps

A jobset YAML (or a directory of them) runs the same pipeline in batch mode -
the root ``jobset`` element is auto-detected, so no flag is required:

    python scripts/run_integration_test.py "examples/job_specs/job_sets/jobset example.yaml"
    python scripts/run_integration_test.py examples/job_specs/job_sets

(``examples/job_specs/job_sets`` is the demo batch directory - pass it as a
path to run every set in it.)

``--keep-old-plt-dir``, ``--keep-old-pdf-dir`` and ``--keep-old-report-dir``
(also accepted by ``plt-optimizer generate``) keep the sheets, proofs and
reports already in the output director(ies). Without them the ``plt/``, ``pdf/``
and ``generation_report/`` directories are removed and recreated for the run, so
each holds exactly this run's output; a run that writes no PDFs (``--no-plots``)
leaves the existing ``pdf/`` untouched.

Every run also appends one row to a timing CSV
(``test_output/integration_test/timing.csv``, gitignored): when it started, when
it ended, how long it took, and the seconds each pipeline stage reported - the
record of which jobs are slow, ranked by the follow-up profiling pass. History
accumulates across sweeps under a per-sweep ``run_id``; ``--timing-csv PATH``
relocates the file, ``--fresh-timing-csv`` drops the history and
``--no-timing-csv`` turns capture off.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # import-time cost stays zero; annotations only
    from plt_optimizer.generate.jobset import JobSetPlan

# Repo root (one level above scripts/) so the pipeline imports and every
# repo-root-relative default (tests_deps/, tools.json, job-config.json,
# test_output/) work regardless of the current working directory.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # allow running as a plain script
    sys.path.insert(0, str(REPO_ROOT))

# Where a batch run is pointed when no path is given, mirroring how the
# no-arg job-spec run falls back to ``tests_deps/test123_spec.yaml``.
DEFAULT_JOBSET_DIR = REPO_ROOT / "examples" / "job_specs" / "job_sets"

# Setup logging for visibility
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Opt-in switch for the color-coded *_default.pdf diagnostic plots (rapid
# travel visualization) in Phase 4. Off by default: the simple-outline
# previews written by the export step are the standard artifacts, and the
# color plots are slow to render. Flip to True (or export_per_cutter_plts'
# default_plots= kwarg / the CLI's --default-plots flag) to produce them.
GENERATE_DEFAULT_PLOTS = True

# Master switch for EVERY PDF the run writes, turned off by ``--no-plots``:
# the export's simple-outline previews (its ``plots=`` kwarg) and Phase 4's
# color-coded ``*_default.pdf`` diagnostics. They are standard artifacts, so it
# stays on; skipping them lets a headless sweep - or a machine where the
# matplotlib PDF backend aborts the process - still run the toolpaths, the
# coordinate validation and every report.
WRITE_PLOTS = True

# Master switch for the PLT-directory wipe, turned off by
# ``--keep-old-plt-dir``. On (the default) every run removes ``<output>/plt``
# before writing its sheets, so the directory holds exactly that run's output
# and a superseded sheet cannot be picked up at the plotter. Off keeps the
# historical merge behavior: same-named files are overwritten, the rest of the
# directory survives.
KEEP_OLD_PLT_DIR = False

# The same switch for the PDF proofs, turned off by ``--keep-old-pdf-dir``: a
# run's ``pdf/`` is its own set. A run with ``--no-plots`` writes no PDFs and
# leaves the existing proofs untouched.
KEEP_OLD_PDF_DIR = False

# The same switch for the report surface (``report.json``, ``summary.txt``,
# ``jobset.json`` and the per-job reports), turned off by
# ``--keep-old-report-dir``. On (the default) the report directories are cleared
# at the start of a run, so they are that run's report - including the failure
# report of a run that blew up - and the report of a job that has since been
# renamed is never read as the current one.
KEEP_OLD_REPORT_DIR = False

# Import pipeline components
from plt_optimizer.core.units import units_to_inches
from plt_optimizer.generate.generation_report import (
    ReportCapture,
    build_report,
    format_summary,
    report_dir_for,
    utc_now_iso,
    write_report,
)
from plt_optimizer.generate.job_config import JobConfig, load_job_config
from plt_optimizer.generate.label_renderer import measure_line_vertical_extents
from plt_optimizer.generate.layout_report import format_layout_report
from plt_optimizer.generate.output_dirs import reset_report_dir
from plt_optimizer.generate.packing.layout import PackedPlate, generate_layout
from plt_optimizer.generate.resolution import (
    ResolvedLabel,
    memoize_extents_probe,
    resolve_job_spec,
)
from plt_optimizer.generate.schema import (
    DEFAULT_LAYOUT_MODE,
    JobSpec,
    LayoutMode,
    PlateSpec,
    parse_yaml,
)
from plt_optimizer.generate.substitution import expand_job_spec
from plt_optimizer.generate.usage_stats import build_usage_stats
from plt_optimizer.generate.vectorize import (
    PerCutterExport,
    export_per_cutter_plts,
    write_default_plots,
)
from plt_optimizer.utils.logging import TextLogger
from plt_optimizer.utils.stage_timing import StageTimings, stage_timer


def load_tool_inventory(inventory_path: Path) -> tuple[list[float], float | None]:
    """Load available cutter diameters from tools.json.

    Args:
        inventory_path: Path to tools.json.

    Returns:
        Tuple of (available cutter diameters in inches, requested
        boundary/hole cutter size in inches or ``None`` when the key is
        absent).

    Raises:
        FileNotFoundError: If inventory_path does not exist.
        json.JSONDecodeError: If JSON is malformed.
    """
    with open(inventory_path) as f:
        data = json.load(f)
    inventory = data.get("available_cutters", [])
    boundary_hole_cutter = data.get("boundary_hole_cutter_size")
    logger.info(f"Loaded cutter inventory: {inventory}")
    logger.info(f"Loaded boundary/hole cutter size: {boundary_hole_cutter}")
    return inventory, boundary_hole_cutter


def print_separator(title: str) -> None:
    """Print a formatted section separator."""
    print("\n" + "=" * 80)
    print(f"  {title}")
    print("=" * 80 + "\n")


def _resolve_output_dir(job_yaml: Path, spec_override: Path | None) -> Path:
    """Resolve the absolute output directory for a run.

    Every artifact of a run (``plt/``, ``pdf/`` and the
    ``generation_report/`` directory) lives under this directory, so both
    the success path and the failure path derive it the same way. With a
    spec override the run is namespaced by the spec's stem
    (``test_output/integration_test/<spec-stem>/``); the default spec keeps
    the historical ``test_output/integration_test/``.

    Args:
        job_yaml: The job spec this run is processing.
        spec_override: The spec path the user passed (``None`` = the
            built-in default spec).

    Returns:
        The absolute output directory.
    """
    if spec_override is None:
        return REPO_ROOT / "test_output" / "integration_test"
    return REPO_ROOT / "test_output" / "integration_test" / job_yaml.stem


def _display_path(path: Path) -> str:
    """Render an artifact path for the console.

    Repo-relative paths read better in the run log, so they are shortened;
    a path outside the repo (an explicit output directory, a scratch tree)
    has no meaningful relative form and is printed absolute.

    Args:
        path: The artifact path to render.

    Returns:
        The path as a string, relative to the repo root when it is inside.
    """
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _report_tools(
    inventory: list[float],
    boundary_hole_cutter: float | None,
    job_config: JobConfig | None,
) -> dict[str, object]:
    """Describe the cutter inventory for the report's ``job.tools`` section.

    Mirrors the mapping the ``generate`` CLI builds, so a report reader
    cannot tell an integration run from a CLI run by shape.

    Args:
        inventory: Available cutter diameters (inches).
        boundary_hole_cutter: Requested boundary/hole cutter size, or
            ``None`` when unset.
        job_config: Loaded shop defaults, or ``None``.

    Returns:
        A JSON-ready mapping.
    """
    defaults = job_config.defaults if job_config is not None else None
    return {
        "available_cutters": list(inventory),
        "boundary_hole_cutter_size": boundary_hole_cutter,
        "cutter_buffer_text": defaults.cutter_buffer_text if defaults is not None else None,
        "cutter_buffer_routing": defaults.cutter_buffer_routing if defaults is not None else None,
    }


def _report_options() -> dict[str, object]:
    """Describe this run's switches for the report's ``job.options`` section.

    Returns:
        A JSON-ready mapping, carrying a ``source`` marker so a reader can
        tell an integration run from a ``generate`` CLI run. ``plots`` and
        ``no_plots`` are the mirror pair the CLI reports (``no_plots`` is
        always present, like the CLI's document), and they follow
        :data:`WRITE_PLOTS` - the ``--no-plots`` switch - so a PDF-less run
        never reports the plots it skipped.
    """
    return {
        "source": "scripts/run_integration_test.py",
        "optimize": True,
        "plots": WRITE_PLOTS,
        "no_plots": not WRITE_PLOTS,
        "keep_old_plt_dir": KEEP_OLD_PLT_DIR,
        "keep_old_pdf_dir": KEEP_OLD_PDF_DIR,
        "keep_old_report_dir": KEEP_OLD_REPORT_DIR,
        "default_plots": GENERATE_DEFAULT_PLOTS,
        "fast_mode": False,
    }


def _job_identity(job: JobSpec | None, job_yaml: Path) -> tuple[str, str, int]:
    """Extract the report's job identity, tolerating a pre-parse failure.

    Args:
        job: The parsed job spec, or ``None`` when the run failed before
            parsing finished (the spec stem is then the identity).
        job_yaml: The job spec path being processed.

    Returns:
        Tuple of (name, filesystem-safe job_id, declared plate count).
    """
    from plt_optimizer.cli.generate import _sanitize_job_id

    if job is None:
        name = job_yaml.stem
        return name, _sanitize_job_id(name), 0
    plate_count = len(job.plates) if job.plates is not None else 0
    return job.name, _sanitize_job_id(job.name), plate_count


# ============================================================================
# PER-RUN TIMING CSV
# ============================================================================
#
# Every run - each file of a directory sweep and each single-file run - appends
# one row to a timing CSV: when it started, when it ended, how long it took, and
# the per-stage seconds its own ``report.json`` recorded. The file is the record
# of which jobs are slow (docs/TODO.md), so a later profiling pass can rank them
# without reading a hundred reports by hand. The schema follows the convention of
# ``scripts/profile_generate.py``: a fixed set of base columns plus one
# ``stage_<name>_s`` column per pipeline stage, a per-sweep ``run_id``/``run_ts``
# pair, and history appended across sweeps.

_TIMING_ERROR_MAX_CHARS = 300
"""Length the report's failure message is truncated to in the ``error`` column."""

INTERRUPTED_NOTE = "INTERRUPTED: the run never finished (stopped by a signal)"
"""The ``error`` cell of a row recorded for a run that never returned.

Written so the cell reads as an interruption rather than a pipeline failure that
reported nothing, and so a reader filtering on ``status`` can tell the two apart.
"""

_TIMING_BASE_COLUMNS: tuple[str, ...] = (
    "run_id",
    "run_ts",
    "index",
    "spec",
    "name",
    "kind",
    "status",
    "exit_code",
    "started_at",
    "finished_at",
    "duration_s",
    "job_duration_s",
    "overhead_s",
    "plates",
    "labels",
    "error",
    "output_dir",
)
"""The CSV's fixed leading columns, in order; ``stage_*`` columns follow."""

_TIMING_HISTORY_MARKERS = frozenset({"run_id", "duration_s"})
"""Columns an existing CSV must carry for its rows to be read as our history.

``profiling/summary.csv`` is keyed by ``run_id`` too and is a TRACKED file, so
``run_id`` alone would let a mistyped ``--timing-csv`` rewrite it into this
schema; requiring ``duration_s`` too names this file's own shape.
"""

_DEFAULT_SPEC_PATH = REPO_ROOT / "tests_deps" / "test123_spec.yaml"
"""The spec a no-argument run executes, named by that run's timing row."""


def _default_timing_csv_path() -> Path:
    """Return the timing CSV's default path, inside the harness output root.

    Derived from :func:`_resolve_output_dir` with no spec override - the root
    the harness writes ``test_output/integration_test/`` reports to, gitignored
    with the rest of ``test_output/`` - so a caller that redirects the output
    root (the test suite's per-run sandbox) redirects the CSV with it.

    Returns:
        The absolute default path of the timing CSV.
    """
    return _resolve_output_dir(_DEFAULT_SPEC_PATH, None) / "timing.csv"


def _timing_display_path(path: Path | None) -> str:
    """Render a path for the CSV, repo-relative when it is inside the repo.

    Args:
        path: The path to render (``None`` renders as an empty cell).

    Returns:
        The path as a repo-relative string, else as given.
    """
    if path is None:
        return ""
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _timing_seconds(value: Any) -> str:
    """Format one seconds value for the CSV.

    Args:
        value: The measured seconds, or ``None``/a non-number when the run
            recorded nothing (an early failure writes no report).

    Returns:
        The seconds with millisecond precision, or ``""`` when unavailable.
    """
    if value is None:
        return ""
    try:
        return f"{float(value):.3f}"
    except (TypeError, ValueError):
        return ""


def _block(report: dict[str, Any] | None, key: str) -> dict[str, Any]:
    """One block of a report, as a mapping, whatever the JSON says it is.

    :func:`_read_run_report` guarantees only a dict at the top level. A report
    whose ``job`` / ``summary`` / ``timings`` is a list, a number or a string - a
    hand-edited file, a truncated write, a future schema change - must cost those
    columns, not the run that finished successfully one second earlier.

    Args:
        report: The parsed report (``None`` when there is none).
        key: The top-level block to read.

    Returns:
        The block when it is a mapping, else an empty dict.
    """
    block = (report or {}).get(key)
    return block if isinstance(block, dict) else {}


def _timing_status(interrupted: bool, exit_code: int) -> str:
    """The ``status`` cell for a finished or a stopped run.

    Args:
        interrupted: The run never returned (stopped by a signal).
        exit_code: The runner's exit code, when it has one.

    Returns:
        ``INTERRUPTED`` / ``PASS`` / ``FAIL``.
    """
    if interrupted:
        return "INTERRUPTED"
    return "PASS" if exit_code == 0 else "FAIL"


def _count(value: Any) -> str:
    """A count cell that a reader can cast: JSON ``null`` becomes an empty cell.

    Args:
        value: A report count (``summary.plates``, ``summary.labels``).

    Returns:
        The value as text, or ``""`` for ``None`` - never the string ``"None"``,
        which the documented ``int(row["plates"])`` read turns into a crash.
    """
    return "" if value is None else str(value)


def _read_run_report(output_dir: Path) -> dict[str, Any] | None:
    """Read a finished run's ``report.json`` for the timing row.

    Best effort on purpose: the row must exist for every run, including one
    that failed before the report was written (or wrote an unreadable one), so
    a missing or corrupt report costs the report-derived columns, not the row.

    Args:
        output_dir: The run's output directory.

    Returns:
        The report mapping, or ``None`` when it could not be read as one.
    """
    try:
        with (report_dir_for(output_dir) / "report.json").open(encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _timing_error_text(job: dict[str, Any]) -> str:
    """Render a run's failure detail as one CSV cell.

    Args:
        job: The report's ``job`` block, whose ``error`` key carries the
            failure (a ``{type, message, stage}`` mapping on a failed run,
            absent on a successful one).

    Returns:
        ``"<type>: <message> (stage <stage>)"`` with the parts that exist,
        empty for a run that did not fail.
    """
    error = job.get("error")
    if not error:
        return ""
    if not isinstance(error, dict):
        return str(error)[:_TIMING_ERROR_MAX_CHARS]
    kind = str(error.get("type") or "")
    message = str(error.get("message") or "")
    stage = str(error.get("stage") or "")
    text = f"{kind}: {message}" if kind else message
    if stage:
        text = f"{text} (stage {stage})"
    return text[:_TIMING_ERROR_MAX_CHARS]


def _timing_kind(spec_path: Path | None, report: dict[str, Any] | None) -> str:
    """Name the pipeline a run went through: ``job`` or ``jobset``.

    The spec FILE is the authority. A run under ``--keep-old-report-dir`` can
    leave the PREVIOUS run's report in the output directory, and that report
    describes a different job - a batch report left by a jobset would mislabel a
    plain spec, and a profiler grouping by ``kind`` would read the wrong
    pipeline. The report is consulted only for the built-in default spec, which
    arrives with no path here; :func:`is_jobset_file` never raises, so a missing
    or unparsable spec classifies as a plain job.

    Args:
        spec_path: The YAML the run processed (``None`` = the built-in default).
        report: The run's report, when one was written (a batch report carries
            a ``jobset`` block).

    Returns:
        ``"jobset"`` for a batch run, else ``"job"``.
    """
    if spec_path is None:
        return "jobset" if report is not None and "jobset" in report else "job"
    from plt_optimizer.generate.jobset import is_jobset_file

    return "jobset" if is_jobset_file(spec_path) else "job"


def _report_matches_spec(report: dict[str, Any] | None, spec_path: Path | None) -> bool:
    """Say whether a ``report.json`` describes the run being recorded.

    The report is read back from the run's output directory, which can hold a
    document this run never wrote: ``--keep-old-report-dir`` keeps the previous
    run's report, and two specs whose stems collide (``job.yaml`` and
    ``job.yml``) share one output directory. Trusting such a file gives the row
    another job's name, plate count, stage times and ``job_duration_s`` - which
    drives ``overhead_s`` strongly negative - so the report is used only when it
    names the spec this run processed. A report with nothing to compare against
    (the built-in default spec, or a document predating the field) is accepted.

    Args:
        report: The report document, or ``None`` when the run wrote none.
        spec_path: The YAML this run processed (``None`` = the built-in default).

    Returns:
        ``True`` when the report may be attributed to this run.
    """
    if report is None or spec_path is None:
        return True
    documented = str((_block(report, "job").get("spec_path")) or "")
    if not documented:
        return True
    try:
        return Path(documented).resolve() == spec_path.resolve()
    except OSError:
        return False


def _timing_overhead(duration_s: float, job_duration_s: Any) -> str:
    """Format the harness's own seconds: wall time minus the pipeline's span.

    The harness bracket strictly contains the report's own ``perf_counter`` span,
    so the delta is the import/warm-up and reporting cost around the pipeline. It
    is formatted as ``""`` when the report gave no duration, and when its value is
    not a number - a hand-edited report must not turn a passing run into a
    traceback. Sub-millisecond rounding noise is clamped to ``0.000`` so a run
    never reports negative overhead.

    Args:
        duration_s: Wall seconds measured by the harness for this run.
        job_duration_s: The report's ``job.duration_seconds``, any type.

    Returns:
        Formatted seconds, or ``""`` when unknowable.
    """
    if job_duration_s is None:
        return ""
    try:
        delta = duration_s - float(job_duration_s)
    except (TypeError, ValueError):
        return ""
    return _timing_seconds(0.0 if abs(delta) < 0.0005 else delta)


@dataclass
class _TimingRecorder:
    """Accumulate per-run timing rows and write them to the sweep's CSV.

    History is loaded on open (unless opened fresh) and kept in memory, so
    :meth:`flush` can rewrite the whole file: the ``stage_*`` column set is the
    union over every recorded run, which the sweep cannot know up front. Rows
    are recorded and flushed one run at a time, so a sweep interrupted in the
    middle keeps every row it already measured.

    A history file this recorder cannot read is treated as empty, never as an
    error: the CSV is a telemetry sidecar, and the docs tell the shop to open it
    in a spreadsheet, which can re-save it as cp1252, add a BOM, or leave a row
    whose shape this writer never emitted.
    """

    path: Path
    """The CSV this recorder writes."""
    run_id: str
    """Short id shared by every row of this sweep."""
    run_ts: str
    """ISO 8601 timestamp of this sweep's start."""
    display: str = ""
    """The path as the operator typed it, echoed by :func:`_report_timing_csv`."""
    columns: list[str] = field(default_factory=lambda: list(_TIMING_BASE_COLUMNS))
    """Header order: base columns first, then ``stage_*`` in first-seen order."""
    rows: list[dict[str, str]] = field(default_factory=list)
    """Every row of the file: history first, then this sweep's rows."""
    history_rows: int = 0
    """Rows loaded from an existing file (excluded from the printed delta)."""
    write_error: str = ""
    """Why the last write failed (empty when the file is current)."""
    history_note: str = ""
    """Why an existing file's rows were NOT loaded (empty when they were)."""
    foreign: bool = False
    """True when the existing file is another tool's CSV, which must not be overwritten."""

    @classmethod
    def open(cls, path: Path, fresh: bool = False, display: str = "") -> _TimingRecorder:
        """Open a recorder for ``path``, loading its history unless ``fresh``.

        Args:
            path: The CSV to write (parent directories are created on flush).
            fresh: Drop any existing rows and rewrite the file from scratch.
            display: The path as the operator typed it, for the console line.

        Returns:
            The recorder, with an unreadable history treated as empty (the
            sweep's own rows are more valuable than the old file's schema).
        """
        recorder = cls(
            path=path, display=display, run_id=uuid.uuid4().hex[:8], run_ts=utc_now_iso()
        )
        if fresh or not path.is_file():
            return recorder
        try:
            # utf-8-sig: a file re-saved by a spreadsheet on Windows arrives with a
            # BOM, which would otherwise rename the first column to "\ufeffrun_id".
            with path.open(newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle)
                header = [column for column in reader.fieldnames or () if column]
                if len(header) > 1 and not _TIMING_HISTORY_MARKERS.issubset(header):
                    # A multi-column header that is not ours means another tool's
                    # file: flush replaces the WHOLE file, so writing here would
                    # delete a tracked CSV (``--timing-csv profiling/summary.csv``,
                    # a typo). Refuse, and keep the rows for a corrected path. A
                    # one-column header is not another tool's schema but a corrupt
                    # file of our own, which the unreadable path replaces.
                    recorder.foreign = True
                    recorder.history_note = "not a timing CSV (no run_id/duration_s)"
                    return recorder
                for column in header:
                    recorder._note_column(column)
                for row in reader:
                    recorder.rows.append({key: value for key, value in row.items() if key})
                    for column in row:
                        # `if column` skips DictReader's restkey on a long row,
                        # which would otherwise add a nameless column.
                        if column:
                            recorder._note_column(column)
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            # A spreadsheet re-save is cp1252, so decoding raises ValueError - the
            # history is worth less than the sweep that is about to run.
            recorder.rows.clear()
            recorder.history_rows = 0
            recorder.columns = list(_TIMING_BASE_COLUMNS)
            recorder.history_note = f"unreadable ({type(exc).__name__})"
            return recorder
        recorder.history_rows = len(recorder.rows)
        return recorder

    @property
    def history_skipped(self) -> bool:
        """True when an existing file's rows were not loaded.

        The reason is immaterial to the run (foreign schema, unreadable, or
        ``--fresh-timing-csv``); it exists so the caller can say that the history
        a previous sweep left behind did not survive this one.
        """
        return bool(self.history_note)

    def _note_column(self, column: str) -> None:
        """Add ``column`` to the header order if this file does not have it yet.

        Args:
            column: A column name seen in history or produced by a run's stages.
        """
        if column not in self.columns:
            self.columns.append(column)

    @property
    def written(self) -> int:
        """Rows this sweep added (the count printed with the CSV path)."""
        return len(self.rows) - self.history_rows

    def record(
        self,
        *,
        index: int,
        spec_path: Path | None,
        output_dir: Path,
        exit_code: int,
        started_at: str,
        duration_s: float,
        interrupted: bool = False,
    ) -> None:
        """Append one run's row, reading back its report.

        Args:
            index: 1-based position of the run in the sweep.
            spec_path: The YAML the run processed (``None`` = the built-in
                default spec).
            output_dir: The run's output directory, whose ``report.json``
                supplies the identity, size and per-stage columns.
            exit_code: The runner's exit code (0 = PASS).
            started_at: ISO 8601 timestamp taken before the run started.
            duration_s: Wall-clock seconds the run took (``time.perf_counter``).
            interrupted: The run never returned (stopped by a signal, killed by the
                OS); it has no exit code of its own and no report of its own.
        """
        report = _read_run_report(output_dir)
        if interrupted:
            # The run never returned, so whatever report sits there is an earlier
            # run's: identity, size and stages are all this row must not claim.
            report = None
        elif not _report_matches_spec(report, spec_path):
            # Stale (a kept report directory) or shared (colliding stems): reading
            # it would attribute another job's identity, size and stages to this run.
            report = None
        job = _block(report, "job")
        summary = _block(report, "summary")
        timings = _block(report, "timings")
        job_duration_s = job.get("duration_seconds")
        row: dict[str, str] = {
            "run_id": self.run_id,
            "run_ts": self.run_ts,
            "index": str(index),
            "spec": _timing_display_path(spec_path),
            "name": str(job.get("name", "")),
            "kind": _timing_kind(spec_path, report),
            "status": _timing_status(interrupted, exit_code),
            "exit_code": str(exit_code),
            "started_at": started_at,
            "finished_at": utc_now_iso(),
            "duration_s": _timing_seconds(duration_s),
            "job_duration_s": _timing_seconds(job_duration_s),
            "overhead_s": _timing_overhead(duration_s, job_duration_s),
            "plates": _count(summary.get("plates")),
            "labels": _count(summary.get("labels")),
            "error": INTERRUPTED_NOTE if interrupted else _timing_error_text(job),
            "output_dir": _timing_display_path(output_dir),
        }
        for stage, seconds in timings.items():
            column = f"stage_{stage}_s"
            if column not in self.columns:
                self.columns.append(column)
            row[column] = _timing_seconds(seconds)
        self.rows.append(row)

    def flush(self) -> bool:
        """Write every row (history included) to the CSV, atomically.

        The file is replaced through a temporary file in the same directory, so
        a reader never sees a half-written sweep and a failed write leaves the
        previous file intact. A write that cannot happen is REPORTED, not
        raised: the CSV is telemetry beside the run, and a locked file (the shop
        has it open in a spreadsheet on the plotter PC), a read-only output
        directory or a full disk must not turn a run that passed into a crash -
        the same rule the report writers follow. The rows stay in memory and the
        next run of the sweep writes everything measured so far, so one failure
        costs at most the rows after it - and :func:`_report_timing_csv` says
        once, at the end, that the file is stale.

        Returns:
            ``True`` when the file now carries every row, ``False`` when the
            write failed (and :attr:`write_error` says why).
        """
        if self.foreign:
            # The replacement is whole-file, so writing here would delete another
            # tool's CSV. Refuse; the run keeps its rows in memory and the closing
            # line reports the path as not written.
            self.write_error = "refusing to overwrite a non-timing CSV"
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle_fd, temp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=f"{self.path.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(handle_fd, "w", newline="", encoding="utf-8") as handle:
                    writer = csv.DictWriter(
                        handle, fieldnames=self.columns, restval="", extrasaction="ignore"
                    )
                    writer.writeheader()
                    writer.writerows(self.rows)
                os.replace(temp_name, self.path)
            except BaseException:
                Path(temp_name).unlink(missing_ok=True)
                raise
        except (OSError, csv.Error, ValueError) as exc:
            # csv.Error (a field name csv refuses) and ValueError (a surrogate in a
            # cell) come out of the writer, not the file system; all three cost the
            # rows, never the run they measured.
            self.write_error = f"{type(exc).__name__}: {exc}"
            return False
        self.write_error = ""
        return True


def _open_timing_recorder(
    csv_path: Path | None, fresh: bool, display: str = ""
) -> _TimingRecorder | None:
    """Build the timing recorder, honoring ``--no-timing-csv``.

    Args:
        csv_path: Where to write, or ``None`` to record nothing.
        fresh: Rewrite the CSV instead of appending to its history.
        display: The path as typed, for the closing console line.

    Returns:
        The recorder, or ``None`` when timing capture is off.
    """
    if csv_path is None:
        return None
    return _TimingRecorder.open(csv_path, fresh=fresh, display=display)


def _report_timing_csv(timing: _TimingRecorder | None) -> None:
    """Print the timing CSV's location after a run, when rows were recorded.

    Args:
        timing: The sweep's recorder, or ``None`` when capture was off.
    """
    if timing is None or timing.written == 0:
        return
    if timing.history_note:
        # Naming the loss matters: a silent rewrite of a history the operator
        # expected to grow is how a week of profiling records disappears.
        logger.warning(f"Timing CSV history not reused ({timing.history_note}): {timing.path}")
        print(
            f"\n[WARN] Timing CSV history not reused ({timing.history_note}): "
            f"{timing.display or _timing_display_path(timing.path)}"
        )
    if timing.write_error:
        logger.warning(f"Timing CSV not written ({timing.write_error}): {timing.path}")
        print(
            f"\n[WARN] Timing CSV not written ({timing.write_error}): "
            f"{timing.display or _timing_display_path(timing.path)}"
        )
        return
    print(
        f"\n[OK] Timing CSV: {timing.display or _timing_display_path(timing.path)} "
        f"(+{timing.written} rows, run_id {timing.run_id})"
    )


# ============================================================================
# PHASE 1: TEST DATA PREPARATION
# ============================================================================
def phase_1_data_prep(
    job_yaml_override: Path | None = None,
) -> tuple[Path, Path, list[float], float | None, Path]:
    """Phase 1: Load test data and inventory.

    Args:
        job_yaml_override: Optional path to an alternative job spec YAML.
            If None, defaults to ``tests_deps/test123_spec.yaml``.

    Returns:
        Tuple of (job_yaml_path, tools_json_path, inventory,
        boundary_hole_cutter_size, job_config_path).
    """
    print_separator("PHASE 1: TEST DATA PREPARATION")

    workspace = REPO_ROOT
    job_yaml = job_yaml_override or workspace / "tests_deps" / "test123_spec.yaml"
    if not job_yaml.is_absolute():
        job_yaml = workspace / job_yaml
    tools_json = workspace / "tools.json"
    job_config_json = workspace / "job-config.json"

    if not job_yaml.exists():
        raise FileNotFoundError(f"Test job YAML not found: {job_yaml}")
    if not tools_json.exists():
        raise FileNotFoundError(f"Tools inventory not found: {tools_json}")

    inventory, boundary_hole_cutter = load_tool_inventory(tools_json)
    if job_config_json.exists():
        logger.info(f"Loaded job defaults from: {job_config_json}")
    else:
        logger.info("No job-config.json found; job spec must declare required fields.")
    logger.info(f"Loaded job spec from: {job_yaml}")
    logger.info(f"Loaded tool inventory from: {tools_json}")

    return job_yaml, tools_json, inventory, boundary_hole_cutter, job_config_json


# ============================================================================
# PHASE 2: PIPELINE EXECUTION
# ============================================================================
def phase_2_resolution_and_layout(
    job_yaml: Path,
    inventory: list[float],
    boundary_hole_cutter_size: float | None = None,
    job_config_path: Path | None = None,
    stage_timings: StageTimings | None = None,
) -> tuple[
    list[ResolvedLabel],
    list[PackedPlate],
    list[PlateSpec] | None,
    str,
    str,
    bool,
    LayoutMode,
    tuple[float, float] | None,
    tuple[float, float] | None,
    JobSpec,
    JobConfig | None,
]:
    """Phase 2: Resolution, bin packing, and verification.

    Executes:
    1. Load and parse JobSpec from YAML
    2. Resolve labels with cutter compensation
    3. Bin pack onto physical plates

    Args:
        job_yaml: Path to test job YAML.
        inventory: List of available cutter diameters.
        boundary_hole_cutter_size: Requested cutter size for label
            boundaries and drill holes (feeds the collision stroke floor;
            ``None`` uses the default).
        job_config_path: Optional path to ``job-config.json`` supplying
            top-layer defaults (and the default plate size for unbounded
            packing). ``None`` keeps the all-optional contract.
        stage_timings: Optional per-stage timing collector; the parse,
            resolve and reporting-layout stages are recorded into it so
            Phase 5's report carries them.

    Returns:
        Tuple of (resolved_labels, packed_plates, provided_plates, job_id,
        name, allow_rotation, layout, default_plate_size,
        default_plate_clearance, job, job_config).
    """
    print_separator("PHASE 2: PIPELINE EXECUTION")

    job_config: JobConfig | None = load_job_config(job_config_path)
    default_plate_size: tuple[float, float] | None = None
    if job_config is not None:
        defaults = job_config.defaults
        if defaults.plate_width is not None and defaults.plate_height is not None:
            default_plate_size = (defaults.plate_width, defaults.plate_height)

    # =========================================================================
    # Step 1: Parse JobSpec
    # =========================================================================
    logger.info("Step 1: Parsing JobSpec from YAML...")
    with stage_timer("parse", logger, timings=stage_timings):
        job = expand_job_spec(parse_yaml(job_yaml, job_config_path=job_config_path), job_yaml)
    logger.info(f"Parsed job: {job.name}")
    logger.info(f"Job-level text_height: {job.text_height}")
    logger.info(f"Job-level margin: {job.margin}")

    # Job-level edge clearances (job spec or job-config.json injection)
    # also shift the unbounded auto-allocated bins.
    from plt_optimizer.cli.generate import _default_plate_clearance

    default_plate_clearance = _default_plate_clearance(job)

    # =========================================================================
    # Step 2: Resolve labels with cutter compensation
    # =========================================================================
    logger.info("Step 2: Resolving labels with cutter compensation...")
    with stage_timer("resolve", logger, timings=stage_timings):
        resolved_labels = resolve_job_spec(
            job,
            available_cutters=inventory,
            boundary_hole_cutter_size=boundary_hole_cutter_size,
            extents_probe=memoize_extents_probe(measure_line_vertical_extents),
            # A relative `toolpath` path (and any spec-relative reference) is
            # resolved against the spec file's own directory, like `generate`.
            spec_dir=job_yaml.parent,
        )

    print("\n--- RESOLUTION RESULTS ---\n")
    for label in resolved_labels:
        print(f"Label ID: {label.id}")
        print(f"  Count: {label.count}")
        print(f'  Dimensions: {label.width}" x {label.height}"')
        print(f'  Margin: {label.margin}"')
        print(f"  Content lines: {len(label.content)}")

        for i, line in enumerate(label.content):
            print(f"    Line {i}: '{line.text}'")
            print(f'      Nominal height: {line.nominal_text_height}"')
            cutter_tag = " (explicit)" if line.cutter_size is not None else ""
            print(f'      Cutter diameter: {line.cutter_diameter}"{cutter_tag}')
            print(f'      Toolpath height: {line.toolpath_text_height}"')
        print()

    # =========================================================================
    # Step 3: Bin packing
    # =========================================================================
    logger.info("Step 3: Running bin packing (layout generation)...")
    with stage_timer("layout", logger, timings=stage_timings):
        packed_plates = generate_layout(
            resolved_labels,
            job.plates,
            allow_rotation=job.allow_rotation,
            layout=job.layout,
            default_plate_size=default_plate_size,
            default_plate_clearance=default_plate_clearance,
        )

    print("\n--- BIN PACKING RESULTS ---\n")
    print(f"Fill order: {job.layout.value}")
    print(f"Total plates generated: {len(packed_plates)}")
    for plate in packed_plates:
        print(f"\nPlate {plate.plate_id}:")
        print(f'  Dimensions: {plate.width}" x {plate.height}"')
        print(f'  Clearances: left={plate.left_clearance}", top={plate.top_clearance}"')
        print(f"  Material: {plate.material if plate.material is not None else '(unset)'}")
        print(f"  Labels packed: {len(plate.labels)}")
        for packed_label in plate.labels:
            print(f"    - {packed_label.label_id}")
            print(f"      Position: ({packed_label.x:.2f}, {packed_label.y:.2f})")
            print(f'      Size: {packed_label.width:.2f}" x {packed_label.height:.2f}"')
            print(f"      Rotated: {packed_label.rotated}")

    print_separator("VERIFICATION POINT: Plate Generation")
    print(f"Total plates generated: {len(packed_plates)}")

    # Filesystem-safe job identifier for per-cutter output naming (mirrors
    # the generate CLI's sanitization).
    from plt_optimizer.cli.generate import _sanitize_job_id

    job_id = _sanitize_job_id(job.name)

    return (
        resolved_labels,
        packed_plates,
        job.plates,
        job_id,
        job.name,
        job.allow_rotation,
        job.layout,
        default_plate_size,
        default_plate_clearance,
        job,
        job_config,
    )


# ============================================================================
# PHASE 2J: JOBSET PLAN (batch mode)
# ============================================================================


def plan_base(plan: JobSetPlan, label_id: str) -> str:
    """Return the member's own (un-namespaced) label id for a pooled label id.

    ``ResolvedLabel`` carries no base-id field: in a jobset the composite
    ``<job_key>/<label_id>`` IS the label's id, and
    :meth:`plt_optimizer.generate.jobset.JobProvenance.base_id` maps it back.
    A plain job spec id passes through unchanged.
    """
    return plan.provenance.base_id(label_id)


def phase_2j_jobset_plan(
    jobset_yaml: Path,
    inventory: list[float],
    boundary_hole_cutter_size: float | None = None,
    job_config_path: Path | None = None,
    stage_timings: StageTimings | None = None,
) -> JobSetPlan:
    """Phase 2 (batch mode): parse the set, run the cross-job gate, prepare members.

    Mirrors the ``generate`` CLI's batch plan stage with the harness's
    prints: one :func:`plt_optimizer.generate.jobset.build_jobset_plan` call,
    which resolves the entries, runs the cross-job gate, and prepares every
    member through the single-job preparation path
    (:func:`plt_optimizer.generate.job_prep.prepare_job`) - per-job
    cutter-driven compression, per-job geometry and per-job plate pinning are
    all preserved. The plan is the same object the CLI hands the export, so
    this run exercises the production batch path, not a copy of it.

    Args:
        jobset_yaml: Path to the jobset YAML.
        inventory: Cutter diameters from ``tools.json``.
        boundary_hole_cutter_size: Requested boundary/hole cutter size.
        job_config_path: ``job-config.json`` supplying the top-layer defaults.
        stage_timings: Per-stage timing collector; the plan stage is recorded
            into it so Phase 5J's report carries it.

    Returns:
        The :class:`plt_optimizer.generate.jobset.JobSetPlan`.

    Raises:
        plt_optimizer.generate.jobset.JobSetError: gate failure, a duplicate
            ``job_key``, plate overflow, a missing member file, ...
    """
    from plt_optimizer.generate.jobset import (
        build_jobset_plan,
        jobset_id_of,
        parse_jobset_yaml,
    )

    print_separator("PHASE 2J: JOBSET PLAN (CROSS-JOB GATE + PER-JOB PREPARATION)")

    set_spec = parse_jobset_yaml(jobset_yaml)
    print(f"Jobset id:     {jobset_id_of(set_spec, jobset_yaml)}")
    print(f"Members ({len(set_spec.jobs)}):")
    for index, entry in enumerate(set_spec.jobs, start=1):
        print(f"  {index}. {entry.job}")

    job_config = load_job_config(job_config_path)
    with stage_timer("resolve", logger, timings=stage_timings):
        plan = build_jobset_plan(
            jobset_yaml,
            job_config=job_config,
            job_config_path=job_config_path,
            inventory=inventory,
            boundary_hole_cutter=boundary_hole_cutter_size,
            stage_timings=stage_timings,
        )

    print("\n--- CROSS-JOB GATE ---\n")
    if plan.warnings:
        for warning in plan.warnings:
            print(f"  ! {warning}")
        print("  (Warnings only - the members are allowed to share plates.)")
    else:
        print("  Clean: no plate-level overrides and no material collisions.")

    print("\n--- PER-JOB PREPARATION ---\n")
    for index, context in enumerate(plan.contexts, start=1):
        print(f"Job {index}: key={context.job_key}  job_id={context.record.job_id}")
        print(f"  Plates declared: {context.plate_count}   Labels: {len(context.resolved_labels)}")
        pinned = sorted({label.plate_id for label in context.resolved_labels if label.plate_id})
        for plate in context.plates or []:
            pad = "  (pinned)" if plate.id in pinned else ""
            material = plate.material if plate.material is not None else "(unset)"
            print(f'    Plate {plate.id}: {plate.width}" x {plate.height}"{pad}  {material}')
        for resolved in context.resolved_labels:
            base = plan_base(plan, resolved.id)
            print(
                f"    Label {base} (id {resolved.id}): "
                f'{resolved.width:.2f}" x {resolved.height:.2f}"  copies={resolved.count}'
            )
        print()

    print("--- MERGED PLATE POOL ---\n")
    print(f"Fill order: {plan.layout.value}   Allow rotation: {plan.allow_rotation}")
    print(f"Pooled (declared) plates: {len(plan.merged_plates or [])}")
    for plate in plan.merged_plates or []:
        material = plate.material if plate.material is not None else "(unset)"
        print(f'  {plate.id}: {plate.width}" x {plate.height}"  {material}')
    if not plan.merged_plates:
        print("  (No declared plates - the packer auto-allocates default sheets.)")

    return plan


def phase_2j_layout(
    plan: JobSetPlan,
    default_plate_size: tuple[float, float] | None = None,
    stage_timings: StageTimings | None = None,
) -> list[PackedPlate]:
    """Phase 2J step 2: pack the merged pool (nominal dimensions, for reporting).

    The same pre-export look Phase 2 gives a single job, over the pooled
    labels of every member - plus the one number the whole feature exists
    for: which jobs end up sharing which sheet.

    Args:
        plan: The plan from :func:`phase_2j_jobset_plan`.
        default_plate_size: Auto-allocated sheet size from ``job-config.json``.
        stage_timings: Per-stage timing collector.

    Returns:
        The packed plates of the nominal (reporting) layout.
    """
    print_separator("PHASE 2J-B: POOL BIN PACKING (ALL JOBS TOGETHER)")
    print(
        "(Nominal label dimensions, like Phase 2 - the export re-packs on "
        "rendered extents,\n so the sheet count that ships is the one Phase 3 reports.)"
    )

    with stage_timer("layout", logger, timings=stage_timings):
        packed_plates = generate_layout(
            plan.merged_labels,
            plan.merged_plates,
            allow_rotation=plan.allow_rotation,
            layout=plan.layout,
            default_plate_size=default_plate_size,
            default_plate_clearance=plan.default_plate_clearance,
        )

    print(f"Total plates generated: {len(packed_plates)}\n")
    mixed = 0
    for plate in packed_plates:
        # owners_of() is keyed by the COMPOSITE ids the pool carries, so the
        # label ids pass through unchanged (base_id() would miss every one).
        owners = plan.provenance.owners_of([label.label_id for label in plate.labels])
        mixed += len(owners) > 1
        print(
            f'Plate {plate.plate_id}: {plate.width}" x {plate.height}"  jobs: {", ".join(owners)}'
        )
        for packed_label in plate.labels:
            job_key = plan.provenance.job_of_label(plan.provenance.base_id(packed_label.label_id))
            rotated = " rotated" if packed_label.rotated else ""
            print(
                f"    - {packed_label.label_id} [{job_key}] "
                f"({packed_label.x:.2f}, {packed_label.y:.2f}) "
                f'{packed_label.width:.2f}" x {packed_label.height:.2f}"{rotated}'
            )
    print(f"\nSheets shared by more than one job: {mixed} of {len(packed_plates)}")
    return packed_plates


def phase_5j_jobset_report(
    *,
    plan: JobSetPlan,
    batch_spec: JobSpec,
    jobset_yaml: Path,
    export_result: PerCutterExport,
    inventory: list[float],
    boundary_hole_cutter: float | None,
    job_config: JobConfig | None,
    capture: ReportCapture,
    stage_timings: StageTimings,
    started_at: str,
    duration_seconds: float,
    default_pdf_paths: list[Path] | None = None,
) -> Path:
    """Phase 5 (batch mode): the per-job reports, the manifest, the batch report.

    Writes exactly what the ``generate`` CLI's batch mode writes, from the same builders:

    - ``<output>/<job_id>/generation_report/`` per member - that job's
      ``report.json`` + ``summary.txt``, measured from the files that carry
      its strokes (its own segments on a shared sheet, never the whole sheet)
    - ``<output>/generation_report/jobset.json`` - the batch manifest
    - ``<output>/generation_report/report.json`` + ``summary.txt`` - the
      batch run's own report, carrying the ``jobset`` block

    Args:
        plan: The plan from :func:`phase_2j_jobset_plan`.
        batch_spec: The set-level ``JobSpec`` the export reported against
            (the first member's spec carrying the set's identity).
        jobset_yaml: The jobset file recorded in the report.
        export_result: The batch export.
        inventory: Cutter inventory from ``tools.json``.
        boundary_hole_cutter: Requested boundary/hole cutter size.
        job_config: Loaded shop defaults.
        capture: The log capture holding the run's WARNING/ERROR records.
        stage_timings: The per-stage timing collector.
        started_at: The run's start timestamp (ISO 8601).
        duration_seconds: The run's wall-clock duration.
        default_pdf_paths: The color-coded plots Phase 4 wrote.

    Returns:
        The batch ``summary.txt`` path.
    """
    from plt_optimizer.generate.jobset_report import (
        build_jobset_block,
        job_of_placement,
        write_job_reports,
        write_manifest,
    )

    print_separator("PHASE 5J: JOBSET REPORTS (PER-JOB + BATCH)")

    report_dir = report_dir_for(export_result.output_dir)
    # Production usage accounting of the whole batch, attributed per job.
    try:
        usage: dict[str, Any] | None = build_usage_stats(
            resolved_labels=plan.merged_labels,
            packed_plates=export_result.packed_plates,
            combined_by_plate=export_result.combined_by_plate,
            plt_files=export_result.plt_paths,
            material_by_plate=export_result.material_by_plate,
            plate_tool_options=export_result.tool_options_by_plate,
            file_tool_options=export_result.file_tool_options,
            job_spec=batch_spec,
            job_config=job_config,
            job_of_label=job_of_placement(export_result, plan),
        )
    except Exception as exc:  # noqa: BLE001 - reporting must not fail a good run
        print(f"Usage accounting failed (report carries no usage block): {exc}")
        usage = None

    finished_at = utc_now_iso()
    tools = _report_tools(inventory, boundary_hole_cutter, job_config)
    options = _report_options()

    reports = write_job_reports(
        plan,
        export_result,
        output_dir=export_result.output_dir,
        job_config=job_config,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration_seconds,
        tools=tools,
        options=options,
        timings=stage_timings,
        clean_report_dir=not KEEP_OLD_REPORT_DIR,
    )
    jobset_block = build_jobset_block(
        plan, export_result, reports, output_dir=export_result.output_dir, root_usage=usage
    )
    manifest = write_manifest(
        plan, export_result, reports, output_dir=export_result.output_dir, root_usage=usage
    )

    report = build_report(
        name=plan.jobset_name,
        job_id=plan.jobset_id,
        spec_path=jobset_yaml,
        output_dir=export_result.output_dir,
        report_dir=report_dir,
        status="success",
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration_seconds,
        tools=tools,
        options=options,
        plate_count=len(export_result.packed_plates),
        resolved_labels=plan.merged_labels,
        rendered_by_id=export_result.rendered_labels,
        packed_plates=export_result.packed_plates,
        plt_files=export_result.plt_paths,
        pdf_files=export_result.pdf_paths,
        default_pdf_files=list(default_pdf_paths or []),
        proof_jpeg=export_result.proof_jpeg,
        records=capture.records,
        stage_records=capture.stage_records,
        timings=stage_timings,
        usage=usage,
        jobset=jobset_block,
    )
    json_path, summary_path = write_report(report_dir, report)

    print("\n--- JOBSET REPORT SURFACE ---\n")
    for job_key, report_path in sorted(reports.job_reports.items()):
        print(f"Job report [{job_key}]: {_display_path(report_path)}")
    print(f"Batch manifest: {_display_path(reports.manifest_path)}")
    print(f"Batch report:   {_display_path(json_path)}")
    print(f"Batch summary:  {_display_path(summary_path)}")

    # The plate map (jobset.json) is where the batch's whole point shows: a
    # sheet carrying more than one job. The block's per-job rows carry the
    # accounting each member's report was measured from.
    plates = list(manifest.get("plates", []))
    shared = [plate for plate in plates if len(plate.get("jobs", [])) > 1]
    print(f"\n--- PLATE MAP ({len(plates)} sheet(s), {len(shared)} shared) ---\n")
    for plate in plates:
        jobs = ", ".join(plate.get("jobs", []))
        material = plate.get("material") or "(unset)"
        print(
            f"  Sheet {plate.get('plate')}: {plate.get('id')}  {material}  "
            f"jobs: {jobs}  files: {len(plate.get('files', []))}"
        )

    cross_job = jobset_block.get("cross_job", {})
    print("\n--- PER-JOB TOTALS (from the shared files) ---\n")
    for row in jobset_block.get("jobs", []):
        print(
            f"  {row.get('job_key')}: distance {row.get('distance_total', 0.0):.3f} in, "
            f"time {row.get('time_total', 0.0):.1f} s, "
            f"unattributed {row.get('unattributed', 0.0):.3f} in"
        )
    print(
        f"\nCross-job: {cross_job.get('strokes_merged', 0)} stroke(s) merged on shared sheets, "
        f"{cross_job.get('distance_saved', 0.0):.3f} in of rapid travel saved"
    )
    print(f"  {cross_job.get('note', '')}")
    _print_file_rates(usage)
    gate = manifest.get("gate", {})
    if gate.get("warnings"):
        print(f"\nGate warnings recorded in the manifest: {len(gate['warnings'])}")
    print()
    print(format_summary(report))

    return summary_path


# ============================================================================
# PHASE 3: OPTIMIZATION AND VISUALIZATION
# ============================================================================
def phase_3_vectorization_and_export(
    resolved_labels: list[ResolvedLabel],
    provided_plates: list[PlateSpec] | None = None,
    output_dir: Path | None = None,
    job_id: str = "job",
    name: str = "",
    allow_rotation: bool = True,
    layout: LayoutMode = DEFAULT_LAYOUT_MODE,
    default_plate_size: tuple[float, float] | None = None,
    default_plate_clearance: tuple[float, float] | None = None,
    job_spec: JobSpec | None = None,
    job_config: JobConfig | None = None,
    available_cutters: list[float] | None = None,
    capture: ReportCapture | None = None,
    stage_timings: StageTimings | None = None,
    layer_specs: dict[str, JobSpec] | None = None,
    provenance: Any | None = None,
    plots: bool = True,
    clean_plt_dir: bool = True,
    clean_pdf_dir: bool = True,
) -> PerCutterExport:
    """Phase 3: Export per-cutter PLT files using the clean Phase 3 pipeline.

    Renders each label independently via ``render_label_to_plt`` (which uses
    the matplotlib TTF text renderer with a custom, lossless HPGL writer),
    bin-packs labels onto plates using their rendered dimensions, then
    assembles the per-label PLT content at packed positions and splits the
    assembly by CUTTER:

    - borders + holes -> one ``[<material>_][p<plate>_]<cutter>_bh_<job_id>.plt``
      per plate
    - text -> one ``[<material>_][p<plate>_]<cutter>[_<color>]_txt_<job_id>.plt``
      per plate and (cutter, stroke-color) layer; colored layers gain a
      1-letter tag, colorless jobs keep the cutter-only name. The cutter
      token is the diameter in integer thousandths of an inch, unpadded
      (``0.060`` -> ``60``). PLT names are capped at 39 characters
      including the extension (the plotter controller rejects longer
      names). The plate
      number is omitted whenever the plate's material spans a single sheet
      and the sanitized material tag is omitted for material-agnostic plates
    - the combined per-plate PLT stays in memory only (returned in
      ``combined_by_plate`` for the Phase 4 color plots)

    PLT files land in ``<output_dir>/plt/`` and simple-outline PDF
    previews in ``<output_dir>/pdf/``.

    Args:
        resolved_labels: List of fully resolved labels from the resolution step.
        provided_plates: Optional list of PlateSpec objects. If None,
            unbounded mode auto-allocates default plates sized by
        job_spec: JobSpec object from parsing (for tool_options header generation).
        job_config: JobConfig object from loading job-config.json.
            ``default_plate_size`` (matching ``export_per_cutter_plts``
            behavior), overflowing onto as many plates as needed.
        output_dir: Optional output directory. Defaults to
            ``test_output/integration_test``.
        job_id: Filesystem-safe job identifier used as the file-name prefix.
        name: Human-readable job name for plot titles (optional).
        allow_rotation: If True (the default), the bin packer may rotate
            labels 90 degrees for tighter layouts (job-level flag).
        layout: Preferential plate fill order (job-level value; a plate may
            override it via ``PlateSpec.layout``).
        default_plate_size: ``(width, height)`` override for auto-allocated
            unbounded bins (from ``job-config.json``).
        default_plate_clearance: ``(left, top)`` edge clearance applied to
            every auto-allocated unbounded bin (from ``job-config.json``).
        available_cutters: Shop cutter inventory (``tools.json``); enables the
            compression-driven cutter reduction pre-pass when provided.
        capture: Optional :class:`ReportCapture` handler attached to the
            export logger so Phase 5's report carries the pipeline's
            WARNING/ERROR records (mirrors the ``generate`` CLI).
        stage_timings: Optional per-stage timing collector forwarded to
            ``export_per_cutter_plts``; Phase 5's report publishes the
            numbers (the stage records are INFO level, so the collector is
            what makes them survive a quieter logger).
        layer_specs: Batch mode only - ``job_key -> member JobSpec``,
            forwarded to the export so every per-cutter header carries the
            options of the job that OWNS the strokes in that file (a jobset
            merges members with different ``tool_options``). ``None`` keeps
            the single-job behavior (one spec for every file).
        provenance: Batch mode only - the plan's
            :class:`plt_optimizer.generate.jobset.JobProvenance`, forwarded
            to the export so it can stamp ``jobset.json`` and the
            job-coloured plate-proof overlays. ``None`` = a single job.
        plots: Write the simple-outline PDF previews alongside the PLTs
            (``--no-plots`` turns them off; toolpaths are unaffected).
        clean_plt_dir: Remove ``<output_dir>/plt`` before writing this run's
            sheets (``--keep-old-plt-dir`` turns the wipe off).
        clean_pdf_dir: Remove ``<output_dir>/pdf`` before writing this run's
            previews (``--keep-old-pdf-dir`` turns the wipe off). A run with
            ``plots=False`` writes no PDFs and leaves the existing proofs
            untouched.

    Returns:
        The :class:`PerCutterExport` with written PLT/PDF paths and the
        in-memory combined content per plate.
    """
    print_separator("PHASE 3: VECTORIZATION AND EXPORT (PER-CUTTER)")

    workspace = REPO_ROOT
    if output_dir is None:
        output_dir = workspace / "test_output" / "integration_test"
    elif not output_dir.is_absolute():
        output_dir = workspace / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"Exporting to: {output_dir}")
    logger.info(f"DEBUG: job_spec is None: {job_spec is None}")
    logger.info(f"DEBUG: job_config is None: {job_config is None}")
    if job_spec and hasattr(job_spec, "tool_options"):
        logger.info(f"DEBUG: job_spec.tool_options: {job_spec.tool_options}")
    if job_config and hasattr(job_config, "defaults"):
        logger.info(
            f"DEBUG: job_config.defaults.tool_options exists: {hasattr(job_config.defaults, 'tool_options')}"
        )

    # A TextLogger mirrors the generate CLI's topology (console +
    # logs_generate/generate.log) so the per-layer rapid-travel reports —
    # baseline -> optimized, the routing/inter-chunk breakdown, and the
    # direction-sweep INFO line — surface in the integration run.
    # propagate=False: the script's root basicConfig handler would print
    # every record a second time.
    export_logger = TextLogger(log_file=REPO_ROOT / "logs_generate" / "generate.log")
    export_logger.logger.propagate = False
    if capture is not None:
        # The capture sits on the package logger, so every child logger in
        # the pipeline (plt_optimizer.generate.*, the optimizer's) propagates
        # its WARNING/ERROR records into it, exactly as in the CLI.
        export_logger.logger.addHandler(capture)

    export_result = export_per_cutter_plts(
        resolved_labels,
        provided_plates,
        output_dir=output_dir,
        job_id=job_id,
        name=name,
        optimize=True,
        plots=plots,
        clean_plt_dir=clean_plt_dir,
        clean_pdf_dir=clean_pdf_dir,
        allow_rotation=allow_rotation,
        layout=layout,
        default_plate_size=default_plate_size,
        default_plate_clearance=default_plate_clearance,
        job_spec=job_spec,
        job_config=job_config,
        logger=export_logger,
        available_cutters=available_cutters,
        stage_timings=stage_timings,
        layer_specs=layer_specs,
        provenance=provenance,
    )

    print("\n--- EXPORT RESULTS ---\n")
    for path in export_result.plt_paths:
        print(f"✓ Exported: {path.relative_to(workspace)}")
    for path in export_result.pdf_paths:
        print(f"✓ Plotted:  {path.relative_to(workspace)}")

    return export_result


# ============================================================================
# PHASE 3.5: COORDINATE VALIDATION
# ============================================================================
def phase_3_5_validate_coordinates(exported_paths: list[Path]) -> None:
    """Phase 3.5: Validate coordinate ranges in exported PLT files.

    PLT files should have only positive coordinates:
    - All x-coordinates must be >= 0
    - All y-coordinates must be >= 0

    Args:
        exported_paths: List of exported PLT file paths.

    Raises:
        AssertionError: If any coordinates violate constraints.
    """
    print_separator("PHASE 3.5: COORDINATE VALIDATION")

    for plt_path in exported_paths:
        logger.info(f"Validating {plt_path.name}...")
        content = plt_path.read_text()

        # Extract all coordinates from PA/PU/PD commands
        coord_pattern = r"(PA|PU|PD)([\d,\-]+)"
        x_coords = []
        y_coords = []

        for _cmd, coords_str in re.findall(coord_pattern, content):
            coords = coords_str.split(",")
            if len(coords) >= 2:
                try:
                    for i in range(0, len(coords) - 1, 2):
                        x = int(coords[i])
                        y = int(coords[i + 1])
                        x_coords.append(x)
                        y_coords.append(y)
                except (ValueError, IndexError):
                    pass

        if not x_coords or not y_coords:
            logger.warning(f"  No coordinates found in {plt_path.name}")
            continue

        min_x, max_x = min(x_coords), max(x_coords)
        min_y, max_y = min(y_coords), max(y_coords)

        # Validate constraints
        assert min_x >= 0, f"{plt_path.name}: X has negative values (min={min_x})"
        assert min_y >= 0, f"{plt_path.name}: Y has negative values (min={min_y})"

        print(f"✓ {plt_path.name}:")
        x0_in = units_to_inches(min_x)
        x1_in = units_to_inches(max_x)
        y0_in = units_to_inches(min_y)
        y1_in = units_to_inches(max_y)
        print(f"    X range: [{min_x:8d}, {max_x:8d}] ({x0_in:.3f}, {x1_in:.3f} inches)")
        print(f"    Y range: [{min_y:8d}, {max_y:8d}] ({y0_in:.3f}, {y1_in:.3f} inches)")
        print("    Coordinates valid: all X≥0, all Y≥0 ✓")


# ============================================================================
# PHASE 3.6: LAYOUT REPORT
# ============================================================================
def phase_3_6_layout_report(
    resolved_labels: list[ResolvedLabel],
    export_result: PerCutterExport,
) -> None:
    """Phase 3.6: Report per-text-line layout effects applied at render time.

    Covers the two render-time typography effects: horizontal compression
    (margin-overflow via ``max_h_compress`` plus text-hole collision
    compression, reported as the *effective* per-line scale: ``1.000``
    natural width, ``0.870`` = 13.0% compressed) and vertical line
    spacing (the effective gap below each line after the render-time
    margin clamp, with the requested value in parentheses whenever the
    clamp changed it). Both numbers come from the render cache the export
    step exposes on ``PerCutterExport.rendered_labels``.

    The lines come from the shared formatter
    :func:`plt_optimizer.generate.layout_report.format_layout_report`
    (same source the ``generate`` CLI prints), so the two surfaces can
    never diverge.

    Args:
        resolved_labels: Resolved labels from Phase 2 (content order and
            line text for the report).
        export_result: The per-cutter export carrying the render cache.
    """
    print_separator("PHASE 3.6: LAYOUT REPORT")

    rendered_by_id = export_result.rendered_labels
    if not rendered_by_id:
        print("\u2139 No rendered labels available; layout report skipped.")
        return

    for line in format_layout_report(resolved_labels, rendered_by_id, full=True):
        print(line)
    print()


# ============================================================================
# PHASE 4: VISUALIZATION (Optional)
# ============================================================================
def phase_4_visualization(export_result: PerCutterExport, name: str = "") -> list[Path]:
    """Phase 4: Generate color-coded PDF previews using the plotter.

    The simple-outline previews (one per per-cutter PLT plus one combined
    ``*_all_*.pdf`` per plate) were already written by the export step into
    ``pdf/``. This phase adds the color-coded default plots (with rapid
    travel visualization):

    - one ``<plt-stem>_default.pdf`` per per-cutter PLT file.

    The combined per-plate default plot (text + borders + holes together
    in one color-coded view) is deliberately NOT generated here -- the
    per-cutter default plots plus the simple combined ``*_all_*.pdf``
    preview already cover both views.

    These color-coded plots are strictly opt-in via the module-level
    :data:`GENERATE_DEFAULT_PLOTS` flag; by default this phase is a no-op.
    The plotting itself is shared with the export pipeline via
    :func:`write_default_plots`.

    Args:
        export_result: The per-cutter export whose PLTs and combined
            content drive the plots.
        name: Human-readable job name for plot titles (optional).

    Returns:
        The ``*_default.pdf`` paths that were written (empty when the phase
        is disabled or the plotting failed), so Phase 5's report can list
        them alongside the export's own artifacts.
    """
    print_separator("PHASE 4: VISUALIZATION (OPTIONAL)")

    if not WRITE_PLOTS:
        print("\u2139 Plots disabled by --no-plots; this run writes no PDFs.")
        return []

    if not GENERATE_DEFAULT_PLOTS:
        print(
            "ℹ Default (color-coded) plots disabled; set GENERATE_DEFAULT_PLOTS = True to enable."
        )
        return []

    try:
        pdf_paths = write_default_plots(
            export_result.output_dir,
            export_result.job_id,
            export_result,
            name=name,
            include_combined=False,
        )
        for pdf_path in pdf_paths:
            print(f"✓ Generated: {pdf_path.name}")
        return pdf_paths
    except Exception as e:
        logger.warning(f"Visualization failed (optional): {e}")
        print(f"⚠ Visualization skipped: {e}")
        return []


# ============================================================================
# PHASE 5: GENERATION REPORT
# ============================================================================
def _print_file_rates(usage: dict[str, Any] | None) -> None:
    """Print the files the time model bills off the plate/job rates.

    The audit surface of per-file billing: a content line engraved at its own
    speed is written to a file of its own, so its minutes come from that block,
    not the plate's. Each line lets the row's seconds be reproduced from the
    printed rate, which is what keeps ``usage.time`` auditable.

    Args:
        usage: The ``usage`` block of the run, if accounting produced one.
    """
    model_by_file = (usage or {}).get("time", {}).get("model_by_file") or {}
    if not model_by_file:
        return
    seconds_by_path = {
        str(row.get("path")): row.get("seconds")
        for row in (usage or {}).get("distance", {}).get("files", [])
    }
    print(f"\n--- PER-FILE RUN RATES ({len(model_by_file)} file(s) off the plate's rates) ---\n")
    for path_key in sorted(model_by_file):
        params = next(iter(model_by_file[path_key].values()))
        line = f"  {Path(path_key).name}: {params.get('cutting_velocity')} in/s"
        row_seconds = seconds_by_path.get(path_key)
        if isinstance(row_seconds, (int, float)):
            line += f" -> {row_seconds:.2f} s"
        print(line)


def phase_5_generation_report(
    job: JobSpec,
    job_yaml: Path,
    export_result: PerCutterExport,
    resolved_labels: list[ResolvedLabel],
    inventory: list[float],
    boundary_hole_cutter: float | None,
    job_config: JobConfig | None,
    capture: ReportCapture,
    stage_timings: StageTimings,
    started_at: str,
    duration_seconds: float,
    default_pdf_paths: list[Path] | None = None,
) -> Path:
    """Phase 5: Write the ``generate`` pipeline's report artifacts.

    Produces the same pair the ``generate`` CLI writes, in the same place
    (``<output_dir>/generation_report/``, a sibling of ``plt/`` and
    ``pdf/``):

    - ``report.json`` -- the machine-readable document (job metadata, the
      headline counts, per-stage timings, the written outputs with the
      packed placements, the per-label/per-line findings, and the
      ``usage`` production-accounting block)
    - ``summary.txt`` -- the human-readable digest of the same data,
      echoed to the console

    The data is gathered from the same objects the CLI uses: Phase 3's
    export ran with a :class:`ReportCapture` handler on the pipeline logger
    (the WARNING/ERROR records) and a :class:`StageTimings` collector (the
    per-stage wall clock, which the INFO-level timing records would not
    survive), and the render cache on ``PerCutterExport`` supplies the
    per-line findings.

    Args:
        job: The parsed job spec (name, plate count for the summary).
        job_yaml: The job spec path recorded in the report.
        export_result: The per-cutter export (output dir, PLT/PDF paths,
            render cache, packed plates).
        resolved_labels: Resolved labels from Phase 2.
        inventory: Cutter inventory from ``tools.json`` (``job.tools``).
        boundary_hole_cutter: Requested boundary/hole cutter size.
        job_config: Loaded shop defaults (the kerf buffers in ``job.tools``).
        capture: The log capture to read the WARNING/ERROR records from.
        stage_timings: The per-stage timing collector.
        started_at: The run's start timestamp (ISO 8601).
        duration_seconds: The run's wall-clock duration.
        default_pdf_paths: The color-coded plots Phase 4 wrote.

    Returns:
        The ``summary.txt`` path that was written.
    """
    print_separator("PHASE 5: GENERATION REPORT")

    name, job_id, plate_count = _job_identity(job, job_yaml)
    report_dir = report_dir_for(export_result.output_dir)
    # Same accounting the CLI attaches, measured from the PLT files Phase 3
    # wrote; a measurement failure never fails a run that engraved fine. The
    # spec/config pair rides along for the same reason it does on the CLI and
    # the batch path: the estimated blocks read their configuration from them
    # (the ``material_weight_per_square_inch`` cascade for ``weight``, the
    # cutter registry for ``time``), so omitting them here would report
    # "not estimated" for a job that does configure them.
    try:
        usage: dict[str, Any] | None = build_usage_stats(
            resolved_labels=resolved_labels,
            packed_plates=export_result.packed_plates,
            combined_by_plate=export_result.combined_by_plate,
            plt_files=export_result.plt_paths,
            material_by_plate=export_result.material_by_plate,
            plate_tool_options=export_result.tool_options_by_plate,
            file_tool_options=export_result.file_tool_options,
            job_spec=job,
            job_config=job_config,
        )
    except Exception as exc:  # noqa: BLE001 - reporting must not fail a good run
        print(f"\u26a0 Usage accounting failed (report carries no usage block): {exc}")
        usage = None
    _print_file_rates(usage)
    report = build_report(
        name=name,
        job_id=job_id,
        spec_path=job_yaml,
        output_dir=export_result.output_dir,
        report_dir=report_dir,
        status="success",
        started_at=started_at,
        finished_at=utc_now_iso(),
        duration_seconds=duration_seconds,
        tools=_report_tools(inventory, boundary_hole_cutter, job_config),
        options=_report_options(),
        plate_count=plate_count,
        resolved_labels=resolved_labels,
        rendered_by_id=export_result.rendered_labels,
        packed_plates=export_result.packed_plates,
        plt_files=export_result.plt_paths,
        pdf_files=export_result.pdf_paths,
        default_pdf_files=list(default_pdf_paths or []),
        proof_jpeg=export_result.proof_jpeg,
        records=capture.records,
        stage_records=capture.stage_records,
        timings=stage_timings,
        usage=usage,
    )
    json_path, summary_path = write_report(report_dir, report)

    print(f"✓ Report:   {_display_path(json_path)}")
    print(f"✓ Summary:  {_display_path(summary_path)}")
    print()
    print(format_summary(report))

    return summary_path


# ============================================================================
# MAIN EXECUTION
# ============================================================================
def _run_single_spec(spec_override: Path | None) -> int:
    """Execute the full end-to-end integration test pipeline for one spec.

    Args:
        spec_override: Optional path to an alternative job spec YAML (e.g.
            ``tests_deps/complex_test_job.yaml``). If None, defaults to
            ``tests_deps/test123_spec.yaml``.

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    # Run bookkeeping shared by BOTH report paths. Like the generate CLI, an
    # integration run leaves ``generation_report/report.json`` +
    # ``summary.txt`` behind whether it succeeded or blew up, so the reason
    # is on disk and not only in the console scrollback. The capture and the
    # timing collector are per-run: directory mode gives every spec its own.
    started_at = utc_now_iso()
    start = time.perf_counter()
    stage = "prep"
    capture = ReportCapture()
    stage_timings = StageTimings()
    job_yaml = spec_override if spec_override is not None else _DEFAULT_SPEC_PATH
    if not job_yaml.is_absolute():
        job_yaml = REPO_ROOT / job_yaml
    output_dir = _resolve_output_dir(job_yaml, spec_override)
    # Report-directory housekeeping at the top of the run, like the generate
    # CLI: the report surface is this run's, including a failure report.
    if not KEEP_OLD_REPORT_DIR:
        reset_report_dir(report_dir_for(output_dir), output_dir)
    job: JobSpec | None = None
    job_config: JobConfig | None = None
    inventory: list[float] = []
    boundary_hole_cutter: float | None = None
    resolved_labels: list[ResolvedLabel] = []
    export_result: PerCutterExport | None = None

    try:
        # Phase 1: Data Preparation
        job_yaml, tools_json, inventory, boundary_hole_cutter, job_config_json = phase_1_data_prep(
            spec_override
        )
        output_dir = _resolve_output_dir(job_yaml, spec_override)

        # Phase 2: Resolution and Layout (nominal-dimension packing for reporting)
        (
            resolved_labels,
            packed_plates,
            provided_plates,
            job_id,
            name,
            allow_rotation,
            layout,
            default_plate_size,
            default_plate_clearance,
            job,
            job_config,
        ) = phase_2_resolution_and_layout(
            job_yaml,
            inventory,
            boundary_hole_cutter,
            job_config_json,
            stage_timings=stage_timings,
        )

        # Phase 3: Per-cutter export using the clean bounds-aware pipeline.
        # The export renders labels onto per-cutter pens, assembles each
        # plate in memory, and writes plt/ + pdf/ outputs named
        # <material>_[<plate>_]{text|bh}_<cutter>_<job_id>.(plt|pdf).
        stage = "export"
        export_result = phase_3_vectorization_and_export(
            resolved_labels,
            provided_plates,
            output_dir,
            job_id,
            name,
            allow_rotation,
            layout,
            default_plate_size,
            default_plate_clearance,
            job,
            job_config,
            available_cutters=inventory,
            capture=capture,
            stage_timings=stage_timings,
            plots=WRITE_PLOTS,
            clean_plt_dir=not KEEP_OLD_PLT_DIR,
            clean_pdf_dir=not KEEP_OLD_PDF_DIR,
        )

        # Phase 3.5: Coordinate Validation (on the written per-cutter PLTs)
        stage = "validate"
        phase_3_5_validate_coordinates(export_result.plt_paths)

        # Phase 3.6: Applied layout report (render-time compression +
        # line-spacing data from the export's render cache).
        phase_3_6_layout_report(resolved_labels, export_result)

        # Phase 4: Visualization (optional)
        stage = "plots"
        default_pdf_paths = phase_4_visualization(export_result, name=name)

        # Phase 5: the generation report (report.json + summary.txt) -- the
        # same artifacts the `generate` CLI writes, from the same builder.
        stage = "report"
        phase_5_generation_report(
            job=job,
            job_yaml=job_yaml,
            export_result=export_result,
            resolved_labels=resolved_labels,
            inventory=inventory,
            boundary_hole_cutter=boundary_hole_cutter,
            job_config=job_config,
            capture=capture,
            stage_timings=stage_timings,
            started_at=started_at,
            duration_seconds=time.perf_counter() - start,
            default_pdf_paths=default_pdf_paths,
        )

        print_separator("INTEGRATION TEST COMPLETE")
        print("✓ Pipeline executed successfully")
        print()
        print("Comparison:")
        print("1. Inspect the generated artifacts under the output directory:")
        print("   - plt/: per-cutter toolpath files")
        print(
            "       [<material>_][p<plate>_]<cutter>[_<color>]_txt_<job>.plt: "
            "one file per text layer"
        )
        print(
            "       [<material>_][p<plate>_]<cutter>_bh_<job>.plt: borders + drill holes together"
        )
        print(
            "       (material tag first when set; plate number only after it, "
            "when a material spans several sheets)"
        )
        print("   - pdf/: simple-outline previews")
        print(
            "       [<material>_][p<plate>_]all_<job>.pdf: combined text + borders + holes per plate"
        )
        if GENERATE_DEFAULT_PLOTS:
            print("       *_default.pdf: color-coded toolpath with rapid travel")
        print("   - generation_report/ (the generate pipeline's report surface)")
        print("       report.json: machine-readable job report (findings, timings, outputs)")
        print("       summary.txt: human-readable digest of the same data")
        print()
        print("2. Compare the simple-outline PDFs with the reference plots:")
        print("   - Reference test: test_output/test_ref_plot.png")
        print("   - Reference borders: test_output/test_ref_borders.png")
        print()
        print("   Use only the simple_mode plots for accurate comparison.")
        print()

        return 0

    except Exception as e:
        logger.error(f"Pipeline failed: {e}", exc_info=True)
        print_separator("INTEGRATION TEST FAILED")
        print(f"✗ Error: {e}")
        _write_failure_report_for_run(
            stage=stage,
            error=e,
            job_yaml=job_yaml,
            output_dir=output_dir,
            job=job,
            job_config=job_config,
            inventory=inventory,
            boundary_hole_cutter=boundary_hole_cutter,
            resolved_labels=resolved_labels,
            export_result=export_result,
            capture=capture,
            stage_timings=stage_timings,
            started_at=started_at,
            duration_seconds=time.perf_counter() - start,
        )
        return 1
    finally:
        # Detach the capture so a directory run's next spec never inherits
        # this run's warnings (the plt_optimizer logger is reused in-process).
        capture.close()


def _write_failure_report_for_run(
    *,
    stage: str,
    error: BaseException,
    job_yaml: Path,
    output_dir: Path,
    job: JobSpec | None,
    job_config: JobConfig | None,
    inventory: list[float],
    boundary_hole_cutter: float | None,
    resolved_labels: list[ResolvedLabel],
    export_result: PerCutterExport | None,
    capture: ReportCapture,
    stage_timings: StageTimings,
    started_at: str,
    duration_seconds: float,
) -> None:
    """Write ``report.json`` + ``summary.txt`` for a run that failed.

    The failure report carries the exception type, its message and the
    pipeline phase it happened in, plus every warning logged before the
    failure and whatever the export had already written -- the same contract
    the ``generate`` CLI keeps (see
    :func:`plt_optimizer.cli.generate._write_failure_report`). Writing the
    report is best-effort: a failure here is logged, never raised, so it can
    not mask the original error.

    Args:
        stage: The phase the failure happened in.
        error: The exception that aborted the run.
        job_yaml: The job spec being processed.
        output_dir: The run's output directory.
        job: The parsed job spec (``None`` when parsing itself failed).
        job_config: Loaded shop defaults, when available.
        inventory: Cutter inventory, when loaded.
        boundary_hole_cutter: Requested boundary/hole cutter size.
        resolved_labels: Labels resolved before the failure (may be empty).
        export_result: The export, when Phase 3 had finished.
        capture: The log capture holding the warnings seen so far.
        stage_timings: The per-stage timing collector.
        started_at: The run's start timestamp (ISO 8601).
        duration_seconds: The run's wall-clock duration so far.
    """
    name, job_id, plate_count = _job_identity(job, job_yaml)
    report_dir = report_dir_for(output_dir)
    report = build_report(
        name=name,
        job_id=job_id,
        spec_path=job_yaml,
        output_dir=output_dir,
        report_dir=report_dir,
        status="failed",
        error={"type": type(error).__name__, "message": str(error), "stage": stage},
        started_at=started_at,
        finished_at=utc_now_iso(),
        duration_seconds=duration_seconds,
        tools=_report_tools(inventory, boundary_hole_cutter, job_config),
        options=_report_options(),
        plate_count=plate_count,
        resolved_labels=resolved_labels,
        rendered_by_id=export_result.rendered_labels if export_result is not None else None,
        packed_plates=export_result.packed_plates if export_result is not None else (),
        plt_files=export_result.plt_paths if export_result is not None else (),
        pdf_files=export_result.pdf_paths if export_result is not None else (),
        default_pdf_files=export_result.default_pdf_paths if export_result is not None else (),
        proof_jpeg=export_result.proof_jpeg if export_result is not None else None,
        records=capture.records,
        stage_records=capture.stage_records,
        timings=stage_timings,
    )
    try:
        json_path, summary_path = write_report(report_dir, report)
    except OSError as exc:
        logger.error(f"Could not write the failure report to {report_dir}: {exc}")
        return
    print(f"✓ Failure report: {json_path}")
    print(f"✓ Failure summary: {summary_path}")
    print()


def _collect_spec_paths(spec_dir: Path) -> list[Path]:
    """Expand a job-spec directory into the YAML files to run.

    Args:
        spec_dir: Directory containing job spec YAML files (scanned
            non-recursively).

    Returns:
        Sorted list of ``*.yaml`` / ``*.yml`` files inside the directory.

    Raises:
        FileNotFoundError: If the directory contains no YAML job specs.
    """
    spec_paths = sorted(
        path
        for path in spec_dir.iterdir()
        if path.is_file() and path.suffix.lower() in (".yaml", ".yml")
    )
    if not spec_paths:
        raise FileNotFoundError(f"No YAML job specs found in directory: {spec_dir}")
    return spec_paths


def _run_auto(spec_path: Path) -> int:
    """Run one YAML through the pipeline its root element selects.

    Jobset files (root ``jobset``) run the batch pipeline, everything else
    the single-job pipeline, so a bare path - and a mixed directory sweep -
    need no flag.

    Args:
        spec_path: The YAML file to run (job spec or jobset).

    Returns:
        The runner's exit code (0 for success).
    """
    from plt_optimizer.generate.jobset import is_jobset_file

    if is_jobset_file(spec_path):
        return _run_single_jobset(spec_path)
    return _run_single_spec(spec_path)


def _run_single_jobset(jobset_yaml: Path) -> int:
    """Execute the full end-to-end integration pipeline for one jobset.

    Batch mode mirrors the ``generate`` CLI's batch pipeline phase for phase, calling
    the same production helpers (``build_jobset_plan``,
    ``export_per_cutter_plts`` with ``layer_specs``/``provenance``,
    ``write_job_reports`` / ``write_manifest`` / ``build_jobset_block``) with
    this harness's intermediate-state prints around them. On top of the
    single-job phases it exercises, that verifies the batch contract: the
    cross-job gate, one shared pool packed across every job, the
    owner-named per-job PLT segments, the job-coloured plate-proof overlays,
    and the three report surfaces (per job, ``jobset.json``, the batch
    ``report.json``).

    Args:
        jobset_yaml: Path to the jobset YAML.

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    from plt_optimizer.cli.generate import _default_plate_size
    from plt_optimizer.generate.jobset import JobSetError

    started_at = utc_now_iso()
    start = time.perf_counter()
    stage = "prep"
    capture = ReportCapture()
    stage_timings = StageTimings()
    if not jobset_yaml.is_absolute():
        jobset_yaml = REPO_ROOT / jobset_yaml
    output_dir = _resolve_output_dir(jobset_yaml, jobset_yaml)
    # Report-directory housekeeping at the top of the batch run (the members'
    # own report directories are cleared in write_job_reports).
    if not KEEP_OLD_REPORT_DIR:
        reset_report_dir(report_dir_for(output_dir), output_dir)
    job_config: JobConfig | None = None
    batch_spec: JobSpec | None = None
    plan: JobSetPlan | None = None
    inventory: list[float] = []
    boundary_hole_cutter: float | None = None
    export_result: PerCutterExport | None = None

    try:
        # Phase 1: files + cutter inventory (the same prep a single job runs).
        jobset_yaml, _tools_json, inventory, boundary_hole_cutter, job_config_json = (
            phase_1_data_prep(jobset_yaml)
        )
        output_dir = _resolve_output_dir(jobset_yaml, jobset_yaml)

        # Phase 2J: parse the set, run the gate, prepare every member.
        stage = "resolve"
        plan = phase_2j_jobset_plan(
            jobset_yaml,
            inventory,
            boundary_hole_cutter,
            job_config_json,
            stage_timings=stage_timings,
        )
        job_config = load_job_config(job_config_json)
        default_plate_size = _default_plate_size(job_config)

        # Phase 2J-B: pack the merged pool (reporting view, per-plate jobs).
        stage = "layout"
        phase_2j_layout(plan, default_plate_size=default_plate_size, stage_timings=stage_timings)

        # The batch-level JobSpec the export reads its pool-wide settings
        # from - the first member's spec carrying the SET's identity, plate
        # pool and label pool (exactly what the CLI builds). Members' own
        # specs reach the per-file headers through ``layer_specs``.
        batch_spec = plan.contexts[0].spec.model_copy(
            update={
                "name": plan.jobset_name,
                "plates": plan.merged_plates,
                "labels": plan.merged_labels,
            }
        )

        # Phase 3: the one batch export over the pooled labels/plates.
        stage = "export"
        export_result = phase_3_vectorization_and_export(
            plan.merged_labels,
            plan.merged_plates,
            output_dir,
            plan.jobset_id,
            plan.jobset_name,
            plan.allow_rotation,
            plan.layout,
            default_plate_size,
            plan.default_plate_clearance,
            batch_spec,
            job_config,
            available_cutters=inventory,
            capture=capture,
            stage_timings=stage_timings,
            layer_specs={context.job_key: context.spec for context in plan.contexts},
            provenance=plan.provenance,
            plots=WRITE_PLOTS,
            clean_plt_dir=not KEEP_OLD_PLT_DIR,
            clean_pdf_dir=not KEEP_OLD_PDF_DIR,
        )

        # Phase 3.5/3.6: coordinate validation and the applied layout report
        # run over every file the batch wrote, shared sheets included.
        stage = "validate"
        phase_3_5_validate_coordinates(export_result.plt_paths)
        phase_3_6_layout_report(plan.merged_labels, export_result)

        # Phase 4: Visualization (optional)
        stage = "plots"
        default_pdf_paths = phase_4_visualization(export_result, name=plan.jobset_name)

        # Phase 5J: per-job reports + the batch manifest + the batch report.
        stage = "report"
        phase_5j_jobset_report(
            plan=plan,
            batch_spec=batch_spec,
            jobset_yaml=jobset_yaml,
            export_result=export_result,
            inventory=inventory,
            boundary_hole_cutter=boundary_hole_cutter,
            job_config=job_config,
            capture=capture,
            stage_timings=stage_timings,
            started_at=started_at,
            duration_seconds=time.perf_counter() - start,
            default_pdf_paths=default_pdf_paths,
        )

        print_separator("INTEGRATION TEST COMPLETE (JOBSET)")
        print("Batch pipeline executed successfully")
        print()
        print("Comparison:")
        print("1. Inspect the generated artifacts under the output directory:")
        print("   - plt/: per-cutter toolpath files, one SEGMENT per job that owns strokes")
        print(
            "       [<material>_][p<plate>_]<cutter>[_<color>]_txt_<job_id>.plt: "
            "that job's text on that cutter"
        )
        print("       [<material>_][p<plate>_]<cutter>_bh_<job_id>.plt: that job's borders + holes")
        print("   - pdf/: simple-outline previews; [<...>_]all_<jobset_id>.pdf shows every job")
        print("       on the sheet, one colour per job, with a name-per-job key box")
        print("   - <job_id>/generation_report/: the per-job report + summary")
        print("   - generation_report/: report.json (with the jobset block) + jobset.json")
        print()
        print("2. Check that every shared sheet is a single file per cutter per job, that the")
        print("   per-job reports charge only that job's strokes, and that the batch report's")
        print("   plate total is no larger than the largest single-job run would have needed.")
        print()

        return 0

    except JobSetError as e:
        # The gate refusing the batch is the most informative outcome a
        # jobset run can have; print it in full (every rule that fired) and
        # still leave the failure report on disk.
        logger.error(f"Jobset gate/parsing refused the batch: {e}", exc_info=True)
        print_separator("INTEGRATION TEST FAILED (JOBSET GATE)")
        print(f"Error: {e}")
        _write_failure_report_for_run(
            stage=stage,
            error=e,
            job_yaml=jobset_yaml,
            output_dir=output_dir,
            job=batch_spec,
            job_config=job_config,
            inventory=inventory,
            boundary_hole_cutter=boundary_hole_cutter,
            resolved_labels=plan.merged_labels if plan is not None else [],
            export_result=export_result,
            capture=capture,
            stage_timings=stage_timings,
            started_at=started_at,
            duration_seconds=time.perf_counter() - start,
        )
        return 1
    except Exception as e:
        logger.error(f"Batch pipeline failed: {e}", exc_info=True)
        print_separator("INTEGRATION TEST FAILED (JOBSET)")
        print(f"Error: {e}")
        _write_failure_report_for_run(
            stage=stage,
            error=e,
            job_yaml=jobset_yaml,
            output_dir=output_dir,
            job=batch_spec,
            job_config=job_config,
            inventory=inventory,
            boundary_hole_cutter=boundary_hole_cutter,
            resolved_labels=plan.merged_labels if plan is not None else [],
            export_result=export_result,
            capture=capture,
            stage_timings=stage_timings,
            started_at=started_at,
            duration_seconds=time.perf_counter() - start,
        )
        return 1
    finally:
        # Detach the capture so a directory run's next set never inherits
        # this run's warnings (the plt_optimizer logger is reused in-process).
        capture.close()


def _run_single_path(spec_path: Path | None, timing: _TimingRecorder | None) -> int:
    """Run the one spec/jobset of single-path mode, recording its timing row.

    Args:
        spec_path: The YAML to run (``None`` = the built-in default spec).
        timing: The recorder for the timing CSV, or ``None`` when capture is
            off.

    Returns:
        Exit code of the run.
    """
    started_at = utc_now_iso()
    start = time.perf_counter()
    exit_code = 1
    try:
        exit_code = _run_auto(spec_path) if spec_path is not None else _run_single_spec(None)
    except BaseException:
        if timing is not None:
            # A single-spec invocation stopped mid-run still costs its row: this is
            # the run the operator stopped on purpose, which is a profiling signal.
            _record_timing_row(timing, 1, spec_path, exit_code, started_at, start, interrupted=True)
            timing.flush()
        raise
    if timing is not None:
        _record_timing_row(timing, 1, spec_path, exit_code, started_at, start)
        timing.flush()
    return exit_code


def _record_timing_row(
    timing: _TimingRecorder,
    index: int,
    spec_path: Path | None,
    exit_code: int,
    started_at: str,
    start: float,
    *,
    interrupted: bool = False,
) -> None:
    """Record one run's row, reading back its report and measuring the wall clock.

    Args:
        timing: The sweep's recorder.
        index: 1-based position of the run in the sweep.
        spec_path: The YAML the run processed (``None`` = the built-in default).
        exit_code: The runner's exit code (0 = PASS).
        started_at: ISO timestamp taken before the run started.
        start: The :func:`time.perf_counter` value taken at the same moment.
        interrupted: The run never returned (a signal, an out-of-memory kill); its
            report is not this run's work, so none of it is read back.
    """
    # The row names the spec that RAN: a no-argument run has no path from the
    # command line, and a blank ``spec`` cell groups those rows under "" in every
    # consumer that keys by spec. Its output root stays the shared tree (no
    # per-spec subdirectory), which is what the default run writes to.
    spec = _DEFAULT_SPEC_PATH if spec_path is None else spec_path
    output_dir = (
        _resolve_output_dir(spec, spec)
        if spec_path is not None
        else _resolve_output_dir(spec, None)
    )
    timing.record(
        index=index,
        spec_path=spec,
        output_dir=output_dir,
        exit_code=exit_code,
        started_at=started_at,
        duration_s=time.perf_counter() - start,
        interrupted=interrupted,
    )


def _run_directory(
    spec_paths: list[Path],
    runner: Callable[[Path], int],
    title: str,
    timing: _TimingRecorder | None = None,
) -> int:
    """Run every file of a directory-mode sweep and print the PASS/FAIL summary.

    Args:
        spec_paths: The files to run, in order.
        runner: Callable taking one path and returning its exit code.
        title: The separator line naming the mode and the file count.
        timing: Recorder for the timing CSV; each run is recorded and flushed
            as it finishes - and a run stopped by a signal is recorded too - so an
            interrupted sweep keeps the rows it measured.

    Returns:
        Exit code (0 when every run passed, 1 if any failed).
    """
    print_separator(title)

    results: list[tuple[Path, int]] = []
    for index, spec_path in enumerate(spec_paths, start=1):
        print_separator(f"RUN {index}/{len(spec_paths)}: {spec_path.name}")
        started_at = utc_now_iso()
        start = time.perf_counter()
        # The run that never returned still costs a row: the job a Ctrl-C stops
        # after 40 minutes, and the one that exhausts memory, are the runs this CSV
        # exists to rank, and neither has an exit code to record. ``BaseException``
        # is deliberate - ``runner`` catches ``Exception`` itself, so anything
        # reaching here (KeyboardInterrupt, MemoryError) must interrupt the sweep as
        # it always did, one row richer. The row is written in the handler, not a
        # ``finally``: the first run of ``run1 run2 run1`` succeeds, and a ``finally`
        # would append a second, INTERRUPTED row for it from the run that stopped.
        exit_code = 1
        try:
            exit_code = runner(spec_path)
        except BaseException:
            if timing is not None:
                _record_timing_row(
                    timing, index, spec_path, exit_code, started_at, start, interrupted=True
                )
                timing.flush()
            raise
        results.append((spec_path, exit_code))
        if timing is not None:
            _record_timing_row(timing, index, spec_path, exit_code, started_at, start)
            timing.flush()

    print_separator("DIRECTORY RUN SUMMARY")
    exit_code = 0
    for spec_path, code in results:
        status = "PASS" if code == 0 else "FAIL"
        print(f"  [{status}] {spec_path.name}")
        exit_code = max(exit_code, code)
    return exit_code


def _usage() -> str:
    """Return the command-line usage text."""
    return (
        "Usage: run_integration_test.py [--no-plots] [--keep-old-plt-dir]\n"
        "       [--keep-old-pdf-dir] [--keep-old-report-dir]\n"
        "       [--timing-csv PATH] [--fresh-timing-csv] [--no-timing-csv]\n"
        "       [PATH]\n"
        "\n"
        "  PATH         A job spec YAML, a jobset YAML, or a directory\n"
        "               of them. Jobsets are auto-detected by their\n"
        "               ``jobset`` root and run the batch pipeline: every\n"
        "               member of the set is prepared, merged into one\n"
        "               plate pool, exported as one run, and reported per\n"
        "               job + as a batch. A mixed directory runs specs and\n"
        "               sets through their own pipeline. With no PATH,\n"
        "               runs tests_deps/test123_spec.yaml; the demo batch\n"
        f"               directory is {DEFAULT_JOBSET_DIR.relative_to(REPO_ROOT)}.\n"
        "  --no-plots   Skip EVERY PDF: the export's simple-outline previews\n"
        "               and Phase 4's color-coded plots. Toolpaths, coordinate\n"
        "               validation and every report are unaffected.\n"
        "  --keep-old-plt-dir\n"
        "               Keep the existing plt/ directory: overwrite only the\n"
        "               files this run writes. Without it the directory is\n"
        "               removed and recreated, so plt/ holds exactly this\n"
        "               run's sheets.\n"
        "  --keep-old-pdf-dir\n"
        "               Keep the existing pdf/ directory: overwrite only the\n"
        "               files this run writes. Without it the directory is\n"
        "               removed and recreated, so pdf/ holds exactly this\n"
        "               run's previews (a --no-plots run writes none and\n"
        "               leaves the existing pdf/ untouched).\n"
        "  --keep-old-report-dir\n"
        "               Keep the existing generation_report/ director(ies):\n"
        "               overwrite only the report files this run writes.\n"
        "               Without it the report surface - the run's own and\n"
        "               every member's <job_id>/generation_report/ - is\n"
        "               cleared at the start of the run, so it is exactly\n"
        "               this run's report.\n"
        "  --timing-csv PATH\n"
        "               Append one timing row per run (start, end, duration\n"
        "               and the per-stage seconds its report recorded) to\n"
        "               PATH, keeping the history already in it. A relative\n"
        "               PATH is resolved against the repo, like PATH.\n"
        "               ``--timing-csv=PATH`` is accepted. Default:\n"
        "               test_output/integration_test/timing.csv\n"
        "  --fresh-timing-csv\n"
        "               Rewrite the timing CSV from scratch instead of\n"
        "               appending to its history.\n"
        "  --no-timing-csv\n"
        "               Do not write a timing CSV at all.\n"
        "               The timing switches are read in command-line order and\n"
        "               the last one wins: --no-timing-csv --timing-csv P writes\n"
        "               to P, --timing-csv P --no-timing-csv writes nothing.\n"
        "  -h, --help   Show this message.\n"
    )


def main(argv: list[str] | None = None) -> int:
    """Execute the full end-to-end integration test pipeline.

    Args:
        argv: Optional CLI arguments. An optional positional argument
            selects an alternative job spec YAML (e.g.
            ``tests_deps/complex_test_job.yaml``) or a directory of job spec
            YAML files (e.g. ``tests_deps``); a directory runs every
            ``*.yaml`` / ``*.yml`` file it contains, in sorted order, and
            prints a PASS/FAIL summary at the end. Defaults to
            ``tests_deps/test123_spec.yaml``.

            Jobset YAMLs (root element ``jobset``) are auto-detected and
            routed to the batch pipeline: every member of the set is
            prepared, merged into one plate pool, exported as one run, and
            reported per job plus as a batch. A directory sweep classifies
            every ``*.yaml`` / ``*.yml`` file and runs specs and sets
            through their own pipeline.

            ``--no-plots`` turns every PDF off and ``--keep-old-plt-dir`` /
            ``--keep-old-pdf-dir`` / ``--keep-old-report-dir`` turn the
            ``plt/`` / ``pdf/`` / ``generation_report/`` wipes off (see
            :data:`WRITE_PLOTS`, :data:`KEEP_OLD_PLT_DIR`,
            :data:`KEEP_OLD_PDF_DIR` and :data:`KEEP_OLD_REPORT_DIR`).

            Every run appends a timing row (start, end, duration, per-stage
            seconds) to :func:`_default_timing_csv_path`; ``--timing-csv`` /
            ``--fresh-timing-csv`` / ``--no-timing-csv`` relocate, reset and
            disable that record (see :class:`_TimingRecorder`).

    Returns:
        Exit code (0 for success, 1 if any run failed).
    """
    argv = list(sys.argv[1:] if argv is None else argv)

    if any(item in ("-h", "--help") for item in argv):
        print(_usage())
        return 0

    # Flags are consumed here and the positional path is what remains; the
    # ``--keep-old-*`` / ``--no-plots`` switches are read off ``argv`` below.
    boolean_flags = (
        "--no-plots",
        "--keep-old-plt-dir",
        "--keep-old-pdf-dir",
        "--keep-old-report-dir",
    )
    positional: list[str] = []
    timing_csv: Path | None = _default_timing_csv_path()
    # The CSV path as typed, echoed back so the closing line reads like the command.
    timing_display = ""
    fresh_timing_csv = False
    items = iter(argv)
    for item in items:
        # ``--timing-csv=PATH`` is what people type in a shell: the value is glued
        # on, so split it off before the flag names are compared.
        name, eq, attached = item.partition("=")
        if name == "--timing-csv":
            value = attached if eq else next(items, "")
            if not value or value.startswith("-"):
                print("--timing-csv requires a path.\n", file=sys.stderr)
                print(_usage(), file=sys.stderr)
                return 2
            timing_csv = Path(value)
            if not timing_csv.is_absolute():
                # Same rule as the positional PATH (``REPO_ROOT / spec_override``):
                # the docs show ``--timing-csv bench/sweep.csv``, which must land in
                # the repo, not in whatever directory the sweep was started from.
                timing_csv = REPO_ROOT / timing_csv
            timing_display = value
        elif item == "--fresh-timing-csv":
            fresh_timing_csv = True
        elif item == "--no-timing-csv":
            timing_csv = None
        elif item in boolean_flags:
            continue
        else:
            positional.append(item)
    global WRITE_PLOTS, KEEP_OLD_PLT_DIR, KEEP_OLD_PDF_DIR, KEEP_OLD_REPORT_DIR
    WRITE_PLOTS = "--no-plots" not in argv
    KEEP_OLD_PLT_DIR = "--keep-old-plt-dir" in argv
    KEEP_OLD_PDF_DIR = "--keep-old-pdf-dir" in argv
    KEEP_OLD_REPORT_DIR = "--keep-old-report-dir" in argv
    unknown = [item for item in positional if item.startswith("-")]
    if unknown:
        print(f"Unrecognized option(s): {', '.join(unknown)}\n", file=sys.stderr)
        print(_usage(), file=sys.stderr)
        return 2

    timing = _open_timing_recorder(timing_csv, fresh_timing_csv, timing_display)
    try:
        return _dispatch_runs(positional, timing)
    finally:
        # One report for every way out of a sweep: the three normal returns, the
        # directory with no specs (a recorder opened and never written), and a
        # KeyboardInterrupt between runs. Rows are flushed per run, so this only
        # prints the closing line - but printing it from inside the branches left
        # the interrupted sweep, the case the CSV exists for, with no statement of
        # where its rows went.
        _report_timing_csv(timing)


def _dispatch_runs(positional: list[str], timing: _TimingRecorder | None) -> int:
    """Run the validated command line and return its exit code.

    Args:
        positional: The non-flag arguments (empty = the built-in default spec, one
            file = a single run, one directory = a sweep).
        timing: The sweep's recorder, or ``None`` when the CSV is switched off.

    Returns:
        Exit code of the run(s).
    """
    if not positional:
        return _run_single_path(None, timing)

    spec_override = Path(positional[0])
    if not spec_override.is_absolute():
        spec_override = REPO_ROOT / spec_override

    if not spec_override.is_dir():
        return _run_single_path(spec_override, timing)

    from plt_optimizer.generate.jobset import is_jobset_file

    try:
        spec_paths = _collect_spec_paths(spec_override)
    except FileNotFoundError as e:
        logger.error(f"Directory mode failed: {e}")
        print_separator("INTEGRATION TEST FAILED")
        print(f"Error: {e}")
        return 1

    set_count = sum(1 for path in spec_paths if is_jobset_file(path))
    spec_count = len(spec_paths) - set_count
    return _run_directory(
        spec_paths,
        _run_auto,
        f"DIRECTORY MODE: {spec_count} job spec(s) + {set_count} jobset(s) in {spec_override}",
        timing,
    )


if __name__ == "__main__":
    sys.exit(main())
