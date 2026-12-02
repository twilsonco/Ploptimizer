#!/usr/bin/env python3
"""Unit tests for the pydantic binding layer of math-expression parameters.

Covers :mod:`plt_optimizer.generate.expr_fields` and the schema-widening
helper in :mod:`plt_optimizer.utils.json_schema_util`:

* ``ExprFloat`` / ``ExprInt`` accept expression strings on the Python/YAML
  path and leave every non-string input on pydantic's existing behaviour, so
  no spec that validated before changes value.
* ``ExprInt``'s JSON branch additionally rounds a numeric with a fractional
  part (``10.0`` is a legal JSON number, so a generated JSON job spec carries
  no intent to reject), while the Python path keeps pydantic's strict int rule.
* ``widen_numeric_schema`` advertises the string form in a generated JSON
  Schema without losing constraints, descriptions, or defaults.

Expression inputs are fed through ``model_validate`` because that is the path
production uses (YAML mapping -> model); the constructor is typed ``float``/
``int`` after validation, as any pydantic ``BeforeValidator`` field is.
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal, Optional, Union

import pytest
from pydantic import BaseModel, Field, ValidationError

from plt_optimizer.core.expression import widen_numeric_schema
from plt_optimizer.generate.expr_fields import ExprFloat, ExprInt


class Numeric(BaseModel):
    """Probe model exercising every annotation on every container shape."""

    length: ExprFloat = 1.0
    half: Optional[ExprFloat] = None
    count: ExprInt = 1
    sizes: List[ExprFloat] = Field(default_factory=list)
    counts: List[ExprInt] = Field(default_factory=list)
    spacing: Optional[Union[ExprFloat, Literal["auto"]]] = None
    positives: List[Annotated[ExprFloat, Field(gt=0.0)]] = Field(default_factory=list)


class Bounded(BaseModel):
    """Probe model carrying Field() constraints alongside the expressions."""

    copies: ExprInt = Field(default=1, ge=1, le=99)
    height: ExprFloat = Field(default=1.0, gt=0.0)


class TestUnionAndConstrainedMembers:
    """The two annotation shapes a plain ``: float`` sweep cannot reach.

    ``line_spacing`` is ``float | Literal["auto"]`` and
    ``relief_engraving_cutters`` is a list of ``Annotated[float, Field(gt=0)]``
    members, so the coercer has to sit INSIDE a union member / inside an existing
    ``Annotated`` - both are places pydantic validates the raw text first if the
    annotation is not carried into the member itself.
    """

    def test_union_member_evaluates_and_keeps_its_literal(self) -> None:
        assert build({"spacing": "sin(pi/4)/2"}).spacing == pytest.approx(0.35355339059327373)
        assert build({"spacing": "auto"}).spacing == "auto"
        assert build({"spacing": 0.5}).spacing == 0.5
        assert build({}).spacing is None

    def test_union_member_reports_the_expression_failure(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            build({"spacing": "1/0"})
        message = str(excinfo.value)
        assert "spacing" in message
        assert "not a valid math expression" in message

    def test_a_non_numeric_string_still_reaches_both_members(self) -> None:
        """``"fast"`` is not an expression, so pydantic's own union report shows."""
        with pytest.raises(ValidationError):
            build({"spacing": "fast"})

    def test_constrained_list_members_evaluate(self) -> None:
        assert build({"positives": ["1/8", 0.0625]}).positives == [0.125, 0.0625]

    def test_the_field_constraint_sees_the_evaluated_value(self) -> None:
        """Coercion runs BEFORE ``gt``: an expression is checked as a number."""
        with pytest.raises(ValidationError, match="greater than"):
            build({"positives": ["-1/8"]})

    def test_shipped_union_field_accepts_an_expression(self) -> None:
        """The real ``line_spacing`` field: a fraction and the ``auto`` literal."""
        from plt_optimizer.generate.schema import JobSpec

        def build_spec(line_spacing: object) -> JobSpec:
            data: Dict[str, Any] = {
                "name": "T",
                "width": 3.0,
                "height": 1.0,
                "content": [{"text": "T"}],
                "line_spacing": line_spacing,
            }
            return JobSpec.model_validate(data)

        assert build_spec("1/4").line_spacing == 0.25
        assert build_spec("auto").line_spacing == "auto"
        assert build_spec(0.5).line_spacing == 0.5


def build(data: Dict[str, Any], model: Any = Numeric) -> Any:
    """Validate a YAML-shaped mapping, the path production uses."""
    return model.model_validate(data)


class TestExprFloat:
    """Float fields accept the expression form."""

    def test_expression_string_resolves_to_float(self) -> None:
        model = build({"length": "5/16"})
        assert model.length == pytest.approx(0.3125)
        assert type(model.length) is float

    def test_expression_with_spaces_resolves(self) -> None:
        assert build({"length": "1/4 + 1/8"}).length == pytest.approx(0.375)

    def test_function_expression_resolves(self) -> None:
        assert build({"length": "sqrt(2)/2"}).length == pytest.approx(0.7071067811865476)

    def test_plain_literals_are_unchanged(self) -> None:
        assert build({"length": 1.5}).length == 1.5
        assert build({"length": 2}).length == 2.0
        assert build({"length": "1.5"}).length == 1.5

    def test_non_numeric_string_still_fails_as_pydantic(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            build({"length": "wide"})
        assert "length" in str(exc_info.value)

    def test_invalid_expression_reports_the_reason(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            build({"length": "1/0"})
        message = str(exc_info.value)
        assert "length" in message
        assert "division by zero" in message

    def test_optional_field_accepts_none_and_expressions(self) -> None:
        assert build({"half": None}).half is None
        assert build({"half": "sqrt(2)/2"}).half == pytest.approx(0.7071067811865476)

    def test_list_members_are_evaluated(self) -> None:
        assert build({"sizes": ["1/8", "3/16", 0.25]}).sizes == [0.125, 0.1875, 0.25]


class TestExprIntOnThePythonPath:
    """Integer fields evaluate expressions and round to nearest."""

    def test_expression_resolves_to_int(self) -> None:
        model = build({"count": "3*8"})
        assert model.count == 24
        assert type(model.count) is int

    def test_half_rounds_away_from_zero(self) -> None:
        assert build({"count": "5/2"}).count == 3
        assert build({"count": "2.5"}).count == 3
        assert build({"count": "3.5"}).count == 4

    def test_plain_literals_are_unchanged(self) -> None:
        assert build({"count": 7}).count == 7
        assert build({"count": "7"}).count == 7

    def test_fractional_python_float_is_still_rejected(self) -> None:
        """Only the *string* form rounds; a literal float keeps today's rule."""
        with pytest.raises(ValidationError):
            build({"count": 2.5})

    def test_list_members_are_evaluated(self) -> None:
        assert build({"counts": ["2**3", 2, "7/2"]}).counts == [8, 2, 4]


class TestJsonPath:
    """``model_validate_json`` evaluates expression strings.

    Job specs are YAML in production (no caller uses ``model_validate_json``),
    so the JSON path is covered for the string form only. A JSON number with a
    fractional part for an ``int`` field keeps pydantic's existing rejection:
    the coercion is a string transform, and inventing a rounding rule for
    numbers would change behaviour no spec depends on.
    """

    def test_json_expression_string_is_evaluated(self) -> None:
        assert Numeric.model_validate_json('{"count": "5/2"}').count == 3
        assert Numeric.model_validate_json('{"length": "5/16"}').length == pytest.approx(0.3125)

    def test_json_whole_number_is_unchanged(self) -> None:
        assert Numeric.model_validate_json('{"count": 7}').count == 7

    def test_json_fractional_number_for_int_field_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="fractional part"):
            Numeric.model_validate_json('{"count": 2.5}')

    def test_json_fractional_float_field_is_accepted(self) -> None:
        assert Numeric.model_validate_json('{"length": 2.5}').length == 2.5

    def test_json_list_members_are_evaluated(self) -> None:
        model = Numeric.model_validate_json('{"counts": [1, 2, "3/2"]}')
        assert model.counts == [1, 2, 2]


class TestConstraintsSurvive:
    """The binding adds input lenience without weakening validation."""

    def test_expression_result_is_still_range_checked(self) -> None:
        with pytest.raises(ValidationError, match="greater than or equal to 1"):
            build({"copies": "2-2"}, Bounded)
        with pytest.raises(ValidationError, match="less than or equal to 99"):
            build({"copies": "10*10"}, Bounded)
        with pytest.raises(ValidationError, match="greater than 0"):
            build({"height": "1-1"}, Bounded)
        assert build({"copies": "2**3"}, Bounded).copies == 8


class TestWidenNumericSchema:
    """Generated JSON Schema advertises the string form."""

    def test_number_and_integer_are_widened(self) -> None:
        schema: Dict[str, Any] = {
            "properties": {
                "w": {"type": "number"},
                "n": {"type": "integer"},
                "name": {"type": "string"},
                "flag": {"type": "boolean"},
                "free": {},
            }
        }
        widened = widen_numeric_schema(schema)
        assert widened["properties"]["w"]["type"] == ["number", "string"]
        assert widened["properties"]["n"]["type"] == ["integer", "string"]
        assert widened["properties"]["name"]["type"] == "string"
        assert widened["properties"]["flag"]["type"] == "boolean"
        assert widened["properties"]["free"] == {}

    def test_constraints_and_descriptions_are_preserved(self) -> None:
        schema = {
            "properties": {
                "n": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 99,
                    "default": 2,
                    "description": "Copies.",
                }
            }
        }
        widened = widen_numeric_schema(schema)["properties"]["n"]
        assert widened["type"] == ["integer", "string"]
        assert widened["minimum"] == 1
        assert widened["maximum"] == 99
        assert widened["default"] == 2
        assert widened["description"] == "Copies."

    def test_array_items_are_widened(self) -> None:
        schema = {"properties": {"sizes": {"type": "array", "items": {"type": "number"}}}}
        widened = widen_numeric_schema(schema)["properties"]["sizes"]
        assert widened["items"]["type"] == ["number", "string"]

    def test_any_of_branches_are_widened(self) -> None:
        schema = {
            "properties": {
                "cutters": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "number"}},
                        {"type": "null"},
                    ]
                }
            }
        }
        branches = widen_numeric_schema(schema)["properties"]["cutters"]["anyOf"]
        assert branches[0]["items"]["type"] == ["number", "string"]
        assert branches[1]["type"] == "null"

    def test_defs_are_widened(self) -> None:
        schema = {"$defs": {"Plate": {"properties": {"width": {"type": "number"}}}}}
        widened = widen_numeric_schema(schema)
        assert widened["$defs"]["Plate"]["properties"]["width"]["type"] == [
            "number",
            "string",
        ]

    def test_input_schema_is_not_mutated(self) -> None:
        schema: Dict[str, Any] = {"properties": {"w": {"type": "number"}}}
        widen_numeric_schema(schema)
        assert schema["properties"]["w"]["type"] == "number"

    @pytest.mark.parametrize(
        "model_name",
        ["JobSpec", "HoleSpec", "PlateSpec", "TextLine", "LabelSpec", "JobDefaults"],
    )
    def test_shipped_schemas_have_no_bare_numeric_type(self, model_name: str) -> None:
        """Invariant: no numeric schema of a job input model stays number-only."""
        schema = widen_numeric_schema(_model_for(model_name).model_json_schema())
        bare = _collect_bare_numeric_paths(schema)
        assert bare == [], f"{model_name}: numeric schemas not widened at {bare}"

    @pytest.mark.parametrize("model_name", ["JobSpec", "JobDefaults"])
    def test_shipped_schemas_advertise_numeric_strings(self, model_name: str) -> None:
        schema = widen_numeric_schema(_model_for(model_name).model_json_schema())
        assert _count_widened_numeric(schema) > 40, model_name


def _model_for(name: str) -> Any:
    """Resolve a job-input model by name (imported lazily to keep the module light)."""
    from plt_optimizer.generate.job_config import JobDefaults
    from plt_optimizer.generate.schema import (
        HoleSpec,
        JobSpec,
        LabelSpec,
        PlateSpec,
        TextLine,
    )

    return {
        "JobSpec": JobSpec,
        "HoleSpec": HoleSpec,
        "PlateSpec": PlateSpec,
        "TextLine": TextLine,
        "LabelSpec": LabelSpec,
        "JobDefaults": JobDefaults,
    }[name]


def _collect_bare_numeric_paths(node: Any, path: str = "$") -> List[str]:
    """Paths whose schema ``type`` is a numeric without ``string``."""
    found: List[str] = []
    if isinstance(node, dict):
        declared = node.get("type")
        if declared in ("number", "integer"):
            found.append(path)
        elif isinstance(declared, list) and "string" not in declared:
            if any(item in ("number", "integer") for item in declared):
                found.append(path)
        for key, value in node.items():
            found.extend(_collect_bare_numeric_paths(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(_collect_bare_numeric_paths(value, f"{path}[{index}]"))
    return found


def _count_widened_numeric(node: Any) -> int:
    """Count schemas widened to a ``string``-inclusive numeric union."""
    count = 0
    if isinstance(node, dict):
        declared = node.get("type")
        if (
            isinstance(declared, list)
            and "string" in declared
            and ("number" in declared or "integer" in declared)
        ):
            count += 1
        for value in node.values():
            count += _count_widened_numeric(value)
    elif isinstance(node, list):
        for value in node:
            count += _count_widened_numeric(value)
    return count
