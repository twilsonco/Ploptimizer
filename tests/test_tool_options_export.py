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
from plt_optimizer.generate.vectorize import (
    PerCutterExport,
    _parse_plt_stem,
    export_per_cutter_plts,
)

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

    def test_each_file_is_timed_at_the_velocity_its_headers_carry(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """A line's own speed bills the file it engraved, not the plate's.

        Every written file is timed at the ``VS`` its own header declares - the
        plate's plain text file at the plate/job text rate, the split file at the
        line's - so the split is visible as a rate, not an average. Billing every
        text file at the plate's rate (the bug) times the split file too cheaply by
        the ratio of the two speeds.
        """
        slow = _text_slow(repo_config)
        spec_text = _line_spec(slow)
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
            file_tool_options=export.file_tool_options,
        )

        rows = {str(row["path"]): row for row in usage["distance"]["files"]}
        declared = {path: float(_header_value(Path(path), "VS") or 0.0) for path in rows}
        assert len(set(declared.values())) > 1, "the line declared no split"
        for path, velocity in declared.items():
            cutting = float(rows[path]["cutting"])
            assert float(rows[path]["by_operation"]["cutting"]) == pytest.approx(cutting / velocity)
        # The split file is the text file the plate's model cannot describe.
        text_files = {
            path: velocity
            for path, velocity in declared.items()
            if _parse_plt_stem(Path(path).name).kind == "txt"
        }
        assert len(set(text_files.values())) == 2, "the text layer did not split"
        split = min(text_files, key=lambda path: text_files[path])
        assert text_files[split] == pytest.approx(slow)
        assert usage["time"]["model_by_file"][split]["text"][_CUTTING_VELOCITY] == (
            pytest.approx(slow)
        )
        assert usage["time"]["model_by_file"][split]["text"]["tool_options_source"] == "file"
        # The per-file seconds are the job's total: the rate moved, the sum did not.
        assert float(usage["time"]["total"]["total"]) == pytest.approx(
            sum(float(row["seconds"]) for row in usage["distance"]["files"]), abs=1e-4
        )


def _text_slow(config: JobConfig) -> float:
    """A text speed that differs from both shipped defaults (so it splits)."""
    text_default = float(_default(config, _CUTTING_VELOCITY, "text"))
    borders_default = float(_default(config, _CUTTING_VELOCITY, "borders_holes"))
    value = text_default - 0.3
    assert value != text_default and value != borders_default
    bounds = _registry(config)[_CUTTING_VELOCITY]
    assert float(bounds["min"]) <= value <= float(bounds["max"])
    return value


def _line_spec(slow: float, *, declared: bool = True) -> str:
    """One label, two lines; the second declares its own text speed.

    The scalar shorthand is the line-level spelling: a content line's strokes
    always engrave on a text pen, so there is no cutter class to name.
    """
    declaration = (
        f"          tool_options:\n            {_CUTTING_VELOCITY}: {slow}\n" if declared else ""
    )
    return f"""job:
  name: Line Split
  plates:
    - id: one
      width: 24.0
      height: 12.0
  labels:
    - id: tag
      count: 1
      width: 6.0
      height: 2.0
      content:
        - text: FAST
          text_height: 0.5
        - text: SLOW
          text_height: 0.5
{declaration}"""


def _two_cutter_spec(slow: float) -> str:
    """One label, two cutters: a text line and a declaring toolpath line.

    The toolpath is a rectangle, so the 0.25 cutter has NO borders/holes work:
    its base text layer is empty, which is exactly the shape that used to
    consume the plain file name for a file that is never written.
    """
    return f"""job:
  name: Empty Base Layer
  plates:
    - id: one
      width: 24.0
      height: 12.0
  labels:
    - id: tag
      count: 1
      width: 6.0
      height: 2.0
      content:
        - text: NAME
          text_height: 0.5
        - toolpath: rect.plt
          cutter_size: 0.25
          tool_options:
            {_CUTTING_VELOCITY}: {{ text: {slow} }}
"""


def _write_rect_fixture(spec_dir: Path) -> None:
    """A 2x1in rectangle toolpath in the spec directory (1016 units/inch)."""
    (spec_dir / "rect.plt").write_text(
        "IN;SP9000;PU0,0;PD0,1016,2032,1016,0;PU;SP;IN;\n", encoding="ascii"
    )


class TestSplitNaming:
    """A tool split names the file that exists; it never invents a second one."""

    def test_an_empty_base_layer_does_not_take_the_plain_name(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """One declaring cutter, one file: the file keeps its plain name."""
        slow = _text_slow(repo_config)
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(_two_cutter_spec(slow), encoding="utf-8")
        _write_rect_fixture(tmp_path)
        job = parse_yaml(spec_file)

        export = export_per_cutter_plts(
            resolve_job_spec(job, spec_dir=spec_file.parent),
            job_id="empty base",
            output_dir=tmp_path / "out",
            job_config=repo_config,
            job_spec=job,
        )

        names = [path.name for path in export.plt_paths]
        slow_files = [p for p in export.plt_paths if _header_value(p) == f"{slow:.2f}"]
        assert len(slow_files) == 1, names
        assert "_txt_2_" not in slow_files[0].name, names

    def test_an_empty_base_layer_is_not_reported_as_a_split(
        self, tmp_path: Path, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The split warning is a cost notice; one file is not a cost."""
        import logging

        slow = _text_slow(repo_config)
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(_two_cutter_spec(slow), encoding="utf-8")
        _write_rect_fixture(tmp_path)
        job = parse_yaml(spec_file)

        with caplog.at_level(logging.WARNING):
            export_per_cutter_plts(
                resolve_job_spec(job, spec_dir=spec_file.parent),
                job_id="empty base",
                output_dir=tmp_path / "out",
                job_config=repo_config,
                job_spec=job,
            )

        assert not [r for r in caplog.records if "is split into" in r.getMessage()]


class TestLineLevelSplits:
    """A content line's own tool options engrave on a pen and a PLT of their own."""

    @staticmethod
    def _txt(export: PerCutterExport) -> List[Path]:
        """Every text file of the run (the spec has a single, material-less plate,
        whose name carries no ``p01_`` token)."""
        return [path for path in export.plt_paths if "_txt_" in path.name]

    def test_the_slow_line_gets_its_own_text_file(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """One plate, one label, two text speeds: two text files."""
        slow = _text_slow(repo_config)
        text_default = float(_default(repo_config, _CUTTING_VELOCITY, "text"))

        export = _export(tmp_path, _line_spec(slow), repo_config)

        files = self._txt(export)
        assert len(files) == 2, [path.name for path in export.plt_paths]
        assert sorted(str(_header_value(path)) for path in files) == sorted(
            [f"{text_default:.2f}", f"{slow:.2f}"]
        )

    def test_the_split_file_takes_the_next_ordinal(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The second file of a cutter is ``..._txt_2_...``, not a tool token."""
        export = _export(tmp_path, _line_spec(_text_slow(repo_config)), repo_config)

        names = sorted(path.name for path in self._txt(export))
        assert len(names) == 2
        split = [name for name in names if "_txt_2_" in name]
        assert split == [name for name in names if "_2" in name], names
        assert len(split) == 1, names

    def test_the_baseline_line_keeps_the_run_speed(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The declaration is per line: the untouched line keeps the cascade."""
        text_default = float(_default(repo_config, _CUTTING_VELOCITY, "text"))

        export = _export(tmp_path, _line_spec(_text_slow(repo_config)), repo_config)

        baseline = [p for p in self._txt(export) if _header_value(p) == f"{text_default:.2f}"]
        assert baseline
        content = baseline[0].read_text(encoding="ascii", errors="replace")
        assert "FAST" not in content  # the file is ink, not glyphs
        # Only the declaring line's strokes left for the other file.
        slow_file = [p for p in self._txt(export) if p not in baseline][0]
        baseline_strokes = content.count("PU")
        slow_strokes = slow_file.read_text(encoding="ascii", errors="replace").count("PU")
        assert baseline_strokes > 0 and slow_strokes > 0

    def test_a_line_that_restates_the_default_does_not_split(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """A declaration equal to the run's value adds no pen, no file."""
        text_default = float(_default(repo_config, _CUTTING_VELOCITY, "text"))

        export = _export(tmp_path, _line_spec(text_default), repo_config)

        files = self._txt(export)
        assert len(files) == 1, [path.name for path in export.plt_paths]
        assert _header_value(files[0]) == f"{text_default:.2f}"

    def test_a_line_with_no_declaration_leaves_one_file(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """No declaration anywhere: the legacy single text file per cutter."""
        text_default = float(_default(repo_config, _CUTTING_VELOCITY, "text"))

        export = _export(tmp_path, _line_spec(0.5, declared=False), repo_config)

        files = self._txt(export)
        assert len(files) == 1
        assert _header_value(files[0]) == f"{text_default:.2f}"

    def test_each_file_knows_the_block_it_engraved_with(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The per-file maps report the line's block, not the plate's."""
        slow = _text_slow(repo_config)

        export = _export(tmp_path, _line_spec(slow), repo_config)

        slow_file = [p for p in self._txt(export) if _header_value(p) == f"{slow:.2f}"][0]
        assert export.file_tool_options[slow_file] == normalize_tool_options(
            {_CUTTING_VELOCITY: {"text": slow}}
        )
        assert f"{slow:g}" in export.file_tool_notes[slow_file]

    def test_the_split_name_still_reads_its_cutter(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The ordinal sits after the kind, so the stem parser keeps the tool."""

        export = _export(tmp_path, _line_spec(_text_slow(repo_config)), repo_config)

        split = [p for p in self._txt(export) if "_txt_2_" in p.name][0]
        assert _parse_plt_stem(split.stem).cutter == "60"
        assert _parse_plt_stem(split.stem).kind == "txt"
