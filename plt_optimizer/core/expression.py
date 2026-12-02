"""
Math-expression support for numeric job-pipeline inputs

Purpose
-------
Job authors think in shop fractions, not decimals: a plate margin is
``1/4 + 1/8``, a bevel is ``sqrt(2)/2``, a run count is ``3*8``. This module
turns such a string into the plain number the rest of the pipeline already
consumes, so every numeric parameter can accept an expression while
downstream cascade, typography, packing, relief, export and reporting keep
seeing plain ``float``/``int``.

Placement and constraints
-------------------------
The evaluator lives in ``core`` on purpose. The inline markup package needs it
and must stay import-light -- stdlib only, Python 3.8 / Windows 7 compatible,
no pydantic (see ``plt_optimizer/generate/markup/AGENTS.md`` and
``core/AGENTS.md``) -- so importing it may never drag pydantic in. This module
therefore has **no third-party imports**; the pydantic field annotations that
bind these coercions to schema fields live in
``plt_optimizer/generate/expr_fields.py``.

Contract
--------
:func:`evaluate_expression` parses a restricted arithmetic language with a
hand-written tokenizer and a recursive-descent parser, and resolves every name
and call against a fixed allowlist. There is no ``eval``, no ``exec``, no
compilation, no name lookup outside the tables, no attribute access and no
non-whitelisted call. It returns a ``float`` or raises
:class:`ExpressionError`.

Accepted:

* ``+ - * / // % **`` (binary), unary ``+``/``-``, parentheses.
* Numeric literals, ``_`` digit grouping (``1_000``), scientific notation.
* Constants (:data:`EXPRESSION_CONSTANTS`): ``pi``, ``tau``, ``e``, ``phi``,
  ``inf``, ``nan``.
* Functions (:data:`EXPRESSION_FUNCTIONS`), positional arguments only.
  Trigonometry in **radians** (``sin``, ``cos``, ``tan``, ``asin``, ``acos``,
  ``atan``, ``atan2``, the hyperbolics and their inverses), degree-taking
  variants (``sind``, ``cosd``, ``tand``, ``asind``, ``acosd``, ``atan2d``) for
  the shop floor that thinks in degrees, and arithmetic helpers (``abs``,
  ``fabs``, ``min``, ``max``, ``pow``, ``round``, ``trunc``, ``floor``,
  ``ceil``, ``sqrt``, ``hypot``, ``exp``, ``expm1``, ``log``, ``log2``,
  ``log10``, ``log1p``, ``fmod``). Functions taking an
  iterable (``sum``, ``dist``, ``prod``, ``gcd``, ``comb``) are excluded: the
  grammar produces no tuple to hand them, and neither does it produce the ``int``
  ``ldexp`` needs (every value in this grammar is a float).

Precedence and associativity match Python exactly: ``-2**2 == -4``,
``2**3**2 == 512``, ``7 // 2 == 3``, ``-7 % 2 == 1``, and ``%`` is modulo --
NOT percent, so ``50%`` is a syntax error and ``50/100`` is what is meant.

Rejected with :class:`ExpressionError`: any other syntax, unknown names and
functions, keyword arguments, division/modulo by zero, ``**`` exponents beyond
:data:`MAX_EXPONENT`, and overflow. ``inf``/``nan`` are reachable only through
their constants, never as the result of an operation (``1/0`` is a division
error, ``10**500`` is an overflow), so an expression cannot silently produce a
value geometry cannot place.

Normalisation, because copy-paste from a datasheet is a real workflow: U+2212
MINUS SIGN, U+00D7 MULTIPLICATION SIGN, U+00F7 DIVISION SIGN and friends are
accepted as ``-``, ``*`` and ``/``, and all whitespace -- NBSP and thin spaces
included -- is ignored.

Determinism note: ``+ - * /`` are IEEE-exact, so the common shop expressions
(``5/16``, ``1/4+1/8``) are bit-identical on every platform. ``sqrt``, the
trigonometric functions and the logarithms come from the platform C library
and can differ by ~1 ULP between the Linux development box and the Windows
plotter PC. Decimal-spelled literals are unaffected.

Key functions:
    evaluate_expression(): Evaluate an expression string to a float.
    coerce_number(): Coercion for float parameters (strings evaluated).
    coerce_to_int(): Coercion for int parameters (rounded to nearest).
    round_to_nearest_int(): Half-away-from-zero rounding.
    widen_numeric_schema(): Widen a generated JSON Schema for editors.

Key constants:
    MAX_EXPONENT: Guard limit for ``**`` exponents.
    EXPRESSION_CONSTANTS: Name to value mapping.
    EXPRESSION_FUNCTIONS: Name to callable mapping.

Author: PLT-Optimizer Team
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, NoReturn, Optional, Sequence, Tuple, Union

__all__ = [
    "ExpressionError",
    "MAX_EXPONENT",
    "EXPRESSION_CONSTANTS",
    "EXPRESSION_FUNCTIONS",
    "evaluate_expression",
    "round_to_nearest_int",
    "coerce_number",
    "coerce_to_int",
    "widen_numeric_schema",
]


class ExpressionError(ValueError):
    """A math expression that cannot be evaluated.

    Subclasses :class:`ValueError` so it plugs straight into pydantic field
    validators, the markup package's ``MarkupError`` translation, and the
    ``tool_options`` coercion, each of which adds its own context (field path,
    tag name, option name) to the message.
    """


#: Guard limit for ``**`` exponents. Without it ``9**9**9`` is a CPU hang
#: rather than an error; every real job parameter is far below it.
MAX_EXPONENT: float = 1000.0

#: Names usable as literal constants inside an expression. Published as a
#: read-only view: the tables ARE the security allowlist, so they must not be
#: widen-able by a caller at runtime.
EXPRESSION_CONSTANTS: Mapping[str, float] = MappingProxyType(
    {
        "pi": math.pi,
        "tau": math.tau,
        "e": math.e,
        "phi": (1.0 + math.sqrt(5.0)) / 2.0,
        "inf": math.inf,
        "nan": math.nan,
    }
)


def _sind(degrees: float) -> float:
    """Sine of an angle given in degrees."""
    return math.sin(math.radians(degrees))


def _cosd(degrees: float) -> float:
    """Cosine of an angle given in degrees."""
    return math.cos(math.radians(degrees))


def _tand(degrees: float) -> float:
    """Tangent of an angle given in degrees."""
    return math.tan(math.radians(degrees))


def _asind(value: float) -> float:
    """Arcsine returned in degrees."""
    return math.degrees(math.asin(value))


def _acosd(value: float) -> float:
    """Arccosine returned in degrees."""
    return math.degrees(math.acos(value))


def _atan2d(y: float, x: float) -> float:
    """Four-quadrant arctangent of ``y``/``x``, returned in degrees."""
    return math.degrees(math.atan2(y, x))


#: Names usable as functions inside an expression (positional arguments only).
#: Read-only view, for the same reason as :data:`EXPRESSION_CONSTANTS`.
EXPRESSION_FUNCTIONS: Mapping[str, Callable[..., Any]] = MappingProxyType(
    {
        # Trigonometry in radians -- the sin(pi/4) spelling.
        "sin": math.sin,
        "cos": math.cos,
        "tan": math.tan,
        "asin": math.asin,
        "acos": math.acos,
        "atan": math.atan,
        "atan2": math.atan2,
        "sinh": math.sinh,
        "cosh": math.cosh,
        "tanh": math.tanh,
        "asinh": math.asinh,
        "acosh": math.acosh,
        "atanh": math.atanh,
        # Trigonometry in degrees -- the spelling a shop floor thinks in.
        "sind": _sind,
        "cosd": _cosd,
        "tand": _tand,
        "asind": _asind,
        "acosd": _acosd,
        "atan2d": _atan2d,
        # Arithmetic helpers.
        "abs": abs,
        "fabs": math.fabs,
        "min": min,
        "max": max,
        "pow": math.pow,
        "round": round,
        "trunc": math.trunc,
        "floor": math.floor,
        "ceil": math.ceil,
        "sqrt": math.sqrt,
        "hypot": math.hypot,
        "exp": math.exp,
        "expm1": math.expm1,
        "log": math.log,
        "log2": math.log2,
        "log10": math.log10,
        "log1p": math.log1p,
        "fmod": math.fmod,
    }
)


#: Multi-character operators, longest first so the tokenizer is greedy.
_OPERATORS = ("**", "//")

#: Single-character operators accepted by the grammar.
#: Single-character operators accepted by the grammar. The comma is the call
#: argument separator: the parser only accepts it inside a call’s argument list,
#: so a top-level "1,2" fails as an unexpected token.
_SINGLE_OPERATORS = "+-*/%(), "

#: Punctuation runs (e.g. ``"1.2.3"``, ``"1..2"``) are reported once, with the
#: whole run, instead of one error per character.
_PUNCTUATION = ".,:;!?@#$\\\"'`"

#: Characters that begin a number literal.
_DIGITS = "0123456789"

#: Whitespace codepoints treated as separators, exotic spaces included.
_WHITESPACE = " \t\n\r\v\f\u00a0\u2007\u2009\u202f\u2060\ufeff"

#: Source normalisation: the typographic operators a datasheet copy-paste
#: brings with them, mapped to their ASCII equivalents.
_NORMALIZE = {
    "\u2212": "-",  # MINUS SIGN
    "\u2013": "-",  # EN DASH
    "\u2014": "-",  # EM DASH
    "\u2215": "/",  # DIVISION SLASH
    "\u00f7": "/",  # DIVISION SIGN
    "\u00d7": "*",  # MULTIPLICATION SIGN
    "\u00b7": "*",  # MIDDLE DOT
    "\u2022": "*",  # BULLET
    "\u00a0": " ",  # NO-BREAK SPACE
    "\u2007": " ",  # FIGURE SPACE
    "\u2009": " ",  # THIN SPACE
    "\u202f": " ",  # NARROW NO-BREAK SPACE
    "\u2060": " ",  # WORD JOINER
    "\ufeff": " ",  # ZERO WIDTH NO-BREAK SPACE
}


@dataclass(frozen=True)
class _Token:
    """One lexical unit of an expression.

    Attributes:
        kind: ``"number"``, ``"name"`` or ``"op"``.
        value: Numeric value for numbers, text for names and operators.
        text: Verbatim source text of the token.
        position: Character offset of the token in the normalized source.
    """

    kind: str
    value: Union[float, str]
    text: str
    position: int


def _syntax(message: str, source: str, position: int) -> ExpressionError:
    """Build an :class:`ExpressionError` that names the source position.

    Args:
        message: Human-readable reason.
        source: Expression text, quoted in the message.
        position: Character offset the failure was detected at.

    Returns:
        The error to raise, formatted
        ``'{message} in {source!r} (at character {column})'``.
    """
    return ExpressionError(f"{message} in {source!r} (at character {position + 1})")


def _normalize(source: str) -> str:
    """Normalize typographic operators and exotic spaces to ASCII.

    Args:
        source: Raw expression text.

    Returns:
        The expression with every normalized codepoint substituted.
    """
    return "".join(_NORMALIZE.get(char, char) for char in source)


def _number_end(source: str, index: int) -> int:
    """Return the offset just past the number literal starting at ``index``.

    Args:
        source: Normalized expression text.
        index: Offset of the first character of the literal.

    Returns:
        The offset of the first character that is not part of the literal.
    """
    end = index
    length = len(source)
    seen_digit = False
    while end < length:
        char = source[end]
        if char in _DIGITS or char == "_":
            seen_digit = True
            end += 1
        elif char == ".":
            if "." in source[index:end]:
                break
            end += 1
        elif char in "eE" and seen_digit:
            follow = source[end + 1 : end + 2]
            if follow in _DIGITS:
                end += 2
            elif follow in ("+", "-") and source[end + 2 : end + 3] in _DIGITS:
                end += 3
            else:
                break
        else:
            break
    return end


def _read_number(source: str, index: int) -> Tuple[_Token, int]:
    """Read the number literal starting at ``index``.

    Args:
        source: Normalized expression text.
        index: Offset of the first character of the literal.

    Returns:
        A ``(token, next_offset)`` pair.

    Raises:
        ExpressionError: The literal is not a valid finite Python float (for
            example ``1.2.3`` or an overflowing ``1e326``).
    """
    end = _number_end(source, index)
    text = source[index:end]
    try:
        value = float(text)
    except ValueError as exc:
        raise _syntax(f"invalid number {text!r}", source, index) from exc
    if math.isinf(value):
        raise _syntax(f"overflow: number literal {text!r} is not finite", source, index)
    return _Token("number", value, text, index), end


def _read_name(source: str, index: int) -> Tuple[_Token, int]:
    """Read the identifier (function name or constant) starting at ``index``.

    Args:
        source: Normalized expression text.
        index: Offset of the first character of the identifier.

    Returns:
        A ``(token, next_offset)`` pair.
    """
    end = index + 1
    while end < len(source) and (source[end].isalnum() or source[end] == "_"):
        end += 1
    text = source[index:end]
    return _Token("name", text, text, index), end


def _read_operator(source: str, index: int) -> Optional[Tuple[_Token, int]]:
    """Read the operator starting at ``index``, if one starts there.

    Args:
        source: Normalized expression text.
        index: Offset to test.

    Returns:
        A ``(token, next_offset)`` pair, or ``None`` when the character is not
        an operator.
    """
    for operator in _OPERATORS:
        if source.startswith(operator, index):
            return _Token("op", operator, operator, index), index + len(operator)
    if source[index] in _SINGLE_OPERATORS:
        return _Token("op", source[index], source[index], index), index + 1
    return None


def _tokenize(source: str) -> List[_Token]:
    """Split an expression into tokens.

    Args:
        source: Normalized expression text.

    Returns:
        The tokens of the expression, in source order.

    Raises:
        ExpressionError: A character, number, or run of punctuation is invalid.
    """
    tokens: List[_Token] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char in _WHITESPACE:
            index += 1
            continue
        if char in _DIGITS or (char == "." and source[index + 1 : index + 2] in _DIGITS):
            token, index = _read_number(source, index)
        elif char.isalpha() or char == "_":
            token, index = _read_name(source, index)
        else:
            operator = _read_operator(source, index)
            if operator is not None:
                token, index = operator
            elif char in _PUNCTUATION:
                end = index
                while end < length and source[end] in _PUNCTUATION:
                    end += 1
                raise _syntax(f"invalid characters {source[index:end]!r}", source, index)
            else:
                raise _syntax(f"invalid character {char!r}", source, index)
        tokens.append(token)
    return tokens


class _Parser:
    """Recursive-descent parser for the expression grammar.

    Precedence, loosest first::

        + -            addition, subtraction
        * / // %       multiplication, division, floor division, modulo
        unary + -      sign
        **             power (right associative, binds tighter than unary)
        atom           number, constant, call, parentheses

    Matching Python: ``-2**2 == -4``, ``2**3**2 == 512``, ``7 // 2 == 3`` and
    ``-7 % 2 == 1``.
    """

    def __init__(self, tokens: Sequence[_Token], source: str) -> None:
        """Bind a token stream to parse.

        Args:
            tokens: Tokens from :func:`_tokenize`.
            source: Expression text, used in error messages.
        """
        self._tokens = list(tokens)
        self._source = source
        self._index = 0

    # -- token stream helpers ------------------------------------------------

    def _peek(self) -> Optional[_Token]:
        """Return the next token without consuming it, or ``None`` at the end."""
        if self._index < len(self._tokens):
            return self._tokens[self._index]
        return None

    def _advance_op(self, *operators: str) -> Optional[_Token]:
        """Consume and return the next token when it is one of ``operators``."""
        token = self._peek()
        if token is not None and token.kind == "op" and token.value in operators:
            self._index += 1
            return token
        return None

    def _fail(self, message: str, position: int) -> NoReturn:
        """Raise a syntax error naming the offending construct and position.

        Args:
            message: Human-readable reason.
            position: Character offset the failure was detected at.

        Raises:
            ExpressionError: Always.
        """
        raise _syntax(message, self._source, position)

    # -- grammar -------------------------------------------------------------

    def parse(self) -> float:
        """Parse the whole token stream into a number.

        Returns:
            The numeric value of the expression.

        Raises:
            ExpressionError: The expression is malformed.
        """
        if not self._tokens:
            self._fail("empty expression", 0)
        value = self._parse_additive()
        trailing = self._peek()
        if trailing is not None:
            self._fail(f"unexpected {trailing.text!r}", trailing.position)
        return value

    def _parse_additive(self) -> float:
        """Parse ``term (('+' | '-') term)*``."""
        value = self._parse_multiplicative()
        while True:
            token = self._advance_op("+", "-")
            if token is None:
                return value
            value = _apply_binary(
                str(token.value), value, self._parse_multiplicative(), token.position
            )

    def _parse_multiplicative(self) -> float:
        """Parse ``unary (('*' | '/' | '//' | '%') unary)*``."""
        value = self._parse_unary()
        while True:
            token = self._advance_op("*", "/", "//", "%")
            if token is None:
                return value
            value = _apply_binary(str(token.value), value, self._parse_unary(), token.position)

    def _parse_unary(self) -> float:
        """Parse ``('+' | '-')* power``; ``-x**2`` is ``-(x**2)``."""
        token = self._advance_op("+", "-")
        if token is None:
            return self._parse_power()
        operand = self._parse_unary()
        if token.value == "-":
            return _apply_binary("-", 0.0, operand, token.position)
        return operand

    def _parse_power(self) -> float:
        """Parse ``atom ['**' unary]``, right associative."""
        base = self._parse_atom()
        token = self._advance_op("**")
        if token is None:
            return base
        return _apply_binary("**", base, self._parse_unary(), token.position)

    def _parse_atom(self) -> float:
        """Parse a number, a constant, a function call, or parentheses.

        Returns:
            The numeric value of the atom.

        Raises:
            ExpressionError: The atom is malformed, or names something outside
                the constant and function tables.
        """
        token = self._peek()
        if token is None:
            self._fail("unexpected end of expression", len(self._source))
        if token.kind == "number":
            self._index += 1
            return float(token.value)
        if token.kind == "op" and token.value == "(":
            self._index += 1
            value = self._parse_additive()
            if self._advance_op(")") is None:
                self._fail("missing ')'", token.position)
            return value
        if token.kind == "name":
            self._index += 1
            following = self._peek()
            if following is not None and following.kind == "op" and following.value == "(":
                return self._parse_call(token)
            name = str(token.value)
            if name in EXPRESSION_CONSTANTS:
                return EXPRESSION_CONSTANTS[name]
            hint = ", did you mean a function call?" if name in EXPRESSION_FUNCTIONS else ""
            self._fail(f"unknown name {name!r}{hint}", token.position)
        self._fail(f"unexpected {token.text!r}", token.position)

    def _parse_call(self, name_token: _Token) -> float:
        """Parse the argument list of ``name(args...)`` and apply the function.

        Args:
            name_token: The function-name token, already consumed.

        Returns:
            The function's numeric result.

        Raises:
            ExpressionError: The name is not whitelisted, the argument list is
                malformed, a keyword argument is used, or the call failed.
        """
        name = str(name_token.value)
        function = EXPRESSION_FUNCTIONS.get(name)
        if function is None:
            self._fail(f"unknown function {name!r}", name_token.position)
        self._index += 1  # consume '('
        arguments: List[float] = []
        if not self._advance_op(")"):
            while True:
                if self._advance_op("=") is not None:
                    self._fail("keyword arguments are not supported", name_token.position)
                arguments.append(self._parse_additive())
                if self._advance_op(",") is None:
                    break
            if self._advance_op(")") is None:
                self._fail(f"missing ')' in {name}() call", name_token.position)
        try:
            return float(function(*arguments))
        except TypeError as exc:
            self._fail(f"{name}() {exc}", name_token.position)
        except (ValueError, OverflowError, ZeroDivisionError) as exc:
            self._fail(f"{name}() failed: {exc}", name_token.position)


def _apply_binary(operator: str, left: float, right: float, position: int) -> float:
    """Apply a binary operator, guarding division and exponent limits.

    Args:
        operator: Operator text (``"+"``, ``"-"``, ``"*"``, ``"/"``, ``"//"``,
            ``"%"``, ``"**"``).
        left: Left operand.
        right: Right operand.
        position: Offset of the operator, for error messages.

    Returns:
        The result of the operation.

    Raises:
        ExpressionError: Division or modulo by zero, an exponent beyond
            :data:`MAX_EXPONENT`, or overflow.
    """
    if operator == "+":
        return left + right
    if operator == "-":
        return left - right
    if operator == "*":
        return left * right
    if operator == "/":
        if right == 0.0:
            raise ExpressionError("division by zero")
        return left / right
    if operator == "//":
        if right == 0.0:
            raise ExpressionError("division by zero")
        return left // right
    if operator == "%":
        if right == 0.0:
            raise ExpressionError("modulo by zero")
        return left % right
    if operator == "**":
        if abs(right) > MAX_EXPONENT:
            raise ExpressionError(f"exponent {right:g} exceeds MAX_EXPONENT ({MAX_EXPONENT:g})")
        try:
            return math.pow(left, right)
        except OverflowError as exc:
            raise ExpressionError("overflow") from exc
    raise ExpressionError(f"unsupported operator {operator!r}")


def evaluate_expression(source: str) -> float:
    """Evaluate a math-expression string.

    Args:
        source: Expression text, e.g. ``"5/16"``, ``"1/4 + 1/8"`` or
            ``"sqrt(2)/2"``.

    Returns:
        The value of the expression as a ``float``. ``inf``/``nan`` are
        reachable only through their constants, never as the result of an
        operation.

    Raises:
        ExpressionError: The expression is empty, syntactically invalid, uses
            an unknown name or function, uses a keyword argument, divides by
            zero, overflows, or has an exponent beyond :data:`MAX_EXPONENT`.
            The message names the offending construct and, for a syntax
            failure, the character position.
    """
    if not isinstance(source, str):
        raise ExpressionError(f"expression must be a string, got {type(source).__name__}")
    normalized = _normalize(source)
    if not normalized.strip():
        raise ExpressionError("empty expression")
    return _Parser(_tokenize(normalized), normalized).parse()


def round_to_nearest_int(value: float) -> int:
    """Round to the nearest integer, halves away from zero.

    Python's :func:`round` is banker's rounding (``round(2.5) == 2``), which
    reads as a bug when a job author writes ``count: 5/2`` and expects three
    copies.

    Args:
        value: Value to round; must be finite.

    Returns:
        The nearest integer, with ``x.5`` rounded away from zero.

    Raises:
        ValueError: ``value`` is not finite.
    """
    if not math.isfinite(value):
        raise ValueError(f"cannot round {value!r} to an integer (expression result is not finite)")
    if value >= 0.0:
        return int(math.floor(value + 0.5))
    return int(math.ceil(value - 0.5))


def coerce_number(value: object) -> object:
    """Coerce a parameter value, evaluating expression strings.

    The validation-time coercion for ``float`` parameters: a string is
    evaluated with :func:`evaluate_expression`, anything else is returned
    unchanged so the field's own validator reports it in pydantic's words.
    ``bool`` is deliberately not special-cased here -- pydantic rejects it for
    numeric fields.

    Args:
        value: Raw value from a job spec, config file, markup tag argument, or
            tool-option mapping.

    Returns:
        The evaluated ``float`` for strings, otherwise ``value`` unchanged.

    Raises:
        ValueError: The string is not a valid expression, e.g.
            ``'"1/0" is not a valid math expression (division by zero)'``.
    """
    if isinstance(value, str):
        return _evaluate_checked(value)
    return value


def coerce_to_int(value: object) -> object:
    """Coerce a parameter value to an ``int``, evaluating expression strings.

    Strings are evaluated and rounded to the nearest integer, halves away from
    zero (``"5/2"`` -> ``3``, ``"2.5"`` -> ``3``, ``"-2.5"`` -> ``-3``).
    Non-strings pass through untouched, so a literal ``2.5`` in a job spec
    keeps its existing behaviour (the field validator rejects it).

    Args:
        value: Raw value from a job spec or config file.

    Returns:
        The rounded ``int`` for strings, otherwise ``value`` unchanged.

    Raises:
        ValueError: The string is not a valid expression, or evaluates to a
            non-finite value.
    """
    if isinstance(value, str):
        return round_to_nearest_int(_evaluate_checked(value))
    return value


def _evaluate_checked(source: str) -> float:
    """Evaluate an expression, reporting failures as the field-level message.

    Args:
        source: Expression text.

    Returns:
        The value of the expression.

    Raises:
        ValueError: The expression is invalid. Message:
            ``'{source!r} is not a valid math expression ({reason})'``, which
            pydantic prefixes with the field path.
    """
    try:
        return evaluate_expression(source)
    except ExpressionError as exc:
        raise ValueError(f"{source!r} is not a valid math expression ({exc})") from exc


def widen_numeric_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Widen a generated JSON Schema so editors accept expression strings.

    Numeric job parameters accept a number *or* a math-expression string at
    validation time, but ``model_json_schema()`` only sees the ``float``/``int``
    annotation. Publish the widened schema so ``$schema`` hover validation and
    editor completion agree with what the pipeline accepts.

    Every ``{"type": "number"}`` becomes ``{"type": ["number", "string"]}`` and
    every ``{"type": "integer"}`` becomes ``{"type": ["integer", "string"]}``,
    recursing through ``properties``, ``items``, ``additionalProperties`` and
    the ``anyOf``/``oneOf``/``allOf`` branches of optional fields. Constraints
    (``minimum``, ``maximum``, ``description``, ``default``) are preserved
    exactly -- which is why this post-processing is used instead of replacing a
    field's schema with ``WithJsonSchema`` (that drops the constraint keywords).

    Args:
        schema: Schema dictionary from ``model_json_schema()``.

    Returns:
        A widened deep copy; the input is not mutated.
    """
    widened = copy.deepcopy(schema)
    _widen(widened)
    return widened


def _widen(node: object) -> None:
    """Recursively widen numeric ``type`` keywords in a schema subtree.

    Args:
        node: Schema node (dictionary, list, or scalar) to widen in place.
    """
    if isinstance(node, dict):
        node_type = node.get("type")
        if node_type == "number":
            node["type"] = ["number", "string"]
        elif node_type == "integer":
            node["type"] = ["integer", "string"]
        for value in node.values():
            _widen(value)
    elif isinstance(node, list):
        for item in node:
            _widen(item)
