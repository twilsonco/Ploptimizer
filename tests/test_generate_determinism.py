"""End-to-end determinism: one spec, N fresh interpreters, byte-identical PLTs.

This is the pin for the product requirement in the root ``AGENTS.md`` section 4
("identical input must engrave identical output"). It is deliberately a
subprocess test: the defect it guards was per-*call* randomness inside one
process, and the mechanism that fixes it (a seed derived from the layer's own
geometry) must also hold across processes and machines -- which is exactly what
``PYTHONHASHSEED`` variation probes, since a ``hash``-derived seed would change
every run.

Measured before the fix (2026-12-02): 10 generate calls of
``tests_deps/expr_twin_decimal_spec.yaml`` produced 2 distinct ``*_txt_*.plt``
byte-strings, and ``logs_generate/generate.log`` showed the ensemble winner
rotating between ``Genetic Algorithm``, ``Simulated Annealing`` and ``Insertion
Heuristic`` for the same spec. The ``*_bh_*.plt`` borders/holes file was already
stable -- label placement is deterministic, the *stroke order* of the engraved
toolpath was not (the opposite of what ``docs/TODO.md`` recorded; see
``docs/DONE.md``).

Why the pin covers ``*.plt`` and the ``usage`` block: the report's *identity*
keys are content-derived (``plt_optimizer/generate/resolution.py`` digests the
label, see ``tests/test_label_identity.py``), so the production-accounting block
in ``generation_report/report.json`` is byte-comparable too, once the run's own
output paths are normalized. The whole ``report.json`` is deliberately NOT
pinned: it carries ``generated_at``, stage timings and log paths, which are
legitimately volatile - so the pin extracts its ``usage`` key and re-serializes
that, which is exactly the part the shop joins between runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = REPO_ROOT / "tests_deps" / "expr_twin_decimal_spec.yaml"

# Three salted interpreters. "0"/"1"/"2" are arbitrary: any difference in the
# emitted bytes that tracks this variable is per-process state leaking into the
# toolpath.
HASH_SEEDS: Tuple[str, ...] = ("0", "1", "2")


def _sha256(data: bytes) -> str:
    """Return the short digest used in assertion messages."""
    return hashlib.sha256(data).hexdigest()[:12]


def _generate_once(base_dir: Path, hash_seed: str) -> Dict[str, bytes]:
    """Run one fresh ``generate`` in a subprocess and return its pinned artifacts.

    Args:
        base_dir: Directory to write this run's output into.
        hash_seed: Value for ``PYTHONHASHSEED``.

    Returns:
        Mapping of output-relative POSIX path -> exact file bytes, for ``*.plt``
        plus the ``usage`` accounting block of ``generation_report/report.json``
        (key ``report.json:usage``, re-serialized as canonical JSON - the report
        file itself is not pinnable, see the module docstring). Every occurrence
        of this run's own output directory is replaced with ``<OUT>`` first: the
        shop runs the same job into a new directory, so a recorded absolute path
        is a fact about where the run wrote, not about what it engraved.

    Raises:
        AssertionError: If the run fails, or emits no PLT files.
    """
    out_dir = base_dir / f"run-hashseed-{hash_seed}"
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = hash_seed
    # ``~/.cache`` and ``~/.matplotlib`` are not writable in a sandboxed CI shell;
    # point every cache at this test's tmp dir so the runs are hermetic and the
    # matplotlib/fontconfig warnings stay out of the captured output.
    env["MPLCONFIGDIR"] = str(base_dir / "mplconfig")
    env["XDG_CACHE_HOME"] = str(base_dir / "xdg-cache")

    completed = subprocess.run(
        [
            sys.executable,
            "main.py",
            "generate",
            str(SPEC),
            "-o",
            str(out_dir),
            "--no-plots",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert completed.returncode == 0, (
        f"generate failed with PYTHONHASHSEED={hash_seed}: "
        f"{completed.stdout[-3000:]}\n{completed.stderr[-3000:]}"
    )

    files = {
        path.relative_to(out_dir).as_posix(): path.read_bytes().replace(
            str(out_dir).encode("utf-8"), b"<OUT>"
        )
        for path in sorted(out_dir.rglob("*.plt"))
    }
    report_path = out_dir / "generation_report" / "report.json"
    assert report_path.is_file(), f"generate emitted no report.json under {out_dir}"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    usage = report.get("usage")
    assert isinstance(usage, dict), f"report.json carries no usage block: {sorted(report)}"
    files["report.json:usage"] = (
        json.dumps(usage, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        .encode("utf-8")
        .replace(str(out_dir).encode("utf-8"), b"<OUT>")
    )
    assert files, f"generate emitted no PLT files under {out_dir}"
    return files


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Dict[str, bytes]]:
    """Generate the spec once per ``PYTHONHASHSEED`` (module-scoped: ~3 subprocesses)."""
    base_dir = tmp_path_factory.mktemp("generate_determinism")
    return {seed: _generate_once(base_dir, seed) for seed in HASH_SEEDS}


def _first_difference(runs: Dict[str, Dict[str, bytes]]) -> str:
    """Describe the first byte-level disagreement, for the assertion message."""
    baseline_seed, baseline = next(iter(runs.items()))
    for seed, files in runs.items():
        if seed == baseline_seed:
            continue
        for name in sorted(baseline):
            if name not in files:
                return f"{name}: present with PYTHONHASHSEED={baseline_seed}, missing with {seed}"
            if baseline[name] != files[name]:
                return (
                    f"{name}: PYTHONHASHSEED={baseline_seed} -> "
                    f"{_sha256(baseline[name])} ({len(baseline[name])} bytes), "
                    f"PYTHONHASHSEED={seed} -> {_sha256(files[name])} "
                    f"({len(files[name])} bytes)"
                )
    return ""


class TestFreshProcessesEmitIdenticalPlts:
    """The shop-facing guarantee: re-running a job engraves the same file."""

    def test_every_plt_is_byte_identical_across_processes(
        self, runs: Dict[str, Dict[str, bytes]]
    ) -> None:
        """All pinned artifact bytes (PLTs and the ``usage`` block) agree between interpreters."""
        assert len(runs) == len(HASH_SEEDS)
        assert _first_difference(runs) == "", (
            "generate output is not a deterministic function of the spec; "
            f"first difference: {_first_difference(runs)}"
        )

    def test_file_set_is_identical_across_processes(
        self, runs: Dict[str, Dict[str, bytes]]
    ) -> None:
        """The same files are emitted (plate count and naming are stable too)."""
        name_sets = {seed: set(files) for seed, files in runs.items()}
        baseline = next(iter(name_sets.values()))
        assert all(names == baseline for names in name_sets.values()), name_sets

    def test_pin_covers_toolpath_and_borders_holes(self, runs: Dict[str, Dict[str, bytes]]) -> None:
        """The pinned set contains engraved text *and* borders/holes files.

        Guards the byte pin against becoming vacuous: the toolpath (``*_txt_``)
        file is the one the stochastic strategies reorder, so a config change that
        stopped emitting it would silently reduce this test to borders only.
        """
        names = set(next(iter(runs.values())))
        assert any("_txt_" in name for name in names), names
        assert any("_bh_" in name for name in names), names

    def test_pin_covers_the_usage_block(self, runs: Dict[str, Dict[str, bytes]]) -> None:
        """The ``usage`` accounting block is in the byte-pinned set, keys included.

        The accounting block is what the shop joins between runs, so its keys
        (``distance.by_label[].label_id`` / ``spec_id``, the ``placements`` lists
        in ``time.by_spec``) are part of the determinism contract, not only the
        engraved bytes. A fresh ``uuid4`` in ``resolution.py`` used to move every
        one of them.
        """
        baseline = next(iter(runs.values()))["report.json:usage"]
        assert b"by_label" in baseline and b"label_" in baseline, baseline[:400]
