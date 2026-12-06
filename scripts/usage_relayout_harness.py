"""Re-layout harness for the ``usage`` per-label accounting rows.

The point of this harness is a measurement a report cannot make: a label's
``distance.by_label`` row is attributed through placement-slot containment, so
a spec edit that moves slots (plate size, ``label_spacing``,
``allow_rotation``, ``count``) moves the row even when the design did not
change. The harness runs the PRODUCTION pipeline for a fixture spec and a set of
mutations of it, and records what each per-copy travel row did under each
mutation, so the invariants are pinned by ``tests/test_usage_relayout.py``:

* a label's own cutting, its intra-label rapid and its drill holes do not move
  when the layout moves (they are properties of the art);
* the layout-relative parts are reported separately (``rapid``, ``tour_share``),
  so a consumer can see the tour number move without mistaking it for a
  consumption change;
* every row reconciles with the job totals, before and after a re-layout.

Run directly to print the mutation table (``uv run python
scripts/usage_relayout_harness.py``) or to record the pinned baseline
(``--write-baseline``), which ``tests/test_usage_relayout.py`` compares against.
Everything is written under a temp directory; nothing in the repo is touched.

The per-copy numbers come from
:func:`plt_optimizer.generate.usage_stats.measure_label_travel`, the same
attribution and normalization the report is built with, because a report row is
per DESIGN: three copies of one design are one row, and the fact that has to
catch is that the three copies carry three different tour numbers.
"""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import yaml  # noqa: E402

from plt_optimizer.generate.job_config import load_job_config  # noqa: E402
from plt_optimizer.generate.job_prep import JobPreparationError, prepare_job  # noqa: E402
from plt_optimizer.generate.usage_stats import (  # noqa: E402
    NORM_FIELDS,
    TOUR_MODEL_CAPPED_FIELD,
    TOUR_MODEL_FIELD,
    build_usage_stats,
    layout_fingerprint,
    measure_label_travel,
)
from plt_optimizer.generate.vectorize import export_per_cutter_plts  # noqa: E402

JOB_CONFIG_PATH = REPO / "job-config.json"
TOOLS_PATH = REPO / "tools.json"
FIXTURE_SPEC = REPO / "tests_deps" / "expr_twin_decimal_spec.yaml"
BASELINE_PATH = REPO / "tests_deps" / "usage_relayout_baseline.json"

#: The fixture's three copies are one design, so the design key that rows are
#: grouped by is derived, not pinned: a fixture edit changes the key, not the
#: test. The four normalized fields plus the own-art tour MODEL and its cap flag:
#: the table's whole point is to show `tour_share` moving under a layout knob
#: while `tour_model_in` does not.
DESIGN_KEYS = (*NORM_FIELDS, TOUR_MODEL_FIELD, TOUR_MODEL_CAPPED_FIELD)


@dataclass
class RunResult:
    """One pipeline run of one spec variant.

    Attributes:
        case: The variant key (``base`` or a mutation name).
        per_copy: The per-copy ground-truth rows, sorted by plate then
            placement id.
        per_design: The report's ``distance.by_design_travel`` rows - one per
            DESIGN, summed over its copies and its plates.
        plate_frame: The sheet-furniture rows, keyed by plate number.
        totals: The measured job totals the rows must reconcile against.
        layout_fingerprints: ``{"plate:N": fp, "total": fp}``.
        plates: How many plates the job packed onto.
        block: The whole ``usage`` block of the run.
    """

    case: str
    per_copy: List[Dict[str, Any]] = field(default_factory=list)
    per_design: List[Dict[str, Any]] = field(default_factory=list)
    plate_frame: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    totals: Dict[str, float] = field(default_factory=dict)
    layout_fingerprints: Dict[str, str] = field(default_factory=dict)
    plates: int = 0
    block: Dict[str, Any] = field(default_factory=dict)
    skipped: str = ""

    def design_rows(self) -> Dict[str, Dict[str, Any]]:
        """The report's per-design rows, keyed by spec id.

        Returns:
            Spec id to the row. No filtering is needed: ``by_design_travel``
            carries no plate-frame row, because sheet furniture belongs to no
            design.
        """
        return {str(row["spec_id"]): row for row in self.per_design}

    def copy_rows_by_design(self) -> Dict[str, List[Dict[str, Any]]]:
        """The ground-truth per-copy rows, grouped by design.

        Returns:
            Spec id to its copies, in placement-id order.
        """
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.per_copy:
            grouped.setdefault(str(row["spec_id"]), []).append(row)
        for rows in grouped.values():
            rows.sort(key=lambda row: str(row["label_id"]))
        return grouped


def mutate(base: Mapping[str, Any], changes: Mapping[str, Any]) -> Dict[str, Any]:
    """Apply a dotted-key mutation to a copy of a spec mapping.

    Args:
        base: The spec mapping (the fixture's YAML, unwrapped from ``job``).
        changes: Dotted paths to values, e.g. ``{"plates.0.width": 14}`` (an
            all-digit path segment indexes a list). A ``None`` value REMOVES the
            key, and prunes every container the removal leaves empty: a spec left
            with ``tool_options: {}`` is not a spec with the block removed, and the
            schema reads an emptied block as an explicit defaulted one - which
            measures the case the caller thought it dropped.

    Returns:
        A mutated deep copy; ``base`` is unchanged.

    Raises:
        KeyError: If a list index named by the path is out of range, or a leaf
            lands on a scalar. A mutation never creates a container: inventing a
            ``plates`` block to mutate would measure a layout the job never asked
            for, so :func:`resolve_knobs` refuses the path and the caller skips
            the case instead (see :func:`run_all`).
        IndexError: If a list index is out of range.
    """
    spec: Dict[str, Any] = copy.deepcopy(dict(base))
    for dotted, value in changes.items():
        parts = dotted.split(".")
        # The containers on the path, outermost first, so a removal can prune
        # inward-out from the leaf (the spec root is never on the list, so it is
        # never pruned, and a container that still has keys stops the walk).
        parents: List[Tuple[Any, str]] = []
        node: Any = spec
        for part in parts[:-1]:
            parents.append((node, part))
            node = node[int(part)] if part.isdigit() else node[part]
        last = parts[-1]
        if value is None:
            if isinstance(node, dict) and last in node:
                del node[last]
                for parent, key in reversed(parents):
                    index = int(key) if key.isdigit() else key
                    child = parent[index]
                    if isinstance(child, (dict, list)) and not child:
                        del parent[index]
                    else:
                        break
            continue
        if isinstance(node, list):
            node[int(last)] = value
        else:
            node[last] = value
    return spec


def run_spec(
    case: str,
    spec: Mapping[str, Any],
    workdir: Path,
    source_spec_path: Path = FIXTURE_SPEC,
) -> RunResult:
    """Run the production pipeline over one spec mapping and measure it.

    Args:
        case: The variant key (used as the job id and output directory name).
        spec: The spec mapping (without the ``job`` wrapper).
        workdir: Directory to write the spec and the emitted PLTs into.
        source_spec_path: Where the un-mutated spec came from - the directory its
            side files (a ``replacement_text_file``, say) are resolved against.

    Returns:
        The run's rows, totals, fingerprints and the whole ``usage`` block.
    """
    out = workdir / case
    out.mkdir(parents=True, exist_ok=True)
    spec_path = out / "spec.yaml"
    spec_path.write_text(yaml.safe_dump({"job": dict(spec)}, sort_keys=False), encoding="utf-8")
    # A spec is written to its own directory, and a production spec resolves its
    # side files (replacement_text_file, and anything else relative to the job
    # file) from the file's own location. Those side files are read-only inputs,
    # so they are linked next to the copy; a symlink costs nothing, and on a
    # machine that cannot create one (Windows without Developer Mode) the real
    # file is copied instead.
    for sibling in sorted(source_spec_path.parent.iterdir()):
        target = out / sibling.name
        if sibling.is_file() and not target.exists():
            try:
                # Absolute: a relative link would resolve against the temp
                # directory, not against the repository.
                target.symlink_to(sibling.resolve())
            except OSError:
                shutil.copy2(sibling, target)

    job_config = load_job_config(JOB_CONFIG_PATH)
    try:
        tools = json.loads(TOOLS_PATH.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError(f"cannot read the cutter inventory {TOOLS_PATH}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{TOOLS_PATH} is not valid JSON: {exc}") from exc
    inventory = tools.get("available_cutters")
    prepared = prepare_job(
        spec_path,
        job_config=job_config,
        job_config_path=JOB_CONFIG_PATH,
        inventory=inventory,
        boundary_hole_cutter=None,
        stage_timings=None,
    )
    job = prepared.job
    export = export_per_cutter_plts(
        prepared.resolved_labels,
        job.plates,
        output_dir=out,
        job_id=case,
        name=job.name,
        optimize=True,
        plots=False,
        default_plots=False,
        clean_plt_dir=True,
        clean_pdf_dir=True,
        allow_rotation=job.allow_rotation,
        fast_mode=False,
        logger=None,
        layout=job.layout,
        job_spec=job,
        job_config=job_config,
        available_cutters=inventory,
        stage_timings=None,
    )
    plt_files = [Path(path) for path in export.plt_paths]
    block = build_usage_stats(
        resolved_labels=prepared.resolved_labels,
        packed_plates=export.packed_plates,
        combined_by_plate=export.combined_by_plate,
        plt_files=plt_files,
        material_by_plate=export.material_by_plate,
        job_spec=job,
        job_config=job_config,
    )
    measured = measure_label_travel(
        plt_files=plt_files,
        packed_plates=export.packed_plates,
        combined_by_plate=export.combined_by_plate,
        material_by_plate=export.material_by_plate,
        resolved_labels=prepared.resolved_labels,
    )
    return RunResult(
        case=case,
        per_copy=list(measured["per_copy"]),
        # The report's OWN design array, not the per-copy rows keyed by spec id:
        # copies of one design share a content-addressed spec id, so keying the
        # copy rows by it keeps one arbitrary copy and reports its art as the
        # design's - which then "moves" between runs whenever placement order
        # shuffles which copy survives. ``by_design_travel`` is the sum.
        per_design=list(block["distance"].get("by_design_travel", ())),
        plate_frame=dict(measured["plate_frame"]),
        totals=dict(measured["totals"]),
        layout_fingerprints={
            "total": layout_fingerprint(export.packed_plates),
            **{
                f"plate:{number}": layout_fingerprint([plate])
                for number, plate in enumerate(export.packed_plates, start=1)
            },
        },
        plates=len(export.packed_plates),
        block=block,
    )


# ==============================================================================
# Cases
# ==============================================================================

#: Every mutation is a slot move, not a design edit - except the last two, which
#: deliberately change the design (``count``) and the material, to pin what the
#: rows are NOT allowed to do: a copy's row never grows with ``count``, and a
#: stock change never touches a travel number.
#: One layout knob per case, with every schema-valid place the knob may live.
_CASE_KNOBS: Dict[str, Tuple[Tuple[str, Any], ...]] = {
    # The fixture ships label_spacing 0, i.e. the copies touch and share border
    # edges, so a segment on a shared edge has no per-label owner in the art
    # itself. The base is the same job at a real pitch; the spacing cases below
    # mutate away from it.
    "base": (("label_spacing", 0.25),),
    "plate_14x10": (("plates.0.width", 14.0), ("plates.0.height", 10.0)),
    "plate_10x14": (("plates.0.width", 10.0), ("plates.0.height", 14.0)),
    "spacing_0p0": (("label_spacing", 0.0),),
    "spacing_0p5": (("label_spacing", 0.5),),
    "margin_1p0": (("plates.0.h_margin", 1.0),),
    "no_rotation": (("allow_rotation", False),),
    "packing_priority_rotations_last": (
        (
            "packing_priority",
            [
                "material",
                "plate_fill",
                "coverage",
                "fill_axis",
                "cross_axis",
                "ink_bbox",
                "rotations",
            ],
        ),
    ),
    "count_2": (("count", 2),),
    "material_acrylic": (("plates.0.material", "acrylic"), ("material", "acrylic")),
}

#: Knobs whose level the spec chooses, listed best match first: a job may put
#: `count` on the label, the plate, or the job, and a mutation must land on the
#: level THIS spec uses (see :func:`resolve_knobs`). A knob not listed here is
#: mutated at exactly the path the case names - plate geometry, `label_spacing`,
#: `allow_rotation` and `packing_priority` are not level-ambiguous in a way that
#: changes what is measured.
_KNOB_ALIASES: Dict[str, Tuple[str, ...]] = {
    "count": ("count", "labels.0.count", "content.0.count"),
    "material": ("material", "plates.0.material", "labels.0.material"),
}


def _declaration_paths(spec: Mapping[str, Any], key: str) -> Tuple[str, ...]:
    """Every path one knob can be written at, best-matching first.

    A spec names the level it uses: the pinned fixture puts the job's stock on
    ``plates.0.material`` and its sheet size on ``plates.0.width``, while a
    label-level job puts stock on the job's ``material`` and takes its sheet from
    the shop defaults. Binding a knob where the spec does not declare it measures
    a field the job ignores - and a job-level layout field on a spec that packs
    explicit plates is a schema error - so the level that ALREADY carries the key
    wins. When nothing declares it, the key is added where the schema defaults it
    for that shape of job: on the first plate when the job declares plates, else
    on the job.

    Args:
        spec: The spec mapping (unwrapped from ``job``).
        key: The bare knob name, e.g. ``"material"``.

    Returns:
        Candidate dotted paths, declarations first, then the defaults.
    """
    declared: List[str] = []
    plates = spec.get("plates")
    labels = spec.get("labels")
    if isinstance(plates, list):
        declared += [
            f"plates.{index}.{key}"
            for index, item in enumerate(plates)
            if isinstance(item, dict) and key in item
        ]
    if key in spec:
        declared.append(key)
    if isinstance(labels, list):
        declared += [
            f"labels.{index}.{key}"
            for index, item in enumerate(labels)
            if isinstance(item, dict) and key in item
        ]
    defaults: List[str] = []
    if isinstance(plates, list) and plates:
        defaults.append(f"plates.0.{key}")
    defaults.append(key)
    if isinstance(labels, list) and labels:
        defaults.append(f"labels.0.{key}")
    return tuple(declared + [path for path in defaults if path not in declared])


def _parents_exist(spec: Mapping[str, Any], dotted: str) -> bool:
    """Does every container on a dotted path exist (the leaf may be new)?

    Args:
        spec: The spec mapping to walk.
        dotted: Dotted path, e.g. ``"plates.0.label_spacing"``.

    Returns:
        ``True`` when every step but the last exists. A leaf is settable inside a
        block the job already declares - `label_spacing` added to an existing
        ``plates[0]`` is a legal knob the schema defaults - while a path whose
        container is absent (``plates.0.width`` on a job that declares no
        ``plates``) would have to invent a layout, and is refused.
    """
    parts = dotted.split(".")
    if len(parts) == 1:
        return True
    node: Any = spec
    for part in parts[:-1]:
        if isinstance(node, list):
            if not part.isdigit() or int(part) >= len(node):
                return False
            node = node[int(part)]
        elif isinstance(node, dict):
            if part not in node:
                return False
            node = node[part]
        else:
            return False
    return isinstance(node, (dict, list))


def resolve_knobs(spec: Mapping[str, Any], knobs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    """Bind a case's knobs to the paths this spec can carry.

    A knob like `count` or `material` is legal at several levels - job, plate,
    label - and a spec names only the level it uses: the pinned fixture puts the
    job's stock on ``plates.0.material``, a label-level job puts it on the job.
    Mutating a path the job cannot express would measure a layout the job did not
    ask for, so a bare knob binds to the first path in
    :func:`_declaration_paths` whose containers exist, and a case whose knobs all
    bind nowhere is reported as skipped by :func:`run_all`.

    Args:
        spec: The spec mapping (unwrapped from ``job``).
        knobs: The case's ``(path, value)`` pairs.

    Returns:
        Resolved ``{path: value}``; a knob with no expressible path is absent.
    """
    resolved: Dict[str, Any] = {}
    for path, value in knobs:
        # A dotted knob (``plates.0.width``) names its own node; only a bare
        # knob (``count``) needs a level picked for it.
        candidates = _declaration_paths(spec, path) if "." not in path else (path,)
        for candidate in candidates:
            if _parents_exist(spec, candidate):
                resolved[candidate] = value
                break
    return resolved


CASES: Dict[str, Dict[str, Any]] = {case: dict(knobs) for case, knobs in _CASE_KNOBS.items()}


def run_all(
    workdir: Path,
    cases: Optional[Sequence[str]] = None,
    spec_path: Path = FIXTURE_SPEC,
) -> Dict[str, RunResult]:
    """Run a spec and every mutation of it.

    Args:
        workdir: Directory for the per-case outputs.
        cases: Case keys to run (default: every case in :data:`CASES`).
        spec_path: The job YAML to mutate (default: the pinned fixture, which is
            what the recorded baseline describes). The mutation set is a property
            of the layout knobs, not of the job, so it applies to any spec.

    Returns:
        Case key to its :class:`RunResult`.
    """
    source = Path(spec_path)
    loaded = yaml.safe_load(source.read_text(encoding="utf-8"))
    base: Dict[str, Any] = loaded["job"]
    keys = list(CASES) if cases is None else list(cases)
    results: Dict[str, RunResult] = {}
    for key in keys:
        knobs = resolve_knobs(base, _CASE_KNOBS[key])
        if not knobs:
            wanted = ", ".join(sorted({path.split(".")[0] for path, _ in _CASE_KNOBS[key]}))
            results[key] = RunResult(case=key, skipped=f"spec has no {wanted}")
            continue
        try:
            mutated = mutate(base, knobs)
        except (KeyError, IndexError) as exc:
            # The job has no such knob (no explicit `plates`, one label, no
            # `plate_fill`). Say which key, do not invent one and call the
            # invention a mutation - and do not abort the other cases.
            results[key] = RunResult(case=key, skipped=f"spec has no {exc}")
            continue
        try:
            results[key] = run_spec(key, mutated, workdir, source)
        except JobPreparationError as exc:
            # The mutation is syntactically fine but the schema refuses it for
            # THIS job, e.g. `count` on a spec driven by a
            # `replacement_text_file` (the file's line count IS the count). A
            # case a job cannot express is reported, not fatal: the point of the
            # harness is to run on any operator spec, not only on the fixture.
            first = str(exc).strip().splitlines()[0] if str(exc).strip() else "rejected"
            results[key] = RunResult(case=key, skipped=f"schema rejects it: {first}")
    return results


# ==============================================================================
# Baseline
# ==============================================================================


def summarize(run: RunResult) -> Dict[str, Any]:
    """Reduce a run to the numbers the baseline pins.

    Args:
        run: One pipeline run.

    Returns:
        A JSON-ready summary: per-design rows, per-copy design-key values, the
        plate-frame rows, the totals and the layout fingerprints.
    """
    return {
        "case": run.case,
        "skipped": run.skipped,
        "plates": run.plates,
        "layout": run.layout_fingerprints,
        "totals": {key: round(float(value), 6) for key, value in run.totals.items()},
        "per_design": {
            # Only the keys the row carries: `by_design_travel` has no as-laid
            # `cutting` / `rapid` pair (a design spans plates, so those are not
            # its properties), and a `null` in the baseline would read as a
            # measurement of zero.
            spec_id: {
                key: row[key]
                for key in (*DESIGN_KEYS, "cutting", "rapid", "holes", "scope", "copies")
                if key in row
            }
            for spec_id, row in sorted(run.design_rows().items())
        },
        "per_copy": {
            spec_id: [
                {
                    **{key: row.get(key) for key in DESIGN_KEYS},
                    "cutting": row.get("cutting"),
                    "rapid": row.get("rapid"),
                }
                for row in rows
            ]
            for spec_id, rows in sorted(run.copy_rows_by_design().items())
        },
        "plate_frame": {
            plate: {key: row.get(key) for key in DESIGN_KEYS}
            for plate, row in sorted(run.plate_frame.items())
        },
    }


def write_baseline(
    path: Path = BASELINE_PATH,
    workdir: Optional[Path] = None,
    spec_path: Path = FIXTURE_SPEC,
) -> Dict[str, Any]:
    """Run every case and pin the summary as the regression baseline.

    Args:
        path: Where to write the baseline JSON.
        workdir: Working directory for the runs (default: a temp dir).
        spec_path: The job YAML to run (default: the pinned fixture, and the one
            the shipped baseline was recorded from).

    Returns:
        The baseline mapping that was written.
    """
    owned = workdir is None
    directory = workdir or Path(tempfile.mkdtemp(prefix="plt-relayout-"))
    runs = run_all(directory, spec_path=spec_path)
    baseline = {
        "fixture": Path(spec_path).name,
        "cases": {k: summarize(r) for k, r in runs.items()},
    }
    path.write_text(json.dumps(baseline, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    if owned:
        # The runs are already measured; a directory the OS will not hand back
        # (an editor holding a file open, say) must not fail the baseline.
        try:
            shutil.rmtree(directory, ignore_errors=True)
        except OSError:  # pragma: no cover - defensive, ignore_errors already set
            print(f"left the work directory behind: {directory}", file=sys.stderr)
    return baseline


def load_baseline(path: Path = BASELINE_PATH) -> Dict[str, Any]:
    """Read the pinned baseline.

    Args:
        path: The baseline JSON.

    Returns:
        The baseline mapping.

    Raises:
        RuntimeError: If the baseline is missing or is not valid JSON.
    """
    try:
        loaded: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # a dev tool must say WHICH file it lost
        raise RuntimeError(f"cannot read the re-layout baseline at {path}: {exc}") from exc
    return loaded


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Print the mutation table, or record the baseline.

    Args:
        argv: Argument override (default: ``sys.argv[1:]``).

    Returns:
        Process exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__ or "")
    parser.add_argument("--write-baseline", action="store_true", help="pin tests_deps baseline")
    parser.add_argument(
        "--spec",
        default=str(FIXTURE_SPEC),
        help="job YAML to mutate and measure (default: the pinned fixture)",
    )
    parser.add_argument("--cases", nargs="*", default=None, help="case keys to run")
    parser.add_argument("--workdir", default=None, help="output directory to keep")
    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])

    spec_path = Path(args.spec)
    if not spec_path.is_file():
        print(f"no such spec: {spec_path}", file=sys.stderr)
        return 2
    directory = (
        Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="plt-relayout-"))
    )
    if args.write_baseline:
        write_baseline(workdir=directory, spec_path=spec_path)
        print(f"baseline written: {BASELINE_PATH}")
        return 0

    runs = run_all(directory, args.cases, spec_path=spec_path)
    base = runs["base"]
    base_design = base.design_rows()
    base_copies = base.copy_rows_by_design()
    print(f"fixture: {spec_path.name}; base plates={base.plates}")
    for case, run in runs.items():
        if run.skipped:
            print(f"  skipped {case}: {run.skipped}")
    for spec_id, rows in sorted(base_copies.items()):
        print(
            f"  design {spec_id}: own="
            f"{[round(float(row['own_cutting']), 4) for row in rows]} "
            f"intra={[round(float(row['rapid_intra']), 4) for row in rows]} "
            f"tour={[round(float(row['tour_share']), 4) for row in rows]} "
            f"model={[row.get(TOUR_MODEL_FIELD) for row in rows]} "
            f"rapid(as reported)={[round(float(row['rapid']), 4) for row in rows]}"
        )
    print(
        f"{'case':22s} {'plate':>5s} {'plates':>6s} "
        f"{'design rows moved':>18s}  per-copy fields moved"
    )
    for case, run in runs.items():
        if run.skipped:
            print(f"{case:22s} {'-':>5s} {'-':>6s} {'-':>18s}  skipped: {run.skipped}")
            continue
        design = run.design_rows()
        moved = sorted(
            spec_id
            for spec_id, row in design.items()
            if any(
                _moved(row.get(key), base_design.get(spec_id, {}).get(key)) for key in DESIGN_KEYS
            )
        )
        copy_moved: Dict[str, List[str]] = {}
        for spec_id, copies in sorted(run.copy_rows_by_design().items()):
            for index, row in enumerate(copies):
                reference = base_copies.get(spec_id, [])
                if index >= len(reference):
                    continue
                fields = [
                    key for key in DESIGN_KEYS if _moved(row.get(key), reference[index].get(key))
                ]
                if fields:
                    copy_moved.setdefault(f"{spec_id[:8]}#{index}", []).extend(fields)
        print(
            f"{case:22s} "
            f"{'Y' if run.layout_fingerprints['total'] != base.layout_fingerprints['total'] else 'n':>5s} "
            f"{run.plates:>6d} "
            f"{len(moved):>18d}  " + json.dumps(copy_moved, sort_keys=True)
        )
    print(f"workdir: {directory}")
    return 0


def _moved(value: Any, reference: Any, tolerance: float = 1e-6) -> bool:
    """Report whether a number changed beyond a tolerance.

    Args:
        value: The number after the mutation.
        reference: The number in the base run.
        tolerance: Absolute difference tolerated as unchanged.

    Returns:
        ``True`` when the numbers differ (including a presence change).
    """
    if value is None or reference is None:
        return bool(value != reference)
    return abs(float(value) - float(reference)) > tolerance


if __name__ == "__main__":
    raise SystemExit(main())
