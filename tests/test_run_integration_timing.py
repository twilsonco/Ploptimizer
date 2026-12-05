"""Tests for the integration harness's per-run timing CSV.

``scripts/run_integration_test.py`` is a script (not an importable package
module), so it is loaded by path with ``importlib`` (mirroring
``tests/test_run_integration_test.py``).

The CSV is the record the follow-up profiling pass ranks the slowest jobs from
(docs/TODO.md): one row per run - each file of a directory sweep, and each
single-file run - carrying when it started, when it ended, how long it took, and
the per-stage seconds its own ``report.json`` recorded. These tests pin the
schema (``_TIMING_BASE_COLUMNS`` plus ``stage_<name>_s`` in first-seen order),
the append-with-history behavior keyed on a per-sweep ``run_id``, the
``--timing-csv`` / ``--fresh-timing-csv`` / ``--no-timing-csv`` switches, and the
rule that a row exists for every run - including one whose report is missing,
unreadable, or a failure.

Every run's output lands in a per-test sandbox under the harness's native repo
output root (``test_output/integration_test/``, gitignored) and is deleted
afterwards; the fixture specs are the frozen ``tests_deps`` batch, copied into a
temp directory because a jobset's member paths resolve relative to the jobset
file.
"""

from __future__ import annotations

import csv
import importlib.util
import json
import math
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "run_integration_test.py"
FIXTURES = REPO_ROOT / "tests_deps"
JOBSET_FIXTURE = "jobset_export_batch.yaml"

# The batch fixture's members are plain job specs, so a directory holding the
# copied set sweeps one jobset and two specs - three runs, in sorted order.
BATCH_MEMBERS = ("jobset_exp_a.yaml", "jobset_exp_b.yaml")


def _load_module() -> Any:
    """Load the harness script as a module (it is not an importable package).

    The module is registered in ``sys.modules`` before it executes: its
    ``_TimingRecorder`` dataclass resolves its (string) annotations through
    ``sys.modules[__name__]``, which fails on a module that was never
    registered.

    Returns:
        The executed ``run_integration_test`` module object.
    """
    spec = importlib.util.spec_from_file_location("plt_run_integration_timing", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness() -> Any:
    """The harness module, loaded once for the file."""
    return _load_module()


@pytest.fixture
def out(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give every run a per-test sandbox under the harness's output root.

    The harness derives each run's artifacts root from
    :func:`_resolve_output_dir` (default: ``test_output/integration_test/`` in
    the repo, namespaced by the spec's stem) and resolves exported paths
    relative to the repo, so the sandbox stays inside that gitignored tree -
    unique per test and removed afterwards. The timing CSV's default path is
    derived from the same function, so it follows the sandbox too.

    Returns:
        The sandbox output root the run writes under.
    """
    root = REPO_ROOT / "test_output" / "integration_test" / f"timing_{tmp_path.name}"
    monkeypatch.setattr(
        harness,
        "_resolve_output_dir",
        lambda job_yaml, spec_override: root / job_yaml.stem,
    )
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _copy_batch(dir: Path) -> Path:
    """Copy the frozen two-member batch fixture (set + members) into ``dir``.

    Args:
        dir: Destination directory (created if missing).

    Returns:
        Path of the copied jobset YAML.
    """
    dir.mkdir(parents=True, exist_ok=True)
    for name in (JOBSET_FIXTURE, *BATCH_MEMBERS):
        shutil.copy(FIXTURES / name, dir / name)
    return dir / JOBSET_FIXTURE


def _rows(path: Path) -> list[Dict[str, str]]:
    """Read the timing CSV's data rows.

    Args:
        path: The CSV to read.

    Returns:
        One mapping per data row, keyed by header.
    """
    with path.open(newline="", encoding="utf-8") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _header(path: Path) -> list[str]:
    """Read the timing CSV's header row."""
    with path.open(newline="", encoding="utf-8") as handle:
        return next(csv.reader(handle))


def _write_report(output_dir: Path, document: Dict[str, Any]) -> Path:
    """Write a run's ``report.json`` where the recorder reads it back.

    Args:
        output_dir: The run's output directory.
        document: The report document to write.

    Returns:
        The written report path.
    """
    report_dir = output_dir / "generation_report"
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / "report.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _success_report(
    name: str = "Timing Probe",
    duration_seconds: float = 0.25,
    stages: Dict[str, float] | None = None,
) -> Dict[str, Any]:
    """Build a minimal success report with the blocks the row reads.

    Args:
        name: The ``job.name`` value.
        duration_seconds: The ``job.duration_seconds`` value.
        stages: The ``timings`` stage map.

    Returns:
        A report document mapping.
    """
    return {
        "job": {"name": name, "status": "success", "duration_seconds": duration_seconds},
        "summary": {"plates": 2, "labels": 7},
        "timings": stages if stages is not None else {"layout": 0.1, "render": 0.15},
    }


def _record(
    harness: Any,
    recorder: Any,
    *,
    output_dir: Path,
    index: int = 1,
    spec_path: Path | None = None,
    exit_code: int = 0,
    duration_s: float = 0.5,
) -> None:
    """Record one fabricated run and flush the CSV.

    Args:
        harness: The harness module (source of :func:`utc_now_iso`).
        recorder: The recorder under test.
        output_dir: The run's output directory, whose report is read back.
        index: The run's 1-based sweep position.
        spec_path: The YAML the run processed.
        exit_code: The runner's exit code.
        duration_s: The measured wall seconds.
    """
    recorder.record(
        index=index,
        spec_path=spec_path,
        output_dir=output_dir,
        exit_code=exit_code,
        started_at=harness.utc_now_iso(),
        duration_s=duration_s,
    )
    recorder.flush()


class TestTimingCsvSchema:
    """The CSV's columns and the values each row carries."""

    def test_header_is_the_base_columns(self, harness: Any, tmp_path: Path) -> None:
        """A sweep with no report stages writes exactly the documented columns.

        The header is pinned as a LITERAL, not against ``_TIMING_BASE_COLUMNS``:
        asserting the writer's own tuple would pass through any rename or
        reorder, and the file's column names are the contract the profiling
        tools key on (``run_id`` / ``run_ts`` / ``spec`` / ``stage_<name>_s``).
        """
        csv_path = tmp_path / "timing.csv"
        recorder = harness._TimingRecorder.open(csv_path)
        _record(harness, recorder, output_dir=tmp_path / "run")

        assert _header(csv_path) == [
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
        ]

    def test_row_carries_identity_timing_and_size(self, harness: Any, tmp_path: Path) -> None:
        """Every base column is filled from the run, its report, and the clock."""
        spec = tmp_path / "job.yaml"
        spec.write_text("name: x\n", encoding="utf-8")
        output_dir = tmp_path / "out"
        _write_report(output_dir, _success_report(stages={"layout": 0.1}))
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, spec_path=spec, duration_s=1.23456)

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["run_id"] and len(row["run_id"]) == 8
        assert row["index"] == "1"
        assert row["spec"] == str(spec)
        assert row["name"] == "Timing Probe"
        assert row["kind"] == "job"
        assert row["status"] == "PASS"
        assert row["exit_code"] == "0"
        assert row["duration_s"] == "1.235"
        assert row["job_duration_s"] == "0.250"
        assert row["plates"] == "2"
        assert row["labels"] == "7"
        assert row["error"] == ""
        assert row["output_dir"] == str(output_dir)
        # Millisecond wall time minus the report's own in-pipeline seconds.
        assert float(row["overhead_s"]) == pytest.approx(1.23456 - 0.25, abs=1e-3)

    def test_kind_follows_the_spec_not_a_leftover_report(self, harness: Any) -> None:
        """A batch report left by an earlier run cannot relabel a plain spec.

        ``--keep-old-report-dir`` keeps the previous run's report in the output
        directory the row is read back from, so ``kind`` names the pipeline THIS
        spec ran - a profiler grouping by it must not read the wrong pipeline.
        """
        batch_report = _success_report()
        batch_report["jobset"] = {"members": 2}

        assert harness._timing_kind(FIXTURES / "jobset_exp_a.yaml", batch_report) == "job"
        assert harness._timing_kind(FIXTURES / JOBSET_FIXTURE, _success_report()) == "jobset"

    def test_the_default_spec_is_classified_from_its_report(self, harness: Any) -> None:
        """The built-in default spec arrives with no path, so its report decides."""
        batch_report = _success_report()
        batch_report["jobset"] = {"members": 2}

        assert harness._timing_kind(None, batch_report) == "jobset"
        assert harness._timing_kind(None, _success_report()) == "job"
        assert harness._timing_kind(None, None) == "job"

    def test_a_spec_that_vanished_mid_sweep_is_not_fatal(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A listed YAML that disappeared classifies as a plain job, no crash."""
        assert harness._timing_kind(tmp_path / "gone.yaml", _success_report()) == "job"

    def test_timestamps_are_iso_8601_and_tz_aware(self, harness: Any, tmp_path: Path) -> None:
        """Start, end and sweep time are parseable, tz-aware ISO 8601."""
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=tmp_path / "run", duration_s=2.0)

        (row,) = _rows(tmp_path / "timing.csv")
        started = datetime.fromisoformat(row["started_at"])
        finished = datetime.fromisoformat(row["finished_at"])
        sweep = datetime.fromisoformat(row["run_ts"])
        assert finished >= started
        assert started.tzinfo is not None
        assert sweep.tzinfo == started.tzinfo
        assert sweep <= started
        assert math.isclose(float(row["duration_s"]), 2.0, abs_tol=1e-3)

    def test_failure_row_names_the_error(self, harness: Any, tmp_path: Path) -> None:
        """A run whose report carries a failure records FAIL plus the reason."""
        output_dir = tmp_path / "out"
        report = _success_report()
        report["job"]["status"] = "failed"
        report["job"]["error"] = {"type": "ValueError", "message": "boom", "stage": "layout"}
        _write_report(output_dir, report)
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, exit_code=1)

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["status"] == "FAIL"
        assert row["exit_code"] == "1"
        assert row["error"] == "ValueError: boom (stage layout)"

    def test_long_failure_message_is_truncated(self, harness: Any, tmp_path: Path) -> None:
        """A pathological report cannot put a megabyte of text in one cell."""
        output_dir = tmp_path / "out"
        report = _success_report()
        report["job"]["error"] = {
            "type": "RuntimeError",
            "message": "x" * 5000,
            "stage": "export",
        }
        _write_report(output_dir, report)
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, exit_code=1)

        (row,) = _rows(tmp_path / "timing.csv")
        # 300 is the documented cell cap - pinned as a literal so shrinking the
        # constant is a deliberate change, not a silent one.
        assert len(row["error"]) == 300
        assert row["error"].startswith("RuntimeError: xxx")

    def test_row_exists_without_a_report(self, harness: Any, tmp_path: Path) -> None:
        """A run that failed before writing a report still gets its timing row."""
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=tmp_path / "never-ran", exit_code=1)

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["status"] == "FAIL"
        assert row["name"] == ""
        assert row["job_duration_s"] == ""
        assert row["overhead_s"] == ""
        assert row["plates"] == ""
        assert float(row["duration_s"]) >= 0.0

    def test_unreadable_report_costs_the_report_columns(self, harness: Any, tmp_path: Path) -> None:
        """A corrupt report is not fatal: the timing columns survive."""
        output_dir = tmp_path / "out"
        _write_report(output_dir, _success_report())
        (output_dir / "generation_report" / "report.json").write_text("{not json", "utf-8")
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir)

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["name"] == ""
        assert row["duration_s"] == "0.500"

    def test_a_report_from_another_spec_is_not_attributed(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A report left by a different run donates nothing to this row.

        ``--keep-old-report-dir`` keeps the previous run's report in the output
        directory, and specs whose stems collide (``job.yaml`` and ``job.yml``)
        share one report directory. Reading such a file writes another job's name,
        plate count and stage times into this row, and its ``duration_seconds``
        drives ``overhead_s`` strongly negative - so a report is trusted only when
        it names the spec being recorded.
        """
        output_dir = tmp_path / "out"
        stale = _success_report(name="Previous Job", duration_seconds=99.0)
        stale["job"]["spec_path"] = str(tmp_path / "other_spec.yaml")
        _write_report(output_dir, stale)
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, spec_path=FIXTURES / "test123_spec.yaml")

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["name"] == ""
        assert row["job_duration_s"] == ""
        assert row["overhead_s"] == ""
        assert row["plates"] == ""
        assert row["kind"] == "job"
        assert row["status"] == "PASS"
        assert row["duration_s"] == "0.500"

    def test_a_report_naming_this_spec_is_read(self, harness: Any, tmp_path: Path) -> None:
        """The normal case: the report names the spec, so it fills the row."""
        spec = FIXTURES / "test123_spec.yaml"
        output_dir = tmp_path / "out"
        report = _success_report()
        report["job"]["spec_path"] = str(spec)
        _write_report(output_dir, report)
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, spec_path=spec)

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["name"] == "Timing Probe"
        assert row["plates"] == "2"
        assert float(row["job_duration_s"]) == pytest.approx(0.25)

    def test_the_default_spec_has_nothing_to_compare(self, harness: Any, tmp_path: Path) -> None:
        """The built-in spec arrives with no path, so its report is always used."""
        output_dir = tmp_path / "out"
        report = _success_report()
        report["job"]["spec_path"] = str(FIXTURES / "test123_spec.yaml")
        _write_report(output_dir, report)
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, spec_path=None)

        assert _rows(tmp_path / "timing.csv")[0]["name"] == "Timing Probe"

    def test_a_report_without_a_spec_field_is_still_read(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """An older report carries no spec path: nothing to contradict, so use it."""
        output_dir = tmp_path / "out"
        _write_report(output_dir, _success_report())
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir, spec_path=FIXTURES / "test123_spec.yaml")

        assert _rows(tmp_path / "timing.csv")[0]["name"] == "Timing Probe"

    def test_a_report_of_the_wrong_shape_costs_columns_not_the_row(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """Valid JSON, wrong types: the row survives with those cells blank.

        :func:`_read_run_report` guarantees a dict at the top and nothing below it,
        and a hand-edited or truncated file can make ``job`` a list. Reading it is
        the last thing a run does after a green pipeline, so a type the reader
        dislikes must not turn that run into a traceback.
        """
        output_dir = tmp_path / "out"
        _write_report(output_dir, {"job": [], "summary": 5, "timings": "parse"})
        csv_path = tmp_path / "timing.csv"
        recorder = harness._TimingRecorder.open(csv_path)

        _record(harness, recorder, output_dir=output_dir, exit_code=0)

        (row,) = _rows(csv_path)
        assert row["status"] == "PASS"
        assert row["name"] == ""
        assert row["plates"] == ""
        assert row["job_duration_s"] == ""
        assert not any(column.startswith("stage_") for column in _header(csv_path))

    def test_json_null_counts_are_blank_cells_not_the_text_none(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A report that counted nothing leaves an empty cell, never ``"None"``.

        The docs hand this file to ``int(row["plates"])``; the four-letter string
        makes that documented line raise on a row that measured a real run.
        """
        output_dir = tmp_path / "out"
        report = _success_report()
        report["summary"]["plates"] = None
        report["summary"]["labels"] = None
        _write_report(output_dir, report)
        csv_path = tmp_path / "timing.csv"
        recorder = harness._TimingRecorder.open(csv_path)

        _record(harness, recorder, output_dir=output_dir)

        (row,) = _rows(csv_path)
        assert row["plates"] == ""
        assert row["labels"] == ""

    def test_a_non_numeric_report_duration_costs_the_two_cells(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A hand-edited duration must not turn a passing run into a traceback."""
        output_dir = tmp_path / "out"
        _write_report(output_dir, _success_report(duration_seconds="0.25s"))
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")

        _record(harness, recorder, output_dir=output_dir)

        (row,) = _rows(tmp_path / "timing.csv")
        assert row["job_duration_s"] == ""
        assert row["overhead_s"] == ""
        assert row["name"] == "Timing Probe"

    def test_overhead_is_never_negative_zero(self, harness: Any) -> None:
        """Report rounding at sub-millisecond scale reads as zero, not ``-0.000``."""
        assert harness._timing_overhead(1.0, 1.0004) == "0.000"
        assert harness._timing_overhead(1.0, 0.4) == "0.600"
        assert harness._timing_overhead(1.0, None) == ""

    def test_stage_columns_are_the_union_across_rows(self, harness: Any, tmp_path: Path) -> None:
        """Each stage becomes one column; a run without it leaves the cell empty."""
        csv_path = tmp_path / "timing.csv"
        first = tmp_path / "run_a"
        second = tmp_path / "run_b"
        _write_report(first, _success_report(stages={"layout": 0.5, "render": 0.25}))
        _write_report(second, _success_report(stages={"layout": 0.125, "relief": 0.75}))
        recorder = harness._TimingRecorder.open(csv_path)

        _record(harness, recorder, output_dir=first, index=1)
        _record(harness, recorder, output_dir=second, index=2)

        header = _header(csv_path)
        assert header == [
            *harness._TIMING_BASE_COLUMNS,
            "stage_layout_s",
            "stage_render_s",
            "stage_relief_s",
        ]
        rows = _rows(csv_path)
        assert [row["stage_layout_s"] for row in rows] == ["0.500", "0.125"]
        assert [row["stage_render_s"] for row in rows] == ["0.250", ""]
        assert [row["stage_relief_s"] for row in rows] == ["", "0.750"]

    def test_seconds_helper_formats_and_falls_back(self, harness: Any) -> None:
        """Seconds render at millisecond precision; non-numbers are blank."""
        assert harness._timing_seconds(1.23456) == "1.235"
        assert harness._timing_seconds(0) == "0.000"
        assert harness._timing_seconds(None) == ""
        assert harness._timing_seconds("n/a") == ""


class TestTimingCsvHistory:
    """History accumulates across sweeps; ``fresh`` resets it."""

    def test_open_loads_history_and_appends(self, harness: Any, tmp_path: Path) -> None:
        """A second sweep keeps the first's rows and adds its own run_id."""
        csv_path = tmp_path / "timing.csv"
        first = harness._TimingRecorder.open(csv_path)
        _record(harness, first, output_dir=tmp_path / "run_a")

        second = harness._TimingRecorder.open(csv_path)
        _record(harness, second, output_dir=tmp_path / "run_b")

        rows = _rows(csv_path)
        assert len(rows) == 2
        assert rows[0]["run_id"] == first.run_id
        assert rows[1]["run_id"] == second.run_id
        assert first.run_id != second.run_id
        assert second.history_rows == 1
        assert second.written == 1

    def test_a_spreadsheet_saved_history_is_skipped_not_fatal(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A history re-saved by a spreadsheet (cp1252) costs rows, never the run.

        The docs tell the shop to open this CSV in a spreadsheet, and Excel on the
        Windows plotter box saves it as cp1252: decoding it as UTF-8 raises
        ``UnicodeDecodeError``, which escaped :meth:`open` and aborted the sweep
        before its first run - the inverse of this feature's own rules.
        """
        csv_path = tmp_path / "timing.csv"
        csv_path.write_bytes("run_id,name\nabcd1234,Caf\u00e9\n".encode("cp1252"))

        recorder = harness._TimingRecorder.open(csv_path)
        _record(harness, recorder, output_dir=tmp_path / "run")

        assert recorder.history_rows == 0
        rows = _rows(csv_path)
        assert [row["run_id"] for row in rows] == [recorder.run_id]
        assert _header(csv_path) == list(harness._TIMING_BASE_COLUMNS)

    def test_a_bom_does_not_rename_the_run_id_column(self, harness: Any, tmp_path: Path) -> None:
        """A spreadsheet's "CSV UTF-8" saves a BOM; history must survive it.

        Read as plain UTF-8 the BOM joins the first header name, so the file gains
        a ``\\ufeffrun_id`` column and every history row's ``run_id`` lands under a
        name the writer never emits.
        """
        csv_path = tmp_path / "timing.csv"
        first = harness._TimingRecorder.open(csv_path)
        _record(harness, first, output_dir=tmp_path / "run_a")
        csv_path.write_bytes(csv_path.read_text(encoding="utf-8").encode("utf-8-sig"))

        second = harness._TimingRecorder.open(csv_path)
        _record(harness, second, output_dir=tmp_path / "run_b")

        assert second.history_rows == 1
        assert _header(csv_path) == list(harness._TIMING_BASE_COLUMNS)
        assert [row["run_id"] for row in _rows(csv_path)] == [first.run_id, second.run_id]

    def test_a_long_history_row_does_not_add_a_nameless_column(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A row with more fields than the header must not widen the schema.

        ``DictReader`` files the extra values under a ``None`` restkey; appended to
        the columns it becomes a nameless column that every later row pads.
        """
        csv_path = tmp_path / "timing.csv"
        csv_path.write_text("run_id,duration_s,name\nabcd1234,1.5,Cafe,extra\n", encoding="utf-8")

        recorder = harness._TimingRecorder.open(csv_path)
        _record(harness, recorder, output_dir=tmp_path / "run")

        assert None not in recorder.columns
        assert _header(csv_path) == list(harness._TIMING_BASE_COLUMNS)

    def test_unreadable_history_does_not_keep_its_columns(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """A file dropped as unreadable contributes no rows AND no column names.

        The header parses (so its columns are already absorbed) and a later line
        fails to - the columns of a file whose rows were thrown away must not be
        written into the replacement, or the schema accumulates a dead column per
        corrupt sweep.
        """
        csv_path = tmp_path / "timing.csv"
        # A field over csv's 128 KiB limit (a spreadsheet that dumped a blob into
        # one cell) fails while reading rows, after the header was absorbed.
        csv_path.write_text(
            "run_id,duration_s,legacy_col\na,1.0," + "x" * 200_000 + "\n", encoding="utf-8"
        )

        recorder = harness._TimingRecorder.open(csv_path)
        _record(harness, recorder, output_dir=tmp_path / "run")

        assert recorder.rows
        assert _header(csv_path) == list(harness._TIMING_BASE_COLUMNS)

    def test_stage_columns_grow_from_history(self, harness: Any, tmp_path: Path) -> None:
        """A stage only a previous sweep used keeps its column."""
        csv_path = tmp_path / "timing.csv"
        old = tmp_path / "run_old"
        _write_report(old, _success_report(stages={"relief": 0.5}))
        first = harness._TimingRecorder.open(csv_path)
        _record(harness, first, output_dir=old)

        new = tmp_path / "run_new"
        _write_report(new, _success_report(stages={"layout": 0.5}))
        second = harness._TimingRecorder.open(csv_path)
        _record(harness, second, output_dir=new)

        assert _header(csv_path) == [
            *harness._TIMING_BASE_COLUMNS,
            "stage_relief_s",
            "stage_layout_s",
        ]
        assert [row["stage_layout_s"] for row in _rows(csv_path)] == ["", "0.500"]

    def test_fresh_drops_the_history(self, harness: Any, tmp_path: Path) -> None:
        """``--fresh-timing-csv`` rewrites the file from scratch."""
        csv_path = tmp_path / "timing.csv"
        first = harness._TimingRecorder.open(csv_path)
        _record(harness, first, output_dir=tmp_path / "run_a")

        second = harness._TimingRecorder.open(csv_path, fresh=True)
        _record(harness, second, output_dir=tmp_path / "run_b")

        rows = _rows(csv_path)
        assert len(rows) == 1
        assert rows[0]["run_id"] == second.run_id
        assert second.history_rows == 0

    def test_flush_is_atomic_and_leaves_no_temp_files(self, harness: Any, tmp_path: Path) -> None:
        """The CSV is replaced whole; the swap leaves no scratch files behind."""
        csv_path = tmp_path / "timing.csv"
        recorder = harness._TimingRecorder.open(csv_path)

        _record(harness, recorder, output_dir=tmp_path / "run_a")
        _record(harness, recorder, output_dir=tmp_path / "run_b")

        assert [path.name for path in tmp_path.iterdir()] == ["timing.csv"]
        assert len(_rows(csv_path)) == 2

    def test_a_write_failure_is_reported_and_the_run_survives(
        self, harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A locked CSV costs the file, never the run (the shop opens it in Excel).

        The timing CSV is telemetry beside the run, so a write that cannot happen
        (file locked on the plotter PC, read-only output directory, full disk)
        is reported and the rows are kept for the next flush - the same rule the
        report writers follow, and the reason ``flush`` is the one place the
        failure is handled: both ``main()`` and ``_run_directory`` call it.
        """
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")
        locked = {"on": True}
        real_replace = harness.os.replace

        def _replace(src: str, dst: str) -> None:
            """Emulate a spreadsheet lock on the destination, then its release."""
            if locked["on"]:
                raise PermissionError("locked")
            real_replace(src, dst)

        monkeypatch.setattr(harness.os, "replace", _replace)

        _record(harness, recorder, output_dir=tmp_path / "run_a")

        assert recorder.write_error == "PermissionError: locked"
        assert not (tmp_path / "timing.csv").exists()

        # The row survived the failed write, so the next flush recovers it - the
        # shop closing the spreadsheet is enough, no re-run needed.
        locked["on"] = False
        assert recorder.flush() is True
        assert recorder.write_error == ""
        assert len(_rows(tmp_path / "timing.csv")) == 1

    def test_report_names_a_failed_write(
        self, harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """The closing line warns when the file was never written."""
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")
        recorder.write_error = "OSError: read-only file system"
        recorder.rows.append({"run_id": recorder.run_id})
        capsys.readouterr()

        harness._report_timing_csv(recorder)

        captured = capsys.readouterr().out
        assert "[WARN] Timing CSV not written (OSError: read-only file system)" in captured
        assert "[OK] Timing CSV:" not in captured

    def test_two_sweeps_on_one_file_the_last_writer_wins(
        self, harness: Any, tmp_path: Path
    ) -> None:
        """Two sweeps at once share the file by last writer, which the docs state.

        Each flush rewrites the file from the history it loaded plus its own rows,
        so a sweep that started while another was mid-flight drops the other's
        rows when it flushes. Pinned as a known limit (run one sweep per file at a
        time) rather than left as a surprise for whoever adds parallelism.
        """
        csv_path = tmp_path / "timing.csv"
        first = harness._TimingRecorder.open(csv_path)
        second = harness._TimingRecorder.open(csv_path)

        _record(harness, first, output_dir=tmp_path / "a")
        _record(harness, second, output_dir=tmp_path / "b")

        rows = _rows(csv_path)
        assert len(rows) == 1
        assert rows[0]["run_id"] == second.run_id

    def test_unreadable_history_is_not_fatal(self, harness: Any, tmp_path: Path) -> None:
        """A CSV that cannot be parsed is replaced, not a crash."""
        csv_path = tmp_path / "timing.csv"
        csv_path.write_text('\x00"unparseable', encoding="utf-8")

        recorder = harness._TimingRecorder.open(csv_path)
        _record(harness, recorder, output_dir=tmp_path / "run_a")

        assert len(_rows(csv_path)) == 1

    def test_a_foreign_csv_is_never_overwritten(self, harness: Any, tmp_path: Path) -> None:
        """Pointing ``--timing-csv`` at another tool's CSV must not destroy it.

        ``flush`` replaces the WHOLE file, so a mistyped path (the tracked
        ``profiling/summary.csv``, which is keyed by ``run_id`` too) would have
        its contents replaced by this schema. Only a header carrying ``run_id``
        AND ``duration_s`` is this file's own history; anything else is left
        byte-for-byte alone and reported as not written.
        """
        csv_path = tmp_path / "summary.csv"
        original = (
            "run_id,run_ts,spec,wall_s\nabc12345,2026-01-01T00:00:00+08:00,bench/a.yaml,12.5\n"
        )
        csv_path.write_text(original, encoding="utf-8")

        recorder = harness._TimingRecorder.open(csv_path)
        _record(harness, recorder, output_dir=tmp_path / "run")

        assert recorder.history_skipped
        assert recorder.flush() is False
        assert recorder.write_error == "refusing to overwrite a non-timing CSV"
        assert csv_path.read_text(encoding="utf-8") == original

    def test_report_names_history_that_was_not_reused(
        self, harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Losing a history the operator expected to grow is said out loud.

        A silent restart is how a month of profiling records vanishes into a
        spreadsheet re-save, so the closing lines name both losses: the history
        that was skipped and the sweep's rows that were written anyway.
        """
        csv_path = tmp_path / "timing.csv"
        csv_path.write_bytes("run_id,run_ts,spec\nabc,t,jos\xe9\n".encode("cp1252"))
        recorder = harness._TimingRecorder.open(csv_path)
        recorder.rows.append({"run_id": recorder.run_id})
        capsys.readouterr()

        harness._report_timing_csv(recorder)

        captured = capsys.readouterr().out
        assert "[WARN] Timing CSV history not reused (unreadable (UnicodeDecodeError))" in captured
        assert "[OK] Timing CSV:" in captured

    def test_report_prints_no_history_warning_when_history_loaded(
        self, harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """The common case stays a single clean line."""
        recorder = harness._TimingRecorder.open(tmp_path / "timing.csv")
        recorder.rows.append({"run_id": recorder.run_id})
        capsys.readouterr()

        harness._report_timing_csv(recorder)

        captured = capsys.readouterr().out
        assert "history not reused" not in captured
        assert "[OK] Timing CSV:" in captured


class TestDirectoryModeWiring:
    """A directory sweep records every run and reports the CSV."""

    def test_sweep_records_one_row_per_file(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Each file of the sweep gets its row, in collection order, with stages."""
        _copy_batch(tmp_path / "specs")
        csv_path = out / "timing.csv"
        capsys.readouterr()

        code = harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(csv_path)])

        captured = capsys.readouterr().out
        assert code == 0
        rows = _rows(csv_path)
        assert [row["index"] for row in rows] == ["1", "2", "3"]
        assert [Path(row["spec"]).name for row in rows] == [
            "jobset_exp_a.yaml",
            "jobset_exp_b.yaml",
            JOBSET_FIXTURE,
        ]
        assert [row["status"] for row in rows] == ["PASS", "PASS", "PASS"]
        assert [row["kind"] for row in rows] == ["job", "job", "jobset"]
        assert all(row["name"] for row in rows)
        assert all(int(row["plates"]) >= 1 for row in rows)
        # The profiling pass ranks on duration; the stage columns say where it went.
        assert all(float(row["duration_s"]) > 0 for row in rows)
        assert all(float(row["job_duration_s"]) > 0 for row in rows)
        stage_cells = [
            (column, row[column]) for row in rows for column in row if column.startswith("stage_")
        ]
        assert any(cell for _, cell in stage_cells)
        assert "[OK] Timing CSV:" in captured
        assert f"(+{len(rows)} rows, run_id {rows[0]['run_id']})" in captured
        # The console contract: the timing sidecar must not touch the summary the
        # shop reads, so the banner and its per-file lines are pinned here.
        assert "DIRECTORY RUN SUMMARY" in captured
        assert "[PASS] jobset_exp_a.yaml" in captured
        assert "[PASS] jobset_exp_b.yaml" in captured
        assert f"[PASS] {JOBSET_FIXTURE}" in captured

    def test_a_stopped_run_still_costs_its_row(
        self,
        harness: Any,
        out: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """A Ctrl-C between runs must not erase the run it stopped - or the closing line.

        The job worth profiling is the one that takes 40 minutes, and that is the
        one an operator stops. The row is written from a ``finally`` and the sweep
        still propagates the signal, with the rows measured so far on disk. The
        signal is raised inside the pipeline, which is the only way it escapes
        ``_run_single_spec`` (that catches ``Exception``); the sandboxed shop
        config makes the batch run record ``FAIL``, a verdict that is not the
        subject here.
        """
        specs_dir = tmp_path / "specs"
        _copy_batch(specs_dir)
        csv_path = out / "timing.csv"
        calls = {"n": 0}

        def stop_on_the_second_run(*_args: Any, **_kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt
            raise AssertionError("unreachable: the counter is consumed first")

        real_export = harness.phase_3_vectorization_and_export

        def export(*args: Any, **kwargs: Any) -> Any:
            """Run the first export for real, then stop inside the second run."""
            if calls["n"] == 0:
                calls["n"] = 1
                return real_export(*args, **kwargs)
            return stop_on_the_second_run(*args, **kwargs)

        monkeypatch.setattr(harness, "phase_3_vectorization_and_export", export)
        capsys.readouterr()

        with pytest.raises(KeyboardInterrupt):
            harness.main([str(specs_dir), "--no-plots", "--timing-csv", str(csv_path)])

        captured = capsys.readouterr().out
        rows = _rows(csv_path)
        # The sweep runs the batch set first (it passes here), then stops inside
        # the second YAML - a member run standalone, whose export is the seam.
        assert [row["status"] for row in rows] == ["PASS", "INTERRUPTED"]
        assert [row["index"] for row in rows] == ["1", "2"]
        stopped = rows[1]
        assert Path(stopped["spec"]).name == "jobset_exp_b.yaml"
        assert stopped["error"] == "INTERRUPTED: the run never finished (stopped by a signal)"
        # The stopped run wrote no report of its own: nothing is attributed to it.
        assert stopped["name"] == ""
        assert stopped["plates"] == ""
        assert not any(cell for column, cell in stopped.items() if column.startswith("stage_"))
        assert float(stopped["duration_s"]) >= 0
        assert "[OK] Timing CSV:" in captured

    def test_a_stopped_single_run_still_costs_its_row(
        self,
        harness: Any,
        out: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """The same rule in single-spec mode, where there is no summary to hide behind.

        The signal is raised inside a phase, the only way it escapes
        ``_run_single_spec`` (that catches ``Exception``, and a phase is reached by
        name from this module, so the seam is patchable).
        """
        specs_dir = tmp_path / "specs"
        _copy_batch(specs_dir)
        csv_path = out / "timing.csv"

        def stop(*_args: Any, **_kwargs: Any) -> Any:
            raise KeyboardInterrupt

        monkeypatch.setattr(harness, "phase_3_vectorization_and_export", stop)
        capsys.readouterr()

        with pytest.raises(KeyboardInterrupt):
            harness.main(
                [str(specs_dir / "jobset_exp_a.yaml"), "--no-plots", "--timing-csv", str(csv_path)]
            )

        rows = _rows(csv_path)
        assert [row["status"] for row in rows] == ["INTERRUPTED"]
        assert "[OK] Timing CSV:" in capsys.readouterr().out

    def test_the_csv_path_is_resolved_against_the_repo(
        self, harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--timing-csv bench/sweep.csv`` lands in the repo, like the PATH does.

        The docs show a relative path; the positional spec is joined to the repo
        root, and a CSV joined to the current directory would scatter sweep files
        across whatever directory the operator happened to start from.
        """
        monkeypatch.setattr(harness, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(
            harness,
            "_resolve_output_dir",
            lambda job_yaml, spec_override: tmp_path / "out" / job_yaml.stem,
        )
        # The run's verdict is not the subject here: with REPO_ROOT moved, the
        # shop's tools.json is no longer where the pipeline looks for it.
        harness.main(
            [
                str(FIXTURES / JOBSET_FIXTURE),
                "--no-plots",
                "--timing-csv",
                "bench/s.csv",
            ]
        )

        assert (tmp_path / "bench" / "s.csv").is_file()

    def test_the_real_default_path(self, harness: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """The documented default, with nothing patched.

        Every other test in this file runs under the :func:`out` sandbox, which
        redirects the default path, so the shipped default is pinned here.
        """
        assert (
            harness._default_timing_csv_path()
            == REPO_ROOT / "test_output" / "integration_test" / "timing.csv"
        )

    def test_a_failing_run_does_not_cost_the_rest_of_the_sweep(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """One broken spec cannot truncate the sweep's record.

        Rows are written per run, so the ranking keeps the failure (with its
        reason) and every run after it keeps its own row and exit code - the
        property the profiling pass depends on to see the whole picture.
        """
        specs = tmp_path / "specs"
        _copy_batch(specs)
        # Sorted first, so it fails before the healthy specs run.
        (specs / "aaa_broken.yaml").write_text("job:\n  name: broken\n", encoding="utf-8")
        csv_path = out / "timing.csv"
        capsys.readouterr()

        code = harness.main([str(specs), "--no-plots", "--timing-csv", str(csv_path)])

        captured = capsys.readouterr().out
        assert code == 1
        rows = _rows(csv_path)
        assert [row["index"] for row in rows] == ["1", "2", "3", "4"]
        assert [row["status"] for row in rows] == ["FAIL", "PASS", "PASS", "PASS"]
        assert [row["exit_code"] for row in rows] == ["1", "0", "0", "0"]
        assert rows[0]["error"]
        assert all(float(row["duration_s"]) > 0 for row in rows)
        assert "[FAIL] aaa_broken.yaml" in captured
        assert "[PASS] jobset_exp_a.yaml" in captured
        assert "[OK] Timing CSV:" in captured

    def test_the_csv_parent_directory_is_created(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """``--timing-csv bench/sweep.csv`` works from a clean checkout."""
        spec = _copy_batch(tmp_path / "specs")
        csv_path = out / "bench" / "deeper" / "sweep.csv"
        capsys.readouterr()

        harness.main([str(spec), "--no-plots", "--timing-csv", str(csv_path)])

        capsys.readouterr()
        assert csv_path.is_file()
        assert len(_rows(csv_path)) == 1

    def test_the_real_default_path_is_the_documented_one(self, harness: Any) -> None:
        """The documented default, with nothing patched.

        Every other test redirects :func:`_resolve_output_dir` into a sandbox, so
        without this one the path the docs print would only be pinned as a string
        in ``_usage()`` - the function that produces it could drift freely.
        """
        assert (
            harness._default_timing_csv_path()
            == REPO_ROOT / "test_output" / "integration_test" / "timing.csv"
        )

    def test_default_path_follows_the_output_root(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """With no ``--timing-csv`` the CSV lands in the harness output root."""
        spec = _copy_batch(tmp_path / "specs")
        capsys.readouterr()

        harness.main([str(spec), "--no-plots"])

        capsys.readouterr()
        assert (_rows(out / "test123_spec" / "timing.csv"))[0]["kind"] == "jobset"

    def test_no_timing_csv_writes_nothing(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """``--no-timing-csv`` turns capture off entirely."""
        _copy_batch(tmp_path / "specs")
        capsys.readouterr()

        code = harness.main([str(tmp_path / "specs"), "--no-plots", "--no-timing-csv"])

        captured = capsys.readouterr().out
        assert code == 0
        assert not (out / "test123_spec" / "timing.csv").exists()
        assert "[OK] Timing CSV:" not in captured

    def test_a_relative_csv_path_lands_in_the_repo(
        self,
        harness: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """A relative ``--timing-csv`` belongs to the repo, not to the CWD.

        The docs show ``--timing-csv bench/sweep.csv`` and the harness resolves the
        positional ``PATH`` against the repo root; a CSV resolved against the CWD
        instead lands beside whatever directory the sweep was started from, and the
        sweep closes by printing an absolute path the operator never typed. The
        working directory is a foreign directory OUTSIDE the repo, so the sweep
        runs with the repo as CWD: a test that chdir'ed the process into the shell's
        tree would run a real pipeline from there and write the repo's
        ``logs_generate/`` under a sibling test's feet.
        """
        root = REPO_ROOT / "test_output" / "integration_test" / f"timing_{tmp_path.name}"
        monkeypatch.setattr(
            harness,
            "_resolve_output_dir",
            lambda job_yaml, spec_override: root / "runs" / job_yaml.stem,
        )
        specs = root / "specs"
        try:
            _copy_batch(specs)
            outside = tmp_path / "elsewhere"
            outside.mkdir()
            monkeypatch.chdir(outside)
            capsys.readouterr()

            code = harness.main([str(specs), "--no-plots", "--timing-csv", "r4_relative.csv"])

            captured = capsys.readouterr().out
            written = REPO_ROOT / "r4_relative.csv"
            assert code == 0
            assert not (outside / "r4_relative.csv").exists()
            assert written.is_file(), "the CSV must land in the repo, like PATH does"
            assert "[OK] Timing CSV: r4_relative.csv" in captured
        finally:
            (REPO_ROOT / "r4_relative.csv").unlink(missing_ok=True)
            shutil.rmtree(root, ignore_errors=True)

    def test_history_grows_across_sweeps_and_fresh_resets(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Two sweeps leave two run_ids; a ``--fresh`` sweep leaves one."""
        _copy_batch(tmp_path / "specs")
        csv_path = out / "timing.csv"
        capsys.readouterr()

        harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(csv_path)])
        harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(csv_path)])
        capsys.readouterr()
        rows = _rows(csv_path)
        assert len(rows) == 6
        assert len({row["run_id"] for row in rows}) == 2
        assert [row["index"] for row in rows] == ["1", "2", "3", "1", "2", "3"]

        harness.main(
            [
                str(tmp_path / "specs"),
                "--no-plots",
                "--timing-csv",
                str(csv_path),
                "--fresh-timing-csv",
            ]
        )
        capsys.readouterr()
        rows = _rows(csv_path)
        assert len(rows) == 3
        assert len({row["run_id"] for row in rows}) == 1

    def test_report_reset_keeps_the_timing_csv(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """The default report wipe leaves the timing history (and index) alone.

        Without ``--keep-old-report-dir`` every run clears its own
        ``generation_report/`` first; the CSV is a sweep-level artifact written
        next to those directories, so the history a shop collects over a week
        survives the wipe (the sweep's ``index.html`` does).
        """
        _copy_batch(tmp_path / "specs")
        csv_path = out / "timing.csv"
        capsys.readouterr()

        harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(csv_path)])
        (out / "index.html").write_text("<html></html>", encoding="utf-8")
        harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(csv_path)])

        capsys.readouterr()
        assert len(_rows(csv_path)) == 6
        assert (out / "index.html").is_file()
        assert (out / "jobset_exp_a" / "generation_report" / "report.json").is_file()

    def test_an_unwritable_csv_never_fails_the_sweep(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """The sweep's exit code is the pipeline's verdict, not the CSV's.

        The shop's usual way to hit this is the CSV open in a spreadsheet on the
        plotter PC: the rows cannot be written and every run passed. The sweep
        says so once, at the end, and still exits on the pipeline.
        """
        _copy_batch(tmp_path / "specs")
        blocked = out / "timing.csv"
        blocked.mkdir(parents=True)
        capsys.readouterr()

        code = harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(blocked)])

        captured = capsys.readouterr().out
        assert code == 0
        assert blocked.is_dir()
        assert captured.count("[WARN] Timing CSV not written") == 1
        assert "[OK] Timing CSV:" not in captured

    def test_failing_run_is_recorded_as_fail(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A spec that aborts yields a FAIL row with its exit code and reason."""
        (tmp_path / "specs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "specs" / "broken.yaml").write_text(
            "name: Broken\ncutter_diameter: 0.06\n", encoding="utf-8"
        )
        csv_path = out / "timing.csv"
        capsys.readouterr()

        code = harness.main([str(tmp_path / "specs"), "--no-plots", "--timing-csv", str(csv_path)])

        capsys.readouterr()
        assert code == 1
        (row,) = _rows(csv_path)
        assert row["status"] == "FAIL"
        assert row["exit_code"] == "1"
        assert float(row["duration_s"]) > 0


class TestSingleSpecModeWiring:
    """A single-file run appends exactly one row."""

    def test_single_spec_appends_one_row(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """One YAML, one row - the same schema the sweep writes."""
        spec = _copy_batch(tmp_path / "specs")
        csv_path = out / "timing.csv"
        capsys.readouterr()

        code = harness.main([str(spec), "--no-plots", "--timing-csv", str(csv_path)])

        capsys.readouterr()
        assert code == 0
        (row,) = _rows(csv_path)
        assert row["index"] == "1"
        assert row["kind"] == "jobset"
        assert row["status"] == "PASS"
        assert float(row["duration_s"]) > 0
        # The harness's wall time brackets the pipeline's own seconds.
        assert float(row["job_duration_s"]) <= float(row["duration_s"])
        assert float(row["overhead_s"]) >= 0.0

    def test_successive_single_runs_append(
        self, harness: Any, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A script looping over specs builds one history file."""
        spec = _copy_batch(tmp_path / "specs")
        csv_path = out / "timing.csv"
        capsys.readouterr()

        harness.main([str(spec), "--no-plots", "--timing-csv", str(csv_path)])
        harness.main([str(spec), "--no-plots", "--timing-csv", str(csv_path)])

        capsys.readouterr()
        rows = _rows(csv_path)
        assert len(rows) == 2
        assert len({row["run_id"] for row in rows}) == 2

    def test_the_default_run_names_the_spec_it_ran(
        self, harness: Any, out: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A no-argument run records the spec it executed, not a blank cell.

        The consumers key rows by ``spec`` (``iteration_report.py``, the docs'
        ranking snippet), so a blank cell would gather every default run under
        the empty string and hide which pipeline produced them.
        """
        csv_path = out / "timing.csv"
        capsys.readouterr()

        code = harness.main(["--no-plots", "--timing-csv", str(csv_path)])

        capsys.readouterr()
        assert code == 0
        (row,) = _rows(csv_path)
        assert row["spec"] == "tests_deps/test123_spec.yaml"
        assert row["kind"] == "job"
        assert row["status"] == "PASS"


class TestCliSurface:
    """The new switches are documented and validated."""

    def test_usage_lists_the_timing_flags(self, harness: Any) -> None:
        """``--help`` names every timing switch and its default path."""
        usage = harness._usage()

        assert "--timing-csv PATH" in usage
        assert "--fresh-timing-csv" in usage
        assert "--no-timing-csv" in usage
        assert "test_output/integration_test/timing.csv" in usage

    def test_timing_csv_accepts_the_equals_form(
        self, harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """``--timing-csv=PATH`` is what people type in a shell.

        A flag loop that compares whole argv items sends it to the unknown-option
        validator, so the message blames a flag that IS supported.
        """
        spec = _copy_batch(tmp_path / "specs")
        csv_path = tmp_path / "timing.csv"
        capsys.readouterr()

        code = harness.main([str(spec), "--no-plots", f"--timing-csv={csv_path}"])

        captured = capsys.readouterr()
        assert code == 0
        assert "Unrecognized option" not in captured.err
        assert csv_path.is_file()
        assert f"[OK] Timing CSV: {csv_path}" in captured.out

    def test_timing_csv_without_a_path_exits_two(
        self, harness: Any, capsys: pytest.CaptureFixture
    ) -> None:
        """``--timing-csv`` with no value is a usage error, not a crash."""
        code = harness.main(["--timing-csv"])

        captured = capsys.readouterr()
        assert code == 2
        assert "--timing-csv requires a path" in captured.err
        assert "Usage: run_integration_test.py" in captured.err

    def test_unknown_option_still_exits_two(
        self, harness: Any, capsys: pytest.CaptureFixture
    ) -> None:
        """Adding the flags did not loosen the existing validation."""
        code = harness.main(["--no-timing-csvv"])

        captured = capsys.readouterr()
        assert code == 2
        assert "Unrecognized option(s)" in captured.err

    def test_recorder_is_off_when_the_path_is_none(self, harness: Any) -> None:
        """``_open_timing_recorder`` is the single place ``--no-timing-csv`` acts."""
        assert harness._open_timing_recorder(None, fresh=False) is None
        assert harness._open_timing_recorder(Path("x.csv"), fresh=True) is not None

    def test_report_prints_nothing_without_rows(
        self, harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A sweep that recorded nothing prints no CSV line."""
        harness._report_timing_csv(None)
        harness._report_timing_csv(harness._TimingRecorder.open(tmp_path / "timing.csv"))

        assert capsys.readouterr().out == ""
