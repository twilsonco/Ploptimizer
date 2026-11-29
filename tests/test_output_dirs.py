"""Tests for :mod:`plt_optimizer.generate.output_dirs` (the PLT-directory wipe).

These pin the housekeeping rule the shop depends on: a run's ``plt/`` holds
exactly that run's sheets, so a superseded sheet can never be picked up at the
plotter - and a directory that cannot be cleared (a locked file, a read-only
share) warns instead of failing a job that would otherwise engrave fine.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional, cast

import pytest

from plt_optimizer.generate.output_dirs import (
    _remove_tree_best_effort,
    reset_plt_dir,
)
from plt_optimizer.utils.logging import TextLogger

WARNING_LOGGER = "plt_optimizer.generate.output_dirs"


class _RecordingLogger:
    """Stand-in for :class:`TextLogger` that keeps the warnings it receives."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)


def _seed_plt_dir(root: Path) -> Path:
    """Create a ``plt`` directory holding sheets and a nested subdirectory."""
    plt = root / "plt"
    (plt / "sub").mkdir(parents=True)
    (plt / "stale.plt").write_text("IN;SP1;PU;SP;EA;\n", encoding="utf-8")
    (plt / "notes.txt").write_text("not a sheet\n", encoding="utf-8")
    (plt / "sub" / "deep.plt").write_text("IN;SP1;PU;SP;EA;\n", encoding="utf-8")
    return plt


class TestResetPltDir:
    """The wipe removes the whole tree and reports what it removed."""

    def test_missing_directory_is_a_silent_noop(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A first run (no plt/ yet) removes nothing and logs nothing."""
        with caplog.at_level(logging.INFO, logger=WARNING_LOGGER):
            assert reset_plt_dir(tmp_path / "plt", tmp_path) == 0
        assert not caplog.records

    def test_the_whole_tree_is_removed(self, tmp_path: Path) -> None:
        """Sheets, non-sheet files and subdirectories all go."""
        plt = _seed_plt_dir(tmp_path)
        assert reset_plt_dir(plt, tmp_path) == 3
        assert not plt.exists()

    def test_only_the_plt_directory_is_touched(self, tmp_path: Path) -> None:
        """``pdf/`` and ``generation_report/`` survive the wipe."""
        plt = _seed_plt_dir(tmp_path)
        pdf = tmp_path / "pdf"
        pdf.mkdir()
        (pdf / "stale.pdf").write_text("proof\n", encoding="utf-8")
        report = tmp_path / "generation_report"
        report.mkdir()
        (report / "notes.txt").write_text("kept\n", encoding="utf-8")

        reset_plt_dir(plt, tmp_path)

        assert (pdf / "stale.pdf").exists()
        assert (report / "notes.txt").exists()

    def test_the_run_root_is_never_deleted(self, tmp_path: Path) -> None:
        """A plt_dir that IS the output root is refused (defensive guard)."""
        (tmp_path / "report.json").write_text("{}\n", encoding="utf-8")
        logger = _RecordingLogger()

        assert reset_plt_dir(tmp_path, tmp_path, cast(TextLogger, logger)) == 0

        assert (tmp_path / "report.json").exists()
        assert logger.warnings and "own output root" in logger.warnings[0]

    def test_a_symlinked_plt_directory_is_never_followed(self, tmp_path: Path) -> None:
        """A ``plt`` link to archived sheets is refused, not emptied."""
        if os.name == "nt":
            pytest.skip("creating a symlink needs privileges on Windows")
        archive = tmp_path / "archive"
        archive.mkdir()
        (archive / "old.plt").write_text("IN;SP;EA;\n", encoding="utf-8")
        link = tmp_path / "plt"
        link.symlink_to(archive, target_is_directory=True)
        logger = _RecordingLogger()

        assert reset_plt_dir(link, tmp_path, cast(TextLogger, logger)) == 0

        assert link.is_symlink()
        assert (archive / "old.plt").exists()
        assert logger.warnings and "symbolic link" in logger.warnings[0]

    def test_a_failed_wipe_warns_and_reports_the_survivors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A locked tree is reported on both logging topologies, not raised."""
        plt = _seed_plt_dir(tmp_path)
        logger = _RecordingLogger()

        def _refuse(path: Path, *args: object, **kwargs: object) -> None:
            raise PermissionError(13, "The process cannot access the file", str(path))

        monkeypatch.setattr("plt_optimizer.generate.output_dirs.shutil.rmtree", _refuse)
        with caplog.at_level(logging.WARNING, logger=WARNING_LOGGER):
            removed = reset_plt_dir(plt, tmp_path, cast(TextLogger, logger))

        assert removed == 3
        assert not (plt / "stale.plt").exists()
        assert not (plt / "sub" / "deep.plt").exists()
        assert len(logger.warnings) == 1
        assert "Could not fully clear the PLT directory" in logger.warnings[0]
        assert str(plt) in caplog.text
        assert "Could not fully clear the PLT directory" in caplog.text


class TestRemoveTreeBestEffort:
    """The rmtree fallback removes what the OS allows and leaves the rest."""

    def test_contents_go_and_the_directory_stays(self, tmp_path: Path) -> None:
        """The caller owns the directory; the fallback empties it."""
        plt = _seed_plt_dir(tmp_path)
        assert _remove_tree_best_effort(plt) == 3
        assert plt.is_dir()
        assert not list(plt.iterdir())

    def test_a_file_that_cannot_be_unlinked_is_left_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One locked sheet must not strand the sheets beside it."""
        plt = _seed_plt_dir(tmp_path)
        real_unlink = Path.unlink

        def _locked(self: Path, missing_ok: bool = False) -> None:
            if self.name == "deep.plt":
                raise PermissionError(13, "The process cannot access the file", str(self))
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _locked)

        assert _remove_tree_best_effort(plt) == 2
        assert (plt / "sub" / "deep.plt").exists()
        assert not (plt / "stale.plt").exists()
        assert not (plt / "notes.txt").exists()

    def test_an_empty_directory_counts_as_zero(self, tmp_path: Path) -> None:
        """A plt/ with no files reports zero removals (and stays quiet)."""
        plt = tmp_path / "plt"
        plt.mkdir()
        assert _remove_tree_best_effort(plt) == 0


class TestLoggingTopology:
    """The wipe's INFO line and its WARNINGs both reach the right sink."""

    def test_a_cleared_directory_logs_one_info_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The success count is INFO, so a default run stays quiet."""
        plt = _seed_plt_dir(tmp_path)
        with caplog.at_level(logging.INFO, logger=WARNING_LOGGER):
            reset_plt_dir(plt, tmp_path)
        messages = [record.getMessage() for record in caplog.records]
        assert any("Cleared 3 stale file(s)" in message for message in messages)

    def test_no_report_logger_is_fine(self, tmp_path: Path) -> None:
        """``logger=None`` (the library default) still clears the directory."""
        plt = _seed_plt_dir(tmp_path)
        assert reset_plt_dir(plt, tmp_path, cast(Optional[TextLogger], None)) == 3
