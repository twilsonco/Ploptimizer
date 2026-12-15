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

WHY THE TRAVEL GOLDEN EXISTS (``docs/TODO.md``, closed 2026-12-03)
    Whole-block byte equality is a *cross-process* pin, so by construction it
    can only see a number that moves between interpreters. A change to the
    attribution walk, the tour pool, or the rounding moves
    ``distance.by_design_travel[].own_cutting`` / ``travel_normalized_in`` in
    all three processes identically and every PLT byte stays intact -- the
    suite stayed green while the accounting moved. ``GOLDEN_TRAVEL`` is what
    closes that: the travel split is recorded at the report's own precision, so
    a model change is a red test with the row and field named, not a silent
    re-baseline of the shop's numbers.

    Two fixtures, because a travel pin is only as strong as its sheet. ``twin``
    (``expr_twin_decimal_spec.yaml``, 1 design on 1 plate) has a single
    ``by_design_travel`` row that IS the plate row, so it pins the split and the
    rounding; ``seer`` (``tests_deps/job_specs/2026-10-06 seer.yaml``, 21
    designs on 2 plates) is where ``tour_share`` is a real apportionment between
    neighbours, so a design row that drifts onto its plate's tour is visible.

Re-recording the golden (only when the travel model changes ON PURPOSE)::

    python -c "from tests.test_generate_determinism import record_golden; print(record_golden())"

It runs this file's own harness (3 processes per case) and refuses to print when
the processes disagree, so what it prints is what the test will read.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import pytest

from plt_optimizer.generate.usage_stats import (
    DESIGN_SCOPE,
    LABEL_SCOPE,
    NORM_FIELDS,
    PLATE_TOTAL_SCOPE,
    USAGE_FLOAT_DECIMALS,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
#: Single design on a single plate. Its one ``by_design_travel`` row equals the
#: plate row, so on its own it cannot tell an apportionment from a total.
SPEC_TWIN = REPO_ROOT / "tests_deps" / "expr_twin_decimal_spec.yaml"
#: Production-shaped sheet: 21 designs over 2 plates, 6 per-cutter files, so a
#: design row is strictly smaller than its plate's row and ``tour_share`` is
#: shared out between neighbours.
SPEC_SEER = REPO_ROOT / "tests_deps" / "job_specs" / "2026-10-06 seer.yaml"

#: Case name (the key :data:`GOLDEN_TRAVEL` is stored under) -> spec to run.
CASE_SPECS: Dict[str, Path] = {"twin": SPEC_TWIN, "seer": SPEC_SEER}

# Three salted interpreters. "0"/"1"/"2" are arbitrary: any difference in the
# emitted bytes that tracks this variable is per-process state leaking into the
# toolpath.
HASH_SEEDS: Tuple[str, ...] = ("0", "1", "2")

#: Key under which the normalized ``usage`` block is stored in a run's map.
USAGE_KEY = "report.json:usage"

#: The optimizer logs a strategy that exceeds ``job_timeout`` at WARNING with
#: this phrase (``plt_optimizer/core/optimizer.py``), and a dropped strategy can
#: change the winning tour. The contract is "deterministic GIVEN A COMPLETED
#: BENCHMARK SET" (``docs/DONE.md``, 2026-12-02), so a golden comparison is
#: SKIPPED, not failed, on a machine that dropped a strategy under load: the
#: recorded numbers say nothing about a run that did not make the same choice.
STRATEGY_TIMEOUT_MARK = "timed out after"

#: Rounding slack for sums of report floats: every part is rounded to
#: :data:`USAGE_FLOAT_DECIMALS`, so a sum of N of them is exact to N half-steps.
SUM_TOL = 5 * 10 ** (-USAGE_FLOAT_DECIMALS)


@dataclass(frozen=True)
class RunOutput:
    """One fresh interpreter's pinned artifacts.

    Attributes:
        files: Output-relative POSIX path -> bytes, for every ``*.plt`` plus the
            normalized ``usage`` block under :data:`USAGE_KEY`.
        console: The run's captured stdout+stderr, scanned for
            :data:`STRATEGY_TIMEOUT_MARK`.
    """

    files: Dict[str, bytes]
    console: str


@dataclass(frozen=True)
class TravelRow:
    """One row of the travel split, at the precision the report ships it at.

    Attributes:
        row_id: The row's key (``spec_id`` for a design row, ``label_id`` for a
            placed copy).
        own_cutting: The row's own art, inches.
        rapid_intra: Pen-up hops that lift from and land inside this row, inches.
        tour_share: The plate's remaining tour rapid apportioned onto this row,
            inches.
        travel_normalized_in: The sum of the three, inches.
    """

    row_id: str
    own_cutting: float
    rapid_intra: float
    tour_share: float
    travel_normalized_in: float


@dataclass(frozen=True)
class TravelGolden:
    """The recorded travel numbers of one pinned case.

    Attributes:
        digest: SHA-256 of the canonical JSON of :func:`_travel_projection`,
            which covers the rows below plus every other travel number in the
            block (plate rows, job totals, unattributed remainder).
        by_design: ``distance.by_design_travel`` rows, sorted by ``spec_id``.
        by_label: ``distance.by_label`` rows, sorted by ``label_id``.
    """

    digest: str
    by_design: Tuple[TravelRow, ...]
    by_label: Tuple[TravelRow, ...]


# ==============================================================================
# The golden (re-recorded 2026-12-14 by record_golden() on this harness).
#
# Why the numbers moved on 2026-12-14: the 2D distance kerning metric
# (oblique pairs pay the hypotenuse; ``kerning_metric`` also joined the
# label identity digest) and the 128-band envelope re-extraction
# (``ENVELOPE_SAMPLES`` 64 -> 128, all 17 catalogs, halving the band chord)
# both shift kerning advances, so every travel row moved a few thousandths
# to hundredths of an inch.
# Why the numbers moved on 2026-12-12: the 64-band envelope re-extraction
# (``ENVELOPE_SAMPLES`` 30 -> 64 in ``fonts/extract_plt_fonts.py``, all 17
# catalogs re-extracted) tightened every band extreme, so every kerning advance
# - and with it every travel row - moved a few thousandths of an inch.
# Why the ``twin`` row_id moved (1090a20a -> 499bb1c8): it is a content-derived
# label id (``resolution.py::generate_label_id``) and the job-layer fields
# ``packing_tail_arms`` (065f26c2) and ``proof_plot_padding`` (107ce529) joined
# the identity digest after the 2026-12-03 recording - the by-design behaviour
# ``tests/AGENTS.md`` records for anonymous labels, unrelated to kerning.
# ==============================================================================

GOLDEN_TRAVEL: Dict[str, TravelGolden] = {
    "twin": TravelGolden(
        digest="4a84fce3c450e38b282f3b7aa177ed652914edd384bf099396b9f95149dd0106",
        by_design=(TravelRow("label_361a6399", 44.343608, 18.585864, 3.847636, 66.777108),),
        by_label=(
            TravelRow("label_361a6399_0", 17.114536, 6.439609, 1.485006, 25.039151),
            TravelRow("label_361a6399_1", 13.614536, 5.764942, 1.181315, 20.560793),
            TravelRow("label_361a6399_2", 13.614536, 6.381313, 1.181315, 21.177164),
        ),
    ),
    "seer": TravelGolden(
        digest="bbc4d9408eefbe4955dd5f0dccf4b6e9011af5286d7550e3a91803bbe424f5da",
        by_design=(
            TravelRow("7x5.33 placards_0000", 60.923074, 20.849027, 6.790075, 88.562176),
            TravelRow("7x5.33 placards_0001", 61.422038, 25.126631, 6.845687, 93.394355),
            TravelRow("7x5.33 placards_0002", 61.540482, 20.736779, 6.858888, 89.136148),
            TravelRow("7x5.33 placards_0003", 56.37862, 18.168936, 6.283581, 80.831137),
            TravelRow("7x5.33 placards_0004", 56.761487, 23.939913, 6.326253, 87.027653),
            TravelRow("7x5.33 placards_0005", 56.426878, 25.382028, 6.28896, 88.097866),
            TravelRow("8x8 placard", 148.778285, 51.414488, 16.581825, 216.774599),
            TravelRow("alarm placard", 52.9808, 16.719285, 11.119015, 80.8191),
            TravelRow("case tags_0000", 12.355974, 2.957269, 2.593133, 17.906376),
            TravelRow("case tags_0001", 14.711558, 2.222737, 3.087497, 20.021792),
            TravelRow("case tags_0002", 6.902468, 2.594893, 1.448613, 10.945974),
            TravelRow("case tags_0003", 12.939978, 2.155555, 2.715697, 17.81123),
            TravelRow("case tags_0004", 6.92688, 1.938407, 1.453736, 10.319023),
            TravelRow("case tags_0005", 13.470947, 2.413198, 2.827131, 18.711276),
            TravelRow("case tags_0006", 7.768694, 2.567284, 1.630406, 11.966384),
            TravelRow("case tags_0007", 11.452603, 1.654645, 2.403544, 15.510792),
            TravelRow("case tags_0008", 8.712985, 1.185742, 1.828583, 11.72731),
            TravelRow("case tags_0009", 9.238187, 1.523482, 1.938807, 12.700476),
            TravelRow("case tags_0010", 8.931043, 1.259708, 1.874347, 12.065098),
            TravelRow("case tags_0011", 9.669871, 0.945513, 2.029404, 12.644788),
            TravelRow("equipment labels", 115.334196, 27.164368, 24.205044, 166.703606),
        ),
        by_label=(
            TravelRow("7x5.33 placards_0000_0", 60.923074, 20.849027, 6.790075, 88.562176),
            TravelRow("7x5.33 placards_0001_0", 61.422038, 25.126631, 6.845687, 93.394355),
            TravelRow("7x5.33 placards_0002_0", 61.540482, 20.736779, 6.858888, 89.136148),
            TravelRow("7x5.33 placards_0003_0", 56.37862, 18.168936, 6.283581, 80.831137),
            TravelRow("7x5.33 placards_0004_0", 56.761487, 23.939913, 6.326253, 87.027653),
            TravelRow("7x5.33 placards_0005_0", 56.426878, 25.382028, 6.28896, 88.097866),
            TravelRow("8x8 placard_0", 148.778285, 51.414488, 16.581825, 216.774599),
            TravelRow("alarm placard_0", 52.9808, 16.719285, 11.119015, 80.8191),
            TravelRow("case tags_0000_0", 12.355974, 2.957269, 2.593133, 17.906376),
            TravelRow("case tags_0001_0", 14.711558, 2.222737, 3.087497, 20.021792),
            TravelRow("case tags_0002_0", 6.902468, 2.594893, 1.448613, 10.945974),
            TravelRow("case tags_0003_0", 12.939978, 2.155555, 2.715697, 17.81123),
            TravelRow("case tags_0004_0", 6.92688, 1.938407, 1.453736, 10.319023),
            TravelRow("case tags_0005_0", 13.470947, 2.413198, 2.827131, 18.711276),
            TravelRow("case tags_0006_0", 7.768694, 2.567284, 1.630406, 11.966384),
            TravelRow("case tags_0007_0", 11.452603, 1.654645, 2.403544, 15.510792),
            TravelRow("case tags_0008_0", 8.712985, 1.185742, 1.828583, 11.72731),
            TravelRow("case tags_0009_0", 9.238187, 1.523482, 1.938807, 12.700476),
            TravelRow("case tags_0010_0", 8.931043, 1.259708, 1.874347, 12.065098),
            TravelRow("case tags_0011_0", 9.669871, 0.945513, 2.029404, 12.644788),
            TravelRow("equipment labels_0", 20.888193, 3.975767, 4.383779, 29.247739),
            TravelRow("equipment labels_1", 22.893231, 6.014299, 4.804574, 33.712104),
            TravelRow("equipment labels_2", 16.888193, 6.341353, 3.544304, 26.773849),
            TravelRow("equipment labels_3", 20.888193, 3.941026, 4.383779, 29.212998),
            TravelRow("equipment labels_4", 12.888193, 2.916156, 2.704829, 18.509177),
            TravelRow("equipment labels_5", 20.888193, 3.975767, 4.383779, 29.247739),
        ),
    ),
}


def _sha256(data: bytes) -> str:
    """Return the short digest used in assertion messages."""
    return hashlib.sha256(data).hexdigest()[:12]


def _canonical(data: Any) -> bytes:
    """Serialize a structure to the canonical JSON the digests are taken over."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def _generate_once(base_dir: Path, case: str, spec: Path, hash_seed: str) -> RunOutput:
    """Run one fresh ``generate`` in a subprocess and return its pinned artifacts.

    Args:
        base_dir: Directory to write this run's output into.
        case: Case name from :data:`CASE_SPECS`, used for the run's directory.
        spec: Job spec to generate.
        hash_seed: Value for ``PYTHONHASHSEED``.

    Returns:
        The run's :class:`RunOutput`.

    Raises:
        AssertionError: If the run fails, or emits no PLT files.
    """
    out_dir = base_dir / f"run-{case}-hashseed-{hash_seed}"
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = hash_seed
    # ``~/.cache`` and ``~/.matplotlib`` are not writable in a sandboxed CI shell;
    # point every cache at this test's tmp dir so the runs are hermetic and the
    # matplotlib/fontmanager warnings stay out of the captured output.
    env["MPLCONFIGDIR"] = str(base_dir / "mplconfig")
    env["XDG_CACHE_HOME"] = str(base_dir / "xdg-cache")

    completed = subprocess.run(
        [
            sys.executable,
            "main.py",
            "generate",
            str(spec),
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
    files[USAGE_KEY] = (
        json.dumps(usage, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        .encode("utf-8")
        .replace(str(out_dir).encode("utf-8"), b"<OUT>")
    )
    assert files, f"generate emitted no PLT files under {out_dir}"
    return RunOutput(files=files, console=completed.stdout + completed.stderr)


def _usage(run: RunOutput) -> Dict[str, Any]:
    """Return the run's normalized ``usage`` block."""
    usage: Dict[str, Any] = json.loads(run.files[USAGE_KEY])
    return usage


def _distance(run: RunOutput) -> Dict[str, Any]:
    """Return the run's ``usage.distance`` block."""
    distance: Dict[str, Any] = _usage(run)["distance"]
    return distance


def _require_fields(row: Mapping[str, Any], key: str) -> None:
    """Fail loudly when a travel row is missing a field the split is named for.

    Args:
        row: One row of ``distance[key]``.
        key: The array the row came from, for the message.

    Raises:
        AssertionError: If any of :data:`NORM_FIELDS` is absent or not a number.
    """
    for field in NORM_FIELDS:
        assert field in row, f"{key} row {row.get('spec_id', row.get('label_id'))} has no {field!r}"
        value = row[field]
        assert isinstance(value, (int, float)) and not isinstance(value, bool), (
            f"{key}.{field} is {value!r}, not a number"
        )
        assert math.isfinite(float(value)), f"{key}.{field} is {value!r}"


def _split_weights(distance: Mapping[str, Any]) -> Dict[Tuple[str, str], int]:
    """Count the contributions each travel row is a sum of.

    ``SUM_TOL`` is one half-step of ``USAGE_FLOAT_DECIMALS`` (6 places), so it is
    the tolerance for ONE rounded number. Every part of a row's split (own,
    intra, tour share) is itself a sum over the row's contributions, each rounded
    on the way out of the report, so the residual of
    ``travel_normalized_in == own + intra + tour`` grows with that count - the
    same reason :func:`test_the_design_rows_partition_their_copies` scales by
    ``len(copies)``. Keyed ``(array, row_id)`` for the split-partition check.

    Args:
        distance: The ``usage.distance`` block.

    Returns:
        ``(array name, row id) -> contribution count`` (at least 1).
    """
    labels_per_plate: Dict[str, int] = {}
    for row in distance["by_label"]:
        plate = str(row["plate"])
        labels_per_plate[plate] = labels_per_plate.get(plate, 0) + 1
    weights: Dict[Tuple[str, str], int] = {}
    for row in distance["by_design_travel"]:
        weights[("by_design_travel", str(row["spec_id"]))] = max(1, int(row["copies"]))
    for row in distance["by_label"]:
        weights[("by_label", str(row["label_id"]))] = 1
    for row in distance["by_plate"]:
        weights[("by_plate", str(row["plate"]))] = max(
            1, labels_per_plate.get(str(row["plate"]), 1)
        )
    return weights


def _travel_rows(distance: Mapping[str, Any], key: str, id_field: str) -> Tuple[TravelRow, ...]:
    """Return one travel array as sorted :class:`TravelRow` tuples.

    Args:
        distance: The ``usage.distance`` block.
        key: The array to read (``by_design_travel`` / ``by_label`` / ``by_plate``).
        id_field: The row's identity field.

    Returns:
        Rows sorted by id, so the golden does not pin the report's display order
        (the byte pin covers that).
    """
    rows: List[Mapping[str, Any]] = list(distance[key])
    for row in rows:
        _require_fields(row, key)
    ordered = sorted(rows, key=lambda row: str(row[id_field]))
    return tuple(
        TravelRow(
            str(row[id_field]),
            *(float(row[field]) for field in NORM_FIELDS),
        )
        for row in ordered
    )


def _travel_projection(distance: Mapping[str, Any]) -> Dict[str, Any]:
    """Return the travel numbers a re-layout cannot move, in digest form.

    The digest deliberately covers the layout-normalised split, the job's travel
    totals and the unattributed remainder, and deliberately NOT the placement
    tour number (a row's ``rapid``), the per-file provenance (``files[]``), or
    the per-class split: those are measured through the slots and are already
    covered by the byte pin of the whole ``usage`` block.

    Args:
        distance: The ``usage.distance`` block.

    Returns:
        A JSON-serializable structure whose canonical form is digested.
    """
    return {
        "fields": list(NORM_FIELDS),
        "total": {
            field: distance["total"][field]
            for field in (
                "cutting",
                "rapid",
                "rapid_intra",
                "rapid_tour",
                "total",
                "travel_normalized_in",
            )
        },
        "unattributed": dict(distance["unattributed"]),
        "by_design": [
            {
                "spec_id": row["spec_id"],
                "scope": row["scope"],
                "copies": row["copies"],
                "holes": row["holes"],
                **{field: row[field] for field in NORM_FIELDS},
            }
            for row in sorted(distance["by_design_travel"], key=lambda row: str(row["spec_id"]))
        ],
        "by_label": [
            {
                "label_id": row["label_id"],
                "spec_id": row["spec_id"],
                "plate": row["plate"],
                "scope": row["scope"],
                "holes": row["holes"],
                **{field: row[field] for field in NORM_FIELDS},
            }
            for row in sorted(distance["by_label"], key=lambda row: str(row["label_id"]))
        ],
        "by_plate": [
            {
                "plate": row["plate"],
                "scope": row["scope"],
                "holes": row["holes"],
                **{field: row[field] for field in NORM_FIELDS},
            }
            for row in sorted(distance["by_plate"], key=lambda row: str(row["plate"]))
        ],
    }


def _travel_digest(distance: Mapping[str, Any]) -> str:
    """Return the full SHA-256 of a run's travel projection."""
    return hashlib.sha256(_canonical(_travel_projection(distance))).hexdigest()


def _skip_if_benchmark_set_incomplete(case: str, runs: Mapping[str, RunOutput]) -> None:
    """Skip (not fail) a golden comparison when a run dropped a strategy.

    Args:
        case: Case name, for the skip message.
        runs: Seed name to run output.
    """
    timed_out = sorted(seed for seed, run in runs.items() if STRATEGY_TIMEOUT_MARK in run.console)
    if timed_out:
        pytest.skip(
            f"{case}: a strategy exceeded job_timeout with PYTHONHASHSEED="
            f"{', '.join(timed_out)}, so the winning tour is not the one the golden "
            "recorded (the contract is determinism given a completed benchmark set)"
        )


def _values(row: TravelRow) -> Tuple[float, float, float, float]:
    """Return a row's four travel numbers in :data:`NORM_FIELDS` order."""
    return (
        row.own_cutting,
        row.rapid_intra,
        row.tour_share,
        row.travel_normalized_in,
    )


def _first_travel_difference(runs: Mapping[str, RunOutput]) -> str:
    """Describe the first travel disagreement between interpreters, if any.

    The message names the array, the row and the field, because that is the
    fact a byte-level digest cannot give you.

    Args:
        runs: Seed name to run output.

    Returns:
        ``""`` when every run agrees, else a one-line description.
    """
    baseline_seed, baseline_run = next(iter(runs.items()))
    baseline_distance = _distance(baseline_run)
    for key, id_field in (
        ("by_design_travel", "spec_id"),
        ("by_label", "label_id"),
        ("by_plate", "plate"),
    ):
        baseline_rows = _travel_rows(baseline_distance, key, id_field)
        for seed, run in runs.items():
            if seed == baseline_seed:
                continue
            rows = _travel_rows(_distance(run), key, id_field)
            if rows == baseline_rows:
                continue
            baseline_by_id = {row.row_id: row for row in baseline_rows}
            by_id = {row.row_id: row for row in rows}
            if set(baseline_by_id) != set(by_id):
                return (
                    f"{key}: PYTHONHASHSEED={baseline_seed} rows {sorted(baseline_by_id)}, "
                    f"PYTHONHASHSEED={seed} rows {sorted(by_id)}"
                )
            for row_id in sorted(baseline_by_id):
                for field, old, new in zip(
                    NORM_FIELDS, _values(baseline_by_id[row_id]), _values(by_id[row_id])
                ):
                    if old != new:
                        return (
                            f"{key}[{row_id}].{field}: PYTHONHASHSEED={baseline_seed} -> "
                            f"{old!r}, PYTHONHASHSEED={seed} -> {new!r}"
                        )
    for seed, run in runs.items():
        if seed == baseline_seed:
            continue
        if _travel_digest(_distance(run)) != _travel_digest(baseline_distance):
            return (
                f"travel projection digest: PYTHONHASHSEED={baseline_seed} -> "
                f"{_travel_digest(baseline_distance)[:16]}, PYTHONHASHSEED={seed} -> "
                f"{_travel_digest(_distance(run))[:16]} (a number outside the rows above moved)"
            )
    return ""


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, RunOutput]:
    """Generate the twin spec once per ``PYTHONHASHSEED`` (module-scoped: ~3 subprocesses)."""
    base_dir = tmp_path_factory.mktemp("generate_determinism")
    return {seed: _generate_once(base_dir, "twin", SPEC_TWIN, seed) for seed in HASH_SEEDS}


@pytest.fixture(scope="module")
def seer_runs(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, RunOutput]:
    """Generate the multi-design spec once per ``PYTHONHASHSEED``."""
    base_dir = tmp_path_factory.mktemp("generate_determinism_seer")
    return {seed: _generate_once(base_dir, "seer", SPEC_SEER, seed) for seed in HASH_SEEDS}


@pytest.fixture(scope="module")
def all_runs(
    runs: Dict[str, RunOutput], seer_runs: Dict[str, RunOutput]
) -> Dict[str, Dict[str, RunOutput]]:
    """Every pinned case, keyed by the name :data:`GOLDEN_TRAVEL` uses."""
    assert set(CASE_SPECS) == {"twin", "seer"}
    return {"twin": runs, "seer": seer_runs}


def _first_difference(runs: Mapping[str, RunOutput]) -> str:
    """Describe the first byte-level disagreement, for the assertion message."""
    baseline_seed = next(iter(runs))
    baseline_files = runs[baseline_seed].files
    for seed, run in runs.items():
        if seed == baseline_seed:
            continue
        for name in sorted(baseline_files):
            if name not in run.files:
                return f"{name}: present with PYTHONHASHSEED={baseline_seed}, missing with {seed}"
            if baseline_files[name] != run.files[name]:
                return (
                    f"{name}: PYTHONHASHSEED={baseline_seed} -> "
                    f"{_sha256(baseline_files[name])} ({len(baseline_files[name])} bytes), "
                    f"PYTHONHASHSEED={seed} -> {_sha256(run.files[name])} "
                    f"({len(run.files[name])} bytes)"
                )
    return ""


def record_golden() -> str:
    """Print the :data:`GOLDEN_TRAVEL` literal for every pinned case.

    Maintainer tool, not a test: run it after an intentional change to the travel
    model (attribution, tour pool, rounding) and paste the output over the
    golden. It runs this file's harness -- 3 fresh processes per case -- and
    raises if the processes disagree, so the printed numbers are exactly what
    :func:`test_travel_numbers_match_the_recorded_golden` will read.

    Returns:
        Python source for the ``GOLDEN_TRAVEL`` assignment.
    """
    base_dir = Path(tempfile.mkdtemp(prefix="plt_travel_golden_"))
    blocks: List[str] = ["GOLDEN_TRAVEL: Dict[str, TravelGolden] = {"]
    for case, spec in CASE_SPECS.items():
        runs_by_seed = {seed: _generate_once(base_dir, case, spec, seed) for seed in HASH_SEEDS}
        timed_out = sorted(
            seed for seed, run in runs_by_seed.items() if STRATEGY_TIMEOUT_MARK in run.console
        )
        if timed_out:
            raise AssertionError(
                f"{case}: a strategy exceeded job_timeout with PYTHONHASHSEED="
                f"{', '.join(timed_out)}; re-record on a quieter machine, the "
                "winning tour of a dropped strategy is not the contract"
            )
        digests = {_travel_digest(_distance(run)) for run in runs_by_seed.values()}
        if len(digests) != 1:
            raise AssertionError(f"{case}: travel is not deterministic: {sorted(digests)}")
        distance = _distance(next(iter(runs_by_seed.values())))
        blocks.append(f'    "{case}": TravelGolden(')
        blocks.append(f'        digest="{digests.pop()}",')
        for attribute, key, id_field in (
            ("by_design", "by_design_travel", "spec_id"),
            ("by_label", "by_label", "label_id"),
        ):
            rows = _travel_rows(distance, key, id_field)
            blocks.append(f"        {attribute}=(")
            for row in rows:
                blocks.append(
                    f"            TravelRow({row.row_id!r}, {row.own_cutting!r}, "
                    f"{row.rapid_intra!r}, {row.tour_share!r}, "
                    f"{row.travel_normalized_in!r}),"
                )
            blocks.append("        ),")
        blocks.append("    ),")
    blocks.append("}")
    return "\n".join(blocks)


class TestFreshProcessesEmitIdenticalPlts:
    """The shop-facing guarantee: re-running a job engraves the same file."""

    def test_every_plt_is_byte_identical_across_processes(self, runs: Dict[str, RunOutput]) -> None:
        """All pinned artifact bytes (PLTs and the ``usage`` block) agree between interpreters."""
        assert len(runs) == len(HASH_SEEDS)
        assert _first_difference(runs) == "", (
            "generate output is not a deterministic function of the spec; "
            f"first difference: {_first_difference(runs)}"
        )

    def test_file_set_is_identical_across_processes(self, runs: Dict[str, RunOutput]) -> None:
        """The same files are emitted (plate count and naming are stable too)."""
        name_sets = {seed: set(run.files) for seed, run in runs.items()}
        baseline = next(iter(name_sets.values()))
        assert all(names == baseline for names in name_sets.values()), name_sets

    def test_pin_covers_toolpath_and_borders_holes(self, runs: Dict[str, RunOutput]) -> None:
        """The pinned set contains engraved text *and* borders/holes files.

        Guards the byte pin against becoming vacuous: the toolpath (``*_txt_``)
        file is the one the stochastic strategies reorder, so a config change that
        stopped emitting it would silently reduce this test to borders only.
        """
        names = set(next(iter(runs.values())).files)
        assert any("_txt_" in name for name in names), names
        assert any("_bh_" in name for name in names), names

    def test_pin_covers_the_usage_block(self, runs: Dict[str, RunOutput]) -> None:
        """The ``usage`` accounting block is in the byte-pinned set, keys included.

        The accounting block is what the shop joins between runs, so its keys
        (``distance.by_label[].label_id`` / ``spec_id``, the ``placements`` lists
        in ``time.by_spec``) are part of the determinism contract, not only the
        engraved bytes. A fresh ``uuid4`` in ``resolution.py`` used to move every
        one of them.
        """
        baseline = next(iter(runs.values())).files[USAGE_KEY]
        assert b"by_label" in baseline and b"label_" in baseline, baseline[:400]


class TestTravelPinIsNotVacuous:
    """A travel golden is worth nothing if the rows it pins can vanish."""

    def test_the_pinned_field_order_is_the_reports_field_list(self) -> None:
        """``NORM_FIELDS`` is still the order the golden's tuples are built in.

        The golden stores ``(own_cutting, rapid_intra, tour_share,
        travel_normalized_in)`` positionally; if the package ever reorders the
        tuple, every recorded number silently lands on the wrong field.
        """
        assert NORM_FIELDS == (
            "own_cutting",
            "rapid_intra",
            "tour_share",
            "travel_normalized_in",
        ), NORM_FIELDS

    def test_every_case_reports_design_and_label_rows(
        self, all_runs: Mapping[str, Mapping[str, RunOutput]]
    ) -> None:
        """Each case engraves travel: rows exist, and the split fields are numbers on all of them."""
        for case, seed_runs in all_runs.items():
            distance = _distance(next(iter(seed_runs.values())))
            design = _travel_rows(distance, "by_design_travel", "spec_id")
            labels = _travel_rows(distance, "by_label", "label_id")
            assert design, f"{case}: by_design_travel is empty"
            assert labels, f"{case}: by_label is empty"
            assert len(design) >= len(GOLDEN_TRAVEL[case].by_design), case
            assert len(labels) >= len(GOLDEN_TRAVEL[case].by_label), case
            for row in design + labels:
                assert row.travel_normalized_in > 0.0, (case, row)
                assert row.own_cutting > 0.0, (case, row)

    def test_the_multi_design_sheet_makes_the_apportionment_real(
        self, seer_runs: Mapping[str, RunOutput]
    ) -> None:
        """On the 21-design sheet a design row is NOT its plate's row.

        The single-design fixture cannot tell an apportionment from a total --
        there its design row equals the plate row exactly. This is the assertion
        that keeps the pin from quietly becoming the twin case twice.
        """
        distance = _distance(next(iter(seer_runs.values())))
        plates = list(distance["by_plate"])
        designs = list(distance["by_design_travel"])
        assert len(plates) >= 2, [row["plate"] for row in plates]
        assert len(designs) >= 2, [row["spec_id"] for row in designs]
        plate_own = {int(row["plate"]): float(row["own_cutting"]) for row in plates}
        for row in designs:
            assert row["scope"] == DESIGN_SCOPE
            assert 0.0 < float(row["own_cutting"]) < max(plate_own.values()), row
            assert 0.0 < float(row["tour_share"]), row
        # Every label row is a placed copy on this sheet: the job draws no sheet
        # furniture, so there is no __plate_frame__ row here (that row is pinned
        # by tests/test_usage_relayout.py on a fixture that draws a border).
        assert {row["scope"] for row in distance["by_label"]} == {LABEL_SCOPE}, [
            row["scope"] for row in distance["by_label"]
        ]
        assert {row["scope"] for row in plates} == {PLATE_TOTAL_SCOPE}

    def test_a_multi_copy_design_row_is_the_sum_of_its_copies(
        self, seer_runs: Mapping[str, RunOutput]
    ) -> None:
        """A design row is the SUM over its copies, never one copy's row.

        The defect this family caught (``docs/DONE.md``, 2026-12-02) took a
        design row from whichever copy survived id de-duplication, so a repack
        that renumbered copies re-billed the row. A sheet of 1-copy designs
        cannot tell the two apart; this one's 6-copy design can.
        """
        distance = _distance(next(iter(seer_runs.values())))
        by_spec: Dict[str, List[Mapping[str, Any]]] = {}
        for row in distance["by_label"]:
            by_spec.setdefault(str(row["spec_id"]), []).append(row)
        multi = {spec: rows for spec, rows in by_spec.items() if len(rows) > 1}
        assert multi, sorted(by_spec)
        design = {str(row["spec_id"]): row for row in distance["by_design_travel"]}
        for spec, copies in multi.items():
            row = design[spec]
            assert int(row["copies"]) == len(copies), (spec, row["copies"], len(copies))
            for field in NORM_FIELDS:
                assert float(row[field]) == pytest.approx(
                    sum(float(copy[field]) for copy in copies), abs=SUM_TOL * len(copies)
                ), (spec, field)
            assert float(row["own_cutting"]) > max(float(copy["own_cutting"]) for copy in copies), (
                spec,
                row,
            )

    def test_the_split_partitions_every_rows_travel(
        self, all_runs: Mapping[str, Mapping[str, RunOutput]]
    ) -> None:
        """``travel_normalized_in`` is own + intra + tour on every row of every case.

        The tolerance is :data:`SUM_TOL` scaled by the row's contribution count
        (:func:`_split_weights`): each part is a sum over the row's labels, each
        rounded at the report's 6 decimals, so a 128-label plate row cannot be
        pinned to one label's rounding. The bound stays a derivation, never a
        literal, and it is independent of the shipped shop config - retuning
        packing moves the layouts, not this invariant.
        """
        for case, seed_runs in all_runs.items():
            distance = _distance(next(iter(seed_runs.values())))
            weights = _split_weights(distance)
            for key, rows in (
                ("by_design_travel", _travel_rows(distance, "by_design_travel", "spec_id")),
                ("by_label", _travel_rows(distance, "by_label", "label_id")),
                ("by_plate", _travel_rows(distance, "by_plate", "plate")),
            ):
                for row in rows:
                    parts = row.own_cutting + row.rapid_intra + row.tour_share
                    tolerance = SUM_TOL * weights[(key, row.row_id)]
                    assert row.travel_normalized_in == pytest.approx(parts, abs=tolerance), (
                        case,
                        key,
                        row.row_id,
                        tolerance,
                    )

    def test_the_design_rows_reconcile_with_the_job(
        self, all_runs: Mapping[str, Mapping[str, RunOutput]]
    ) -> None:
        """The 2026-11-16 invariant, at design scope: the rows add up to the job.

        ``by_design_travel`` is a partition of the job, not a sample of it, so its
        own cutting is the job's cutting and its normalized travel is the job's
        travel. A row that double-counted a plate, or a design dropped by the
        attribution walk, breaks this before the golden's digest does.
        """
        for case, seed_runs in all_runs.items():
            distance = _distance(next(iter(seed_runs.values())))
            design = _travel_rows(distance, "by_design_travel", "spec_id")
            total = distance["total"]
            assert sum(row.own_cutting for row in design) == pytest.approx(
                float(total["cutting"]), abs=SUM_TOL * len(design)
            ), case
            assert sum(row.travel_normalized_in for row in design) == pytest.approx(
                float(total["travel_normalized_in"]), abs=SUM_TOL * len(design)
            ), case


class TestTravelNumbersArePinned:
    """The accounting numbers themselves, pinned the way the bytes are."""

    def test_travel_numbers_are_identical_across_processes(
        self, all_runs: Mapping[str, Mapping[str, RunOutput]]
    ) -> None:
        """Every travel number -- row, field and digest -- matches between interpreters."""
        for case, seed_runs in all_runs.items():
            assert len(seed_runs) == len(HASH_SEEDS)
            assert _first_travel_difference(seed_runs) == "", (
                f"{case}: usage travel is not a deterministic function of the spec; "
                f"first difference: {_first_travel_difference(seed_runs)}"
            )

    def test_travel_numbers_match_the_recorded_golden(
        self, all_runs: Mapping[str, Mapping[str, RunOutput]]
    ) -> None:
        """The recorded numbers are what the machine produced -- no silent re-baseline.

        Cross-process equality cannot see a deterministic change, so the values
        are recorded: an attribution walk that re-bills a row, a tour pool whose
        weights changed, or a rounding change moves a number here, names the row
        and field, and requires a deliberate re-record (see
        :func:`record_golden`).
        """
        for case, seed_runs in all_runs.items():
            _skip_if_benchmark_set_incomplete(case, seed_runs)
            golden = GOLDEN_TRAVEL[case]
            distance = _distance(next(iter(seed_runs.values())))
            design = _travel_rows(distance, "by_design_travel", "spec_id")
            labels = _travel_rows(distance, "by_label", "label_id")
            assert design == golden.by_design, f"{case}: by_design_travel moved"
            assert labels == golden.by_label, f"{case}: by_label travel moved"
            assert _travel_digest(distance) == golden.digest, (
                f"{case}: the travel projection digest moved; the rows above are "
                "identical, so a travel number outside them (plate rows, job "
                "totals, unattributed remainder) changed"
            )

    def test_the_golden_itself_is_not_vacuous(self) -> None:
        """The recorded golden pins real, distinguishable rows.

        Guards the golden against its own rot: an emptied array, a zeroed row, or
        a truncated digest turns the test above into a tautology.
        """
        assert set(GOLDEN_TRAVEL) == set(CASE_SPECS), sorted(GOLDEN_TRAVEL)
        for case, golden in GOLDEN_TRAVEL.items():
            assert len(golden.digest) == 64, (case, golden.digest)
            assert golden.by_design and golden.by_label, case
            for row in golden.by_design + golden.by_label:
                assert row.travel_normalized_in > 0.0, (case, row)
                assert row.own_cutting > 0.0, (case, row)
                assert row.travel_normalized_in == pytest.approx(
                    row.own_cutting + row.rapid_intra + row.tour_share, abs=SUM_TOL
                ), (case, row)
        assert len({row.row_id for row in GOLDEN_TRAVEL["seer"].by_design}) >= 2
        assert len({row.row_id for row in GOLDEN_TRAVEL["twin"].by_label}) >= 2
