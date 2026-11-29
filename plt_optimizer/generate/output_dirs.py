"""Output-directory housekeeping for the generation pipeline.

The generate pipeline writes its production artifacts - the per-cutter PLT
sheets - into ``<output_dir>/plt/``, and a shop re-runs the same job over and
over as a label is tuned. Merged output leaves the superseded sheets sitting
beside the current ones, and the one file an operator must not pick up at the
plotter is the PLT of the revision before the one being engraved. This module
owns the one housekeeping step that prevents it: clearing the PLT directory
before a run writes its sheets.

Kept separate from :mod:`plt_optimizer.generate.vectorize` (which pulls in
numpy, matplotlib and vpype) so the rule is importable - and testable - on the
light import path, and so the export module stays about geometry.

Example:
    >>> from pathlib import Path
    >>> from plt_optimizer.generate.output_dirs import reset_plt_dir
    >>> reset_plt_dir(Path("/tmp/out/plt"), Path("/tmp/out"))  # doctest: +SKIP
    0
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from plt_optimizer.utils.logging import TextLogger

# Module logger: the CLI's report capture listens on the package logger, so a
# warning raised here reaches the generation report's ``warnings`` list.
_LOG = logging.getLogger(__name__)

__all__ = ["reset_plt_dir"]


def _remove_tree_best_effort(plt_dir: Path) -> int:
    """Delete as much of a directory tree as the operating system allows.

    Fallback for :func:`reset_plt_dir` when :func:`shutil.rmtree` refuses: one
    locked file (a PLT open in a viewer, a sheet the plotter controller still
    holds) must not strand the rest of the tree, because the sheets that *can*
    be removed are the ones that would otherwise be engraved by mistake.
    Entries are visited deepest-first so a directory is empty before the
    :meth:`pathlib.Path.rmdir` that follows its contents.

    Args:
        plt_dir: Directory whose **contents** are removed (the directory itself
            is left in place).

    Returns:
        Number of files (and symlinks) successfully removed.
    """
    removed = 0
    entries = sorted(
        plt_dir.rglob("*"),
        key=lambda entry: (len(entry.parts), entry.as_posix()),
        reverse=True,
    )
    for entry in entries:
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
                removed += 1
            elif entry.is_dir():
                entry.rmdir()
        except OSError:
            continue
    return removed


def _warn(message: str, logger: TextLogger | None = None) -> None:
    """Report a housekeeping problem on both logging topologies.

    Args:
        message: The warning text (already fully formatted).
        logger: Optional report logger; ``None`` logs to the module logger only.
    """
    _LOG.warning(message)
    if logger:
        logger.warning(message)


def reset_plt_dir(
    plt_dir: Path,
    output_dir: Path,
    logger: TextLogger | None = None,
) -> int:
    """Remove the PLT output directory so a run writes its sheets from scratch.

    A shop engraves a revision, copies the sheets in ``plt/`` to the plotter,
    tweaks the job, and engraves again. Clearing the directory first makes
    ``plt/`` exactly the run's own output, so a superseded sheet is never
    picked up between the two runs.

    The delete is **best effort**: whatever can be removed is removed, and a
    failure (a locked file, a read-only share) is logged as a WARNING naming
    the directory and the run continues. Housekeeping must never fail a job
    that would otherwise engrave fine, and the warning - which reaches the
    generation report - makes the survivor visible.

    Never follows a symlink: :func:`shutil.rmtree` refuses a symlinked
    directory, which is detected and reported here before any delete, so a
    ``plt`` link pointing at (for example) a share of archived sheets is never
    emptied.

    Args:
        plt_dir: The ``<output_dir>/plt`` directory to remove.
        output_dir: Base output directory, used only as a guard: a ``plt_dir``
            that resolves to the run's own root is never deleted (it would take
            the report, the PDFs and the proofs with it).
        logger: Optional report logger; receives the same warnings as the
            module log.

    Returns:
        Number of files removed (``0`` when the directory did not exist).
    """
    if plt_dir.is_symlink():
        _warn(
            f"Refusing to clear the PLT directory {plt_dir}: it is a symbolic "
            "link. Remove the link by hand and re-run.",
            logger,
        )
        return 0
    if not plt_dir.exists():
        return 0
    if plt_dir.resolve() == output_dir.resolve():
        _warn(
            f"Refusing to clear the PLT directory {plt_dir}: it is the run's own output root.",
            logger,
        )
        return 0

    try:
        removed = sum(1 for entry in plt_dir.rglob("*") if entry.is_file())
        shutil.rmtree(plt_dir)
    except OSError as exc:
        removed = _remove_tree_best_effort(plt_dir)
        _warn(
            f"Could not fully clear the PLT directory {plt_dir} ({exc}); "
            f"{removed} file(s) were removed and the rest were left in place. "
            "Close any program holding a sheet open, or delete the directory "
            "by hand, so a superseded sheet is never engraved by mistake.",
            logger,
        )
        return removed

    if removed:
        _LOG.info("Cleared %d stale file(s) from %s", removed, plt_dir)
    return removed
