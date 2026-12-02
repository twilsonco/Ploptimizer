"""Math expressions in ``tool_options`` values and in configured bounds.

An engraver speed is the parameter a shop most likes to spell as a fraction
(``VS: 3/4``, ``{"min": "1/2"}``), so both the declared value and the
``min``/``max`` bounds of ``job-config.json`` go through
:func:`plt_optimizer.core.expression.evaluate_expression` before any comparison.

Every expectation involving the SHIPPED ``job-config.json`` is computed from the
config's own ``tool_options`` metadata (command, type, range) through the same
format helper the generator uses, so retuning ``job-config.json`` can never
break a previously working test. Synthetic metadata is used only where the test
is about the clamp helpers themselves.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

import pytest

from plt_optimizer.generate.job_config import (
    JobConfig,
    load_job_config,
)
from plt_optimizer.generate.schema import (
    ContentEntry,
    JobSpec,
)
from plt_optimizer.generate.tool_options import (
    _clamp_float,
    _clamp_int,
    _format_float_header,
    generate_tool_option_headers,
    normalize_tool_options,
)

_REPO_CONFIG_PATH = Path(__file__).resolve().parents[1] / "job-config.json"

_FLOAT_META: Dict[str, Any] = {"command": "VS", "type": "float", "min": 0.0, "max": 1.0}
_INT_META: Dict[str, Any] = {"command": "SP", "type": "int", "min": 0, "max": 8}


@pytest.fixture(scope="module")
def repo_config() -> JobConfig:
    """The shipped ``job-config.json`` (the config layer under test)."""
    config = load_job_config(_REPO_CONFIG_PATH)
    assert config is not None
    return config


def _shipped_float_option(config: JobConfig) -> tuple[str, Dict[str, Any]]:
    """Return one registered float option that carries numeric bounds.

    Skips the test when the shop config no longer registers such an option: the
    generator iterates the config's own keys, so a config-shape change is not a
    regression.
    """
    options = config.defaults.tool_options or {}
    for key, meta in sorted(options.items()):
        if meta.get("type") != "float":
            continue
        low, high = meta.get("min"), meta.get("max")
        if isinstance(low, (int, float)) and isinstance(high, (int, float)):
            return key, dict(meta)
    pytest.skip("job-config.json registers no float option with numeric bounds")
    raise AssertionError  # pragma: no cover - unreachable


class TestClampFloatExpressions:
    """``_clamp_float`` evaluates the value, then the bounds, then compares."""

    def test_expression_value_is_evaluated(self) -> None:
        assert _clamp_float("3/4", "VS", _FLOAT_META) == pytest.approx(0.75)

    def test_expression_with_spaces_is_evaluated(self) -> None:
        assert _clamp_float("1/4 + 1/8", "VS", _FLOAT_META) == pytest.approx(0.375)

    def test_plain_numeric_string_is_unchanged(self) -> None:
        """``"0.75"`` worked before this feature and still means 0.75."""
        assert _clamp_float("0.75", "VS", _FLOAT_META) == 0.75

    def test_number_value_is_unchanged(self) -> None:
        assert _clamp_float(0.75, "VS", _FLOAT_META) == 0.75

    def test_bounds_apply_to_the_evaluated_value(self, caplog: pytest.LogCaptureFixture) -> None:
        """``3/4 + 1/2`` is 1.25, so it clamps to max -- and warns once."""
        with caplog.at_level(logging.WARNING):
            assert _clamp_float("3/4 + 1/2", "VS", _FLOAT_META) == 1.0
        assert "VS" in caplog.text

    def test_expression_bounds_are_evaluated(self) -> None:
        meta = {"command": "VS", "type": "float", "min": "1/2", "max": "7/8"}
        assert _clamp_float(0.25, "VS", meta) == 0.5
        assert _clamp_float(0.9, "VS", meta) == 0.875  # 7/8, not the literal "7/8"
        assert _clamp_float("5/8", "VS", meta) == 0.625

    def test_a_bad_expression_is_reported_and_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A bad engraver speed is a hard error, never a silent default."""
        with caplog.at_level(logging.ERROR):
            with pytest.raises(ValueError, match="division by zero"):
                _clamp_float("1/0", "VS", _FLOAT_META)
        assert "expression '1/0'" in caplog.text

    def test_a_non_numeric_string_keeps_the_float_report(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``"fast"`` is still reported as "expected float", with the reason."""
        with caplog.at_level(logging.ERROR):
            with pytest.raises(ValueError):
                _clamp_float("fast", "VS", _FLOAT_META)
        assert "expected float" in caplog.text

    def test_a_bad_bound_is_reported_and_raised(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(ValueError, match="not a valid math expression"):
                _clamp_float(0.5, "VS", {"command": "VS", "type": "float", "min": "abc"})
        assert "invalid min bound" in caplog.text


class TestClampIntExpressions:
    """Integer options round an expression result; a literal float truncates."""

    def test_expression_rounds_to_nearest(self) -> None:
        assert _clamp_int("5/2", "SP", _INT_META) == 3
        assert _clamp_int("2*3+1", "SP", _INT_META) == 7

    def test_literal_fractional_float_keeps_its_behaviour(self) -> None:
        """Only strings are evaluated; a literal 2.5 truncates as it always did."""
        assert _clamp_int(2.5, "SP", _INT_META) == 2

    def test_expression_bound_is_evaluated(self) -> None:
        meta = {"command": "SP", "type": "int", "min": "3+1", "max": 8}
        assert _clamp_int("7/2", "SP", meta) == 4  # 3.5 rounds up, at the min bound
        assert _clamp_int(1, "SP", meta) == 4  # below the evaluated min
        assert _clamp_int("9*2", "SP", meta) == 8  # 18 clamps to the numeric max

    def test_expression_value_clamps_to_a_numeric_bound(self) -> None:
        assert _clamp_int("9*2", "SP", _INT_META) == 8

    def test_fraction_above_max_clamps_after_rounding(self) -> None:
        assert _clamp_float("7/8 + 1/8", "VS", _FLOAT_META) == 1.0

    def test_a_bad_expression_is_reported_and_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(ValueError, match="not a valid math expression"):
                _clamp_int("sqrt(-1)", "SP", _INT_META)
        assert "expected int" in caplog.text


class TestDeclaredToolOptions:
    """The declaration path: spec/config mappings, plate signatures, headers."""

    def test_a_declared_expression_is_evaluated(self, repo_config: JobConfig) -> None:
        options = repo_config.defaults.tool_options or {}
        key, meta = _shipped_float_option(repo_config)
        expected = (meta["min"] + meta["max"]) / 2
        block = normalize_tool_options(
            {key: f"({meta['min']} + {meta['max']}) / 2"}, metadata=options
        )
        assert block[key]["text"] == pytest.approx(expected)
        assert block[key]["borders_holes"] == pytest.approx(expected)

    def test_a_bad_expression_is_dropped_with_one_error(
        self, repo_config: JobConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A broken declaration is reported and ignored; the run keeps its rest."""
        options = repo_config.defaults.tool_options or {}
        key, _meta = _shipped_float_option(repo_config)
        with caplog.at_level(logging.ERROR):
            block = normalize_tool_options({key: "1/0", "shop_custom_speed": 99}, metadata=options)
        assert block == {"shop_custom_speed": {"text": 99, "borders_holes": 99}}
        assert key in caplog.text
        assert "is not a valid float" in caplog.text

    def test_headers_carry_the_evaluated_value(self, repo_config: JobConfig) -> None:
        """The emitted HPGL block is the number, so the plotter sees no text."""
        key, meta = _shipped_float_option(repo_config)
        low, high = meta["min"], meta["max"]
        value = (low + high) / 2
        job = JobSpec(
            name="Test",
            width=3.0,
            height=1.0,
            content=[ContentEntry(text="Test")],
            tool_options={key: f"({low} + {high}) / 2"},
        )
        headers = generate_tool_option_headers(job, repo_config, "text")
        assert _format_float_header(str(meta["command"]), value) in headers

    def test_an_expression_declaration_signature_matches_the_number(
        self, repo_config: JobConfig
    ) -> None:
        """A plate declared ``3/4`` and one declared ``0.75`` share a signature."""
        from plt_optimizer.generate.tool_options import tool_options_key

        options = repo_config.defaults.tool_options or {}
        key, meta = _shipped_float_option(repo_config)
        low, high = meta["min"], meta["max"]
        midpoint = (low + high) / 2
        by_expression = normalize_tool_options({key: f"({low} + {high}) / 2"}, metadata=options)
        by_number = normalize_tool_options({key: midpoint}, metadata=options)
        assert tool_options_key(by_expression) == tool_options_key(by_number)
