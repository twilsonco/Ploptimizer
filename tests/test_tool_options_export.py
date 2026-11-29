"""Export tests for per-plate ``tool_options`` (headers, names, notes, usage).

A plate engraves with exactly one set of header commands, so a label that
declares its own ``tool_options`` is packed onto a plate of its own and the
PLT files written for that plate must carry the declared block. Every
expectation about a default is read from the shipped ``job-config.json``, so a
shop retuning its registry cannot break a previously working test.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from plt_optimizer.generate.job_config import JobConfig, load_job_config
from plt_optimizer.generate.resolution import resolve_job_spec
from plt_optimizer.generate.schema import parse_yaml
from plt_optimizer.generate.tool_options import normalize_tool_options
from plt_optimizer.generate.usage_stats import build_usage_stats
from plt_optimizer.generate.vectorize import PerCutterExport, export_per_cutter_plts

_REPO_CONFIG_PATH = Path("job-config.json")
_CUTTING_VELOCITY = "cutting_velocity"


@pytest.fixture(scope="module")
def repo_config() -> JobConfig:
    """The shipped ``job-config.json`` (the config layer under test)."""
    config = load_job_config(_REPO_CONFIG_PATH)
    assert config is not None and config.defaults.tool_options is not None
    return config


def _registry(config: JobConfig) -> Dict[str, Any]:
    """The shipped ``tool_options`` registry, narrowed for these assertions."""
    registry = config.defaults.tool_options
    assert registry is not None
    return registry


def _default(config: JobConfig, key: str, cutter_class: str) -> Any:
    """One class of an option's dual default, read from the shipped config."""
    default = _registry(config)[key]["default"]
    assert isinstance(default, dict), f"{key} has no dual default in {config.path}"
    return default[cutter_class]


def _slow_value(config: JobConfig) -> float:
    """A borders speed that differs from both shipped defaults (so it splits)."""
    default = _default(config, _CUTTING_VELOCITY, "borders_holes")
    text_default = _default(config, _CUTTING_VELOCITY, "text")
    value = float(default) - 0.3
    assert value != float(default) and value != float(text_default)
    bounds = _registry(config)[_CUTTING_VELOCITY]
    assert float(bounds["min"]) <= value <= float(bounds["max"])
    return value


def _spec(slow: float, *, declared: bool) -> str:
    """A two-label job on two plain plates, one label declaring a slow border.

    Both plates declare nothing, so each tool group claims one of them; the
    group order is the label order, so plate 1 is the baseline and plate 2 the
    declared one.
    """
    declaration = (
        f"      tool_options:\n        {_CUTTING_VELOCITY}: {{ borders_holes: {slow} }}\n"
        if declared
        else ""
    )
    return f"""job:
  name: Split Pair
  plates:
    - id: one
      width: 24.0
      height: 12.0
    - id: two
      width: 24.0
      height: 12.0
  labels:
    - id: plain
      count: 1
      width: 4.0
      height: 1.5
      content:
        - text: PLAIN
          text_height: 0.5
    - id: slow
      count: 1
      width: 4.0
      height: 1.5
{declaration}      content:
        - text: SLOW
          text_height: 0.5
"""


def _export(tmp_path: Path, spec_text: str, config: JobConfig) -> PerCutterExport:
    """Run the real export of ``spec_text`` into ``tmp_path/out``."""
    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(spec_text, encoding="utf-8")
    job = parse_yaml(spec_file)
    return export_per_cutter_plts(
        resolve_job_spec(job, spec_dir=spec_file.parent),
        job.plates,
        output_dir=tmp_path / "out",
        job_id="split",
        optimize=False,
        plots=False,
        clean_plt_dir=False,
        job_spec=job,
        job_config=config,
    )


def _files(export: PerCutterExport, kind: str, plate: int) -> List[Path]:
    """The written files of one plate, filtered by layer kind (``bh`` / ``txt``).

    The plate token opens a material-less name (``p02_15_bh_job.plt``) and
    follows the material tag when the plate has one (``wkuv_p02_...``), so the
    match is on the token boundary, not on a leading underscore.
    """
    plate_token = f"p{plate:02d}_"
    return [
        path
        for path in export.plt_paths
        if (path.name.startswith(plate_token) or f"_{plate_token}" in path.name)
        and f"_{kind}_" in path.name
    ]


def _header_value(path: Path, command: str = "VS") -> Optional[str]:
    """The raw value of the first ``command<n>;`` header token in a PLT file."""
    text = path.read_text(encoding="ascii", errors="replace")
    for token in text.split(";"):
        token = token.strip()
        if token.startswith(command):
            return token[len(command) :]
    return None


class TestSplitPairHeaders:
    """The declared block reaches the PLT files of the plate that carries it."""

    def test_the_declared_plate_engraves_at_its_own_speed(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The split plate's borders/holes file carries the declared speed."""
        slow = _slow_value(repo_config)

        export = _export(tmp_path, _spec(slow, declared=True), repo_config)

        assert len(export.plt_paths) > 0
        borders = _files(export, "bh", 2)
        assert borders, [path.name for path in export.plt_paths]
        assert _header_value(borders[0]) == f"{slow:.2f}"

    def test_the_baseline_plate_is_untouched(self, tmp_path: Path, repo_config: JobConfig) -> None:
        """The plate that declares nothing keeps the config's own defaults."""
        slow = _slow_value(repo_config)
        borders_default = float(_default(repo_config, _CUTTING_VELOCITY, "borders_holes"))
        assert slow != borders_default

        export = _export(tmp_path, _spec(slow, declared=True), repo_config)

        borders = _files(export, "bh", 1)
        assert borders
        assert _header_value(borders[0]) == f"{borders_default:.2f}"

    def test_the_text_class_keeps_cascading(self, tmp_path: Path, repo_config: JobConfig) -> None:
        """A borders-only declaration leaves the text file at the text default."""
        slow = _slow_value(repo_config)
        text_default = float(_default(repo_config, _CUTTING_VELOCITY, "text"))

        export = _export(tmp_path, _spec(slow, declared=True), repo_config)

        text_files = _files(export, "txt", 2)
        assert text_files
        assert _header_value(text_files[0]) == f"{text_default:.2f}"

    def test_a_job_with_no_declaration_is_one_baseline_group(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """No declaration: every plate keeps the config defaults (legacy bytes)."""
        borders_default = float(_default(repo_config, _CUTTING_VELOCITY, "borders_holes"))

        export = _export(tmp_path, _spec(_slow_value(repo_config), declared=False), repo_config)

        for path in _files(export, "bh", 1) + _files(export, "bh", 2):
            assert _header_value(path) == f"{borders_default:.2f}"
        assert dict(export.tool_options_by_plate) == {}


class TestSplitPairNaming:
    """A split plate is named like any other plate; the reason is in the report."""

    def test_filenames_carry_plain_plate_numbers(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """No tool-option token ever reaches a filename."""
        slow = _slow_value(repo_config)

        export = _export(tmp_path, _spec(slow, declared=True), repo_config)

        names = [path.name for path in export.plt_paths]
        assert any(name.startswith("p01_") for name in names)
        assert any(name.startswith("p02_") for name in names)
        joined = " ".join(names).lower()
        for token in (f"vs{slow:g}", f"{slow:g}", "borders_holes"):
            assert token not in joined

    def test_the_export_reports_the_block_and_the_reason(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The per-plate maps carry the block and the operator-facing note."""
        slow = _slow_value(repo_config)

        export = _export(tmp_path, _spec(slow, declared=True), repo_config)

        assert export.tool_options_by_plate[2] == normalize_tool_options(
            {_CUTTING_VELOCITY: {"borders_holes": slow}}
        )
        # The map is sparse: a plate that declares nothing is absent, not None.
        assert export.tool_options_by_plate.get(1) is None
        note = export.tool_notes_by_plate[2]
        assert f"{slow:g}" in note and "borders/holes" in note
        assert 1 not in export.tool_notes_by_plate

    def test_a_per_file_note_names_the_plate_of_every_file(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """Each written file knows the block it was engraved with."""
        slow = _slow_value(repo_config)

        export = _export(tmp_path, _spec(slow, declared=True), repo_config)

        borders = _files(export, "bh", 2)[0]
        assert export.file_tool_options[borders] == export.tool_options_by_plate[2]
        assert export.file_tool_notes[borders] == export.tool_notes_by_plate[2]


class TestUsageFollowsThePlate:
    """A plate declared slower is billed slower (the plan's usage contract)."""

    def test_the_plate_estimate_uses_the_plate_block(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """``usage.time`` resolves each plate from the block it engraved with."""
        slow = _slow_value(repo_config)
        spec_file = tmp_path / "spec.yaml"
        spec_text = _spec(slow, declared=True)
        spec_file.write_text(spec_text, encoding="utf-8")
        job = parse_yaml(spec_file)
        resolved = resolve_job_spec(job, spec_dir=spec_file.parent)

        export = _export(tmp_path, spec_text, repo_config)
        usage = build_usage_stats(
            resolved_labels=resolved,
            packed_plates=export.packed_plates,
            combined_by_plate=export.combined_by_plate,
            plt_files=export.plt_paths,
            material_by_plate=export.material_by_plate,
            job_spec=job,
            job_config=repo_config,
            plate_tool_options=export.tool_options_by_plate,
        )

        model = usage["time"]["model_by_plate"]
        assert model["2"]["borders_holes"][_CUTTING_VELOCITY] == pytest.approx(slow)
        assert model["2"]["text"][_CUTTING_VELOCITY] == pytest.approx(
            float(_default(repo_config, _CUTTING_VELOCITY, "text"))
        )
        # The job-level model stays the untouched baseline.
        assert usage["time"]["model"]["borders_holes"][_CUTTING_VELOCITY] == pytest.approx(
            float(_default(repo_config, _CUTTING_VELOCITY, "borders_holes"))
        )

    def test_a_run_without_declarations_reports_no_plate_models(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The additive key is absent when nothing was declared."""
        spec_text = _spec(_slow_value(repo_config), declared=False)
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(spec_text, encoding="utf-8")
        job = parse_yaml(spec_file)
        resolved = resolve_job_spec(job, spec_dir=spec_file.parent)

        export = _export(tmp_path, spec_text, repo_config)
        usage = build_usage_stats(
            resolved_labels=resolved,
            packed_plates=export.packed_plates,
            combined_by_plate=export.combined_by_plate,
            plt_files=export.plt_paths,
            material_by_plate=export.material_by_plate,
            job_spec=job,
            job_config=repo_config,
            plate_tool_options=export.tool_options_by_plate,
        )

        assert "model_by_plate" not in usage["time"]
