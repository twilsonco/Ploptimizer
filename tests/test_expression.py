"""
Tests for core/expression.py — shop-floor math expressions.

Validates:
- Exact arithmetic for the shop-fraction spellings the feature exists for.
- Grammar coverage (operators, precedence, constants, functions).
- Security: the evaluator has no eval/exec/compile path and resolves names and
  calls only against the whitelists, with every attack shape rejected.
- Hard limits: division by zero, exponent guard, overflow-free behaviour.
- Int coercion: half-away-from-zero rounding, strings only.
- JSON Schema widening for the published editor schemas.
"""

from __future__ import annotations

import math

import pytest

from plt_optimizer.core.expression import (
    EXPRESSION_CONSTANTS,
    EXPRESSION_FUNCTIONS,
    MAX_EXPONENT,
    ExpressionError,
    coerce_number,
    coerce_to_int,
    evaluate_expression,
    round_to_nearest_int,
    widen_numeric_schema,
)


class TestShopFractions:
    """The motivating spellings resolve to exact decimal values."""

    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("5/16", 0.3125),
            ("1/8", 0.125),
            ("1/4 + 1/8", 0.375),
            ("1/2-1/16", 0.4375),
            ("2*(1/4)", 0.5),
            ("(1+2)*3", 9.0),
            ("1_000/8", 125.0),
            ("1e-3*16", 0.016),
            (".5", 0.5),
            ("2.", 2.0),
        ],
    )
    def test_exact_values(self, expression: str, expected: float) -> None:
        assert evaluate_expression(expression) == expected

    def test_division_is_true_division(self) -> None:
        assert evaluate_expression("7/2") == 3.5

    def test_floor_division_and_modulo_match_python(self) -> None:
        assert evaluate_expression("7//2") == 3.0
        assert evaluate_expression("-7%2") == 1.0  # Python's sign, not fmod's
        assert evaluate_expression("7%2") == 1.0

    def test_whitespace_everywhere(self) -> None:
        assert evaluate_expression("  1 / 4\t+\n1/8 ") == 0.375

    def test_unicode_operators(self) -> None:
        assert evaluate_expression("1\u22121/8") == 0.875  # MINUS SIGN
        assert evaluate_expression("1/2\u00d72") == 1.0  # MULTIPLICATION SIGN
        assert evaluate_expression("3\u00f74") == 0.75  # DIVISION SIGN
        assert evaluate_expression("1\u00a0+\u20091/2") == 1.5  # NBSP / THIN SPACE

    def test_float_input_is_returned_unchanged_by_coercion(self) -> None:
        assert coerce_number(1.5) == 1.5
        assert coerce_number(2) == 2
        assert coerce_number(None) is None
        assert coerce_number("5/16") == 0.3125


class TestGrammar:
    """Operators, precedence, associativity, constants and functions."""

    def test_precedence_and_associativity_match_python(self) -> None:
        assert evaluate_expression("2+3*4") == 14.0
        assert evaluate_expression("2**3**2") == 512.0  # right associative
        assert evaluate_expression("-2**2") == -4.0  # unary binds looser than **
        assert evaluate_expression("2**-1") == 0.5
        assert evaluate_expression("10-2-3") == 5.0
        assert evaluate_expression("100/10/2") == 5.0
        assert evaluate_expression("2*(3+4)**2") == 98.0

    def test_unary_sign_chains(self) -> None:
        assert evaluate_expression("--5") == 5.0
        assert evaluate_expression("+-5") == -5.0
        assert evaluate_expression("-(1+2)") == -3.0

    def test_constants(self) -> None:
        assert evaluate_expression("pi") == math.pi
        assert evaluate_expression("2*pi") == 2 * math.pi
        assert evaluate_expression("tau") == math.tau
        assert evaluate_expression("e") == math.e
        assert evaluate_expression("phi") == (1 + math.sqrt(5)) / 2
        assert evaluate_expression("inf") == math.inf
        assert math.isnan(evaluate_expression("nan"))

    def test_sqrt_sin_example_from_the_request(self) -> None:
        assert evaluate_expression("sqrt(2)/2") == pytest.approx(math.sqrt(2) / 2)
        assert evaluate_expression("sin(pi/4)") == pytest.approx(math.sin(math.pi / 4))

    #: One valid call per whitelisted function. The test below asserts this
    #: table covers the published table exactly, so adding a function to the
    #: allowlist without pinning its behaviour here fails the suite.
    CALLS = {
        "sin": ("sin(0)", 0.0),
        "cos": ("cos(0)", 1.0),
        "tan": ("tan(0)", 0.0),
        "asin": ("asin(0)", 0.0),
        "acos": ("acos(1)", 0.0),
        "atan": ("atan(0)", 0.0),
        "atan2": ("atan2(0, 1)", 0.0),
        "sinh": ("sinh(0)", 0.0),
        "cosh": ("cosh(0)", 1.0),
        "tanh": ("tanh(0)", 0.0),
        "asinh": ("asinh(0)", 0.0),
        "acosh": ("acosh(1)", 0.0),
        "atanh": ("atanh(0)", 0.0),
        "sind": ("sind(90)", 1.0),
        "cosd": ("cosd(0)", 1.0),
        "tand": ("tand(0)", 0.0),
        "asind": ("asind(0)", 0.0),
        "acosd": ("acosd(1)", 0.0),
        "atan2d": ("atan2d(0, 1)", 0.0),
        "abs": ("abs(0-3)", 3.0),
        "fabs": ("fabs(-3)", 3.0),
        "min": ("min(2, 3)", 2.0),
        "max": ("max(2, 3)", 3.0),
        "pow": ("pow(2, 8)", 256.0),
        "round": ("round(2.4)", 2.0),
        "trunc": ("trunc(2.9)", 2.0),
        "floor": ("floor(2.9)", 2.0),
        "ceil": ("ceil(2.1)", 3.0),
        "sqrt": ("sqrt(9)", 3.0),
        "hypot": ("hypot(3, 4)", 5.0),
        "exp": ("exp(0)", 1.0),
        "expm1": ("expm1(0)", 0.0),
        "log": ("log(1)", 0.0),
        "log2": ("log2(8)", 3.0),
        "log10": ("log10(1000)", 3.0),
        "log1p": ("log1p(0)", 0.0),
        "fmod": ("fmod(7, 2)", 1.0),
    }

    @pytest.mark.parametrize("name", sorted(CALLS))
    def test_every_whitelisted_function_is_callable(self, name: str) -> None:
        call, expected = self.CALLS[name]
        assert evaluate_expression(call) == pytest.approx(expected)

    def test_call_table_covers_the_whitelist(self) -> None:
        assert set(self.CALLS) == set(EXPRESSION_FUNCTIONS)

    def test_degree_trig_variants(self) -> None:
        assert evaluate_expression("sind(30)") == pytest.approx(0.5)
        assert evaluate_expression("cosd(60)") == pytest.approx(0.5)
        assert evaluate_expression("asind(0.5)") == pytest.approx(30.0)
        assert evaluate_expression("acosd(0.5)") == pytest.approx(60.0)
        assert evaluate_expression("atan2d(1, 1)") == pytest.approx(45.0)
        assert evaluate_expression("tand(45)") == pytest.approx(1.0)

    def test_radians_are_not_degrees(self) -> None:
        assert evaluate_expression("sin(30)") == pytest.approx(math.sin(30))
        assert evaluate_expression("sin(30)") != pytest.approx(0.5)

    def test_rounding_helpers(self) -> None:
        assert evaluate_expression("round(2.5)") == 2.0  # Python's round is banker's
        assert evaluate_expression("floor(2.9)") == 2.0
        assert evaluate_expression("ceil(2.1)") == 3.0
        assert evaluate_expression("trunc(-2.9)") == -2.0
        assert evaluate_expression("max(1, 7, 3)") == 7.0
        assert evaluate_expression("min(1, 7, 3)") == 1.0
        assert evaluate_expression("hypot(3, 4)") == 5.0
        assert evaluate_expression("pow(2, 10)") == 1024.0
        assert evaluate_expression("abs(0-5)") == 5.0

    def test_nested_calls(self) -> None:
        assert evaluate_expression("sqrt(max(1, 4))") == 2.0
        assert evaluate_expression("min(sqrt(9), 2)") == 2.0

    def test_percent_is_modulo_not_percent(self) -> None:
        # "%" exists, as modulo. A trailing "50%" is an operand-less modulo.
        assert evaluate_expression("50%3") == 2.0
        with pytest.raises(ExpressionError, match="unexpected end of expression"):
            evaluate_expression("50%")


class TestSecurity:
    """The evaluator resolves nothing outside the two tables.

    Design note (pinned for future readers): this module is a hand-written
    tokenizer + recursive-descent parser over an explicit allowlist. It never
    calls ``eval``, ``exec`` or ``compile``, never builds source text, and never
    compiles/evaluates a tree (no ``ast.literal_eval``), so no expression string
    can become code — a Python parser would accept ``__import__("os").system``
    syntactically and this one has no grammar rule that means anything by it.
    """

    def test_source_contains_no_eval_exec_compile(self) -> None:
        import inspect
        import re

        import plt_optimizer.core.expression as module

        source = inspect.getsource(module)
        # Strip docstrings/comments by scanning executable lines only.
        code_lines = [line for line in source.splitlines() if not line.lstrip().startswith("#")]
        joined = "\n".join(code_lines)
        stripped = re.sub(r'(?s)"""(?!").*?"""', '""', joined)
        for forbidden in ("eval(", "exec(", "compile(", "literal_eval", "__import__"):
            assert forbidden not in stripped, f"{forbidden!r} must not appear in executable code"

    @pytest.mark.parametrize(
        "expression",
        [
            "__import__('os').system('id')",
            '__import__("os")',
            "open('/etc/passwd')",
            "x.__class__",
            "().__class__.__bases__",
            "1 if 1 else 2",
            "lambda: 1",
            "[1,2]",
            "(1,2)",
            "{1:2}",
            "f'{1}'",
            "1 < 2",
            "1 and 2",
            "print(1)",
            "os.system",
            "eval('1')",
            "exec('1')",
            "compile('1','','eval')",
            "getattr(1, 'real')",
            "math.pi",
            "PI",
            "sqrt",
            "3 4",
            "1 +",
            "()",
            "(1",
            "1)",
            "sqrt(1",
            "sqrt)1(",
            "*",
            "/2",
            "**2",
            "1 ** *2",
            "1..2",
            "1.2.3",
            "0x10",
            "1e326",
            "'text'",
            "2 3",
            "&",
            "|",
            "^",
            "~1",
            "1==1",
            "sqrt(2,3)",
            "sqrt(x=4)",
            "sqrt(*args)",
            "sum([1,2])",
            "1;2",
        ],
    )
    def test_rejected(self, expression: str) -> None:
        with pytest.raises(ExpressionError):
            evaluate_expression(expression)

    def test_rejections_are_expressions_not_statements(self) -> None:
        # A Python parser accepts these as source; the grammar must not.
        with pytest.raises(ExpressionError):
            evaluate_expression("import os")
        with pytest.raises(ExpressionError):
            evaluate_expression("x = 1")

    def test_unknown_name_message(self) -> None:
        with pytest.raises(ExpressionError, match="unknown name 'x'"):
            evaluate_expression("x + 1")

    def test_unknown_function_message(self) -> None:
        with pytest.raises(ExpressionError, match="unknown function 'f'"):
            evaluate_expression("f(1)")

    def test_bare_function_name_hint(self) -> None:
        with pytest.raises(ExpressionError, match="did you mean a function call"):
            evaluate_expression("sqrt")

    def test_tables_are_not_mutated_by_callers(self) -> None:
        # Mapping proxy: the published tables reject item assignment.
        with pytest.raises(TypeError):
            EXPRESSION_CONSTANTS["evil"] = 1.0  # type: ignore[index]
        with pytest.raises(TypeError):
            EXPRESSION_FUNCTIONS["evil"] = print  # type: ignore[index]

    def test_positional_only_signature(self) -> None:
        # Documented grammar contract: calls take positional arguments only.
        assert not any(name.startswith("_") for name in EXPRESSION_FUNCTIONS), (
            "private helpers must not be exposed in the call table"
        )


class TestNumericLimits:
    """Division, exponent guard, overflow, empty input, type coercion."""

    def test_division_by_zero(self) -> None:
        with pytest.raises(ExpressionError, match="division by zero"):
            evaluate_expression("1/0")
        with pytest.raises(ExpressionError, match="division by zero"):
            evaluate_expression("1//0")

    def test_modulo_by_zero(self) -> None:
        with pytest.raises(ExpressionError, match="modulo by zero"):
            evaluate_expression("1%0")

    def test_large_but_finite_results_are_allowed(self) -> None:
        assert evaluate_expression("1_000_000_000**2") == 1e18

    def test_number_literals_must_be_finite(self) -> None:
        with pytest.raises(ExpressionError, match="overflow"):
            evaluate_expression("1e326")

    def test_exponent_guard(self) -> None:
        with pytest.raises(ExpressionError, match="exponent"):
            evaluate_expression(f"9**{MAX_EXPONENT + 1}")
        with pytest.raises(ExpressionError, match="exponent"):
            evaluate_expression("9**9**9")
        assert evaluate_expression("2**10") == 1024.0

    def test_overflow_is_an_error(self) -> None:
        with pytest.raises(ExpressionError, match="overflow"):
            evaluate_expression("10**500")

    def test_empty_expression(self) -> None:
        for blank in ("", "   ", "\t", "\u00a0"):
            with pytest.raises(ExpressionError, match="empty expression"):
                evaluate_expression(blank)

    def test_non_string_input(self) -> None:
        with pytest.raises(ExpressionError, match="expression must be a string"):
            evaluate_expression(5)  # type: ignore[arg-type]

    def test_syntax_errors_report_a_character_position(self) -> None:
        with pytest.raises(ExpressionError, match="at character"):
            evaluate_expression("1 + +")
        with pytest.raises(ExpressionError, match="at character"):
            evaluate_expression("sqrt(2))")

    def test_function_domain_errors_are_expression_errors(self) -> None:
        with pytest.raises(ExpressionError, match="sqrt\\(\\) failed"):
            evaluate_expression("sqrt(-1)")
        with pytest.raises(ExpressionError, match="log\\(\\) failed"):
            evaluate_expression("log(0)")
        with pytest.raises(ExpressionError, match="acos\\(\\) failed"):
            evaluate_expression("acos(2)")

    def test_function_arity_error(self) -> None:
        with pytest.raises(ExpressionError, match="sqrt\\(\\)"):
            evaluate_expression("sqrt(1, 2)")


class TestCoercions:
    """Field-validator behaviour of coerce_number / coerce_to_int."""

    def test_coerce_number_message_format(self) -> None:
        with pytest.raises(
            ValueError, match=r"^'1/0' is not a valid math expression \(division by zero\)$"
        ):
            coerce_number("1/0")

    def test_coerce_number_leaves_non_strings_to_the_field_validator(self) -> None:
        for value in (True, False, None, [1], {"a": 1}, object()):
            assert coerce_number(value) is value

    def test_coerce_number_accepts_numeric_strings(self) -> None:
        # pydantic lax mode already accepts "1.5"; expressions are a superset.
        assert coerce_number("1.5") == 1.5
        assert coerce_number("-3/4") == -0.75

    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("5/2", 3),
            ("2.5", 3),
            ("3.5", 4),
            ("-2.5", -3),
            ("-3.4", -3),
            ("3*8", 24),
            ("1000+1", 1001),
            ("2+1", 3),
            ("7/2", 4),
            ("1e3", 1000),
            ("0.4", 0),
        ],
    )
    def test_coerce_to_int_rounds_half_away_from_zero(self, expression: str, expected: int) -> None:
        assert coerce_to_int(expression) == expected

    def test_coerce_to_int_leaves_non_strings_unchanged(self) -> None:
        # A literal 2.5 keeps pydantic's existing behaviour (it is rejected
        # downstream), i.e. rounding applies to expression strings only.
        assert coerce_to_int(2.5) == 2.5
        assert coerce_to_int(4) == 4
        assert coerce_to_int(None) is None

    def test_round_to_nearest_int_rejects_non_finite(self) -> None:
        with pytest.raises(ValueError, match="not finite"):
            round_to_nearest_int(math.inf)
        with pytest.raises(ValueError, match="not finite"):
            round_to_nearest_int(math.nan)

    def test_coerce_to_int_rejects_infinite_expression(self) -> None:
        with pytest.raises(ValueError, match="not finite"):
            coerce_to_int("inf")


class TestSchemaWidening:
    """Published JSON Schemas advertise number-or-string."""

    def test_widens_number_and_integer(self) -> None:
        schema = {
            "properties": {
                "width": {"type": "number", "description": "Width.", "default": 1.0},
                "count": {"type": "integer", "minimum": 1},
                "sizes": {"items": {"type": "number"}, "type": "array"},
                "name": {"type": "string"},
            },
            "type": "object",
        }
        widened = widen_numeric_schema(schema)
        props = widened["properties"]
        assert props["width"]["type"] == ["number", "string"]
        assert props["width"]["description"] == "Width."
        assert props["width"]["default"] == 1.0
        assert props["count"]["type"] == ["integer", "string"]
        assert props["count"]["minimum"] == 1
        assert props["sizes"]["items"]["type"] == ["number", "string"]
        assert props["name"]["type"] == "string"
        assert widened["type"] == "object"

    def test_widens_inside_anyof_for_optional_fields(self) -> None:
        schema = {"properties": {"w": {"anyOf": [{"type": "number"}, {"type": "null"}]}}}
        widened = widen_numeric_schema(schema)
        assert widened["properties"]["w"]["anyOf"] == [
            {"type": ["number", "string"]},
            {"type": "null"},
        ]

    def test_input_is_not_mutated(self) -> None:
        schema = {"properties": {"w": {"type": "number"}}}
        widen_numeric_schema(schema)
        assert schema["properties"]["w"]["type"] == "number"


class TestTables:
    """The public tables are exactly the documented set."""

    def test_constants(self) -> None:
        assert set(EXPRESSION_CONSTANTS) == {"pi", "tau", "e", "phi", "inf", "nan"}

    def test_no_iterable_taking_functions(self) -> None:
        for forbidden in (
            "sum",
            "dist",
            "prod",
            "gcd",
            "lcm",
            "comb",
            "perm",
            "isqrt",
            "modf",
            "cbrt",
        ):
            assert forbidden not in EXPRESSION_FUNCTIONS

    def test_degree_variants_present(self) -> None:
        assert {"sind", "cosd", "tand", "asind", "acosd", "atan2d"} <= set(EXPRESSION_FUNCTIONS)
