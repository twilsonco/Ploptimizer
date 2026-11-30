"""Emission tests for the ``borders_holes_output`` cascade field.

A label's plate-cut border (SP2) and its drill holes (SP3) share the
boundary/hole cutter, so they are engraved in one run and written to one
``<cutter>_bh_<job>.plt`` file. The field splits that run: ``separate`` writes a
borders-only ``_b_`` file and a holes-only ``_h_`` file, ``borders_only`` and
``holes_only`` write one layer and log a warning about the layer they drop. The
mode changes FILES only -- the plate is packed, cleared and proofed with both
layers under every mode -- so every test here compares a mode against the
``combined`` baseline it must not disturb.

Every expectation about a default is read from the shipped ``job-config.json``
(the config layer under test), never pinned here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest

from plt_optimizer.generate.job_config import JobConfig, load_job_config
from plt_optimizer.generate.jobset import JobSetPlan, build_jobset_plan
from plt_optimizer.generate.resolution import resolve_job_spec
from plt_optimizer.generate.schema import parse_yaml
from plt_optimizer.generate.vectorize import (
    LAYER_BOUNDARY,
    LAYER_HOLES,
    PerCutterExport,
    _format_cutter,
    _parse_plt_stem,
    export_per_cutter_plts,
    plt_has_geometry,
)

_REPO_CONFIG_PATH = Path("job-config.json")
#: A frozen fixture: holes on declared plates, i.e. a job whose structural layer
#: has BOTH borders and drill holes -- the shape every mode test needs.
FIXTURE_JOB = Path("tests_deps/hole_adjust_for_cutter_job.yaml")
_BORDER_TOKEN = f"SP{LAYER_BOUNDARY};"
_HOLE_TOKEN = f"SP{LAYER_HOLES};"


@pytest.fixture(scope="module")
def repo_config() -> JobConfig:
    """The shipped ``job-config.json`` (the config layer under test)."""
    config = load_job_config(_REPO_CONFIG_PATH)
    assert config is not None and config.defaults.tool_options is not None
    return config


def _default_velocity(config: JobConfig) -> float:
    """The shipped borders/holes ``cutting_velocity`` default."""
    registry = config.defaults.tool_options
    assert registry is not None
    return float(registry["cutting_velocity"]["default"]["borders_holes"])


def _spec(job_extra: str = "", label_extra: str = "", *, name: str = "Borders Holes Modes") -> str:
    """A one-label job with a border and two drill holes on one plate.

    Args:
        job_extra: Extra ``job:`` keys, indented two spaces (the job-level mode).
        label_extra: Extra label keys, indented six spaces (the label-level mode).
        name: The job name, which is the file-name token of a layer only this
            job uses (jobset tests need distinct names to tell members apart).

    Returns:
        The YAML text. The label has no ``tool_options`` and the plate declares
        nothing, so the structural files carry the config's own headers.
    """
    return f"""job:
  name: {name}
  width: 4.0
  height: 2.0
  text_height: 0.4
  font: dino
{job_extra}  plates:
    - id: one
      width: 24.0
      height: 12.0
  labels:
    - id: tag
{label_extra}      content:
        - text: MODES
      holes:
        - location: top
          diameter: 0.2
        - location: bottom
          diameter: 0.2
"""


class _CaptureLogger:
    """Minimal :class:`TextLogger` stand-in that records the warnings it is sent.

    The export path warns only through an injected logger (``logger=None``
    silences it), so the dropped-layer contract is unreachable without one.
    """

    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(message)

    def info(self, message: str, *args: object) -> None:
        pass


def _export(
    tmp_path: Path,
    spec_text: str,
    config: Optional[JobConfig],
    *,
    logger: Optional[Any] = None,
    config_path: Optional[Path] = None,
) -> PerCutterExport:
    """Run the real export of ``spec_text`` into ``tmp_path/out``.

    Args:
        tmp_path: The directory to write into (``spec.yaml`` and ``out/``).
        spec_text: The spec YAML.
        config: The shop config the export sees (its tool headers).
        logger: The logger to inject -- the export warns only through one.
        config_path: The config FILE the spec loader reads, so the
            ``job-config.json`` layer cascades into the job exactly as
            ``plt-optimizer generate`` does (``parse_yaml`` alone never consults
            the config, which would make the config layer untestable).

    Returns:
        The export result.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(spec_text, encoding="utf-8")
    job = parse_yaml(spec_file, job_config_path=config_path)
    return export_per_cutter_plts(
        resolve_job_spec(job, spec_dir=spec_file.parent),
        job.plates,
        output_dir=tmp_path / "out",
        job_id="modes",
        optimize=False,
        plots=False,
        clean_plt_dir=False,
        job_spec=job,
        job_config=config,
        logger=logger,
    )


def _files(export: PerCutterExport, kind: str) -> List[Path]:
    """The written files of one layer kind (``bh`` / ``b`` / ``h`` / ``txt``)."""
    return [path for path in export.plt_paths if f"_{kind}_" in path.name]


def _header_value(path: Path, command: str = "VS") -> Optional[str]:
    """The raw value of the first ``command<value>`` header token in a PLT file."""
    for token in path.read_text(encoding="ascii", errors="replace").split(";"):
        token = token.strip()
        if token.startswith(command):
            return token[len(command) :]
    return None


def _structural_text(export: PerCutterExport, kind: str) -> str:
    """The concatenation of every written file of one structural kind."""
    return "".join(
        path.read_text(encoding="ascii", errors="replace") for path in _files(export, kind)
    )


def _strokes(text: str) -> List[str]:
    """The pen-down strokes of a PLT text, one string per stroke.

    Args:
        text: The PLT text.

    Returns:
        One entry per stroke: its ``PU`` move and the ``PD``/``AA`` commands that
        draw it, headers and ``SP`` selects dropped. A written layer file carries
        no pen selects at all (the pen filter strips them and the file name names
        the tool), so strokes -- not pens -- are what a test can compare. A
        drill hole is recognisable by the ``AA`` arcs that draw its circle, which
        is how the borders layer is told from the holes layer of a written file.
    """
    strokes: List[str] = []
    current: List[str] = []
    for raw in text.replace("\n", ";").split(";"):
        token = raw.strip()
        if not token:
            continue
        if token.startswith("PU"):
            if len(current) > 1:
                strokes.append(";".join(current))
            current = [token]
        elif token.startswith(("PD", "AA")):
            current.append(token)
        elif token.startswith(("SP", "IN", "PA")):
            if len(current) > 1:
                strokes.append(";".join(current))
            current = []
    if len(current) > 1:
        strokes.append(";".join(current))
    return strokes


def _circles(strokes: List[str]) -> List[str]:
    """The strokes that draw a circle (a drill hole)."""
    return [stroke for stroke in strokes if "AA" in stroke]


def _lines(strokes: List[str]) -> List[str]:
    """The strokes that draw straight geometry (a plate cut / border)."""
    return [stroke for stroke in strokes if "AA" not in stroke]


def _working_job_config(mode: str, tmp_path: Path) -> JobConfig:
    """A copy of the shipped ``job-config.json`` declaring one output mode.

    Only the mode is added, so every other knob is identical to the baseline run
    (the two runs lay out the same sheet); the YAML under test declares nothing
    about the mode, so the value the job engraves with can only come from this
    file -- which is the working-file layer of the cascade.

    Args:
        mode: The value to write, e.g. ``"separate"``.
        tmp_path: Where to write the file; it is created if needed.

    Returns:
        The loaded config (``path.parent / "job-config.json"`` is the file the
        spec must be parsed against for the layer to apply).
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    raw = json.loads(_REPO_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["borders_holes_output"] = mode
    path = tmp_path / "job-config.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    config = load_job_config(path)
    assert config is not None
    return config


def _job_export(
    tmp_path: Path,
    spec_path: Path,
    config: JobConfig,
    out: str,
    *,
    config_path: Optional[Path] = _REPO_CONFIG_PATH,
) -> PerCutterExport:
    """Render, pack and export a frozen fixture through the real pipeline.

    Args:
        tmp_path: Parent directory for the output.
        spec_path: The fixture YAML to run.
        config: The shop config (the working-file copy in the cascade test).
        out: The output directory name, so two runs never share a directory.
        config_path: The config FILE the spec is parsed against, so the
            working-file layer cascades into the job as ``generate`` does.

    Returns:
        The export result.
    """
    job = parse_yaml(spec_path, job_config_path=config_path)
    return export_per_cutter_plts(
        resolve_job_spec(job, spec_dir=spec_path.parent),
        job.plates,
        output_dir=tmp_path / out,
        job_id=spec_path.stem,
        allow_rotation=job.allow_rotation,
        optimize=False,
        plots=False,
        clean_plt_dir=False,
        job_spec=job,
        job_config=config,
    )


def _baseline_strokes(tmp_path: Path, config: JobConfig) -> List[str]:
    """The structural strokes of the ``combined`` baseline of the tiny test spec.

    Args:
        tmp_path: Parent directory for the baseline's own output.
        config: The shop config the baseline runs with.

    Returns:
        Every structural stroke the combined borders-and-holes run engraves.
    """
    return _strokes(_structural_text(_export(tmp_path / "base", _spec(), config), "bh"))


def _fixture_baseline_strokes(tmp_path: Path, config: JobConfig) -> List[str]:
    """The structural strokes of the ``combined`` baseline of the frozen fixture.

    Args:
        tmp_path: Parent directory for the baseline's own output.
        config: The shop config the baseline runs with.

    Returns:
        Every structural stroke the combined borders-and-holes run engraves.
    """
    export = _job_export(tmp_path, FIXTURE_JOB, config, "baseline")
    return _strokes(_structural_text(export, "bh"))


class TestStructuralFileSets:
    """Each mode writes exactly the file set its name promises."""

    def test_combined_is_the_undeclared_default(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """No declaration: one ``_bh_`` file, no ``_b_``/``_h_`` (legacy bytes)."""
        export = _export(tmp_path, _spec(), repo_config)

        assert len(_files(export, "bh")) == 1, [path.name for path in export.plt_paths]
        assert not _files(export, "b")
        assert not _files(export, "h")

    def test_separate_writes_borders_and_holes_files(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """``separate``: a ``_b_`` and a ``_h_`` file, and no ``_bh_`` file."""
        export = _export(
            tmp_path, _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        assert not _files(export, "bh"), [path.name for path in export.plt_paths]
        borders = _files(export, "b")
        holes = _files(export, "h")
        assert len(borders) == 1 and len(holes) == 1, [path.name for path in export.plt_paths]
        baseline = _baseline_strokes(tmp_path, repo_config)
        assert _strokes(borders[0].read_text(encoding="ascii")) == _lines(baseline)
        assert _strokes(holes[0].read_text(encoding="ascii")) == _circles(baseline)

    @pytest.mark.parametrize(
        ("mode", "kept_kind", "dropped_kind", "circles"),
        [("borders_only", "b", "h", False), ("holes_only", "h", "b", True)],
    )
    def test_single_layer_modes_write_one_file(
        self,
        tmp_path: Path,
        repo_config: JobConfig,
        mode: str,
        kept_kind: str,
        dropped_kind: str,
        circles: bool,
    ) -> None:
        """The single-layer modes write one file that carries one pen."""
        export = _export(
            tmp_path, _spec(job_extra=f"  borders_holes_output: {mode}\n"), repo_config
        )

        written = _files(export, kept_kind)
        assert len(written) == 1, [path.name for path in export.plt_paths]
        assert not _files(export, "bh")
        assert not _files(export, dropped_kind)
        baseline = _baseline_strokes(tmp_path, repo_config)
        strokes = _strokes(written[0].read_text(encoding="ascii"))
        assert strokes == (_circles(baseline) if circles else _lines(baseline))
        assert strokes and len(strokes) < len(baseline)

    def test_the_names_stay_inside_the_plotter_length_cap(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The extra name token never breaks the 39-character limit."""
        export = _export(
            tmp_path, _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        for path in export.plt_paths:
            assert len(path.name) <= 39, path.name

    def test_separate_files_share_the_structural_headers(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """Both files of a split carry the plate's ``borders_holes`` block."""
        velocity = _default_velocity(repo_config)

        export = _export(
            tmp_path, _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        for kind in ("b", "h"):
            files = _files(export, kind)
            assert files
            assert _header_value(files[0]) == f"{velocity:.2f}", files[0].name

    def test_the_text_layer_is_untouched_by_the_mode(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """Every mode writes the same text files (the mode is structural only)."""
        baseline = sorted(
            p.name for p in _files(_export(tmp_path / "a", _spec(), repo_config), "txt")
        )

        for mode in ("separate", "borders_only", "holes_only"):
            export = _export(
                tmp_path / mode, _spec(job_extra=f"  borders_holes_output: {mode}\n"), repo_config
            )
            assert sorted(p.name for p in _files(export, "txt")) == baseline

    def test_a_label_without_holes_still_writes_borders_only(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """A holes-less label still gets its borders file in ``borders_only``."""
        spec = _spec(job_extra="  borders_holes_output: borders_only\n")
        spec = (
            spec.replace("      holes:\n", "      holes: []\n")
            .replace("        - location: top\n          diameter: 0.2\n", "")
            .replace("        - location: bottom\n          diameter: 0.2\n", "")
        )

        export = _export(tmp_path, spec, repo_config)

        assert not _files(export, "h")
        assert not _files(export, "bh")
        assert _files(export, "b"), [path.name for path in export.plt_paths]


class TestLayerContentIsNotRewritten:
    """Splitting writes the same strokes; it does not re-derive geometry."""

    @pytest.mark.parametrize("mode", ["separate", "borders_only"])
    def test_borders_are_the_baseline_strokes(
        self, tmp_path: Path, repo_config: JobConfig, mode: str
    ) -> None:
        """The borders the plate cuts are identical under every mode that cuts them."""
        export = _export(
            tmp_path / mode, _spec(job_extra=f"  borders_holes_output: {mode}\n"), repo_config
        )

        assert _strokes(_structural_text(export, "b")) == _lines(
            _baseline_strokes(tmp_path, repo_config)
        )

    @pytest.mark.parametrize("mode", ["separate", "holes_only"])
    def test_holes_are_the_baseline_strokes(
        self, tmp_path: Path, repo_config: JobConfig, mode: str
    ) -> None:
        """The drill holes the plate punches are identical under every mode that punches them."""
        export = _export(
            tmp_path / mode, _spec(job_extra=f"  borders_holes_output: {mode}\n"), repo_config
        )

        assert _strokes(_structural_text(export, "h")) == _circles(
            _baseline_strokes(tmp_path, repo_config)
        )

    def test_separate_carries_every_stroke_of_the_combined_run(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The two files of a split together hold the one run's strokes."""
        combined = _export(tmp_path / "base", _spec(), repo_config)
        export = _export(
            tmp_path / "base2", _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        # A multiset: the combined run draws each label's border and its holes in
        # one visit, a split groups a whole layer in one file, so the strokes are
        # identical while the interleaving is not (order inside a layer is the
        # plotter's own optimization domain).
        assert sorted(
            _strokes(_structural_text(export, "b")) + _strokes(_structural_text(export, "h"))
        ) == sorted(_strokes(_structural_text(combined, "bh")))
        assert _circles(_strokes(_structural_text(export, "b"))) == []
        assert _lines(_strokes(_structural_text(export, "h"))) == []


class TestDroppedLayerWarnings:
    """A layer the mode refuses to engrave is never silent."""

    @pytest.mark.parametrize(
        ("mode", "phrase"),
        [("borders_only", "holes"), ("holes_only", "borders")],
    )
    def test_a_dropped_layer_is_logged(
        self,
        tmp_path: Path,
        repo_config: JobConfig,
        mode: str,
        phrase: str,
    ) -> None:
        """The warning names the mode, the dropped layer and the label."""
        capture = _CaptureLogger()

        _export(
            tmp_path,
            _spec(job_extra=f"  borders_holes_output: {mode}\n"),
            repo_config,
            logger=capture,
        )

        message = "\n".join(capture.warnings)
        assert f'borders_holes_output="{mode}"' in message
        assert phrase in message
        assert "tag" in message

    @pytest.mark.parametrize("mode", ["combined", "separate"])
    def test_a_full_write_logs_no_dropped_layer_warning(
        self,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
        repo_config: JobConfig,
        mode: str,
    ) -> None:
        """Nothing is dropped when both layers are written, so nothing warns."""
        with caplog.at_level("WARNING"):
            _export(tmp_path, _spec(job_extra=f"  borders_holes_output: {mode}\n"), repo_config)

        assert "does not engrave" not in "\n".join(record.getMessage() for record in caplog.records)

    def test_holes_only_on_a_holes_less_label_stays_silent(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """A layer with no strokes to drop produces no warning."""
        spec = _spec(job_extra="  borders_holes_output: holes_only\n").replace(
            "      holes:\n        - location: top\n          diameter: 0.2\n"
            "        - location: bottom\n          diameter: 0.2\n",
            "",
        )

        with caplog.at_level("WARNING"):
            _export(tmp_path, spec, repo_config)

        assert "does not engrave" not in "\n".join(record.getMessage() for record in caplog.records)


class TestCascade:
    """label → job → ``job-config.json`` → ``combined``."""

    def test_the_label_beats_the_job(self, tmp_path: Path, repo_config: JobConfig) -> None:
        """A label declaring ``combined`` cancels the job's split."""
        spec = _spec(
            job_extra="  borders_holes_output: separate\n",
            label_extra="      borders_holes_output: combined\n",
        )

        export = _export(tmp_path, spec, repo_config)

        assert len(_files(export, "bh")) == 1, [path.name for path in export.plt_paths]
        assert not _files(export, "b")
        assert not _files(export, "h")

    def test_the_job_beats_the_shipped_config(self, tmp_path: Path, repo_config: JobConfig) -> None:
        """The repo config ships ``combined``; the job's declaration wins."""
        assert repo_config.defaults.borders_holes_output is not None
        assert repo_config.defaults.borders_holes_output.value == "combined"

        export = _export(
            tmp_path, _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        assert _files(export, "b") and _files(export, "h")

    def test_the_config_is_the_layer_below_the_job(self, tmp_path: Path) -> None:
        """A working file that ships a split writes two files with no YAML declaration."""
        config = _working_job_config("separate", tmp_path)

        export = _export(
            tmp_path / "out",
            _spec(),
            config,
            config_path=tmp_path / "job-config.json",
        )

        assert _files(export, "b") and _files(export, "h"), [path.name for path in export.plt_paths]

    def test_no_config_at_all_falls_back_to_combined(self, tmp_path: Path) -> None:
        """``--job-config`` absent is the same file set as ``combined``."""
        export = _export(tmp_path, _spec(), load_job_config(tmp_path / "missing.json"))

        assert len(_files(export, "bh")) == 1

    def test_a_plate_level_declaration_is_rejected(self, tmp_path: Path) -> None:
        """The mode cascades label → job only; a plate cannot set it."""
        spec = _spec().replace(
            "    - id: one\n", "    - id: one\n      borders_holes_output: separate\n"
        )
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(spec, encoding="utf-8")

        with pytest.raises(Exception, match="borders_holes_output"):
            parse_yaml(spec_file)

    def test_a_text_line_declaration_is_rejected(self, tmp_path: Path) -> None:
        """A text line cannot set the mode (it is a label/job field)."""
        spec = _spec().replace(
            "        - text: MODES\n",
            "        - text: MODES\n          borders_holes_output: separate\n",
        )
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(spec, encoding="utf-8")

        with pytest.raises(Exception, match="borders_holes_output"):
            parse_yaml(spec_file)

    def test_an_unknown_mode_is_rejected(self, tmp_path: Path) -> None:
        """The enum accepts its four values only."""
        spec = _spec(job_extra="  borders_holes_output: borders_and_holes\n")
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(spec, encoding="utf-8")

        with pytest.raises(Exception, match="borders_holes_output"):
            parse_yaml(spec_file)


class TestFileNameParsing:
    """The new layer tokens round-trip through the stem parser."""

    @pytest.mark.parametrize("kind", ["bh", "b", "h"])
    def test_the_structural_kinds_parse(self, kind: str) -> None:
        """``_b_``/``_h_`` parse as structural files of the boundary/hole tool."""
        name = f"{_format_cutter(0.015)}_{kind}_modes.plt"

        stem = _parse_plt_stem(name)

        assert stem.kind == kind
        assert stem.cutter == _format_cutter(0.015)

    def test_the_hole_cutter_owns_the_structural_files(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """A split's files belong to the same tool as the combined run did."""
        combined = _export(tmp_path / "a", _spec(), repo_config)
        export = _export(
            tmp_path / "b", _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        baseline = _parse_plt_stem(_files(combined, "bh")[0].name)
        for kind in ("b", "h"):
            assert _parse_plt_stem(_files(export, kind)[0].name).cutter == baseline.cutter

    def test_a_structural_file_never_claims_geometry_of_another_pen(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The pen filter is exact: each file holds its own layer's geometry."""
        export = _export(
            tmp_path, _spec(job_extra="  borders_holes_output: separate\n"), repo_config
        )

        baseline = _baseline_strokes(tmp_path, repo_config)
        assert _strokes(_structural_text(export, "b")) == _lines(baseline)
        assert _strokes(_structural_text(export, "h")) == _circles(baseline)
        assert plt_has_geometry(_structural_text(export, "b"))
        assert plt_has_geometry(_structural_text(export, "h"))


class TestFrozenFixturePlate:
    """A frozen fixture with borders AND drill holes, run through the whole pipeline.

    `tests_deps/hole_adjust_for_cutter_job.yaml` declares plates, several labels
    and drill holes, so its structural layer carries both pens and the modes can
    be checked on a production-shaped job: the file set, the layer contents, and
    the working-file layer of the cascade (the YAML declares no mode at all).
    """

    @staticmethod
    def _text(mode: Optional[str] = None) -> str:
        """The fixture's YAML, with a job-level output mode injected.

        Args:
            mode: The mode to declare under ``job:``, or ``None`` for the
                fixture exactly as frozen (it declares nothing, so the config
                layer decides).

        Returns:
            The spec text.
        """
        text = FIXTURE_JOB.read_text(encoding="utf-8")
        if mode is None:
            return text
        lines = text.splitlines(keepends=True)
        index = lines.index("job:\n") + 1
        lines.insert(index, f"  borders_holes_output: {mode}\n")
        return "".join(lines)

    @pytest.mark.parametrize(
        ("mode", "kinds"),
        [
            (None, ("bh",)),
            ("combined", ("bh",)),
            ("separate", ("b", "h")),
            ("borders_only", ("b",)),
            ("holes_only", ("h",)),
        ],
    )
    def test_the_fixture_plate_writes_the_promised_file_set(
        self, tmp_path: Path, repo_config: JobConfig, mode: Optional[str], kinds: Tuple[str, ...]
    ) -> None:
        """Every mode writes exactly its files on a real multi-label plate."""
        export = _export(tmp_path, self._text(mode), repo_config)
        names = [path.name for path in export.plt_paths]
        for kind in kinds:
            assert len(_files(export, kind)) == 1, names
        for kind in ("bh", "b", "h"):
            if kind not in kinds:
                assert not _files(export, kind), names

    def test_the_working_file_default_reaches_the_export(self, tmp_path: Path) -> None:
        """The fixture YAML declares no mode, so the working file decides the sheet.

        With the config's mode set to `separate` the plate's structural tool
        writes a borders file and a holes file, and the two together carry exactly
        the strokes the same job engraves with the config on `combined`: the
        working-file layer changes FILES, never geometry. Both runs are parsed
        against a config file (the cascade layer under test), so only the mode
        differs between them.
        """
        split_dir = tmp_path / "split"
        split_config = _working_job_config("separate", split_dir)
        export = _export(
            split_dir,
            self._text(),
            split_config,
            config_path=split_dir / "job-config.json",
        )
        assert not _files(export, "bh"), [path.name for path in export.plt_paths]
        assert len(_files(export, "b")) == 1 and len(_files(export, "h")) == 1, [
            path.name for path in export.plt_paths
        ]

        base_dir = tmp_path / "base"
        base_config = _working_job_config("combined", base_dir)
        baseline = sorted(
            _strokes(
                _structural_text(
                    _export(
                        base_dir,
                        self._text(),
                        base_config,
                        config_path=base_dir / "job-config.json",
                    ),
                    "bh",
                )
            )
        )
        assert sorted(_strokes(_structural_text(export, "b") + _structural_text(export, "h"))) == (
            baseline
        )

    def test_a_split_of_the_fixture_keeps_each_layer_pure(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """The fixture's holes file is pure arc geometry; the strokes partition.

        The multiset (not the sequence) is the contract: the combined run draws
        each label's border and its holes in one visit, a split groups a whole
        layer in one file, so the strokes are identical while the interleaving is
        not -- order inside a layer is the plotter's own optimization domain.
        """
        export = _export(tmp_path, self._text("separate"), repo_config)
        borders = _strokes(_structural_text(export, "b"))
        holes = _strokes(_structural_text(export, "h"))
        baseline = sorted(
            _strokes(_structural_text(_export(tmp_path / "base", self._text(), repo_config), "bh"))
        )
        assert borders and holes
        assert all("AA" in stroke for stroke in holes)
        assert sorted(borders + holes) == baseline


class TestJobsetModeSplit:
    """A shared sheet whose members disagree on the mode splits per member.

    One file carries one layer set and one owner segment, so a member asking for
    `separate` and a member asking for a single layer cannot share a structural
    run: each gets the files its own mode promises, named for its own job.
    """

    @staticmethod
    def _plan(tmp_path: Path, modes: List[Tuple[str, str]], config: JobConfig) -> JobSetPlan:
        """Build a jobset whose members declare the given job-level modes.

        Args:
            tmp_path: Directory to write the batch and its members into.
            modes: ``(job id, mode)`` pairs, in jobset-file order.
            config: The shop config shared by every member.

        Returns:
            The merged plan (both members pack on the shared 24x12 plate).
        """
        root = tmp_path / "jobset"
        root.mkdir(parents=True, exist_ok=True)
        for job_id, mode in modes:
            text = _spec(job_extra=f"  borders_holes_output: {mode}\n", name=job_id)
            (root / f"{job_id}.yaml").write_text(text, encoding="utf-8")
        batch = root / "batch.yaml"
        batch.write_text(
            "jobset:\n  name: Mode Batch\n  jobs:\n"
            + "".join(f"    - job: {job_id}.yaml\n" for job_id, _ in modes),
            encoding="utf-8",
        )
        return build_jobset_plan(batch, job_config=config)

    @staticmethod
    def _export(plan: JobSetPlan, tmp_path: Path, config: JobConfig) -> PerCutterExport:
        """Export a merged jobset plan through the segmented (jobset) path."""
        return export_per_cutter_plts(
            plan.merged_labels,
            plan.merged_plates,
            output_dir=tmp_path / "out",
            job_id=plan.jobset_id,
            name=plan.jobset_name,
            layout=plan.layout,
            allow_rotation=plan.allow_rotation,
            default_plate_clearance=plan.default_plate_clearance,
            plots=False,
            optimize=False,
            provenance=plan.provenance,
            layer_specs={context.job_key: context.spec for context in plan.contexts},
            job_config=config,
            job_spec=plan.contexts[0].spec,
        )

    def test_members_with_different_modes_write_their_own_files(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """Alpha splits its run into borders and holes; Beta engraves holes only.

        Alpha (``separate``) writes a borders file and a holes file; Beta
        (``holes_only``) writes its own holes file. No file is shared and no
        ``_bh_`` file exists: a single-layer mode writes the layer it engraves.
        """
        plan = self._plan(tmp_path, [("Alpha", "separate"), ("Beta", "holes_only")], repo_config)
        export = self._export(plan, tmp_path, repo_config)
        names = [path.name for path in export.plt_paths]

        assert not _files(export, "bh"), names
        borders = _files(export, "b")
        holes = _files(export, "h")
        assert len(borders) == 1, names
        assert len(holes) == 2, names
        assert "Alpha" in borders[0].name and "Beta" not in borders[0].name, names
        owners = {name for name in ("Alpha", "Beta") if any(name in p.name for p in holes)}
        assert owners == {"Alpha", "Beta"}, names

    def test_a_member_single_layer_file_carries_only_that_layer(
        self, tmp_path: Path, repo_config: JobConfig
    ) -> None:
        """Beta's holes-only file punches holes and cuts no borders."""
        plan = self._plan(tmp_path, [("Alpha", "separate"), ("Beta", "holes_only")], repo_config)
        export = self._export(plan, tmp_path, repo_config)
        beta = [path for path in _files(export, "h") if "Beta" in path.name]
        assert len(beta) == 1, [path.name for path in export.plt_paths]
        strokes = _strokes(beta[0].read_text(encoding="utf-8"))
        assert strokes and all("AA" in stroke for stroke in strokes)

    def test_a_member_dropping_a_layer_warns(self, tmp_path: Path, repo_config: JobConfig) -> None:
        """The borders Beta refuses to engrave are logged, once."""
        logger: Any = _CaptureLogger()
        plan = self._plan(tmp_path, [("Alpha", "separate"), ("Beta", "holes_only")], repo_config)
        export_per_cutter_plts(
            plan.merged_labels,
            plan.merged_plates,
            output_dir=tmp_path / "out",
            job_id=plan.jobset_id,
            name=plan.jobset_name,
            layout=plan.layout,
            allow_rotation=plan.allow_rotation,
            default_plate_clearance=plan.default_plate_clearance,
            plots=False,
            optimize=False,
            provenance=plan.provenance,
            layer_specs={context.job_key: context.spec for context in plan.contexts},
            job_config=repo_config,
            job_spec=plan.contexts[0].spec,
            logger=logger,
        )
        dropped = [line for line in logger.warnings if "does not engrave" in line]
        assert len(dropped) == 1, logger.warnings
        assert "borders" in dropped[0] and "borders_holes_output" in dropped[0]
