"""Jobset routing tests for ``scripts/run_integration_test.py``.

Pins the auto-detection contract of ``docs/plans/jobset-autodetect.md``:
a YAML whose root element is ``jobset`` runs through the batch pipeline at
every call site the harness accepts - a single file, a directory sweep, and
the no-argument default - so ``--jobset`` is an optional explicit alias
(``--jobset <dir>`` takes only the sets in a folder; ``--help`` and the
usage-error paths keep the flag documented). The batch pipeline itself is
pinned by ``tests/test_run_integration_report.py`` and
``tests/test_cli.py::TestCliJobset``; this file runs ``main()`` and inspects
only the routing artifacts - which run document (``jobset.json`` vs a plain
``report.json``) the sweep leaves behind.

Every run's output lands in a per-test sandbox under the harness's native
repo output root (``test_output/integration_test/``, gitignored via the
``*_output`` rule) and is deleted after the test, namespaced by spec stem
exactly like the harness default - the harness resolves exported paths
relative to the repo, so output CANNOT move outside the working tree.
The fixture specs are the frozen
``tests_deps`` batch (root ``jobset_export_batch.yaml``; members
``jobset_exp_a.yaml`` / ``jobset_exp_b.yaml``), paths resolving relative to
the jobset file - so a test copies the set into a temp directory to exercise
directory mode with relative members.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path
from typing import Any, Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "run_integration_test.py"
FIXTURES = REPO_ROOT / "tests_deps"
JOBSET_FIXTURE = "jobset_export_batch.yaml"


def _load_module() -> Any:
    """Load the harness script as a module (it is not an importable package).

    Returns:
        The executed ``run_integration_test`` module object.
    """
    spec = importlib.util.spec_from_file_location("plt_run_integration_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness() -> Any:
    """The harness module, loaded once for the file."""
    return _load_module()


def _read_json(path: Path) -> Dict[str, Any]:
    """Read a written JSON document as a mapping."""
    document: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


@pytest.fixture
def out(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give every run a per-test sandbox under the harness's output root.

    The harness derives each run's artifacts root from
    :func:`_resolve_output_dir` (default: ``test_output/integration_test/``
    in the repo, namespaced by the spec's stem) and prints exported paths
    relative to the repo, so the sandbox stays inside that gitignored tree -
    unique per test (keyed on ``tmp_path``) and removed afterwards.

    Returns:
        The sandbox output root the run writes under.
    """
    root = REPO_ROOT / "test_output" / "integration_test" / f"itest_{tmp_path.name}"
    monkeypatch.setattr(
        harness,
        "_resolve_output_dir",
        lambda job_yaml, spec_override: root / job_yaml.stem,
    )
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _copy_batch(dir: Path) -> Path:
    """Copy the frozen two-member batch fixture into ``dir``.

    Args:
        dir: Destination directory (created if missing).

    Returns:
        Path of the copied jobset YAML.
    """
    dir.mkdir(parents=True, exist_ok=True)
    for name in (JOBSET_FIXTURE, "jobset_exp_a.yaml", "jobset_exp_b.yaml"):
        shutil.copy(FIXTURES / name, dir / name)
    return dir / JOBSET_FIXTURE


def _minimal_spec(path: Path) -> Path:
    """Write a copy of a frozen member spec (a valid single-job YAML).

    Args:
        path: Destination path for the spec copy.

    Returns:
        The written path.
    """
    path.write_bytes((FIXTURES / "jobset_exp_a.yaml").read_bytes())
    return path


class TestDetectAtEveryCallSite:
    """The auto-detection contract: every path form sees the ``jobset`` root."""

    def test_single_jobset_file_without_flag_is_batched(
        self, harness: Any, out: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A jobset file as the bare positional runs the batch pipeline.

        Before auto-detection this invocation printed the
        ``passed a jobset file to the single-job runner`` refusal and exited
        1; the plan's core requirement is that it now exits 0 with the batch
        manifest, exactly like the flagged form.
        """
        code = harness.main([str(FIXTURES / JOBSET_FIXTURE), "--no-plots"])
        assert code == 0
        report_dir = out / JOBSET_FIXTURE.removesuffix(".yaml") / "generation_report"
        manifest = _read_json(report_dir / "jobset.json")
        assert [job["name"] for job in manifest["jobs"]] == ["Export Alpha", "Export Beta"]
        batch_report = _read_json(report_dir / "report.json")
        assert batch_report["job"]["status"] == "success"
        assert batch_report["job"]["job_id"] == "Export_Batch"
        assert "Batch manifest:" in capsys.readouterr().out

    def test_mixed_directory_runs_specs_and_batches_sets(
        self, harness: Any, out: Path, tmp_path: Path
    ) -> None:
        """A plain directory sweep classifies every YAML it finds.

        The members and the set all sit at the sweep's top level (the scan is
        non-recursive, sorted): each member runs the single-job path and the
        set the batch pipeline - one sweep, both pipelines, exit 0, each run
        reporting under its own ``<stem>/generation_report`` namespace.
        """
        for name in ("jobset_exp_a.yaml", "jobset_exp_b.yaml"):
            shutil.copy(FIXTURES / name, tmp_path / name)
        _minimal_spec(tmp_path / "solo_spec.yaml")
        batch = _copy_batch(tmp_path)
        batch.rename(tmp_path / "zz_batch.yaml")
        code = harness.main([str(tmp_path), "--no-plots"])
        assert code == 0
        batch_report = _read_json(out / "zz_batch" / "generation_report" / "report.json")
        assert batch_report["job"]["job_id"] == "Export_Batch"
        assert (out / "zz_batch" / "generation_report" / "jobset.json").is_file()
        solo_report = _read_json(out / "solo_spec" / "generation_report" / "report.json")
        assert solo_report["job"]["job_id"] == "Export_Alpha"


class TestJobsetRouting:
    """Flag behaviour around the auto-detected default."""

    def test_run_reclassifies_a_file_passed_with_the_explicit_flag(
        self, harness: Any, out: Path
    ) -> None:
        """``--jobset <file>`` still routes a FILE to the batch runner.

        The flag path re-probes the file it names: an explicit
        ``--jobset <jobset file>`` is the flagged spelling of the auto-detected
        run, and the flag is consumed, never passed on as a target.
        """
        code = harness.main([str(FIXTURES / JOBSET_FIXTURE), "--jobset", "--no-plots"])
        assert code == 0
        manifest = _read_json(
            out / JOBSET_FIXTURE.removesuffix(".yaml") / "generation_report" / "jobset.json"
        )
        assert len(manifest["jobs"]) == 2

    def test_run_single_spec_without_flag_is_unchanged(self, harness: Any, out: Path) -> None:
        """A job spec positional never enters the batch path (no ``jobset.json``)."""
        code = harness.main([str(FIXTURES / "jobset_exp_a.yaml"), "--no-plots"])
        assert code == 0
        report_dir = out / "jobset_exp_a" / "generation_report"
        assert not (report_dir / "jobset.json").exists()
        assert _read_json(report_dir / "report.json")["job"]["job_id"] == "Export_Alpha"

    def test_run_skips_plain_job_specs_in_jobset_directory_mode(
        self, harness: Any, out: Path, tmp_path: Path
    ) -> None:
        """``--jobset <dir>`` sweeps only files whose root is ``jobset``.

        A plain spec beside the set is skipped, so the batch ``report.json``
        carries the composite batch identity alone - the spec's own ``job_id``
        never appears in the report the flagged sweep writes.
        """
        _copy_batch(tmp_path)
        _minimal_spec(tmp_path / "plain_spec.yaml")
        code = harness.main([str(tmp_path), "--jobset", "--no-plots"])
        assert code == 0
        report_dir = out / "jobset_export_batch" / "generation_report"
        assert _read_json(report_dir / "report.json")["job"]["job_id"] == "Export_Batch"
        assert (report_dir / "jobset.json").is_file()
        assert not (out / "plain_spec").exists()  # the plain spec was skipped

    def test_run_jobset_defaults_to_the_shipped_jobset_dir(self, harness: Any, out: Path) -> None:
        """No path at all runs the shipped batch directory in batch mode.

        ``--jobset`` with no positional selects the default directory, which
        holds only sets, so the artifacts prove batch mode ran; the patched
        output root keeps every byte under the temp dir.
        """
        code = harness.main(["--jobset", "--no-plots"])
        assert code == 0
        manifests = sorted(out.rglob("jobset.json"))
        assert manifests, "the default jobset directory wrote no batch manifest"
        for manifest_path in manifests:
            assert len(_read_json(manifest_path)["jobs"]) >= 2


class TestJobsetArgParsing:
    """Usage-error surfaces the flag keeps after going optional."""

    def test_two_paths_with_jobset_is_a_usage_error(
        self, harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """``--jobset`` takes at most one path."""
        code = harness.main(["--jobset", str(tmp_path / "a.yaml"), str(tmp_path / "b.yaml")])
        assert code == 2
        assert "--jobset takes at most one path" in capsys.readouterr().err

    def test_unknown_option_is_a_usage_error(
        self, harness: Any, capsys: pytest.CaptureFixture
    ) -> None:
        """An unrecognized option exits 2 with the usage text."""
        code = harness.main(["--nope", "--no-plots"])
        assert code == 2
        assert "Unrecognized option(s): --nope" in capsys.readouterr().err

    def test_help_documents_the_optional_flag(
        self, harness: Any, capsys: pytest.CaptureFixture
    ) -> None:
        """``--help`` exits 0 and documents ``--jobset`` as the optional alias."""
        code = harness.main(["--help"])
        assert code == 0
        usage = capsys.readouterr().out
        assert "--jobset" in usage
        assert "auto-detected" in usage
