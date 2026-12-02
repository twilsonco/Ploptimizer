"""Tests for math-expression arguments in inline markup tags.

Every numeric tag argument (``<scale:N>``, ``<sup:N>``/``<sub:N>``, ``<c:D>``,
``<cb:D>``, ``<space:X>``) accepts a math expression as well as a plain number,
evaluated at parse time by
:func:`plt_optimizer.core.expression.evaluate_expression` and then checked
against the tag's own bounds.

Pinned here:

* the evaluated value reaches the ``Style`` field the tag owns, and equals the
  same value spelled as a decimal;
* bounds are checked on the EVALUATED value, not on the text;
* a bad expression raises ``MarkupError`` (the job-aborts contract) with a
  message that still contains the historic ``is not a number`` phrase;
* a tag argument is a non-whitespace run, so an expression must be written
  without spaces -- ``<scale:3 / 2>`` is NOT one argument;
* ``serialize_runs`` re-emits the canonical decimal, so ``<scale:3/2>``
  round-trips as ``<scale:1.5>``.
"""

from __future__ import annotations

import pytest

from plt_optimizer.generate.markup import (
    MAX_SCALE_ARG,
    MAX_SPACE_ARG,
    MIN_SCALE_ARG,
    MarkupError,
    Style,
    parse_markup,
    serialize_runs,
)

# The Style field each tag name writes.
_TAG_FIELD = {
    "scale": "scale",
    "sup": "sup_sub",
    "sub": "sup_sub",
    "c": "cutter",
    "cb": "cutter_buffer",
    "space": "dynamic_space",
}

# Tags that serialize as a self-closing marker: they have no closing tag, so
# test text for them must not append one.
_SELF_CLOSING = {"space"}

# (tag, expression, expected value, the same value spelled as a plain decimal)
EXPRESSION_ARGS = [
    ("scale", "3/2", 1.5, "1.5"),
    ("scale", "1/4+1", 1.25, "1.25"),
    ("sup", "1/4", 0.25, "0.25"),
    ("sub", "3/8", 0.375, "0.375"),
    ("c", "1/16", 0.0625, "0.0625"),
    ("cb", "3/256", 0.01171875, "0.01171875"),
    ("space", "3/2", 1.5, "1.5"),
]


def _line(name: str, arg: str) -> str:
    """Build one markup line styled by ``name`` with ``arg`` (bare form: ``""``)."""
    open_tag = f"<{name}:{arg}>" if arg else f"<{name}>"
    return open_tag + "x" + ("" if name in _SELF_CLOSING else f"</{name}>")


def _style_of(text: str, name: str = "") -> Style:
    """Parse one markup line and return the style carrying ``name``'s argument.

    A paired tag styles its text run (the last one); a self-closing marker tag
    such as ``<space>`` carries its value on the marker run itself (the first).
    """
    runs = [run for run in parse_markup(text).runs if run.text]
    assert runs, text
    return runs[0].style if name in _SELF_CLOSING else runs[-1].style


class TestExpressionArguments:
    """Each numeric tag argument evaluates its expression."""

    @pytest.mark.parametrize("name,expression,expected,decimal", EXPRESSION_ARGS)
    def test_expression_arg_equals_its_decimal_spelling(
        self, name: str, expression: str, expected: float, decimal: str
    ) -> None:
        assert _style_of(_line(name, expression), name) == _style_of(_line(name, decimal), name)

    @pytest.mark.parametrize("name,expression,expected,_decimal", EXPRESSION_ARGS)
    def test_expression_arg_reaches_its_style_field(
        self, name: str, expression: str, expected: float, _decimal: str
    ) -> None:
        """The evaluated value lands on the Style field the tag owns."""
        value = getattr(_style_of(_line(name, expression), name), _TAG_FIELD[name])
        if name in {"sup", "sub"}:  # sup/sub store a (shift, direction) pair
            assert value is not None
            assert value.shift == pytest.approx(expected)
        else:
            assert value == pytest.approx(expected)

    @pytest.mark.parametrize(
        "expression,expected",
        [
            ("sqrt(2)/2", 0.7071067811865476),
            ("sin(pi/2)", 1.0),
            ("2*3/4", 1.5),
            ("2**2", 4.0),
            ("(1+2)/2", 1.5),
            ("1/4+1/4+1/2", 1.0),
            ("1.5", 1.5),
        ],
    )
    def test_scale_accepts_the_whole_grammar(self, expression: str, expected: float) -> None:
        """Arithmetic, parens, power, and the function/constant table all work."""
        assert _style_of(_line("scale", expression)).scale == pytest.approx(expected)

    def test_bare_tags_keep_their_no_argument_forms(self) -> None:
        """The bare ``<sup>``/``<sub>``/``<space>`` forms are untouched."""
        assert _style_of(_line("sup", "")).sup_sub is not None
        assert _style_of(_line("space", ""), "space").dynamic_space == pytest.approx(1.0)


class TestBoundsOnEvaluatedValue:
    """Range checks run on the evaluated number, never on the text."""

    def test_expression_over_the_ceiling_is_rejected(self) -> None:
        with pytest.raises(MarkupError, match="outside the supported range"):
            parse_markup(_line("scale", f"{MAX_SCALE_ARG}+1/2"))

    def test_expression_under_the_floor_is_rejected(self) -> None:
        with pytest.raises(MarkupError, match="outside the supported range"):
            parse_markup(_line("scale", "1/4-1/8"))  # 0.125 < MIN_SCALE_ARG

    @pytest.mark.parametrize("expression", ["4", "8/2", "2**2", f"{MAX_SCALE_ARG}"])
    def test_expression_exactly_on_the_ceiling_is_accepted(self, expression: str) -> None:
        assert _style_of(_line("scale", expression)).scale == pytest.approx(MAX_SCALE_ARG)

    def test_expression_exactly_on_the_floor_is_accepted(self) -> None:
        assert _style_of(_line("scale", "1/5")).scale == pytest.approx(MIN_SCALE_ARG)

    def test_space_expression_over_the_ceiling_is_rejected(self) -> None:
        with pytest.raises(MarkupError, match="outside the supported range"):
            parse_markup(_line("space", f"{MAX_SPACE_ARG}+1"))

    def test_space_fraction_below_zero_is_rejected(self) -> None:
        with pytest.raises(MarkupError, match="outside the supported range"):
            parse_markup(_line("space", "0-1"))


class TestBadExpressionArguments:
    """A bad argument is a ``MarkupError`` -- the job-aborts, fail-loud contract."""

    @pytest.mark.parametrize(
        "tag_text,reason",
        [
            ("<scale:abc>", "is not a number"),
            ("<scale:>", "is not a number"),
            ("<scale:1/0>", "division by zero"),
            ("<scale:9**9**9>", "exponent"),
            ("<scale:sqrt(-1)>", "domain error"),
            ("<scale:open('/etc/passwd')>", "is not a number"),
            ("<scale:__import__('os')>", "is not a number"),
            ("<scale:1.2.3>", "is not a number"),
            ("<sup:abc>", "is not a number"),
            ("<sub:abc>", "is not a number"),
            ("<c:abc>", "is not a number"),
            ("<cb:abc>", "is not a number"),
            ("<space:abc>", "is not a number"),
        ],
    )
    def test_message_names_the_failure(self, tag_text: str, reason: str) -> None:
        with pytest.raises(MarkupError) as excinfo:
            parse_markup(f"{tag_text}x")
        assert reason in str(excinfo.value)

    def test_message_keeps_the_canonical_example(self) -> None:
        """The error still teaches the tag's canonical argument form."""
        with pytest.raises(MarkupError, match=r"scale tag argument .*<scale:1\.2>"):
            parse_markup("<scale:abc>x")

    def test_space_expression_division_by_zero_is_reported(self) -> None:
        with pytest.raises(MarkupError, match="division by zero"):
            parse_markup(_line("space", "1/0"))


class TestTokenizerConstraint:
    """A tag argument is a non-whitespace run, so expressions must be space-free."""

    def test_spaced_expression_is_not_one_argument(self) -> None:
        """``<scale:3 / 2>`` is not one argument: the tag stays literal text."""
        styled = parse_markup("<scale:3 / 2>x")
        assert styled.plain_text == "<scale:3 / 2>x"
        assert all(run.style.scale == 1.0 for run in styled.runs)

    def test_spaced_expression_close_tag_then_fails_loud(self) -> None:
        """Its closing tag has no open tag to match, so the job aborts."""
        with pytest.raises(MarkupError, match="no matching open tag"):
            parse_markup("<scale:3 / 2>x</scale>")


class TestCanonicalSerialization:
    """Expressions serialize as canonical decimals (markup is not byte-preserving)."""

    def test_scale_expression_round_trips_as_its_decimal(self) -> None:
        assert serialize_runs(parse_markup("<scale:3/2>abc</scale>").runs) == (
            "<scale:1.5>abc</scale>"
        )

    def test_cutter_buffer_expression_round_trips_as_its_decimal(self) -> None:
        assert serialize_runs(parse_markup("<cb:3/256>abc</cb>").runs) == ("<cb:0.0117188>abc</cb>")

    def test_reserialized_markup_reparses_to_the_same_style(self) -> None:
        """The canonical form is stable: the second parse equals the first."""
        styled = parse_markup("<scale:1/4+1>abc</scale>")
        once = serialize_runs(styled.runs)
        assert _style_of(once) == styled.runs[-1].style
        assert serialize_runs(parse_markup(once).runs) == once
