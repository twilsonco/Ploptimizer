"""Tests for tool option (header) generation and integration.

This module tests:
- Tool option header command generation from JobSpec
- Bounds clamping with warning logs
- Dual default selection (text vs borders_holes)
- PLT file prepending with headers
- Integration with full generation pipeline

Every expectation involving the SHIPPED ``job-config.json`` is computed from
the config's own ``tool_options`` metadata (command, type, range, default)
through the same clamp/format helpers the generator uses, so retuning
``job-config.json`` can never break a previously working test. The
spec-declared values come from the frozen ``tests_deps/`` fixtures (test-owned
constants), never from the shop config.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

import pytest
from pydantic import ValidationError

from plt_optimizer.core.units import Z_UNITS_PER_INCH
from plt_optimizer.generate.job_config import (
    JobConfig,
    JobDefaults,
    load_job_config,
)
from plt_optimizer.generate.resolution import resolve_job_spec
from plt_optimizer.generate.schema import (
    ContentEntry,
    JobSpec,
    LabelSpec,
    PlateSpec,
    parse_yaml,
)
from plt_optimizer.generate.tool_options import (
    CUTTER_CLASSES,
    TEXT_CLASS,
    _clamp_float,
    _clamp_int,
    _format_bool_header,
    _format_float_header,
    _format_int_header,
    declared_class_values,
    format_tool_option_note,
    generate_tool_option_headers,
    merge_tool_option_blocks,
    normalize_tool_options,
    prepend_tool_option_headers,
    resolve_tool_option_values,
    tool_delta_signature,
    tool_options_key,
    validate_tool_options_shape,
)

_REPO_CONFIG_PATH = Path("job-config.json")

# The frozen demo fixture's spec-declared values (tests_deps, test-owned
# constants -- never the shop config).
_DEMO_VALUES: dict[str, Any] = {
    "cutting_velocity": 1.5,
    "dwell_time": 75,
    "spindle_speed": 15000,
    "z_clearance": 0.3,
    "proximity": False,
}


@pytest.fixture
def repo_config() -> JobConfig:
    """The shipped ``job-config.json`` (the config layer under test)."""
    config = load_job_config(_REPO_CONFIG_PATH)
    assert config is not None
    return config


def _options(config: JobConfig) -> dict[str, dict[str, Any]]:
    """Return the shipped config's tool_options metadata mapping."""
    return config.defaults.tool_options or {}


def _meta(config: JobConfig, key: str) -> dict[str, Any]:
    """Return the shipped config's metadata for one tool option.

    Skips the test when the shop config no longer carries the option: the
    header generator iterates the config's own keys, so a removed option
    simply never emits -- a config-shape change, not a regression.

    Args:
        config: The loaded shipped config.
        key: The tool option key.

    Returns:
        The option's metadata dict.
    """
    options = _options(config)
    if key not in options:
        pytest.skip(f"job-config.json no longer configures tool option {key!r}")
    return options[key]


def _dual_default(meta: dict[str, Any], plt_type: str) -> Any:
    """Resolve one option's dual default for a plt type (``None`` = omitted)."""
    default = meta.get("default")
    if isinstance(default, dict):
        return default.get(plt_type)
    return default


def _default(config: JobConfig, key: str, plt_type: str = "text") -> Any:
    """Return the shipped config's default for one option + plt type."""
    return _dual_default(_meta(config, key), plt_type)


def _expected(config: JobConfig, key: str, value: Any) -> str:
    """Render the header the shipped config's metadata produces for ``value``.

    Mirrors :func:`generate_tool_option_headers`' clamp + format pipeline for
    one option, so the expectation tracks the config's command, type and range
    exactly (a retuned range re-derives the clamped value).

    Args:
        config: The loaded shipped config.
        key: The tool option key.
        value: The value the header carries.

    Returns:
        The formatted HPGL header string.
    """
    meta = _meta(config, key)
    command = meta.get("command", "")
    param_type = meta.get("type", "bool")
    if param_type == "float":
        return _format_float_header(command, _clamp_float(value, key, meta))
    if param_type == "int":
        return _format_int_header(command, _clamp_int(value, key, meta))
    return _format_bool_header(command, value)


def _job(**tool_options: Any) -> JobSpec:
    """Build a minimal job carrying the given spec-declared tool options."""
    return JobSpec(
        name="Test",
        width=3.0,
        height=1.0,
        content=[ContentEntry(text="Test")],
        tool_options=tool_options,
    )


class TestResolveToolOptionValues:
    """The resolver that feeds both the HPGL header and the runtime estimate."""

    def test_it_selects_the_layer_dual_default(self, repo_config: JobConfig) -> None:
        """``text`` and ``borders_holes`` resolve to their own defaults."""
        text = resolve_tool_option_values(_job(), repo_config, "text")
        holes = resolve_tool_option_values(_job(), repo_config, "borders_holes")
        for key, meta in _options(repo_config).items():
            default = meta.get("default")
            if isinstance(default, dict):
                assert text[key] == _expected_value(repo_config, key, default["text"])
                assert holes[key] == _expected_value(repo_config, key, default["borders_holes"])

    def test_a_job_spec_value_beats_the_config_default(self, repo_config: JobConfig) -> None:
        values = resolve_tool_option_values(_job(cutting_velocity=1.25), repo_config, "text")
        assert values["cutting_velocity"] == pytest.approx(1.25)

    def test_values_are_clamped_to_the_configured_range(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The resolver clamps, and warns, exactly as the header emitter did."""
        maximum: float = _meta(repo_config, "cutting_velocity").get("max", 100.0)
        with caplog.at_level(logging.WARNING):
            values = resolve_tool_option_values(
                _job(cutting_velocity=maximum + 500.0), repo_config, "text"
            )
        assert values["cutting_velocity"] == pytest.approx(maximum)
        assert "clamping to" in caplog.text

    def test_options_with_no_resolvable_value_are_omitted(self, repo_config: JobConfig) -> None:
        """A layer whose default is ``None`` gets no header and no rate.

        ``default: null`` outright is rejected by ``JobDefaults`` (the option
        must declare a default), so "unset" is per layer - the shape the shop
        uses to enable an option on one layer only.
        """
        registry = dict(_options(repo_config))
        entry = dict(registry["cutting_velocity"])
        entry["default"] = {"text": 1.5, "borders_holes": None}
        registry["cutting_velocity"] = entry
        config = _config_with(registry)
        assert "cutting_velocity" in resolve_tool_option_values(_job(), config, "text")
        assert "cutting_velocity" not in resolve_tool_option_values(_job(), config, "borders_holes")

    def test_nothing_resolves_without_a_config_registry(self) -> None:
        """The registry is required: a bare spec declares values but no commands.

        Without ``tool_options`` metadata there is no command to emit, so the
        resolver reports nothing - which is what makes the usage estimate fall
        back to "not estimable" instead of inventing a rate.
        """
        assert resolve_tool_option_values(_job(cutting_velocity=2.5), None, "text") == {}
        assert resolve_tool_option_values(_job(), None, "text") == {}

    def test_the_headers_are_formatted_from_the_resolved_values(
        self, repo_config: JobConfig
    ) -> None:
        """The anti-drift guarantee: the estimate reads the numbers the PLT carries.

        For every layer, formatting the resolver's output reproduces
        :func:`generate_tool_option_headers` exactly - so a run time reported
        from those same values can never disagree with the engraved file.
        """
        job = _job(cutting_velocity=1.5, dwell_time=75)
        for plt_type in ("text", "borders_holes"):
            values = resolve_tool_option_values(job, repo_config, plt_type)
            headers = generate_tool_option_headers(job, repo_config, plt_type)
            assert headers == [_expected(repo_config, key, value) for key, value in values.items()]


def _config_with(tool_options: dict[str, Any]) -> JobConfig:
    """A config carrying exactly the given ``tool_options`` registry."""
    return JobConfig(
        path=Path("test-job-config.json"),
        defaults=JobDefaults(tool_options=tool_options),
    )


def _expected_value(config: JobConfig, key: str, value: Any) -> Any:
    """The resolver's expected value for one option: the clamped default.

    Args:
        config: The loaded shipped config.
        key: The tool option key.
        value: The pre-clamp value.

    Returns:
        The value the resolver reports for it.
    """
    meta = _meta(config, key)
    param_type = meta.get("type", "bool")
    if param_type == "float":
        return _clamp_float(value, key, meta)
    if param_type == "int":
        return _clamp_int(value, key, meta)
    return value


class TestToolOptionHeaderGeneration:
    """Tests for header command generation."""

    def test_generate_headers_with_job_spec_overrides(self, repo_config: JobConfig) -> None:
        """Tool options from job spec override job-config defaults."""
        job = parse_yaml(
            Path("tests_deps/tool_options_demo_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        headers = generate_tool_option_headers(job, repo_config, "text")
        header_strs = "\n".join(headers)

        # Every spec-declared value emits its header, formatted through the
        # shipped config's own command/type/range metadata.
        for key, value in _DEMO_VALUES.items():
            assert _expected(repo_config, key, value) in header_strs

    def test_generate_headers_with_defaults(self, repo_config: JobConfig) -> None:
        """Tool options use job-config defaults when not specified."""
        job = parse_yaml(
            Path("tests_deps/tool_options_default_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        headers = generate_tool_option_headers(job, repo_config, "text")
        header_strs = "\n".join(headers)

        # The headers carry the config's own text-side defaults (computed,
        # never hardcoded -- a retuned default re-derives the expectation).
        assert len(headers) > 0
        for key in ("cutting_velocity", "dwell_time"):
            assert _expected(repo_config, key, _default(repo_config, key)) in header_strs

    def test_bool_formatting(self, repo_config: JobConfig) -> None:
        """Bool values are formatted as 1/0."""
        job = parse_yaml(
            Path("tests_deps/tool_options_bool_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        headers = generate_tool_option_headers(job, repo_config, "text")
        header_strs = "\n".join(headers)

        # Check bool formatting: false=0, true=1 (the commands come from the
        # shipped config's metadata).
        assert _expected(repo_config, "spindle", False) in header_strs
        assert _expected(repo_config, "vacuum", False) in header_strs
        assert _expected(repo_config, "proximity", True) in header_strs

    def test_float_formatting_2_decimals(self, repo_config: JobConfig) -> None:
        """Float values are formatted with 2 decimal places."""
        job = parse_yaml(
            Path("tests_deps/tool_options_demo_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        headers = generate_tool_option_headers(job, repo_config, "text")
        header_strs = "\n".join(headers)

        # The spec's 1.5 cutting velocity formats through the config command.
        assert _expected(repo_config, "cutting_velocity", 1.5) in header_strs

    def test_z_clearance_scaling(self, repo_config: JobConfig) -> None:
        """Z clearance is scaled by 1000 (inches to Z plotter units)."""
        job = parse_yaml(
            Path("tests_deps/tool_options_demo_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        headers = generate_tool_option_headers(job, repo_config, "text")
        header_strs = "\n".join(headers)

        # The Z scale is the device contract (root AGENTS.md section 4:
        # Z_UNITS_PER_INCH = 1000, proven by the reference headers), applied to
        # the SPEC's 0.3in clearance -- not a shop value. The scaling fires
        # only for the "ZU" command, so the expectation tracks the config.
        meta = _meta(repo_config, "z_clearance")
        if meta.get("command") == "ZU":
            assert f"ZU{int(0.3 * Z_UNITS_PER_INCH)};" in header_strs
        else:
            assert _expected(repo_config, "z_clearance", 0.3) in header_strs

    def test_bounds_clamping_warning(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Out-of-bounds values are clamped and warnings logged."""
        # The out-of-range value is derived from the shipped config's own max,
        # so the clamp fires whatever range the shop tunes to.
        meta = _meta(repo_config, "cutting_velocity")
        if meta.get("max") is None:
            pytest.skip("job-config.json gives cutting_velocity no upper bound")
        too_high = float(meta["max"]) + 1.0
        job = _job(cutting_velocity=too_high)

        with caplog.at_level(logging.WARNING):
            headers = generate_tool_option_headers(job, repo_config, "text")
            clamped = [r.getMessage() for r in caplog.records if "clamp" in r.getMessage().lower()]

        assert clamped, "expected a clamping WARNING"
        # The clamped header carries the config's max, formatted verbatim.
        assert _expected(repo_config, "cutting_velocity", too_high) in headers

    def test_dual_defaults_text_type(self, repo_config: JobConfig) -> None:
        """Text plt_type selects correct default."""
        headers_text = generate_tool_option_headers(_job(), repo_config, "text")

        # Verify headers are generated (would use text defaults from config)
        assert isinstance(headers_text, list)

    def test_dual_defaults_borders_holes_type(self, repo_config: JobConfig) -> None:
        """borders_holes plt_type selects correct default."""
        headers_bh = generate_tool_option_headers(_job(), repo_config, "borders_holes")

        # Verify headers are generated (would use borders_holes defaults)
        assert isinstance(headers_bh, list)

    def test_dual_defaults_select_the_configured_side(self, repo_config: JobConfig) -> None:
        """Each plt_type emits its own configured default.

        The two sides are only comparable where the shop actually configures
        DIFFERENT defaults, so the assertion is conditional on the config.
        """
        differing = [
            key
            for key, meta in _options(repo_config).items()
            if isinstance(meta.get("default"), dict)
            and meta["default"].get("text") is not None
            and meta["default"].get("borders_holes") is not None
            and meta["default"]["text"] != meta["default"]["borders_holes"]
        ]
        if not differing:
            pytest.skip("job-config.json configures identical text/borders defaults")
        key = sorted(differing)[0]
        text_headers = "\n".join(generate_tool_option_headers(_job(), repo_config, "text"))
        bh_headers = "\n".join(generate_tool_option_headers(_job(), repo_config, "borders_holes"))
        assert _expected(repo_config, key, _default(repo_config, key, "text")) in text_headers
        assert _expected(repo_config, key, _default(repo_config, key, "borders_holes")) in (
            bh_headers
        )

    def test_no_config_returns_empty(self) -> None:
        """Without job_config, no headers generated even with job_spec."""
        job = _job(cutting_velocity=1.5)

        headers = generate_tool_option_headers(job, None, "text")

        # Should return empty list when no config
        assert headers == []

    def test_null_tool_options_omitted(self, repo_config: JobConfig) -> None:
        """Tool options with null defaults in config are omitted."""
        headers = generate_tool_option_headers(_job(), repo_config, "text")

        # Every option whose text-side default is non-null emits exactly one
        # header; a null default is skipped by the generator.
        expected_keys = [
            key
            for key, meta in _options(repo_config).items()
            if _dual_default(meta, "text") is not None
        ]
        assert len(headers) == len(expected_keys)


class TestToolOptionHeaderPrepending:
    """Tests for prepending headers to PLT content."""

    def test_prepend_headers_after_init(self, repo_config: JobConfig) -> None:
        """Headers are inserted after IN; command."""
        plt_content = "IN;\nPA;\nPU0,0;\n"
        job = _job(cutting_velocity=1.5)

        result = prepend_tool_option_headers(plt_content, job, repo_config, "text")

        # Headers should be present after IN; command
        assert "IN;" in result
        # The cutting_velocity command (from the config metadata) is present.
        command = _meta(repo_config, "cutting_velocity")["command"]
        assert command in result
        # IN; should come before PA;
        in_pos = result.find("IN;")
        pa_pos = result.find("PA;")
        assert in_pos < pa_pos
        # Headers should be between IN; and PA;
        between = result[in_pos:pa_pos]
        assert command in between  # At least one header should be between IN; and PA;

    def test_prepend_preserves_existing_content(self, repo_config: JobConfig) -> None:
        """Geometry content is preserved when headers are prepended."""
        plt_content = "IN;\nPA;\nPU0,0;\nPD100,100;\n"

        result = prepend_tool_option_headers(plt_content, _job(), repo_config, "text")

        # Original geometry should be present
        assert "PU0,0;" in result
        assert "PD100,100;" in result

    def test_prepend_no_headers_returns_original(self) -> None:
        """No headers means original content is returned."""
        plt_content = "IN;\nPA;\nPU0,0;\n"

        result = prepend_tool_option_headers(plt_content, _job(), None, "text")

        # Should be identical (no config = no headers)
        assert result == plt_content


class TestToolOptionsIntegration:
    """Integration tests with the full generation pipeline."""

    def test_resolve_tool_options_preserved(self) -> None:
        """tool_options are preserved through resolution."""
        job = parse_yaml(
            Path("tests_deps/tool_options_demo_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        # Verify tool_options are present
        assert job.tool_options is not None
        assert "cutting_velocity" in job.tool_options

    def test_tool_options_in_yaml_parse(self) -> None:
        """Tool options from YAML are correctly parsed."""
        job = parse_yaml(
            Path("tests_deps/tool_options_demo_job.yaml"), job_config_path=_REPO_CONFIG_PATH
        )

        # The values come from the frozen fixture, never the shop config.
        options = job.tool_options or {}
        for key, value in _DEMO_VALUES.items():
            assert options[key] == value


class TestToolOptionsEdgeCases:
    """Edge case tests."""

    def test_empty_tool_options_dict(self, repo_config: JobConfig) -> None:
        """Empty tool_options dict is handled correctly."""
        job = _job()

        headers = generate_tool_option_headers(job, repo_config, "text")

        # Should fall back to config defaults
        assert len(headers) > 0

    def test_tool_options_none(self, repo_config: JobConfig) -> None:
        """tool_options=None uses config defaults."""
        job = JobSpec(
            name="Test",
            width=3.0,
            height=1.0,
            content=[ContentEntry(text="Test")],
            tool_options=None,
        )

        headers = generate_tool_option_headers(job, repo_config, "text")

        # Should use config defaults
        assert len(headers) > 0

    def test_partial_tool_options_override(self, repo_config: JobConfig) -> None:
        """Specifying only some tool_options uses job config for the rest."""
        job = _job(cutting_velocity=1.5)

        headers = generate_tool_option_headers(job, repo_config, "text")
        header_strs = "\n".join(headers)

        # Specified value should be present
        assert _expected(repo_config, "cutting_velocity", 1.5) in header_strs

        # Default value for an unspecified option should also be present
        dwell_default: Optional[Any] = _default(repo_config, "dwell_time")
        assert _expected(repo_config, "dwell_time", dwell_default) in header_strs


def _command(config: JobConfig, key: str) -> str:
    """The device command the shipped config gives one option (``VS``)."""
    return str(_meta(config, key)["command"])


class TestNormalizeToolOptions:
    """A plate/label declaration becomes per-cutter-class form."""

    def test_a_scalar_fills_both_cutter_classes(self) -> None:
        """The shape specs have always used applies to text AND borders/holes."""
        assert normalize_tool_options({"cutting_velocity": 0.5}) == {
            "cutting_velocity": {"text": 0.5, "borders_holes": 0.5}
        }

    def test_a_class_keyed_mapping_fills_only_the_classes_it_names(self) -> None:
        """The shop's case: a slower speed for borders/holes only."""
        assert normalize_tool_options({"cutting_velocity": {"borders_holes": 0.5}}) == {
            "cutting_velocity": {"borders_holes": 0.5}
        }

    def test_classes_are_emitted_in_canonical_order(self) -> None:
        """Declaration order never reaches the block, so keys stay comparable."""
        block = normalize_tool_options({"z_clearance": {"borders_holes": 0.4, "text": 0.2}})
        assert list(block["z_clearance"]) == list(CUTTER_CLASSES)

    def test_options_are_emitted_in_sorted_order(self) -> None:
        """A block's keys are sorted, never in the YAML's order."""
        block = normalize_tool_options({"z_clearance": 0.2, "cutting_velocity": 0.5})
        assert list(block) == ["cutting_velocity", "z_clearance"]

    def test_nothing_declared_is_empty(self) -> None:
        """``None`` and ``{}`` are both the job baseline."""
        assert normalize_tool_options(None) == {}
        assert normalize_tool_options({}) == {}

    def test_an_unknown_cutter_class_is_rejected(self) -> None:
        """A per-class value's keys name a cutter class, and nothing else."""
        with pytest.raises(ValueError, match="unknown cutter class"):
            normalize_tool_options({"z_clearance": {"holes": 0.4}})

    def test_the_declaration_source_is_quoted_in_the_error(self) -> None:
        """The operator is told WHICH tier declared the bad shape."""
        with pytest.raises(ValueError, match=r"plates\[\]\"?\.tool_options"):
            normalize_tool_options({"z_clearance": {"holes": 0.4}}, source="plates[].tool_options")

    def test_a_header_metadata_block_is_not_a_declaration(self) -> None:
        """``{command: ..., type: ...}`` (the config's shape) is not a value."""
        with pytest.raises(ValueError, match="unknown cutter class"):
            normalize_tool_options({"z_clearance": {"command": "ZU", "type": "float"}})

    def test_a_registration_block_is_rejected_too(self) -> None:
        """Nested mappings are never a tool-option value."""
        with pytest.raises(ValueError, match="tool_options"):
            validate_tool_options_shape({"z_clearance": {"text": {"value": 0.2}}})

    def test_a_registered_number_is_clamped_to_the_configured_range(
        self, repo_config: JobConfig
    ) -> None:
        """Normalization is config-aware, so a plate signature is comparable."""
        meta = _meta(repo_config, "cutting_velocity")
        block = normalize_tool_options(
            {"cutting_velocity": meta["max"] * 10}, metadata=_options(repo_config)
        )
        assert block["cutting_velocity"] == {
            "text": meta["max"],
            "borders_holes": meta["max"],
        }

    def test_an_unregistered_option_passes_through_unclamped(self) -> None:
        """A shop option the config does not register is data, not an error."""
        assert normalize_tool_options({"shop_custom_speed": 99}) == {
            "shop_custom_speed": {"text": 99, "borders_holes": 99}
        }

    def test_a_value_of_the_wrong_type_is_dropped_with_one_error(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A bad value is reported and ignored; the run keeps its other options."""
        with caplog.at_level(logging.ERROR):
            block = normalize_tool_options(
                {"dwell_time": {"text": "fast"}, "cutting_velocity": 0.5},
                metadata=_options(repo_config),
            )
        assert block == {"cutting_velocity": {"text": 0.5, "borders_holes": 0.5}}
        assert "dwell_time.text" in caplog.text

    def test_a_scalar_of_the_wrong_type_quotes_the_option_not_a_class(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The path in the report matches the shape the operator declared."""
        with caplog.at_level(logging.ERROR):
            block = normalize_tool_options({"dwell_time": "fast"}, metadata=_options(repo_config))
        assert block == {}
        assert "dwell_time: value" in caplog.text


class TestToolOptionKey:
    """The hashable signature that partitions plates the way material does."""

    def test_the_key_is_independent_of_declaration_order(self) -> None:
        left = normalize_tool_options({"z_clearance": 0.2, "cutting_velocity": 0.5})
        right = normalize_tool_options({"cutting_velocity": 0.5, "z_clearance": 0.2})
        assert tool_options_key(left) == tool_options_key(right)

    def test_one_and_one_zero_are_one_value(self) -> None:
        """A ``1`` and a ``1.0`` spelling of the same speed share a plate."""
        assert tool_options_key(
            normalize_tool_options({"cutting_velocity": 1})
        ) == tool_options_key(normalize_tool_options({"cutting_velocity": 1.0}))

    def test_a_class_the_declaration_omits_has_no_entry(self) -> None:
        """A borders/holes-only override is NOT the same plate as both classes."""
        partial = tool_options_key(
            normalize_tool_options({"cutting_velocity": {"borders_holes": 1}})
        )
        full = tool_options_key(normalize_tool_options({"cutting_velocity": 1}))
        assert partial == (("cutting_velocity", "borders_holes", 1.0),)
        assert partial != full

    def test_nothing_declared_is_the_empty_signature(self) -> None:
        assert tool_options_key(None) == ()
        assert tool_options_key(normalize_tool_options({})) == ()


class TestMergeToolOptionBlocks:
    """Labels win over the plate, per option AND per cutter class."""

    def test_the_earlier_block_wins(self) -> None:
        label = normalize_tool_options({"cutting_velocity": {"borders_holes": 0.4}})
        plate = normalize_tool_options({"cutting_velocity": {"borders_holes": 0.9}})
        assert merge_tool_option_blocks(label, plate) == {
            "cutting_velocity": {"borders_holes": 0.4}
        }

    def test_a_partial_declaration_leaves_the_other_class_to_the_plate(self) -> None:
        """A label that slows text only does not silence the plate's borders."""
        label = normalize_tool_options({"cutting_velocity": {"text": 1.25}})
        plate = normalize_tool_options({"cutting_velocity": {"borders_holes": 0.5}})
        assert merge_tool_option_blocks(label, plate) == {
            "cutting_velocity": {"text": 1.25, "borders_holes": 0.5}
        }

    def test_the_inputs_are_not_mutated(self) -> None:
        label = normalize_tool_options({"cutting_velocity": {"text": 1.25}})
        plate = normalize_tool_options({"cutting_velocity": {"borders_holes": 0.5}})
        merge_tool_option_blocks(label, plate)
        assert label == {"cutting_velocity": {"text": 1.25}}
        assert plate == {"cutting_velocity": {"borders_holes": 0.5}}

    def test_nothing_declared_merges_to_empty(self) -> None:
        assert merge_tool_option_blocks(None, {}, None) == {}


class TestFormatToolOptionNote:
    """The operator-facing line in a proof-plot title."""

    def test_one_class_override_names_the_class(self, repo_config: JobConfig) -> None:
        block = normalize_tool_options({"cutting_velocity": {"borders_holes": 0.5}})
        assert format_tool_option_note(block, repo_config) == (
            f"{_command(repo_config, 'cutting_velocity')} 0.5 (borders/holes)"
        )

    def test_both_classes_sharing_a_value_are_not_repeated(self, repo_config: JobConfig) -> None:
        block = normalize_tool_options({"cutting_velocity": 0.5})
        assert format_tool_option_note(block, repo_config) == (
            f"{_command(repo_config, 'cutting_velocity')} 0.5"
        )

    def test_two_values_are_shown_per_class(self, repo_config: JobConfig) -> None:
        block = normalize_tool_options({"cutting_velocity": {"text": 1.5, "borders_holes": 0.5}})
        assert format_tool_option_note(block, repo_config) == (
            f"{_command(repo_config, 'cutting_velocity')} 1.5 text / 0.5 borders/holes"
        )

    def test_a_bool_renders_on_or_off(self, repo_config: JobConfig) -> None:
        block = normalize_tool_options({"vacuum": {"borders_holes": False}})
        assert format_tool_option_note(block, repo_config).endswith("(borders/holes)")
        assert " off " in f" {format_tool_option_note(block, repo_config)} "

    def test_nothing_declared_has_no_note(self, repo_config: JobConfig) -> None:
        assert format_tool_option_note(None, repo_config) == ""

    def test_an_unregistered_option_is_named_by_its_key(self) -> None:
        assert format_tool_option_note(normalize_tool_options({"shop_custom": 7}), None) == (
            "shop_custom 7"
        )


class TestResolveWithPlateAndLabelOverrides:
    """The cascade a plate engraves with: plate/label, job, config, omit."""

    def test_an_override_beats_the_job_spec(self, repo_config: JobConfig) -> None:
        job = _job(cutting_velocity=1.5)
        values = resolve_tool_option_values(
            job, repo_config, "borders_holes", {"cutting_velocity": 0.5}
        )
        assert values["cutting_velocity"] == 0.5

    def test_the_other_cutter_class_keeps_cascading(self, repo_config: JobConfig) -> None:
        """The whole point of a class-keyed override: text is untouched."""
        overrides = {"cutting_velocity": {"borders_holes": 0.5}}
        job = _job()
        assert (
            resolve_tool_option_values(job, repo_config, "borders_holes", overrides)[
                "cutting_velocity"
            ]
            == 0.5
        )
        assert resolve_tool_option_values(job, repo_config, "text", overrides)[
            "cutting_velocity"
        ] == _default(repo_config, "cutting_velocity", "text")

    def test_the_job_spec_sits_between_the_override_and_the_default(
        self, repo_config: JobConfig
    ) -> None:
        """An override naming only text leaves borders/holes on the config default."""
        overrides = {"cutting_velocity": {"text": 1.25}}
        job = _job()
        assert (
            resolve_tool_option_values(job, repo_config, "text", overrides)["cutting_velocity"]
            == 1.25
        )
        assert resolve_tool_option_values(job, repo_config, "borders_holes", overrides)[
            "cutting_velocity"
        ] == _default(repo_config, "cutting_velocity", "borders_holes")

    def test_an_override_without_a_job_spec_still_reaches_the_defaults(
        self, repo_config: JobConfig
    ) -> None:
        """A plate-only batch (jobset members) engraves with the plate's block."""
        values = resolve_tool_option_values(
            None, repo_config, "borders_holes", {"z_clearance": 0.4}
        )
        assert values["z_clearance"] == 0.4
        assert values["spindle_speed"] == _default(repo_config, "spindle_speed", "borders_holes")

    def test_an_out_of_range_override_warns_once(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A scalar fills both classes, so it is clamped (and logged) once."""
        meta = _meta(repo_config, "cutting_velocity")
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            values = resolve_tool_option_values(
                _job(), repo_config, "text", {"cutting_velocity": meta["max"] * 10}
            )
        assert values["cutting_velocity"] == meta["max"]
        warnings = [r for r in caplog.records if "clamping" in r.getMessage()]
        assert len(warnings) == 1

    def test_a_class_keyed_override_warns_once_per_class(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Two bad class values are two declarations, so two warnings."""
        meta = _meta(repo_config, "cutting_velocity")
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            normalize_tool_options(
                {"cutting_velocity": {"text": meta["max"] * 10, "borders_holes": 0}},
                metadata=_options(repo_config),
            )
        assert len([r for r in caplog.records if "clamping" in r.getMessage()]) == 2


class TestHeadersWithPlateAndLabelOverrides:
    """The override reaches the HPGL the machine reads."""

    def test_the_override_replaces_the_job_value_in_one_class(self, repo_config: JobConfig) -> None:
        job = _job(cutting_velocity=1.5)
        overrides = {"cutting_velocity": {"borders_holes": 0.5}}
        bh = "\n".join(generate_tool_option_headers(job, repo_config, "borders_holes", overrides))
        text = "\n".join(generate_tool_option_headers(job, repo_config, "text", overrides))
        assert _expected(repo_config, "cutting_velocity", 0.5) in bh
        assert _expected(repo_config, "cutting_velocity", 1.5) in text

    def test_a_plate_only_run_emits_the_defaults_plus_the_override(
        self, repo_config: JobConfig
    ) -> None:
        headers = generate_tool_option_headers(None, repo_config, "text", {"dwell_time": 40})
        joined = "\n".join(headers)
        assert _expected(repo_config, "dwell_time", 40) in joined
        assert _expected(repo_config, "spindle_speed", _default(repo_config, "spindle_speed")) in (
            joined
        )

    def test_prepending_needs_no_job_spec(self, repo_config: JobConfig) -> None:
        """A jobset member's file carries the PLATE's block on top of its own."""
        content = "IN;PA;SP1;PU0,0;PD10,10;\n"
        result = prepend_tool_option_headers(
            content, None, repo_config, "borders_holes", {"cutting_velocity": 0.5}
        )
        # The headers go between IN; and PA;, the geometry is untouched.
        assert _expected(repo_config, "cutting_velocity", 0.5) in result
        assert result.endswith("PA;SP1;PU0,0;PD10,10;\n")
        assert result.startswith("IN;")

    def test_no_override_is_the_baseline_header(self, repo_config: JobConfig) -> None:
        """The no-declaration path is byte-identical to passing nothing at all."""
        job = _job(cutting_velocity=1.5)
        assert generate_tool_option_headers(job, repo_config, "text", {}) == (
            generate_tool_option_headers(job, repo_config, "text")
        )


class TestDeclarationsInSpecs:
    """Plates and labels declare tool options the way jobs do."""

    def test_a_plate_declares_its_block(self) -> None:
        plate = PlateSpec(id="p1", width=6.0, height=4.0, tool_options={"cutting_velocity": 0.5})
        assert plate.tool_options == {"cutting_velocity": 0.5}

    def test_a_label_declares_its_block(self) -> None:
        label = LabelSpec(
            id="lbl",
            width=2.0,
            height=1.0,
            content=[ContentEntry(text="X")],
            tool_options={"cutting_velocity": {"borders_holes": 0.5}},
        )
        assert label.tool_options == {"cutting_velocity": {"borders_holes": 0.5}}

    def test_a_plate_rejects_a_non_declaration(self) -> None:
        with pytest.raises(Exception, match="unknown cutter class"):
            PlateSpec(id="p1", width=6.0, height=4.0, tool_options={"cutting_velocity": {"all": 1}})

    def test_a_plate_rejects_an_unknown_field(self) -> None:
        """The plate tier forbids typos, like every other plate key."""
        with pytest.raises(Exception, match="tool_option"):
            PlateSpec.model_validate(
                {"id": "p1", "width": 6.0, "height": 4.0, "tool_option": {"cutting_velocity": 0.5}}
            )

    def test_resolution_normalizes_the_label_block(self) -> None:
        """A label's declaration is per-class form by the time it packs."""
        job = JobSpec(
            name="J",
            width=6.0,
            height=4.0,
            labels=[
                LabelSpec(
                    id="lbl",
                    width=2.0,
                    height=1.0,
                    content=[ContentEntry(text="X")],
                    tool_options={"cutting_velocity": {"borders_holes": 0.5}},
                )
            ],
        )
        resolved = resolve_job_spec(job)
        assert resolved[0].tool_options == {"cutting_velocity": {"borders_holes": 0.5}}

    def test_the_job_tier_is_not_stamped_on_labels(self) -> None:
        """The job's block reaches files through the header resolver, not labels.

        Stamping it on every label would make a label's signature non-empty and
        split every plate on a single job-wide override.
        """
        job = JobSpec(
            name="J",
            width=6.0,
            height=4.0,
            tool_options={"cutting_velocity": 1.0},
            labels=[
                LabelSpec(id="lbl", width=2.0, height=1.0, content=[ContentEntry(text="X")]),
            ],
        )
        assert resolve_job_spec(job)[0].tool_options is None

    def test_a_plate_declaration_survives_yaml(self, tmp_path: Path) -> None:
        """The whole cascade is declarable in a job spec file."""
        spec = tmp_path / "spec.yaml"
        spec.write_text(
            "job:\n"
            "  name: Plate Tools\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 6.0\n"
            "      height: 4.0\n"
            "      tool_options:\n"
            "        cutting_velocity:\n"
            "          borders_holes: 0.5\n"
            "  labels:\n"
            "    - id: lbl\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: X\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec)
        assert job.plates is not None
        assert job.plates[0].tool_options == {"cutting_velocity": {"borders_holes": 0.5}}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestLineLevelToolOptions:
    """The line-level block: its accepted shape, its class rule, its delta."""

    _OPTION = "cutting_velocity"

    def test_a_line_accepts_the_scalar_shorthand(self) -> None:
        """The shorthand is the normal line spelling: no class nesting."""
        entry = ContentEntry(text="SLOW", tool_options={self._OPTION: 0.8})

        assert entry.tool_options == {self._OPTION: 0.8}

    def test_the_text_class_spelling_is_equivalent(self) -> None:
        """``{text: 0.8}`` is the same declaration as ``0.8`` on a line."""
        entry = ContentEntry(text="SLOW", tool_options={self._OPTION: {TEXT_CLASS: 0.8}})

        assert declared_class_values(entry.tool_options or {}, TEXT_CLASS) == {self._OPTION: 0.8}

    def test_borders_holes_on_a_line_is_rejected(self) -> None:
        """A line cannot reach a borders/holes pen, so the class is refused."""
        with pytest.raises(ValidationError, match="borders_holes"):
            ContentEntry(text="SLOW", tool_options={self._OPTION: {"borders_holes": 0.5}})

    def test_an_unknown_cutter_class_on_a_line_is_rejected(self) -> None:
        """The only class a line can name is ``text``, and the message says so."""
        with pytest.raises(ValidationError, match="text"):
            ContentEntry(text="SLOW", tool_options={self._OPTION: {"speed": 0.8}})

    def test_a_restatement_of_the_base_value_is_not_a_split(self) -> None:
        """A line that writes the run's own value keeps the shared pen."""
        declared = declared_class_values({self._OPTION: 1.5}, TEXT_CLASS)

        assert tool_delta_signature(declared, {self._OPTION: 1.5}) == ()

    def test_a_different_value_is_a_split(self) -> None:
        """A line that changes a command carries it into its own signature."""
        declared = declared_class_values({self._OPTION: 0.8}, TEXT_CLASS)

        assert tool_delta_signature(declared, {self._OPTION: 1.5}) == ((self._OPTION, 0.8),)

    def test_both_spellings_of_one_value_split_the_same_way(self) -> None:
        """The shorthand and the class form are the same block, not two pens."""
        base = {self._OPTION: 1.5}
        scalar = declared_class_values({self._OPTION: 0.8}, TEXT_CLASS)
        classes = declared_class_values({self._OPTION: {TEXT_CLASS: 0.8}}, TEXT_CLASS)

        assert tool_delta_signature(scalar, base) == tool_delta_signature(classes, base)

    def test_an_int_option_compares_without_a_float_artifact(self) -> None:
        """``1`` and ``1.0`` are one value; ``1`` and ``2`` are not."""
        declared = declared_class_values({"dwell_time": 1}, TEXT_CLASS)

        assert tool_delta_signature(declared, {"dwell_time": 1.0}) == ()
        assert tool_delta_signature(declared, {"dwell_time": 2}) == (("dwell_time", 1),)
