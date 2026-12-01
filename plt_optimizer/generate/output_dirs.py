"""Output-directory housekeeping for the generation pipeline.

The generate pipeline writes three artifact trees under its output directory -
the per-cutter PLT sheets in ``plt/``, the PDF proofs in ``pdf/`` and the
report surface (``report.json``, ``summary.txt``, ``jobset.json``) in
``generation_report/`` - and a shop re-runs the same job over and over as a
label is tuned. Merged output leaves the superseded artifacts sitting beside
the current ones, and the one file an operator must not pick up at the plotter
is the PLT of the revision before the one being engraved. This module owns the
one housekeeping step that prevents it: clearing an output directory before a
run writes into it.

Every tree follows the same rule - the directory holds exactly the artifacts
this run writes - and each tree has its own opt-out switch, the CLI's
``--keep-old-plt-dir`` / ``--keep-old-pdf-dir`` / ``--keep-old-report-dir``.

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
from typing import Literal

from plt_optimizer.utils.logging import TextLogger

# Module logger: the CLI's report capture listens on the package logger, so a
# warning raised here reaches the generation report's ``warnings`` list.
_LOG = logging.getLogger(__name__)

__all__ = [
    "OutputTree",
    "reset_output_dir",
    "reset_pdf_dir",
    "reset_plt_dir",
    "reset_report_dir",
]

#: The artifact trees a run owns, keyed by their directory name under the
#: output root. Each has its own wipe switch; the wording of the warnings
#: explains what is at stake for that tree.
OutputTree = Literal["plt", "pdf", "report"]

#: The noun used for each tree in the housekeeping messages.
_TREE_NOUN: dict[OutputTree, str] = {"plt": "PLT", "pdf": "PDF", "report": "report"}

#: The clause naming the risk a survivor of each tree creates.
_TREE_RISK: dict[OutputTree, str] = {
    "plt": "so a superseded sheet is never engraved by mistake",
    "pdf": "so a superseded proof is never handed out as the current one",
    "report": "so a superseded run's report is never read as this run's",
}


def _remove_tree_best_effort(target_dir: Path) -> int:
    """Delete as much of a directory tree as the operating system allows.

    Fallback for :func:`reset_output_dir` when :func:`shutil.rmtree` refuses:
    one locked file (a PLT open in a viewer, a sheet the plotter controller
    still holds) must not strand the rest of the tree, because the files that
    *can* be removed are the ones that would otherwise be used by mistake.
    Entries are visited deepest-first so a directory is empty before the
    :meth:`pathlib.Path.rmdir` that follows its contents.

    Args:
        target_dir: Directory whose **contents** are removed (the directory
            itself is left in place).

    Returns:
        Number of files (and symlinks) successfully removed.
    """
    removed = 0
    entries = sorted(
        target_dir.rglob("*"),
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


def reset_output_dir(
    target_dir: Path,
    output_dir: Path,
    logger: TextLogger | None = None,
    *,
    tree: OutputTree = "plt",
) -> int:
    """Remove one output directory so a run writes its artifacts from scratch.

    A shop engraves a revision, copies the sheets in ``plt/`` to the plotter,
    tweaks the job, and engraves again. Clearing the directory first makes it
    exactly the run's own output, so a superseded artifact is never picked up
    between the two runs.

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
        target_dir: The directory to remove (``<output_dir>/plt``, ``pdf`` or
            ``generation_report``).
        output_dir: Base output directory, used only as a guard: a
            ``target_dir`` that resolves to the run's own root is never deleted
            (it would take the other artifact trees with it).
        logger: Optional report logger; receives the same warnings as the
            module log.
        tree: Which artifact tree is being cleared, for the wording of the
            warnings (what is at stake differs per tree).

    Returns:
        Number of files removed (``0`` when the directory did not exist).
    """
    noun = _TREE_NOUN[tree]
    risk = _TREE_RISK[tree]
    if target_dir.is_symlink():
        _warn(
            f"Refusing to clear the {noun} directory {target_dir}: it is a "
            "symbolic link. Remove the link by hand and re-run.",
            logger,
        )
        return 0
    if not target_dir.exists():
        return 0
    if target_dir.resolve() == output_dir.resolve():
        _warn(
            f"Refusing to clear the {noun} directory {target_dir}: it is the "
            "run's own output root.",
            logger,
        )
        return 0

    try:
        removed = sum(1 for entry in target_dir.rglob("*") if entry.is_file())
        shutil.rmtree(target_dir)
    except OSError as exc:
        removed = _remove_tree_best_effort(target_dir)
        _warn(
            f"Could not fully clear the {noun} directory {target_dir} ({exc}); "
            f"{removed} file(s) were removed and the rest were left in place. "
            f"Close any program holding a file open, or delete the directory "
            f"by hand, {risk}.",
            logger,
        )
        return removed

    if removed:
        _LOG.info("Cleared %d stale file(s) from %s", removed, target_dir)
    return removed


def reset_plt_dir(
    plt_dir: Path,
    output_dir: Path,
    logger: TextLogger | None = None,
) -> int:
    """Remove the ``plt/`` directory so a run writes its sheets from scratch.

    A shop engraves a revision, copies the sheets in ``plt/`` to the plotter,
    tweaks the job, and engraves again. Clearing the directory first makes
    ``plt/`` exactly the run's own output, so a superseded sheet is never
    picked up between the two runs. Same rule and same best-effort behavior as
    :func:`reset_output_dir`; see it for the full contract.

    Args:
        plt_dir: The ``<output_dir>/plt`` directory to remove.
        output_dir: Base output directory, used only as the run-root guard.
        logger: Optional report logger; receives the same warnings as the
            module log.

    Returns:
        Number of files removed (``0`` when the directory did not exist).
    """
    return reset_output_dir(plt_dir, output_dir, logger, tree="plt")


def reset_pdf_dir(
    pdf_dir: Path,
    output_dir: Path,
    logger: TextLogger | None = None,
) -> int:
    """Remove the ``pdf/`` directory so a run writes its proofs from scratch.

    Proofs are what get handed to a customer as the picture of the job, so a
    run's ``pdf/`` is its own: a proof of a retired revision is not left beside
    the current sheets. Same rule and same best-effort behavior as
    :func:`reset_output_dir`; see it for the full contract.

    Args:
        pdf_dir: The ``<output_dir>/pdf`` directory to remove.
        output_dir: Base output directory, used only as the run-root guard.
        logger: Optional report logger; receives the same warnings as the
            module log.

    Returns:
        Number of files removed (``0`` when the directory did not exist).
    """
    return reset_output_dir(pdf_dir, output_dir, logger, tree="pdf")


def reset_report_dir(
    report_dir: Path,
    output_dir: Path,
    logger: TextLogger | None = None,
) -> int:
    """Remove the report directory so a run writes its report from scratch.

    ``generation_report/`` is written by the pipeline alone (``report.json``,
    ``summary.txt`` and, for a batch, ``jobset.json``), and the report is the
    LAST thing a run writes - so the clear happens at the START of the run.
    After any run the directory is that run's report, including the failure
    report of a run that blew up on the way to the plotter, and a report from a
    job that has since been renamed is never read as the current one. Same rule
    and same best-effort behavior as :func:`reset_output_dir`; see it for the
    full contract.

    Args:
        report_dir: The report directory to remove.
        output_dir: Base output directory, used only as the run-root guard.
        logger: Optional report logger; receives the same warnings as the
            module log.

    Returns:
        Number of files removed (``0`` when the directory did not exist).
    """
    return reset_output_dir(report_dir, output_dir, logger, tree="report")
