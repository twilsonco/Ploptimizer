"""Tests for PLT-Optimizer CLI routing and subcommands.

These tests cover:
- Main entry point argument parsing
- Subcommand routing (optimize, generate, watch)
- Help text display
- Error handling for missing commands
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest

from plt_optimizer.generate import vectorize

#: Fixture roots for the jobset end-to-end tests (paths are cwd-relative,
#: which is the pytest rootdir; the repo's real config is used on purpose so
#: the run exercises the production cascade).
FIXTURES = Path("tests_deps")
REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_CONFIG = Path("job-config.json")


def _read_json(path: Path) -> Dict[str, Any]:
    """Read a written JSON document as a mapping."""
    document: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


class TestMainEntryPoint:
    """Tests for the main.py entry point routing."""

    def test_missing_subcommand_exits_with_help(self, capsys: pytest.CaptureFixture) -> None:
        """Test that running without a subcommand shows help and exits."""
        with patch.object(sys, "argv", ["plt-optimizer"]):
            with pytest.raises(SystemExit) as exc_info:
                from main import main

                main()

        # Should exit with error code (argparse returns 2 for usage errors)
        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        # argparse writes usage errors to stderr; subcommands appear in the usage line
        combined = captured.out + captured.err
        # Help should contain the subcommands
        assert "optimize" in combined
        assert "generate" in combined
        assert "watch" in combined

    def test_optimize_subcommand_routes_correctly(self) -> None:
        """Test that 'optimize' command routes to optimize.run()."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "optimize", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        # Help should display optimize-specific options
        assert exc_info.value.code == 0

    def test_generate_subcommand_routes_correctly(self) -> None:
        """Test that 'generate' command routes to generate.run()."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "generate", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        # Help should display generate-specific options
        assert exc_info.value.code == 0

    def test_watch_subcommand_routes_correctly(self) -> None:
        """Test that 'watch' command routes to watch.run()."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "watch", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        # Help should display watch-specific options
        assert exc_info.value.code == 0


class TestOptimizeSubcommand:
    """Tests for the optimize subcommand argument parsing."""

    def test_optimize_requires_input_file(self, capsys: pytest.CaptureFixture) -> None:
        """Test that optimize requires an input file argument."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "optimize"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        assert exc_info.value.code != 0
        captured = capsys.readouterr()
        # argparse writes usage errors to stderr
        combined = (captured.out + captured.err).lower()
        # Should mention missing argument or show usage
        assert "error" in combined or "argument" in combined

    def test_optimize_accepts_input_file(self) -> None:
        """Test that optimize accepts a valid input file path."""
        from plt_optimizer.cli.optimize import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        # Should not raise
        args = parser.parse_args(["input.plt"])
        assert args.input == Path("input.plt")

    def test_optimize_output_argument(self) -> None:
        """Test that optimize accepts -o/--output argument."""
        from plt_optimizer.cli.optimize import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(["input.plt", "-o", "output.plt"])
        assert args.output == Path("output.plt")

    def test_optimize_fast_mode_flag(self) -> None:
        """Test that optimize accepts --fast-mode flag."""
        from plt_optimizer.cli.optimize import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(["input.plt", "--fast-mode"])
        assert args.fast_mode is True


class TestGenerateSubcommand:
    """Tests for the generate subcommand argument parsing."""

    def test_generate_requires_spec_file(self, capsys: pytest.CaptureFixture) -> None:
        """Test that generate requires a specification file.

        The positional is optional (``--jobset`` can replace it), so the
        contract is enforced by the dispatcher: a bare ``generate`` prints the
        usage line and returns non-zero instead of exiting at parse time.
        """
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "generate"]):
            assert main() != 0

        err = capsys.readouterr().err
        assert "Missing the job specification path" in err
        assert "--jobset" in err

    def test_generate_accepts_jobset_flag(self) -> None:
        """``--jobset`` parses as a path and leaves the positional unset."""
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(["--jobset", "batch.yaml"])
        assert args.jobset == Path("batch.yaml")
        assert args.spec is None

    def test_generate_jobset_runs_the_jobset_pipeline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """End to end: ``generate --jobset`` packs the set, writes shared per-cutter
        PLTs, one report per member, ``jobset.json`` and the batch report.

        Runs with the repo's real ``job-config.json``/``tools.json`` and the
        two-member export fixture, plots disabled (matplotlib is not a CLI
        requirement on the Win7 target). The cwd is redirected into ``tmp_path``
        so the run's ``./logs_generate`` directory does not pollute the repo.
        """
        from main import main

        work = tmp_path / "cwd"
        work.mkdir()
        monkeypatch.chdir(work)
        out_dir = tmp_path / "out"

        argv = [
            "plt-optimizer",
            "generate",
            "--jobset",
            str(REPO_ROOT / FIXTURES / "jobset_export_batch.yaml"),
            "--job-config",
            str(REPO_ROOT / REPO_CONFIG),
            "--tools",
            str(REPO_ROOT / "tools.json"),
            "-o",
            str(out_dir),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        assert main() == 0
        assert "Generated jobset" in capsys.readouterr().out

        report_dir = out_dir / "generation_report"
        manifest = _read_json(report_dir / "jobset.json")
        batch_report = _read_json(report_dir / "report.json")
        assert batch_report["job"]["status"] == "success"
        assert batch_report["job"]["job_id"] == "Export_Batch"
        assert batch_report["job"]["spec_path"].endswith("jobset_export_batch.yaml")
        # The batch report keeps the composite ids (the set's namespace).
        assert [label["id"] for label in batch_report["labels"]] == [
            "Export_Alpha::main",
            "Export_Alpha::second",
            "Export_Beta::main",
        ]
        assert batch_report["usage"]["distance"]["by_job"]
        jobset_rows = batch_report["jobset"]["jobs"]
        assert [row["job_key"] for row in jobset_rows] == ["Export_Alpha", "Export_Beta"]

        plt_dir = out_dir / "plt"
        shared = sorted(p.name for p in plt_dir.glob("*.plt"))
        assert len(shared) >= 2
        # Layers merge by tool, so a shared layer is named for the batch and a
        # layer a member owns alone keeps that member's name - both spellings
        # have to show up in one batch's file set.
        assert any("Export_Alpha" in name for name in shared)
        assert any("Export_Beta" in name for name in shared)

        for entry in manifest["jobs"]:
            job_report = _read_json(out_dir / entry["report"])
            assert job_report["job"]["name"] == entry["name"]
            assert job_report["job"]["status"] == "success"
            # A member's ids are its own (the composite namespace is stripped).
            assert [label["id"] for label in job_report["labels"]] == [
                label["id"].split("::")[-1] for label in job_report["labels"]
            ]
            # A member's report DOES carry by_job, holding exactly its own row:
            # its toolpath is measured out of the batch's merged files, so the
            # per-job breakdown is what separates its share of a shared run.
            member_rows = job_report["usage"]["distance"].get("by_job") or []
            assert [row["job"] for row in member_rows] == [entry["job_key"]]

    def test_generate_detects_a_positional_jobset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A positional YAML with a ``jobset`` root routes to the batch runner.

        ``--jobset`` is no longer required: the dispatcher probes the root
        element (``plt_optimizer.generate.jobset.is_jobset_file``) and hands
        the path to the jobset runner with the positional cleared, so the
        flagless invocation is byte-identical to the flagged one.
        """
        from main import main
        from plt_optimizer.cli import generate as generate_cli

        seen: list[argparse.Namespace] = []

        def _record(args: argparse.Namespace) -> int:
            seen.append(args)
            return 0

        monkeypatch.setattr(generate_cli, "_run_generate_jobset", _record)
        jobset = REPO_ROOT / FIXTURES / "jobset_export_batch.yaml"
        monkeypatch.setattr(sys, "argv", ["plt-optimizer", "generate", str(jobset)])
        assert main() == 0
        assert len(seen) == 1
        assert seen[0].jobset == jobset
        assert seen[0].spec is None

    def test_generate_positional_job_spec_is_not_jobset_routed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A positional job spec (no ``jobset`` root) never enters the batch runner."""
        from main import main
        from plt_optimizer.cli import generate as generate_cli

        calls: list[argparse.Namespace] = []

        def _record(args: argparse.Namespace) -> int:
            calls.append(args)
            return 0

        monkeypatch.setattr(generate_cli, "_run_generate_jobset", _record)
        work = tmp_path / "cwd"
        work.mkdir()
        monkeypatch.chdir(work)
        spec = work / "a.yaml"
        spec.write_text("name: A\n", encoding="utf-8")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "plt-optimizer",
                "generate",
                str(spec),
                "--job-config",
                str(REPO_ROOT / REPO_CONFIG),
                "--tools",
                str(REPO_ROOT / "tools.json"),
            ],
        )
        # The spec is intentionally minimal (fails schema validation); the
        # point is the routing: it reached the single-job path, not batch.
        assert main() != 0
        assert calls == []

    def test_generate_positional_jobset_runs_the_batch_pipeline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """End to end: ``generate batch.yaml`` (no flag) == ``generate --jobset batch.yaml``.

        Mirrors :meth:`test_generate_jobset_runs_the_jobset_pipeline` with the
        jobset passed as the positional spec: same batch manifest, batch
        report (whose ``spec_path`` is the jobset file), per-member reports
        and shared per-cutter PLTs.
        """
        from main import main

        work = tmp_path / "cwd"
        work.mkdir()
        monkeypatch.chdir(work)
        out_dir = tmp_path / "out"

        argv = [
            "plt-optimizer",
            "generate",
            str(REPO_ROOT / FIXTURES / "jobset_export_batch.yaml"),
            "--job-config",
            str(REPO_ROOT / REPO_CONFIG),
            "--tools",
            str(REPO_ROOT / "tools.json"),
            "-o",
            str(out_dir),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        assert main() == 0
        assert "Generated jobset" in capsys.readouterr().out

        report_dir = out_dir / "generation_report"
        manifest = _read_json(report_dir / "jobset.json")
        batch_report = _read_json(report_dir / "report.json")
        assert batch_report["job"]["status"] == "success"
        assert batch_report["job"]["job_id"] == "Export_Batch"
        assert batch_report["job"]["spec_path"].endswith("jobset_export_batch.yaml")
        assert [row["job_key"] for row in batch_report["jobset"]["jobs"]] == [
            "Export_Alpha",
            "Export_Beta",
        ]
        for entry in manifest["jobs"]:
            job_report = _read_json(out_dir / entry["report"])
            assert job_report["job"]["status"] == "success"
        assert sorted((out_dir / "plt").glob("*.plt"))

    def test_generate_jobset_rejects_a_job_spec_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """``--jobset`` and the positional spec are mutually exclusive."""
        from main import main

        jobset = tmp_path / "batch.yaml"
        jobset.write_text("jobset:\n  - job: a.yaml\n", encoding="utf-8")
        spec = tmp_path / "a.yaml"
        spec.write_text("name: A\n", encoding="utf-8")
        monkeypatch.setattr(
            sys, "argv", ["plt-optimizer", "generate", str(spec), "--jobset", str(jobset)]
        )
        assert main() != 0
        assert "mutually exclusive" in capsys.readouterr().err

    def test_generate_accepts_spec_file(self) -> None:
        """Test that generate accepts a spec file path."""
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(["spec.yaml"])
        assert args.spec == Path("spec.yaml")

    def test_generate_output_is_directory(self) -> None:
        """-o parses as an output directory (default None -> spec parent)."""
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(["spec.yaml", "-o", "/tmp/out"])
        assert args.output == Path("/tmp/out")

        args = parser.parse_args(["spec.yaml"])
        assert args.output is None

    def test_generate_no_plots_flag(self) -> None:
        """--no-plots defaults to False (plots on) and flips with the flag."""
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        assert parser.parse_args(["spec.yaml"]).no_plots is False
        assert parser.parse_args(["spec.yaml", "--no-plots"]).no_plots is True

    def test_generate_default_plots_flag(self) -> None:
        """--default-plots is an opt-in flag, off by default."""
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        assert parser.parse_args(["spec.yaml"]).default_plots is False
        assert parser.parse_args(["spec.yaml", "--default-plots"]).default_plots is True

    def test_generate_keep_old_output_dir_flags(self) -> None:
        """Every artifact directory is wiped by default; each flag opts out.

        The three switches are independent: keeping the old sheets is not a
        reason to keep the old proofs, and all three default to the wipe.
        """
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        defaults = parser.parse_args(["spec.yaml"])
        assert defaults.keep_old_plt_dir is False
        assert defaults.keep_old_pdf_dir is False
        assert defaults.keep_old_report_dir is False

        for flag, attribute in (
            ("--keep-old-plt-dir", "keep_old_plt_dir"),
            ("--keep-old-pdf-dir", "keep_old_pdf_dir"),
            ("--keep-old-report-dir", "keep_old_report_dir"),
        ):
            parsed = parser.parse_args(["spec.yaml", flag])
            assert getattr(parsed, attribute) is True
            others = [
                name
                for name in (
                    "keep_old_plt_dir",
                    "keep_old_pdf_dir",
                    "keep_old_report_dir",
                )
                if name != attribute
            ]
            assert all(getattr(parsed, name) is False for name in others)

    def test_sanitize_job_id(self) -> None:
        """Job names transliterate and reduce to letters, digits, underscores."""
        from plt_optimizer.cli.generate import _sanitize_job_id

        assert _sanitize_job_id("Complex Plant Signage - Batch 42") == (
            "Complex_Plant_Signage_Batch_42"
        )
        assert _sanitize_job_id("  Hello   World!  ") == "Hello_World"
        assert _sanitize_job_id("a/b\\c:d*e") == "a_b_c_d_e"
        assert _sanitize_job_id("keep.dots-and_9") == "keep_dots_and_9"
        # International characters transliterate to ASCII.
        assert _sanitize_job_id("Café Sign #3 (2x4)") == "Cafe_Sign_3_2x4"
        assert _sanitize_job_id("Ñoño 日本語") == "Nono"
        # Scripts with no ASCII form fall back to the default id.
        assert _sanitize_job_id("日本語") == "job"
        assert _sanitize_job_id("!!!") == "job"
        assert _sanitize_job_id("") == "job"
        # Windows device names stay openable on the plotter PC.
        assert _sanitize_job_id("con") == "con_"

    def test_generate_writes_per_cutter_dir_output(self, tmp_path: Path) -> None:
        """run() writes per-cutter PLTs under <output>/plt with job-id names."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "cli_spec.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Cli Smoke Job\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hello\n"
            "          text_height: 0.5\n"
        )

        out_dir = tmp_path / "out"

        class MockArgs:
            spec = spec_file
            output = out_dir
            verbose = False
            no_plots = True
            default_plots = False
            tools = Path("tools.json")
            job_config = None
            fast_mode = False

        assert run(MockArgs()) == 0

        plt_files = sorted(p.name for p in (out_dir / "plt").iterdir())
        assert plt_files, "no per-cutter PLT files written"
        assert all(name.endswith("_Cli_Smoke_Job.plt") for name in plt_files)
        assert any("_txt_" in name for name in plt_files)
        assert any("_bh_" in name for name in plt_files)
        # --no-plots: no PDF previews.
        assert not (out_dir / "pdf").exists() or not list((out_dir / "pdf").iterdir())

    def test_generate_sanitizes_and_caps_output_names(self, tmp_path: Path) -> None:
        """Dirty job names produce safe, controller-length-capped PLT names."""
        from plt_optimizer.cli.generate import run
        from plt_optimizer.core.filenames import MAX_PLOT_FILENAME_CHARS

        spec_file = tmp_path / "cli_spec.yaml"
        spec_file.write_text(
            "job:\n"
            '  name: "Café Sign #3 (2x4) — ' + "long" * 12 + '"\n'
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "      material: wk(uv)\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      material: wk(uv)\n"
            "      content:\n"
            "        - text: Hello\n"
            "          text_height: 0.5\n",
            # The spec loader reads UTF-8; writing with the locale default
            # (cp1252 on Windows) would mangle the non-ASCII job name.
            encoding="utf-8",
        )

        out_dir = tmp_path / "out"

        class MockArgs:
            spec = spec_file
            output = out_dir
            verbose = False
            no_plots = True
            default_plots = False
            tools = Path("tools.json")
            job_config = None
            fast_mode = False

        assert run(MockArgs()) == 0

        plt_files = sorted(p.name for p in (out_dir / "plt").iterdir())
        assert plt_files, "no per-cutter PLT files written"
        for name in plt_files:
            # Letters, digits, underscores and the single extension dot only.
            assert set(name) <= set(
                "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_."
            ), name
            assert len(name) <= MAX_PLOT_FILENAME_CHARS, name
        # The material tag is sanitized too (wk(uv) -> wk_uv).
        assert all("wk_uv" in name for name in plt_files)


class TestWatchSubcommand:
    """Tests for the watch subcommand argument parsing."""

    def test_watch_requires_watch_dir(self, capsys: pytest.CaptureFixture) -> None:
        """Test that watch requires --watch-dir."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "watch"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        assert exc_info.value.code != 0
        captured = capsys.readouterr()
        # argparse writes usage errors to stderr
        combined = (captured.out + captured.err).lower()
        # Should mention missing required argument
        assert "error" in combined or "--watch-dir" in combined

    def test_watch_accepts_watch_dir(self) -> None:
        """Test that watch accepts --watch-dir argument."""
        from plt_optimizer.cli.watch import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(["--watch-dir", "/some/path"])
        assert args.watch_dir == Path("/some/path")

    def test_watch_accepts_all_arguments(self) -> None:
        """Test parsing of all valid watch arguments."""
        from plt_optimizer.cli.watch import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        args = parser.parse_args(
            [
                "--watch-dir",
                "/watch",
                "--output-dir",
                "/output",
                "--log-dir",
                "/logs",
                "--processed-dir",
                "/archive",
                "--fast-mode",
                "--debug-save-files",
            ]
        )

        assert args.watch_dir == Path("/watch")
        assert args.output_dir == Path("/output")
        assert args.log_dir == Path("/logs")
        assert args.processed_dir == Path("/archive")
        assert args.fast_mode is True
        assert args.debug_save_files is True


class TestCLIIntegration:
    """Integration tests for CLI routing."""

    def test_generate_stub_runs(self, tmp_path: Path) -> None:
        """Test that generate stub executes and returns success."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "test_spec.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Stub Test\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hello\n"
            "          text_height: 0.5\n"
        )

        class MockArgs:
            spec = spec_file
            output = None
            verbose = False
            no_plots = True
            default_plots = False
            tools = Path("tools.json")
            job_config = None
            fast_mode = False

        result = run(MockArgs())
        assert result == 0

    def test_generate_expands_replacement_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A replacement_text_file template expands via the generate CLI.

        Per the schema contract, expand_job_spec() must run between
        parse_yaml() and resolve_job_spec(); a 2-line data file against a
        single template label must yield 2 static labels (not an
        unexpanded template reaching the resolver).
        """
        from plt_optimizer.cli.generate import run

        (tmp_path / "r.txt").write_text("ALPHA\nBETA\n", encoding="utf-8")
        spec_file = tmp_path / "repl_spec.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Repl Cli Job\n"
            "  text_height: 0.3\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: tmpl\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      replacement_text_file: r.txt\n"
            "      content:\n"
            "        - text: PLACEHOLDER\n"
            "          text_height: 0.5\n",
            encoding="utf-8",
        )

        out_dir = tmp_path / "out"

        class MockArgs:
            spec = spec_file
            output = out_dir
            verbose = False
            no_plots = True
            default_plots = False
            tools = Path("tools.json")
            job_config = None
            fast_mode = False

        assert run(MockArgs()) == 0

        # Post-expansion count: 2 instances (tmpl_0000, tmpl_0001), not 1 template.
        # The count lives in the report (the stdout carries one summary line).
        report = json.loads(
            (out_dir / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["summary"]["labels"] == 2
        assert len(report["labels"]) == 2

        plt_files = list((out_dir / "plt").glob("*.plt"))
        assert plt_files, "no per-cutter PLT files written"

    def test_generate_missing_replacement_file_fails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A template pointing at a missing data file aborts with exit code 1."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "repl_spec.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Missing Repl Job\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: tmpl\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      replacement_text_file: missing.txt\n"
            "      content:\n"
            "        - text: PLACEHOLDER\n",
            encoding="utf-8",
        )

        class MockArgs:
            spec = spec_file
            output = tmp_path / "out"
            verbose = False
            no_plots = True
            default_plots = False
            tools = Path("tools.json")
            job_config = None
            fast_mode = False

        assert run(MockArgs()) == 1
        captured = capsys.readouterr()
        assert "replacement text file" in captured.err.lower()


def _zigzag_path(base_y: int) -> str:
    """Build a many-facet zigzag stroke (classified as TEXT by the Profiler).

    Args:
        base_y: Y coordinate of the path's baseline in plot units.

    Returns:
        HPGL fragment with one PU followed by 40 tiny PD segments.
    """
    pts = ";".join(f"PD{x * 20},{base_y + (15 if x % 2 else 0)}" for x in range(1, 41))
    return f"PU0,{base_y};{pts};"


def _write_text_plt(directory: Path, name: str = "text.plt", paths: int = 2) -> Path:
    """Write a small hand-made text-like PLT (zigzags) into ``directory``.

    Args:
        directory: Directory to write into (always a tmp_path subtree).
        name: File name for the PLT.
        paths: Number of zigzag stroke paths to emit.

    Returns:
        Path to the written PLT file.
    """
    body = "".join(_zigzag_path(i * 100) for i in range(paths))
    plt_path = directory / name
    plt_path.write_text(f"IN;SP1;{body}PU0,0;SP;IN;", encoding="utf-8")
    return plt_path


def _write_structural_plt(directory: Path, name: str = "grid.plt") -> Path:
    """Write a structural PLT (five long single-segment lines) into ``directory``.

    Args:
        directory: Directory to write into (always a tmp_path subtree).
        name: File name for the PLT.

    Returns:
        Path to the written PLT file.
    """
    lines = "".join(f"PU0,{y};PD1000,{y};" for y in range(0, 5000, 1000))
    plt_path = directory / name
    plt_path.write_text(f"IN;SP1;{lines}PU0,0;SP;IN;", encoding="utf-8")
    return plt_path


def _read_metrics_rows(csv_path: Path) -> List[Dict[str, str]]:
    """Read job_metrics.csv rows written by the optimize CLI.

    Args:
        csv_path: Path to the CSV metrics file.

    Returns:
        List of row dicts (header-keyed), excluding the header row.
    """
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


class TestOptimizeRun:
    """End-to-end tests for plt_optimizer.cli.optimize.run().

    Every test passes an explicit ``log_dir`` under tmp_path (or chdirs into
    tmp_path) so nothing is ever written into ./logs_optimize or the repo.
    The module-level logger singletons are isolated per test so the CSV
    metrics assertions read the tmp file created by that test's run().
    """

    @pytest.fixture(autouse=True)
    def isolated_logging(self) -> Iterator[None]:
        """Reset logging singletons/handlers so run() logs into tmp paths only.

        Yields:
            Nothing; restores logger handlers, level, and module singletons
            after each test.
        """
        import plt_optimizer.utils.logging as logging_module

        logger = logging.getLogger("plt_optimizer")
        saved_text = logging_module._text_logger
        saved_csv = logging_module._csv_logger
        saved_level = logger.level
        saved_handlers = list(logger.handlers)
        for handler in saved_handlers:
            logger.removeHandler(handler)
        logging_module._text_logger = None
        logging_module._csv_logger = None
        try:
            yield
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            for handler in saved_handlers:
                logger.addHandler(handler)
            logger.setLevel(saved_level)
            logging_module._text_logger = saved_text
            logging_module._csv_logger = saved_csv

    @staticmethod
    def _args(
        input_path: Path,
        output: Optional[Path] = None,
        log_dir: Optional[Path] = None,
        fast_mode: bool = True,
        verbose: bool = False,
    ) -> argparse.Namespace:
        """Build an argparse.Namespace matching optimize's expected attributes.

        Args:
            input_path: Value for the positional input argument.
            output: Value for -o/--output (None triggers default derivation).
            log_dir: Value for --log-dir (None triggers the ./logs_optimize
                default; tests pairing None with it must chdir to tmp_path).
            fast_mode: Value for --fast-mode.
            verbose: Value for -v/--verbose.

        Returns:
            Namespace consumable by optimize.run().
        """
        return argparse.Namespace(
            input=input_path,
            output=output,
            log_dir=log_dir,
            fast_mode=fast_mode,
            verbose=verbose,
        )

    def test_missing_input_file_returns_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A nonexistent input path exits 1 with an error on stderr."""
        from plt_optimizer.cli.optimize import run

        missing = tmp_path / "nope.plt"
        args = self._args(missing, log_dir=tmp_path / "logs")

        assert run(args) == 1
        captured = capsys.readouterr()
        assert "does not exist" in captured.err
        assert not (tmp_path / "logs").exists()

    def test_directory_input_returns_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """An input path that is a directory exits 1 with an error on stderr."""
        from plt_optimizer.cli.optimize import run

        args = self._args(tmp_path, log_dir=tmp_path / "logs")

        assert run(args) == 1
        captured = capsys.readouterr()
        assert "not a file" in captured.err

    def test_log_dir_permission_error_returns_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A PermissionError while creating the log dir exits 1 with stderr."""
        from plt_optimizer.cli.optimize import run

        plt_file = _write_text_plt(tmp_path)
        args = self._args(plt_file, log_dir=tmp_path / "locked_logs")

        with patch.object(Path, "mkdir", autospec=True, side_effect=PermissionError("denied")):
            assert run(args) == 1
        captured = capsys.readouterr()
        assert "Cannot create log directory" in captured.err

    def test_default_log_dir_created_under_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With log_dir=None, logs land in ./logs_optimize relative to CWD."""
        from plt_optimizer.cli.optimize import run

        plt_file = _write_text_plt(tmp_path)
        monkeypatch.chdir(tmp_path)
        args = self._args(plt_file, log_dir=None)

        assert run(args) == 0
        log_dir = tmp_path / "logs_optimize"
        assert (log_dir / "optimizer.log").is_file()
        assert (log_dir / "job_metrics.csv").is_file()

    def test_fast_mode_success_default_output_path(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Fast-mode run writes <stem>_optimized.plt next to input and logs success."""
        from plt_optimizer.cli.optimize import run

        plt_file = _write_text_plt(tmp_path)
        log_dir = tmp_path / "logs"
        args = self._args(plt_file, output=None, log_dir=log_dir)

        assert run(args) == 0

        out_file = tmp_path / "text_optimized.plt"
        assert out_file.is_file()
        captured = capsys.readouterr()
        assert "Optimized: text.plt -> text_optimized.plt" in captured.out

        rows = _read_metrics_rows(log_dir / "job_metrics.csv")
        assert len(rows) == 1
        assert rows[0]["status"] == "success"
        assert rows[0]["method"] == "NearestNeighbor + 2-Opt (Fast Mode)"
        assert float(rows[0]["percent_improvement"].rstrip("%")) == pytest.approx(87.6, abs=0.5)

    def test_default_output_name_is_sanitized(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A dirty input stem yields a safe output name (suffix kept)."""
        from plt_optimizer.cli.optimize import run

        plt_file = _write_text_plt(tmp_path, name="Café (2x4) sign.plt")
        args = self._args(plt_file, output=None, log_dir=tmp_path / "logs")

        assert run(args) == 0

        name = "Cafe_2x4_sign_optimized.plt"
        assert (tmp_path / name).is_file()
        captured = capsys.readouterr()
        assert f"-> {name}" in captured.out

    def test_default_output_name_is_capped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """An over-length input stem is capped at the controller limit."""
        from plt_optimizer.cli.optimize import run
        from plt_optimizer.core.filenames import MAX_PLOT_FILENAME_CHARS

        plt_file = _write_text_plt(tmp_path, name="Café (2x4) " + "z" * 40 + ".plt")
        args = self._args(plt_file, output=None, log_dir=tmp_path / "logs")

        assert run(args) == 0

        produced = [p.name for p in tmp_path.glob("*.plt") if p != plt_file]
        assert len(produced) == 1
        name = produced[0]
        assert len(name) == MAX_PLOT_FILENAME_CHARS
        assert set(name) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.")
        assert name.startswith("Cafe_2x4_")
        # The user-facing summary reports the name that was actually written.
        captured = capsys.readouterr()
        assert f"-> {name}" in captured.out

    def test_explicit_output_verbose_structural_pipeline(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Verbose fast-mode on a structural doc: DEBUG level, no stdout summary."""
        from plt_optimizer.cli.optimize import run

        plt_file = _write_structural_plt(tmp_path)
        out_file = tmp_path / "nested" / "out.plt"
        log_dir = tmp_path / "logs"
        args = self._args(plt_file, output=out_file, log_dir=log_dir, verbose=True)

        assert run(args) == 0
        assert out_file.is_file()
        # verbose=True raises the shared text logger to DEBUG.
        assert logging.getLogger("plt_optimizer").level == logging.DEBUG
        # The stdout summary is suppressed in verbose mode.
        captured = capsys.readouterr()
        assert "Optimized:" not in captured.out

        rows = _read_metrics_rows(log_dir / "job_metrics.csv")
        assert len(rows) == 1
        assert rows[0]["status"] == "success"
        assert rows[0]["optimized_file"] == "out"

    def test_ensemble_branch_with_none_improvement(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default (non-fast) mode builds ParallelEnsembleStrategy and logs all benchmarks.

        OptimizerEngine is swapped for a fake returning a hand-built
        ParallelEnsembleOptimizationResult whose benchmarks mix a None and a
        non-None improvement_percent, exercising both formatting sub-branches
        of the benchmark logging and notes building without spawning workers.
        """
        from plt_optimizer.cli.optimize import run
        from plt_optimizer.core.optimizer import (
            BlockTraverseState,
            OptimizationResult,
            ParallelEnsembleOptimizationResult,
            ParallelEnsembleStrategy,
            StrategyBenchmarkResult,
        )

        captured_strategies: List[Any] = []

        def _fake_engine_factory(strategy: Any) -> Any:
            class _FakeEngine:
                def __init__(self, strategy: Any) -> None:
                    captured_strategies.append(strategy)

                def optimize(self, blocks: List[Any]) -> Any:
                    traverse = tuple(
                        BlockTraverseState(
                            block_id=block.block_id,
                            reversed=False,
                            entrance=block.entrance.as_tuple(),
                            exit=block.exit.as_tuple(),
                        )
                        for block in blocks
                    )
                    inner = OptimizationResult(
                        traverse_order=traverse,
                        connections=(),
                        total_travel_distance=42.0,
                        initial_position=None,
                    )
                    bench_none = StrategyBenchmarkResult(
                        strategy_name="NoOp (Baseline)",
                        result=inner,
                        execution_time_seconds=0.01,
                        improvement_percent=None,
                    )
                    bench_val = StrategyBenchmarkResult(
                        strategy_name="Genetic Algorithm",
                        result=inner,
                        execution_time_seconds=0.02,
                        improvement_percent=25.0,
                    )
                    return ParallelEnsembleOptimizationResult(
                        result=inner,
                        winner_name="Genetic Algorithm",
                        all_benchmarks=(bench_none, bench_val),
                    )

            return _FakeEngine(strategy)

        monkeypatch.setattr("plt_optimizer.cli.optimize.OptimizerEngine", _fake_engine_factory)

        plt_file = _write_text_plt(tmp_path)
        log_dir = tmp_path / "logs"
        args = self._args(plt_file, log_dir=log_dir, fast_mode=False)

        assert run(args) == 0
        assert (tmp_path / "text_optimized.plt").is_file()
        assert len(captured_strategies) == 1
        assert isinstance(captured_strategies[0], ParallelEnsembleStrategy)

        captured = capsys.readouterr()
        assert "Optimized: text.plt -> text_optimized.plt (saved 94.8%)" in captured.out

        rows = _read_metrics_rows(log_dir / "job_metrics.csv")
        assert len(rows) == 1
        assert rows[0]["method"] == "Genetic Algorithm"
        # Notes join both benchmarks: None renders as N/A, 25.0 as a percent.
        assert "NoOp (Baseline): 42.000 (improvement=N/A)" in rows[0]["notes"]
        assert "Genetic Algorithm: 42.000 (improvement=25.00%)" in rows[0]["notes"]

    def test_benchmark_log_includes_no_baseline_line(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A benchmark with None improvement_percent logs 'no baseline comparison'."""
        from plt_optimizer.cli.optimize import run
        from plt_optimizer.core.optimizer import (
            BlockTraverseState,
            OptimizationResult,
            ParallelEnsembleOptimizationResult,
            StrategyBenchmarkResult,
        )

        def _fake_engine_factory(strategy: Any) -> Any:
            class _FakeEngine:
                def __init__(self, strategy: Any) -> None:
                    pass

                def optimize(self, blocks: List[Any]) -> Any:
                    traverse = tuple(
                        BlockTraverseState(
                            block_id=block.block_id,
                            reversed=False,
                            entrance=block.entrance.as_tuple(),
                            exit=block.exit.as_tuple(),
                        )
                        for block in blocks
                    )
                    inner = OptimizationResult(
                        traverse_order=traverse,
                        connections=(),
                        total_travel_distance=10.0,
                        initial_position=None,
                    )
                    bench = StrategyBenchmarkResult(
                        strategy_name="Insertion Heuristic",
                        result=inner,
                        execution_time_seconds=0.5,
                        improvement_percent=None,
                    )
                    return ParallelEnsembleOptimizationResult(
                        result=inner,
                        winner_name="Insertion Heuristic",
                        all_benchmarks=(bench,),
                    )

            return _FakeEngine(strategy)

        monkeypatch.setattr("plt_optimizer.cli.optimize.OptimizerEngine", _fake_engine_factory)
        caplog.set_level(logging.DEBUG, logger="plt_optimizer")

        plt_file = _write_text_plt(tmp_path)
        args = self._args(plt_file, log_dir=tmp_path / "logs", fast_mode=False)

        assert run(args) == 0
        combined = "\n".join(r.getMessage() for r in caplog.records)
        assert "Strategy benchmark results:" in combined
        assert "no baseline comparison" in combined

    def test_empty_blocks_returns_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When the Chunker yields no blocks, run() warns and exits 1."""
        from plt_optimizer.cli.optimize import run

        class _EmptyChunker:
            def __init__(self, config: Any = None) -> None:
                pass

            def chunk(self, *args: Any, **kwargs: Any) -> List[Any]:
                return []

        monkeypatch.setattr("plt_optimizer.cli.optimize.Chunker", _EmptyChunker)

        plt_file = _write_text_plt(tmp_path)
        args = self._args(plt_file, log_dir=tmp_path / "logs")

        assert run(args) == 1
        assert not (tmp_path / "text_optimized.plt").exists()

    def test_parse_failure_logs_failed_metrics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A parse-time exception exits 1 and records a 'failed' CSV row."""
        from plt_optimizer.cli.optimize import run

        class _BoomParser:
            def parse_file(self, path: Path) -> Any:
                raise RuntimeError("boom")

        monkeypatch.setattr("plt_optimizer.cli.optimize.PLTParser", _BoomParser)

        plt_file = _write_text_plt(tmp_path)
        log_dir = tmp_path / "logs"
        args = self._args(plt_file, log_dir=log_dir)

        assert run(args) == 1
        rows = _read_metrics_rows(log_dir / "job_metrics.csv")
        assert len(rows) == 1
        assert rows[0]["status"] == "failed"
        assert "boom" in rows[0]["notes"]
        assert rows[0]["optimized_file"] == ""

    def test_parse_failure_verbose_logs_traceback(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verbose mode dumps the full traceback when the pipeline raises."""
        from plt_optimizer.cli.optimize import run

        class _BoomParser:
            def parse_file(self, path: Path) -> Any:
                raise RuntimeError("kaboom")

        monkeypatch.setattr("plt_optimizer.cli.optimize.PLTParser", _BoomParser)
        caplog.set_level(logging.DEBUG, logger="plt_optimizer")

        plt_file = _write_text_plt(tmp_path)
        args = self._args(plt_file, log_dir=tmp_path / "logs", verbose=True)

        assert run(args) == 1
        combined = "\n".join(r.getMessage() for r in caplog.records)
        assert "Optimization failed: kaboom" in combined
        assert "Traceback (most recent call last)" in combined

    def test_zero_original_distance_reports_zero_improvement(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A single-path doc has zero rapid travel; improvement prints as 0.0%."""
        from plt_optimizer.cli.optimize import run

        plt_file = _write_text_plt(tmp_path, paths=1)
        log_dir = tmp_path / "logs"
        args = self._args(plt_file, log_dir=log_dir)

        assert run(args) == 0
        captured = capsys.readouterr()
        assert "saved 0.0%" in captured.out

        rows = _read_metrics_rows(log_dir / "job_metrics.csv")
        assert len(rows) == 1
        assert rows[0]["status"] == "success"
        assert float(rows[0]["percent_improvement"].rstrip("%")) == pytest.approx(0.0)


class TestGenerateRun:
    """End-to-end tests for plt_optimizer.cli.generate.run().

    ``run()`` hardcodes ``./logs_generate`` as its log directory, so every
    test chdirs into ``tmp_path`` (via monkeypatch) and asserts the repo's
    ``logs_generate/`` stays untouched. The module-level logging singletons
    are reset per test (same isolation pattern as :class:`TestOptimizeRun`)
    so logger handlers never keep file handles open in the repo.
    """

    @pytest.fixture(autouse=True)
    def isolated_run_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Confine every run() side effect to tmp_path and reset loggers.

        Args:
            tmp_path: Pytest-provided temporary directory (becomes cwd).
            monkeypatch: Pytest monkeypatch fixture.

        Yields:
            Nothing; restores logger handlers, level, and module singletons
            after each test.
        """
        import plt_optimizer.utils.logging as logging_module

        monkeypatch.chdir(tmp_path)
        logger = logging.getLogger("plt_optimizer")
        saved_text = logging_module._text_logger
        saved_csv = logging_module._csv_logger
        saved_level = logger.level
        saved_handlers = list(logger.handlers)
        for handler in saved_handlers:
            logger.removeHandler(handler)
        logging_module._text_logger = None
        logging_module._csv_logger = None
        try:
            yield
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            for handler in saved_handlers:
                logger.addHandler(handler)
            logger.setLevel(saved_level)
            logging_module._text_logger = saved_text
            logging_module._csv_logger = saved_csv

    @staticmethod
    def _args(
        spec: Path,
        output: Optional[Path] = None,
        verbose: bool = False,
        no_plots: bool = True,
        default_plots: bool = False,
        tools: Optional[Path] = None,
        job_config: Optional[Path] = None,
        fast_mode: bool = False,
        keep_old_plt_dir: bool = False,
        keep_old_pdf_dir: bool = False,
        keep_old_report_dir: bool = False,
    ) -> argparse.Namespace:
        """Build an argparse.Namespace matching generate's expected attributes.

        Args:
            spec: Value for the positional spec argument.
            output: Value for -o/--output (None triggers the spec-parent
                default).
            verbose: Value for -v/--verbose.
            no_plots: Value for --no-plots.
            default_plots: Value for --default-plots.
            tools: Value for --tools (None selects the tools.json default).
            job_config: Value for --job-config (None opts out of the job
                defaults layer).
            fast_mode: Value for --fast-mode.
            keep_old_plt_dir: Value for --keep-old-plt-dir (False keeps the
                default: the plt/ directory is recreated by the run).
            keep_old_pdf_dir: Value for --keep-old-pdf-dir (False keeps the
                default: the pdf/ directory is recreated by the run).
            keep_old_report_dir: Value for --keep-old-report-dir (False keeps
                the default: generation_report/ is recreated by the run).

        Returns:
            Namespace consumable by generate.run().
        """
        return argparse.Namespace(
            spec=spec,
            output=output,
            verbose=verbose,
            no_plots=no_plots,
            default_plots=default_plots,
            tools=tools if tools is not None else Path("tools.json"),
            job_config=job_config,
            fast_mode=fast_mode,
            keep_old_plt_dir=keep_old_plt_dir,
            keep_old_pdf_dir=keep_old_pdf_dir,
            keep_old_report_dir=keep_old_report_dir,
        )

    @staticmethod
    def _write_spec(directory: Path, name: str = "spec.yaml") -> Path:
        """Write a minimal valid label-list job spec into ``directory``.

        Args:
            directory: Directory to write into.
            name: File name for the YAML spec.

        Returns:
            Path to the written spec file.
        """
        spec_file = directory / name
        spec_file.write_text(
            "job:\n"
            "  name: Generate Run Job\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hello\n"
            "          text_height: 0.5\n",
            encoding="utf-8",
        )
        return spec_file

    # ------------------------------------------------------------------
    # _load_cutter_inventory (pure function)
    # ------------------------------------------------------------------

    def test_inventory_missing_file_returns_nones(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A missing tools.json short-circuits to ideal cutters silently."""
        from plt_optimizer.cli.generate import _load_cutter_inventory

        inventory, boundary = _load_cutter_inventory(tmp_path / "nope.json")
        assert inventory is None
        assert boundary is None
        assert capsys.readouterr().out == ""

    def test_inventory_invalid_json_returns_nones(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Malformed JSON is swallowed into (None, None) without printing."""
        from plt_optimizer.cli.generate import _load_cutter_inventory

        bad = tmp_path / "tools.json"
        bad.write_text("{not json", encoding="utf-8")

        inventory, boundary = _load_cutter_inventory(bad)
        assert inventory is None
        assert boundary is None
        assert capsys.readouterr().out == ""

    def test_inventory_open_oserror_returns_nones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An OSError while reading the file also degrades to (None, None)."""
        import builtins

        from plt_optimizer.cli.generate import _load_cutter_inventory

        tools = tmp_path / "tools.json"
        tools.write_text('{"available_cutters": [0.03]}', encoding="utf-8")

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise OSError("permission denied")

        monkeypatch.setattr(builtins, "open", _boom)
        inventory, boundary = _load_cutter_inventory(tools)
        assert inventory is None
        assert boundary is None

    def test_inventory_both_keys_returns_values_and_stays_quiet(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A full inventory returns both values without printing anything.

        The notices are logged at INFO (they land in the log file and the
        report's ``job.tools`` section), never printed: the CLI's stdout
        carries only the final summary line.
        """
        from plt_optimizer.cli.generate import _load_cutter_inventory

        tools = tmp_path / "tools.json"
        tools.write_text(
            '{"available_cutters": [0.03, 0.06], "boundary_hole_cutter_size": 0.015}',
            encoding="utf-8",
        )

        inventory, boundary = _load_cutter_inventory(tools)
        assert inventory is not None
        assert inventory == pytest.approx([0.03, 0.06])
        assert boundary == pytest.approx(0.015)
        captured = capsys.readouterr()
        assert captured.out == ""

    def test_inventory_keys_absent_returns_nones_without_prints(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A JSON file lacking both keys yields (None, None) and stays quiet."""
        from plt_optimizer.cli.generate import _load_cutter_inventory

        tools = tmp_path / "tools.json"
        tools.write_text('{"description": "empty shop"}', encoding="utf-8")

        inventory, boundary = _load_cutter_inventory(tools)
        assert inventory is None
        assert boundary is None
        assert capsys.readouterr().out == ""

    # ------------------------------------------------------------------
    # run(): validation and logging setup
    # ------------------------------------------------------------------

    def test_missing_spec_returns_one(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        """A nonexistent spec path aborts with exit code 1 before logging."""
        from plt_optimizer.cli.generate import run

        args = self._args(tmp_path / "missing.yaml")
        assert run(args) == 1
        assert "does not exist" in capsys.readouterr().err

    def test_directory_spec_returns_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A directory passed as the spec aborts with exit code 1."""
        from plt_optimizer.cli.generate import run

        args = self._args(tmp_path)
        assert run(args) == 1
        assert "not a file" in capsys.readouterr().err

    def test_log_dir_permission_error_returns_one(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A PermissionError creating ./logs_generate aborts before parsing."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        original_mkdir = Path.mkdir

        def _guarded_mkdir(self_path: Path, *args: Any, **kwargs: Any) -> None:
            if self_path.name == "logs_generate":
                raise PermissionError("denied")
            original_mkdir(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", _guarded_mkdir)
        args = self._args(spec_file)

        assert run(args) == 1
        assert "Cannot create log directory" in capsys.readouterr().err

    def test_verbose_sets_debug_level(self, tmp_path: Path) -> None:
        """-v raises the shared plt_optimizer logger to DEBUG for the run."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file, verbose=True)

        levels: List[int] = []
        original_export = vectorize.export_per_cutter_plts

        def _spy(*export_args: Any, **export_kwargs: Any) -> Any:
            levels.append(logging.getLogger("plt_optimizer").level)
            return original_export(*export_args, **export_kwargs)

        with patch.object(vectorize, "export_per_cutter_plts", _spy):
            assert run(args) == 0

        assert levels == [logging.DEBUG]

    def test_default_level_is_warning(self, tmp_path: Path) -> None:
        """The generate pipeline runs at WARNING, not INFO.

        The operational chatter (stage timers, per-plate optimization
        summaries, the strategy benchmark tables) is INFO, and the report
        already carries everything worth knowing -- so the default run
        keeps it out of the log entirely.
        """
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        levels: List[int] = []
        original_export = vectorize.export_per_cutter_plts

        def _spy(*export_args: Any, **export_kwargs: Any) -> Any:
            levels.append(logging.getLogger("plt_optimizer").level)
            return original_export(*export_args, **export_kwargs)

        with patch.object(vectorize, "export_per_cutter_plts", _spy):
            assert run(args) == 0

        assert levels == [logging.WARNING]

    def test_run_restores_the_shared_logger_level(self, tmp_path: Path) -> None:
        """The command leaves the shared logger at the level it found.

        The ``plt_optimizer`` logger is a process-wide singleton. A CLI
        must not leave it permanently quieter (or louder) for whatever
        runs next in the same process -- a later test's ``caplog`` would
        otherwise never see its INFO records.
        """
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        logger = logging.getLogger("plt_optimizer")
        original_level = logger.level
        try:
            assert run(args) == 0
            assert logger.level == original_level
        finally:
            logger.setLevel(original_level)

    def test_default_log_file_has_no_info_records(self, tmp_path: Path) -> None:
        """A default run's log file holds only WARNING and ERROR records."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        log_text = (tmp_path / "logs_generate" / "generate.log").read_text(encoding="utf-8")
        assert "INFO" not in log_text

    def test_spawned_workers_inherit_the_logging_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The optimizer's spawned worker pool inherits the log policy.

        The ensemble runs its strategies in a spawned ProcessPoolExecutor
        pool. A worker starts with a clean interpreter and builds its own
        logger, so it knows nothing about the parent's handler
        configuration: without the environment handoff it logs at the
        default INFO level to stdout, and its "Running <strategy> on N
        blocks" chatter lands on the caller's stdout even though the
        parent runs at WARNING with the console on stderr.
        """
        from plt_optimizer.cli.generate import run
        from plt_optimizer.utils.logging import (
            LOG_CONSOLE_ENV_VAR,
            LOG_FILE_ENV_VAR,
            LOG_LEVEL_ENV_VAR,
        )

        monkeypatch.delenv(LOG_LEVEL_ENV_VAR, raising=False)
        monkeypatch.delenv(LOG_CONSOLE_ENV_VAR, raising=False)
        monkeypatch.delenv(LOG_FILE_ENV_VAR, raising=False)

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0

        # The published policy is what a spawned worker reads back.
        assert os.environ[LOG_LEVEL_ENV_VAR] == str(logging.WARNING)
        assert os.environ[LOG_CONSOLE_ENV_VAR] == "stderr"
        assert (
            Path(os.environ[LOG_FILE_ENV_VAR])
            == (tmp_path / "logs_generate" / "generate.log").absolute()
        )

    # ------------------------------------------------------------------
    # run(): parse-stage error handling
    # ------------------------------------------------------------------

    def test_invalid_spec_returns_one(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        """A spec failing Pydantic validation aborts with a parse error."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "bad.yaml"
        spec_file.write_text(
            "job:\n  name: Bad\n  count: -1\n  content:\n    - text: Hi\n",
            encoding="utf-8",
        )
        args = self._args(spec_file)

        assert run(args) == 1
        assert "Error parsing specification" in capsys.readouterr().err

    def test_root_level_job_without_plates_reports_zero_counts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Root-level content jobs exercise the labels/plates None branches.

        Pattern 2 (root-level ``content`` + ``count``, no ``labels`` key and
        no ``plates`` key) must report zero counts and still export onto the
        default plate.
        """
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "root.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Root Job\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  count: 2\n"
            "  content:\n"
            "    - text: Root\n"
            "      text_height: 0.4\n",
            encoding="utf-8",
        )
        args = self._args(spec_file, output=tmp_path / "out")

        assert run(args) == 0
        captured = capsys.readouterr()
        assert "0 plates" not in captured.out
        assert "0 unique labels" not in captured.out
        assert list((tmp_path / "out" / "plt").glob("*.plt"))

        report = json.loads(
            (tmp_path / "out" / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["summary"]["plates"] == 0
        assert report["summary"]["labels"] == 1

    # ------------------------------------------------------------------
    # run(): export-stage error handling
    # ------------------------------------------------------------------

    def test_label_render_error_aborts_job(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A LabelRenderError from export is logged and aborts with exit 1."""
        from plt_optimizer.cli.generate import run
        from plt_optimizer.generate.label_renderer import LabelRenderError

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise LabelRenderError("boom")

        monkeypatch.setattr("plt_optimizer.generate.vectorize.export_per_cutter_plts", _boom)
        caplog.set_level(logging.DEBUG, logger="plt_optimizer")
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 1
        captured = capsys.readouterr()
        assert "boom" in captured.err
        assert "Generation FAILED" in captured.err
        assert "Generation failed: boom" in caplog.text

        report = json.loads(
            (tmp_path / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["job"]["status"] == "failed"
        assert report["job"]["error"]["type"] == "LabelRenderError"
        assert report["job"]["error"]["message"] == "boom"
        assert report["job"]["error"]["stage"] == "export"

    def test_layout_fit_error_aborts_job(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A LayoutFitError from export is logged and aborts with exit 1."""
        from plt_optimizer.cli.generate import run
        from plt_optimizer.generate.packing.layout import LayoutFitError

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise LayoutFitError("no room")

        monkeypatch.setattr("plt_optimizer.generate.vectorize.export_per_cutter_plts", _boom)
        caplog.set_level(logging.DEBUG, logger="plt_optimizer")
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 1
        captured = capsys.readouterr()
        assert "no room" in captured.err
        assert "Generation failed: no room" in caplog.text

        report = json.loads(
            (tmp_path / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["job"]["status"] == "failed"
        assert report["job"]["error"]["type"] == "LayoutFitError"

    def test_os_error_during_export_aborts_job(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An OSError during export (e.g. disk full) aborts with exit 1."""
        from plt_optimizer.cli.generate import run

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr("plt_optimizer.generate.vectorize.export_per_cutter_plts", _boom)
        caplog.set_level(logging.DEBUG, logger="plt_optimizer")
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 1
        captured = capsys.readouterr()
        assert "disk full" in captured.err
        assert "Generation failed: disk full" in caplog.text

        report = json.loads(
            (tmp_path / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["job"]["status"] == "failed"
        assert report["job"]["error"]["type"] == "OSError"

    # ------------------------------------------------------------------
    # run(): success reporting
    # ------------------------------------------------------------------

    def test_stdout_carries_exactly_one_summary_line(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """A successful run prints one summary line and nothing else.

        The stdout contract: everything the pipeline learned about the job
        lives in the report, so an agent driving the CLI is not flooded.
        """
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        captured = capsys.readouterr()
        non_empty = [line for line in captured.out.splitlines() if line.strip()]
        assert len(non_empty) == 1
        assert "report:" in non_empty[0]
        assert "generation_report" in non_empty[0]

    def test_report_directory_holds_both_artifacts(
        self,
        tmp_path: Path,
    ) -> None:
        """A successful run writes report.json and summary.txt."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        report_dir = tmp_path / "generation_report"
        assert (report_dir / "report.json").is_file()
        assert (report_dir / "summary.txt").is_file()

    def test_output_directories_are_recreated_by_default(
        self,
        tmp_path: Path,
    ) -> None:
        """A run removes the previous run's sheets, proofs and report.

        The shop tunes a label, re-runs, then carries ``plt/`` to the plotter,
        hands over ``pdf/`` and reads ``generation_report/``: a superseded
        artifact in any of the three can be used by mistake, so all three
        directories are recreated by the run.
        """
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        out = tmp_path / "out"
        (out / "plt").mkdir(parents=True)
        (out / "plt" / "stale.plt").write_text("IN;SP1;PU;SP;EA;\n", encoding="utf-8")
        (out / "pdf").mkdir(parents=True)
        (out / "pdf" / "stale.pdf").write_text("proof\n", encoding="utf-8")
        (out / "generation_report").mkdir(parents=True)
        (out / "generation_report" / "notes.txt").write_text("stale\n", encoding="utf-8")

        # PDFs are written, so the proofs are housekeeping's business (a
        # plotless run leaves them alone - see the test below).
        assert run(self._args(spec_file, output=out, no_plots=False)) == 0

        report = json.loads((out / "generation_report" / "report.json").read_text("utf-8"))
        written = sorted(Path(path).name for path in report["outputs"]["plt_files"])
        assert written and written == sorted(p.name for p in (out / "plt").iterdir())
        assert report["outputs"]["pdf_files"]
        assert report["job"]["options"]["keep_old_plt_dir"] is False
        assert report["job"]["options"]["keep_old_pdf_dir"] is False
        assert report["job"]["options"]["keep_old_report_dir"] is False
        assert not (out / "plt" / "stale.plt").exists()
        assert not (out / "pdf" / "stale.pdf").exists()
        assert not (out / "generation_report" / "notes.txt").exists()

    def test_a_plotless_run_leaves_the_previous_proofs(
        self,
        tmp_path: Path,
    ) -> None:
        """A run that writes no PDFs does not empty ``pdf/`` to match.

        Clearing a directory the run will not refill would destroy proofs for
        no benefit, so the wipe is skipped together with the PDF stage.
        """
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        out = tmp_path / "out"
        (out / "pdf").mkdir(parents=True)
        (out / "pdf" / "earlier.pdf").write_text("proof\n", encoding="utf-8")

        assert run(self._args(spec_file, output=out, no_plots=True)) == 0

        assert (out / "pdf" / "earlier.pdf").exists()

    def test_keep_old_plt_dir_keeps_the_previous_sheets(
        self,
        tmp_path: Path,
    ) -> None:
        """``--keep-old-plt-dir`` overwrites by name and leaves the rest."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        out = tmp_path / "out"
        (out / "plt").mkdir(parents=True)
        (out / "plt" / "stale.plt").write_text("IN;SP1;PU;SP;EA;\n", encoding="utf-8")

        assert run(self._args(spec_file, output=out, keep_old_plt_dir=True)) == 0

        report = json.loads((out / "generation_report" / "report.json").read_text("utf-8"))
        names = {path.name for path in (out / "plt").iterdir()}
        assert "stale.plt" in names
        assert {Path(path).name for path in report["outputs"]["plt_files"]} <= names
        assert report["job"]["options"]["keep_old_plt_dir"] is True

    def test_keep_old_pdf_dir_keeps_the_previous_proofs(
        self,
        tmp_path: Path,
    ) -> None:
        """``--keep-old-pdf-dir`` overwrites proofs by name and leaves the rest."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        out = tmp_path / "out"
        (out / "pdf").mkdir(parents=True)
        (out / "pdf" / "earlier.pdf").write_text("proof\n", encoding="utf-8")

        assert run(self._args(spec_file, output=out, keep_old_pdf_dir=True)) == 0

        report = json.loads((out / "generation_report" / "report.json").read_text("utf-8"))
        assert report["job"]["options"]["keep_old_pdf_dir"] is True
        assert (out / "pdf" / "earlier.pdf").exists()

    def test_keep_old_report_dir_keeps_the_previous_report_files(
        self,
        tmp_path: Path,
    ) -> None:
        """``--keep-old-report-dir`` overwrites the report by name and leaves the rest.

        This is the historical merge behavior, kept for a shop that accumulates
        notes in the report directory between runs.
        """
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        out = tmp_path / "out"
        (out / "generation_report").mkdir(parents=True)
        (out / "generation_report" / "notes.txt").write_text("kept\n", encoding="utf-8")

        assert run(self._args(spec_file, output=out, keep_old_report_dir=True)) == 0

        report = json.loads((out / "generation_report" / "report.json").read_text("utf-8"))
        assert report["job"]["options"]["keep_old_report_dir"] is True
        assert (out / "generation_report" / "notes.txt").exists()

    def test_report_is_written_for_a_failed_job(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed run still leaves a report behind, with the reason."""
        from plt_optimizer.cli.generate import run

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr("plt_optimizer.generate.vectorize.export_per_cutter_plts", _boom)
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 1
        report_dir = tmp_path / "generation_report"
        assert (report_dir / "report.json").is_file()
        assert (report_dir / "summary.txt").is_file()

        report = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
        assert report["job"]["status"] == "failed"

    def test_report_is_written_for_a_parse_failure(
        self,
        tmp_path: Path,
    ) -> None:
        """A spec that fails validation still leaves a report behind."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "bad.yaml"
        spec_file.write_text(
            "job:\n  name: Bad\n  count: -1\n  content:\n    - text: Hi\n",
            encoding="utf-8",
        )
        args = self._args(spec_file)

        assert run(args) == 1
        report = json.loads(
            (tmp_path / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["job"]["status"] == "failed"
        assert report["job"]["error"]["stage"] == "parse"

    def test_default_output_dir_is_spec_parent(self, tmp_path: Path) -> None:
        """With -o omitted, PLTs land in plt/ next to the spec file.

        Also asserts the repo's ``logs_generate/`` is untouched: run() must
        log into ./logs_generate under the (tmp) cwd instead.
        """
        from plt_optimizer.cli.generate import run

        repo_log = Path(__file__).resolve().parents[1] / "logs_generate" / "generate.log"
        repo_before = repo_log.stat().st_mtime_ns if repo_log.exists() else None

        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        plt_files = list((tmp_path / "plt").glob("*.plt"))
        assert plt_files, "no per-cutter PLT files written next to the spec"
        assert all(p.name.endswith("_Generate_Run_Job.plt") for p in plt_files)
        # run() logs into ./logs_generate under cwd (tmp_path), never the repo.
        assert (tmp_path / "logs_generate" / "generate.log").is_file()

        repo_after = repo_log.stat().st_mtime_ns if repo_log.exists() else None
        assert repo_after == repo_before

    def test_jobset_default_output_dir_is_jobset_parent(self, tmp_path: Path) -> None:
        """``--jobset`` with no -o writes next to the jobset file, not the cwd.

        The batch shares the single-job rule (output defaults to the input
        file's directory), and the summary line must be run's only stdout.
        """
        from plt_optimizer.cli.generate import run

        root = tmp_path / "batch"
        root.mkdir()
        member = root / "member.yaml"
        member.write_text(
            "job:\n"
            "  name: Batch Default Job\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hello\n"
            "          text_height: 0.5\n",
            encoding="utf-8",
        )
        batch = root / "batch.yaml"
        batch.write_text(
            "jobset:\n  name: Batch Default\n  jobs:\n    - job: member.yaml\n", encoding="utf-8"
        )
        args = argparse.Namespace(
            spec=None,
            jobset=batch,
            output=None,
            verbose=False,
            no_plots=True,
            default_plots=False,
            tools=tmp_path / "tools.json",
            job_config=None,
            fast_mode=False,
        )

        assert run(args) == 0
        assert list((root / "plt").glob("*.plt")), "PLTs must land beside the jobset file"

    def test_jobset_member_failure_writes_the_root_report(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A member that cannot load fails the batch with an inspectable report.

        The failure report is the batch's own ``report.json`` at stage
        ``resolve`` (member loading happens inside plan building), carries the
        member path in the message, and no manifest is written - an operator
        must be able to find out why a batch produced nothing.
        """
        import json

        from plt_optimizer.cli.generate import run

        batch = tmp_path / "batch.yaml"
        batch.write_text(
            "jobset:\n  name: Broken Batch\n  jobs:\n    - job: missing.yaml\n", encoding="utf-8"
        )
        args = argparse.Namespace(
            spec=None,
            jobset=batch,
            output=tmp_path / "out",
            verbose=False,
            no_plots=True,
            default_plots=False,
            tools=tmp_path / "tools.json",
            job_config=None,
            fast_mode=False,
        )

        assert run(args) == 1
        report_path = tmp_path / "out" / "generation_report" / "report.json"
        assert report_path.is_file()
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["job"]["status"] == "failed"
        assert report["job"]["name"] == "Broken Batch"
        assert report["job"]["spec_path"].endswith("batch.yaml")
        assert report["job"]["error"]["stage"] == "resolve"
        assert "missing.yaml" in report["job"]["error"]["message"]
        assert report["job"]["error"]["type"] == "JobSetError"
        assert not (tmp_path / "out" / "generation_report" / "jobset.json").exists()
        assert "FAILED" in capsys.readouterr().err

    def test_jobset_usage_breakdown_never_fails_a_good_batch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """A raising usage builder degrades to a warning, not a failed batch.

        Reporting is additive: the batch's PLTs, manifest and report must
        survive a reporting bug, exactly as in single-job mode.
        """
        import json

        import plt_optimizer.generate.usage_stats as usage_module
        from plt_optimizer.cli.generate import run

        batch = tmp_path / "batch.yaml"
        batch.write_text(
            "jobset:\n  name: Guarded Batch\n  jobs:\n    - job: member.yaml\n", encoding="utf-8"
        )
        (tmp_path / "member.yaml").write_text(
            "job:\n"
            "  name: Guarded Job\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "      left_clearance: 0.25\n"
            "      top_clearance: 0.25\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hello\n"
            "          text_height: 0.5\n",
            encoding="utf-8",
        )

        def explode(**kwargs: object) -> Dict[str, Any]:
            raise RuntimeError("usage exploded")

        monkeypatch.setattr(usage_module, "build_usage_stats", explode)
        args = argparse.Namespace(
            spec=None,
            jobset=batch,
            output=tmp_path / "out",
            verbose=False,
            no_plots=True,
            default_plots=False,
            tools=tmp_path / "tools.json",
            job_config=None,
            fast_mode=False,
        )

        assert run(args) == 0
        report = json.loads(
            (tmp_path / "out" / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["job"]["status"] == "success"
        assert report["usage"] is None  # the key stays, its value degrades to null
        assert list((tmp_path / "out" / "plt").glob("*.plt"))
        assert (tmp_path / "out" / "generation_report" / "jobset.json").is_file()
        capsys.readouterr()

    def test_pdf_and_default_plot_paths_are_reported(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-empty pdf/default-pdf path lists land in the report, not stdout.

        The CLI's stdout carries only the one-line summary; the written
        file listings live in the report's ``outputs`` section.
        """
        from plt_optimizer.cli.generate import run
        from plt_optimizer.generate.vectorize import PerCutterExport

        plt_path = tmp_path / "plt" / "01_txt_0.060_job.plt"
        pdf_path = tmp_path / "pdf" / "01_txt_0.060_job.pdf"
        default_pdf = tmp_path / "pdf" / "01_all_job_default.pdf"
        proof_jpeg = tmp_path / "job_proof.jpeg"

        def _fake_export(*args: Any, **kwargs: Any) -> PerCutterExport:
            return PerCutterExport(
                plt_paths=[plt_path],
                pdf_paths=[pdf_path],
                default_pdf_paths=[default_pdf],
                proof_jpeg=proof_jpeg,
            )

        monkeypatch.setattr("plt_optimizer.generate.vectorize.export_per_cutter_plts", _fake_export)
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        captured = capsys.readouterr()
        assert "Generated 1 per-cutter PLT file(s):" not in captured.out

        report = json.loads(
            (tmp_path / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["outputs"]["plt_files"] == [str(plt_path)]
        assert report["outputs"]["pdf_files"] == [str(pdf_path)]
        assert report["outputs"]["default_pdf_files"] == [str(default_pdf)]
        # The composite proof sheet is reported by path, machine-readable.
        assert report["outputs"]["proof_jpeg"] == str(proof_jpeg)
        summary = (tmp_path / "generation_report" / "summary.txt").read_text(encoding="utf-8")
        assert f"Proof: {proof_jpeg}" in summary

    # ------------------------------------------------------------------
    # run(): LAYOUT REPORT (compression + line spacing)
    # ------------------------------------------------------------------

    @staticmethod
    def _export_with_rendered(
        plt_path: Path,
        *,
        compression: dict[int, float] | None = None,
        spacing: dict[int, float] | None = None,
    ) -> object:
        """Build a fake export factory returning one rendered label per resolved label.

        The fake mirrors the real render-cache contract: ``rendered_labels``
        keyed by label id, each carrying the given render-time maps on a
        :class:`RenderedLabel` built from the resolved label.
        """
        from plt_optimizer.generate.label_renderer import RenderedLabel
        from plt_optimizer.generate.vectorize import PerCutterExport

        def _fake_export(*args: Any, **kwargs: Any) -> PerCutterExport:
            resolved_labels = args[0]
            rendered = {
                label.id: RenderedLabel(
                    source_label=label,
                    plt_content="IN;PA;SP;",
                    x_min=0.0,
                    y_min=0.0,
                    x_max=label.width,
                    y_max=label.height,
                    width=label.width,
                    height=label.height,
                    compression_by_line=dict(compression or {}),
                    line_spacing_by_line=dict(spacing or {}),
                )
                for label in resolved_labels
            }
            return PerCutterExport(plt_paths=[plt_path], rendered_labels=rendered)

        return _fake_export

    def test_layout_report_compact_is_not_printed(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The compact layout report is not on stdout; it is in the report."""
        from plt_optimizer.cli.generate import run

        plt_path = tmp_path / "plt" / "60_txt_job.plt"
        monkeypatch.setattr(
            "plt_optimizer.generate.vectorize.export_per_cutter_plts",
            self._export_with_rendered(plt_path, spacing={0: 0.2}),
        )
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        captured = capsys.readouterr()
        assert "Layout report:" not in captured.out
        assert "spacing below" not in captured.out

        report = json.loads(
            (tmp_path / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        findings = report["labels"][0]["lines"][0]["findings"]
        assert {"type": "spacing", "requested": 0.0, "effective": 0.2} in findings

    def test_layout_report_quiet_when_untouched(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Compact mode prints no report at all for a clean job."""
        from plt_optimizer.cli.generate import run

        plt_path = tmp_path / "plt" / "60_txt_job.plt"
        monkeypatch.setattr(
            "plt_optimizer.generate.vectorize.export_per_cutter_plts",
            self._export_with_rendered(plt_path),
        )
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file)

        assert run(args) == 0
        captured = capsys.readouterr()
        assert "Layout report:" not in captured.out

    def test_layout_report_verbose_prints_full_table(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verbose mode prints the full table, including untouched labels."""
        from plt_optimizer.cli.generate import run

        plt_path = tmp_path / "plt" / "60_txt_job.plt"
        monkeypatch.setattr(
            "plt_optimizer.generate.vectorize.export_per_cutter_plts",
            self._export_with_rendered(plt_path),
        )
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file, verbose=True)

        assert run(args) == 0
        captured = capsys.readouterr()
        assert "Layout report:" in captured.out
        assert "Label l1:" in captured.out
        assert "all lines at natural width / spacing" in captured.out

    def test_layout_field_forwarded_to_export(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The job-level layout enum must reach export_per_cutter_plts."""
        from plt_optimizer.cli.generate import run
        from plt_optimizer.generate.schema import LayoutMode
        from plt_optimizer.generate.vectorize import PerCutterExport

        captured_kwargs: dict[str, Any] = {}

        def _capture_export(*args: Any, **kwargs: Any) -> PerCutterExport:
            captured_kwargs.update(kwargs)
            return PerCutterExport(plt_paths=[], pdf_paths=[], default_pdf_paths=[])

        monkeypatch.setattr(
            "plt_optimizer.generate.vectorize.export_per_cutter_plts", _capture_export
        )
        spec_file = self._write_spec(tmp_path, name="rows_spec.yaml")
        spec_file.write_text(
            spec_file.read_text(encoding="utf-8").replace(
                "  name: Generate Run Job\n",
                "  name: Generate Run Job\n  layout: rows\n",
            ),
            encoding="utf-8",
        )

        assert run(self._args(spec_file)) == 0
        assert captured_kwargs["layout"] is LayoutMode.ROWS

    # ------------------------------------------------------------------
    # run(): --job-config layer
    # ------------------------------------------------------------------

    def test_job_config_flag_default_and_override(self) -> None:
        """--job-config defaults to job-config.json and accepts overrides."""
        from plt_optimizer.cli.generate import setup_parser

        parser = argparse.ArgumentParser()
        setup_parser(parser)

        assert parser.parse_args(["spec.yaml"]).job_config == Path("job-config.json")
        assert parser.parse_args(["spec.yaml", "--job-config", "j.json"]).job_config == Path(
            "j.json"
        )

    def test_default_plate_size_helper(self) -> None:
        """_default_plate_size needs both dimensions to produce a tuple."""
        from plt_optimizer.cli.generate import _default_plate_size
        from plt_optimizer.generate.job_config import JobConfig, JobDefaults

        assert _default_plate_size(None) is None
        assert _default_plate_size(JobConfig(path=Path("j.json"), defaults=JobDefaults())) is None
        half = JobDefaults(plate_width=24.0)
        assert _default_plate_size(JobConfig(path=Path("j.json"), defaults=half)) is None
        full = JobDefaults(plate_width=24.0, plate_height=16.0)
        assert _default_plate_size(JobConfig(path=Path("j.json"), defaults=full)) == (24.0, 16.0)

    def test_default_plate_clearance_helper(self) -> None:
        """_default_plate_clearance emits a pair when either clearance is set."""
        from plt_optimizer.cli.generate import _default_plate_clearance
        from plt_optimizer.generate.schema import JobSpec, TextLine

        def _job(**clearances: float) -> JobSpec:
            return JobSpec(  # type: ignore[arg-type]
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")], **clearances
            )

        assert _default_plate_clearance(_job()) is None
        assert _default_plate_clearance(_job(left_clearance=0.0, top_clearance=0.0)) is None
        assert _default_plate_clearance(_job(left_clearance=1.5)) == (1.5, 0.0)
        assert _default_plate_clearance(_job(left_clearance=1.0, top_clearance=2.0)) == (
            1.0,
            2.0,
        )

    def test_job_config_supplies_required_fields(self, tmp_path: Path) -> None:
        """A complete config lets a spec omit the required fields entirely."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "bare.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Bare Cli Job\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 12.0\n"
            "  labels:\n"
            "    - id: l1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hi\n",
            encoding="utf-8",
        )
        config_file = tmp_path / "job-config.json"
        config_file.write_text(
            json.dumps(
                {
                    "max_h_compress": 0.5,
                    "hole_margin": 0.0625,
                    "min_hole_margin": 0.05,
                    "hole_text_collision_distance": 0.1,
                    "plate_width": 24.0,
                    "plate_height": 16.0,
                }
            ),
            encoding="utf-8",
        )
        args = self._args(spec_file, output=tmp_path / "out", job_config=config_file)

        assert run(args) == 0
        assert list((tmp_path / "out" / "plt").glob("*.plt"))

    def test_missing_required_fields_abort(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """An empty config plus a bare spec aborts with the required-field error."""
        from plt_optimizer.cli.generate import run

        spec_file = self._write_spec(tmp_path)
        config_file = tmp_path / "job-config.json"
        config_file.write_text("{}", encoding="utf-8")
        args = self._args(spec_file, job_config=config_file)

        assert run(args) == 1
        assert "required field" in capsys.readouterr().err

    def test_default_plate_size_forwarded_to_export(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The configured plate size and clearance reach export_per_cutter_plts."""
        from plt_optimizer.cli.generate import run
        from plt_optimizer.generate.vectorize import PerCutterExport

        captured_kwargs: dict[str, Any] = {}

        def _capture_export(*args: Any, **kwargs: Any) -> PerCutterExport:
            captured_kwargs.update(kwargs)
            return PerCutterExport(plt_paths=[], pdf_paths=[], default_pdf_paths=[])

        monkeypatch.setattr(
            "plt_optimizer.generate.vectorize.export_per_cutter_plts", _capture_export
        )
        config_file = tmp_path / "job-config.json"
        config_file.write_text(
            json.dumps(
                {
                    "max_h_compress": 0.5,
                    "hole_margin": 0.0625,
                    "min_hole_margin": 0.05,
                    "hole_text_collision_distance": 0.1,
                    "plate_width": 30.0,
                    "plate_height": 20.0,
                    "left_clearance": 1.5,
                    "top_clearance": 0.75,
                }
            ),
            encoding="utf-8",
        )
        spec_file = self._write_spec(tmp_path)
        args = self._args(spec_file, job_config=config_file)

        assert run(args) == 0
        assert captured_kwargs["default_plate_size"] == (30.0, 20.0)
        assert captured_kwargs["default_plate_clearance"] == (1.5, 0.75)

    def test_no_plate_spec_runs_on_config_default_plates(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A spec without ``plates:`` exports onto the config-sized defaults."""
        from plt_optimizer.cli.generate import run

        spec_file = tmp_path / "no_plate.yaml"
        spec_file.write_text(
            "job:\n"
            "  name: Default Plate Job\n"
            "  layout: rows\n"
            "  labels:\n"
            "    - id: l1\n"
            "      count: 30\n"
            "      width: 6.0\n"
            "      height: 4.0\n"
            "      content:\n"
            "        - text: Hello\n",
            encoding="utf-8",
        )
        config_file = tmp_path / "job-config.json"
        config_file.write_text(
            json.dumps(
                {
                    "max_h_compress": 0.5,
                    "hole_margin": 0.0625,
                    "min_hole_margin": 0.05,
                    "hole_text_collision_distance": 0.1,
                    "plate_width": 24.0,
                    "plate_height": 16.0,
                }
            ),
            encoding="utf-8",
        )
        args = self._args(spec_file, output=tmp_path / "out", job_config=config_file)

        # 30 labels of 6x4 need more than one 24x16 sheet: the unbounded
        # default plates must overflow rather than abort.
        assert run(args) == 0
        report = json.loads(
            (tmp_path / "out" / "generation_report" / "report.json").read_text(encoding="utf-8")
        )
        assert report["summary"]["plates"] == 0
        assert len(report["outputs"]["plates"]) >= 2
        exported = sorted(p.name for p in (tmp_path / "out" / "plt").glob("*.plt"))
        plate_numbers = {name.split("_")[0] for name in exported}
        assert len(plate_numbers) >= 2


class TestHelpDisplay:
    """Tests for help text display."""

    def test_main_help_shows_subcommands(self, capsys: pytest.CaptureFixture) -> None:
        """Test that main --help shows all subcommands."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "optimize" in captured.out
        assert "generate" in captured.out
        assert "watch" in captured.out

    def test_optimize_help_shows_options(self, capsys: pytest.CaptureFixture) -> None:
        """Test that optimize --help shows all options."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "optimize", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        # Should show optimize-specific options
        assert "--fast-mode" in captured.out or "-o" in captured.out

    def test_watch_help_shows_options(self, capsys: pytest.CaptureFixture) -> None:
        """Test that watch --help shows all options."""
        from main import main

        with patch.object(sys, "argv", ["plt-optimizer", "watch", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        # Should show watch-specific options
        assert "--watch-dir" in captured.out


class TestNoMatplotlibImportPath:
    """Python 3.8 / Windows 7 guard (plt_optimizer/cli/AGENTS.md).

    The watch/optimize CLI path must stay importable without matplotlib.
    These tests run in a subprocess with a ``sys.meta_path`` blocker that
    raises on any matplotlib import, simulating the Win7 environment where
    matplotlib cannot be installed.
    """

    _BLOCKER_CODE = """
import sys

class MatplotlibBlocker:
    def find_module(self, fullname, path=None):
        if "matplotlib" in fullname:
            raise ImportError("Simulated unavailability")
        return None

sys.meta_path.insert(0, MatplotlibBlocker())

import main  # noqa: F401
sys.argv = ["plt-optimizer", "watch", "--help"]
try:
    main.main()
except SystemExit as exc:
    sys.exit(exc.code if exc.code is not None else 0)
"""

    def test_import_main_and_watch_help_without_matplotlib(self) -> None:
        """``import main`` + ``watch --help`` succeed with matplotlib blocked."""
        import subprocess

        project_root = str(Path(__file__).resolve().parent.parent)
        result = subprocess.run(
            [sys.executable, "-c", self._BLOCKER_CODE],
            cwd=project_root,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"watch path pulled in matplotlib or failed: rc={result.returncode} "
            f"stderr={result.stderr}"
        )
        assert "--watch-dir" in result.stdout
