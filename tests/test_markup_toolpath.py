"""Tests for the inline ``<toolpath>`` tag (:mod:`plt_optimizer.generate.markup`).

Covers the tag's whole markup-side contract: the attribute-list grammar (the
only tag shape of an ``accepts_attributes`` tag), literal-first fallbacks for the
bare/colon/``name:args`` forms, the four-attribute vocabulary (``translate_x`` is
unknown BY DESIGN -- an inline slot's x is owned by the text cursor), value
ranges, the frozen :class:`ToolpathRef` value semantics, the slot marker
character, the ``serialize_runs`` round-trip and the injected
``toolpath_resolver`` (the ``<f:...>``/``<tc:...>`` resolver mirror).

The pipeline side (geometry loading, kerning, the fit gate) is pinned in
``tests/test_inline_toolpath_render.py`` and ``tests/test_phase3_export.py``.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from plt_optimizer.generate.markup import (
    DEFAULT_SPACE_FRACTION,
    MAX_TOOLPATH_SCALE,
    MIN_TOOLPATH_SCALE,
    PLAIN,
    SELF_CLOSING_MARKER,
    TAG_REGISTRY,
    TOOLPATH_MARKER,
    TOOLPATH_TAG,
    TOOLPATH_TRANSLATE_LIMIT,
    MarkupError,
    Style,
    ToolpathRef,
    is_toolpath_marker,
    parse_markup,
    register_tag,
    serialize_runs,
    split_styled_words,
)

#: The slot style a bare ``<toolpath=x.plt>`` produces.
SLOT = Style(toolpath=ToolpathRef(path="x.plt"))


def slot(path: str, **pose: float) -> Style:
    """Return the style of a slot at ``path`` with the given pose attributes.

    Args:
        path: The toolpath file as authored.
        **pose: Any of ``scale`` / ``rotation`` / ``translate_y``.

    Returns:
        The :class:`Style` the parser produces for that tag.
    """

    mapping = {"rotation": "rotation_degrees"}
    ref = ToolpathRef(path=path, **{mapping.get(k, k): v for k, v in pose.items()})
    return Style(toolpath=ref)


class TestToolpathRegistry:
    """The tag is registered last, self-closing and attribute-form only."""

    def test_registered_last_after_space(self) -> None:
        """Registration order is a serialization pin; ``toolpath`` sits last."""
        assert list(TAG_REGISTRY)[-1] == TOOLPATH_TAG
        assert list(TAG_REGISTRY)[-2] == "space"

    def test_spec_shape(self) -> None:
        """Attribute tags are self-closing, take no ``name:args``, own a slot marker."""
        spec = TAG_REGISTRY[TOOLPATH_TAG]
        assert spec.self_closing is True
        assert spec.accepts_attributes is True
        assert spec.accepts_args is False
        assert spec.args_optional is False
        assert spec.slot_marker == TOOLPATH_MARKER
        assert spec.is_active(PLAIN) is False
        assert spec.is_active(SLOT) is True

    def test_marker_is_not_whitespace(self) -> None:
        """The slot marker is NOT a space: the walker must kern the slot as ink."""
        assert TOOLPATH_MARKER == "\x00"
        assert not TOOLPATH_MARKER.isspace()
        # A whitespace sentinel would be STRIPPED by the walker's space-segment
        # test (``segment.strip() == ""``) and engrave as a gap, not ink:
        # ``\x1f`` -- the obvious choice -- is whitespace to ``str.strip``.
        assert TOOLPATH_MARKER.strip() == TOOLPATH_MARKER
        assert SELF_CLOSING_MARKER == " "  # <space> keeps its own marker.
        assert is_toolpath_marker(TOOLPATH_MARKER) is True
        assert is_toolpath_marker(TOOLPATH_MARKER * 2) is True
        assert is_toolpath_marker(" ") is False
        assert is_toolpath_marker("a" + TOOLPATH_MARKER) is False
        assert is_toolpath_marker("") is False

    def test_space_tag_is_untouched(self) -> None:
        """The new sibling does not disturb ``<space>``'s marker or shape."""
        spec = TAG_REGISTRY["space"]
        assert spec.slot_marker == SELF_CLOSING_MARKER
        assert spec.accepts_attributes is False
        styled = parse_markup("a<space:2>b")
        # ONE marker space; the renderer widens its gap to 2 space widths.
        assert styled.plain_text == "a b"
        assert styled.runs[1].style.dynamic_space == 2 * DEFAULT_SPACE_FRACTION
        assert styled.toolpath_refs == (None, None, None)

    def test_register_tag_validates_attribute_form(self) -> None:
        """An attribute tag must be self-closing, args-free and carry a serializer."""
        with pytest.raises(ValueError, match="self_closing=True"):
            register_tag("attrspan", lambda style, arg: style, accepts_attributes=True)
        with pytest.raises(ValueError, match="self_closing=True"):
            register_tag(
                "attrargs",
                lambda style, arg: style,
                accepts_args=True,
                args_optional=True,
                arg=lambda style: "",
                accepts_attributes=True,
            )
        with pytest.raises(ValueError, match="needs an arg serializer"):
            register_tag(
                "attrnoarg",
                lambda style, arg: style,
                self_closing=True,
                accepts_attributes=True,
            )


class TestParseAttributeForm:
    """The attribute list is the tag's only markup shape, and it is strict."""

    def test_bare_path_only(self) -> None:
        """The namesake attribute (``toolpath=...``) is the required path."""
        styled = parse_markup('<toolpath="art/logo.plt">')
        assert styled.has_markup is True
        assert styled.plain_text == TOOLPATH_MARKER
        assert styled.toolpath_refs == (slot("art/logo.plt").toolpath,)

    def test_unquoted_value(self) -> None:
        """A bare value is legal while it holds no space, quote, ``<`` or ``>``."""
        styled = parse_markup("<toolpath=logo.plt>")
        assert styled.toolpath_refs == (slot("logo.plt").toolpath,)

    def test_single_quoted_value(self) -> None:
        """Single quotes are a quoting form too."""
        styled = parse_markup("<toolpath='my logo.plt'>")
        assert styled.toolpath_refs == (slot("my logo.plt").toolpath,)

    def test_quoted_path_keeps_spaces(self) -> None:
        """A double-quoted path may contain spaces."""
        styled = parse_markup('<toolpath="art/my logo.plt" scale=0.5>')
        assert styled.toolpath_refs == (slot("art/my logo.plt", scale=0.5).toolpath,)

    def test_full_pose(self) -> None:
        """All four attributes parse into one frozen ref."""
        styled = parse_markup('<toolpath="logo.plt" scale=0.5 rotation=90 translate_y=-0.1>')
        (ref,) = styled.toolpath_refs
        assert ref == ToolpathRef(
            path="logo.plt", scale=0.5, rotation_degrees=90.0, translate_y=-0.1
        )

    def test_defaults_are_the_content_item_defaults(self) -> None:
        """Unwritten attributes take the pipeline's toolpath defaults."""
        (ref,) = parse_markup("<toolpath=logo.plt>").toolpath_refs
        assert (ref.scale, ref.rotation_degrees, ref.translate_y) == (1.0, 0.0, 0.0)

    def test_no_translate_x_field(self) -> None:
        """The ref has no ``translate_x``: the text cursor owns the slot's x."""
        assert not hasattr(ToolpathRef(path="a.plt"), "translate_x")
        assert not hasattr(Style(), "translate_x")

    def test_multiple_slots_on_one_line(self) -> None:
        """Two slots are two marker characters, each with its own ref."""
        styled = parse_markup("a<toolpath=x.plt>b<toolpath=y.plt scale=2>c")
        assert styled.plain_text == f"a{TOOLPATH_MARKER}b{TOOLPATH_MARKER}c"
        assert styled.toolpath_refs == (
            None,
            slot("x.plt").toolpath,
            None,
            slot("y.plt", scale=2.0).toolpath,
            None,
        )

    def test_custom_delimiters(self) -> None:
        """The attribute form honours the ``html_brackets`` delimiters."""
        styled = parse_markup("a{toolpath=x.plt}b", "{", "}")
        assert styled.plain_text == f"a{TOOLPATH_MARKER}b"

    def test_nests_inside_span_tags(self) -> None:
        """A slot inside a span rides the enclosing style (cutter/pen composition)."""
        styled = parse_markup('<b><i><toolpath="x.plt"></i></b>')
        (run,) = styled.runs
        assert run.text == TOOLPATH_MARKER
        assert run.style.bold is True
        assert run.style.italic is True
        assert run.style.toolpath == ToolpathRef(path="x.plt")

    def test_marker_counts_as_markup(self) -> None:
        """A line whose only markup is a slot routes through the markup render path."""
        assert parse_markup("<toolpath=x.plt>").has_markup is True


class TestLiteralFallbacks:
    """Anything that is not the attribute grammar engraves literally."""

    @pytest.mark.parametrize(
        "text",
        [
            "<toolpath>",  # the bare form: no path, no attributes
            "<toolpath:2>",  # attribute tags have no name:args form
            "<toolpath=>",  # a payload that is not a pair
            "<toolpath = 'x.plt'>",  # no whitespace allowed around '='
            "<toolpath=a b>",  # a bare value cannot hold a space
            "<toolpath=a, b>",  # ... and a comma is not a separator
            "</toolpath>",  # a self-closing tag has no close form
            "<TOOLPATH=x.plt>",  # tag names are case-sensitive
            "<toolpathx=x.plt>",  # an unregistered name
        ],
    )
    def test_literal_text(self, text: str) -> None:
        """A non-tag body is literal text and contributes no markup."""
        styled = parse_markup(text)
        assert styled.plain_text == text
        assert styled.has_markup is False
        assert TOOLPATH_MARKER not in styled.plain_text

    def test_missing_closing_delimiter_is_literal(self) -> None:
        """An unterminated tag is literal, like every other body."""
        styled = parse_markup('a<toolpath="x.plt" b')
        assert styled.plain_text == 'a<toolpath="x.plt" b'
        assert styled.has_markup is False

    def test_other_tags_never_take_attributes(self) -> None:
        """The attribute grammar is legal ONLY for a registered attribute tag."""
        for text in ('<b="x">', '<scale="2">', '<space="2">', '<tc="red">'):
            styled = parse_markup(text)
            assert styled.plain_text == text
            assert styled.has_markup is False


class TestPayloadValidation:
    """A well-formed list with a bad value is a hard error, not literal text."""

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ('<toolpath="a.plt" translate_x=1>', "unknown toolpath attribute"),
            ('<toolpath="a.plt" optimize=false>', "unknown toolpath attribute"),
            ('<toolpath="a.plt" Scale=2>', "unknown toolpath attribute"),
            ('<toolpath="a.plt" scale=abc>', "is not a number"),
            ('<toolpath="a.plt" scale=nan>', "is not a finite number"),
            ('<toolpath="a.plt" scale=inf>', "is not a finite number"),
            ('<toolpath="a.plt" scale=0>', "outside"),
            ('<toolpath="a.plt" scale=-1>', "outside"),
            (f'<toolpath="a.plt" scale={MAX_TOOLPATH_SCALE * 10}>', "outside"),
            ('<toolpath="a.plt" scale=0.5 scale=1>', "appears twice"),
            ('<toolpath="">', "needs a file path"),
            # A quoted value CAN hold spaces, so a whitespace-only path parses
            # as a pair -- and is rejected as a path, not as a malformed payload.
            ('<toolpath=" "> ', "needs a file path"),
            ('<toolpath=" " scale=0.5>', "needs a file path"),
            (
                f'<toolpath="a.plt" translate_y={TOOLPATH_TRANSLATE_LIMIT * 2}>',
                "exceeds",
            ),
        ],
    )
    def test_raises(self, text: str, message: str) -> None:
        """The error names the tag position and the offending payload."""
        with pytest.raises(MarkupError) as excinfo:
            parse_markup(text)
        assert message in str(excinfo.value)
        assert "at position 0" in str(excinfo.value)

    def test_boundary_values_accepted(self) -> None:
        """The documented range endpoints are accepted."""
        (ref,) = parse_markup(f'<toolpath="a.plt" scale={MIN_TOOLPATH_SCALE}>').toolpath_refs
        assert ref.scale == MIN_TOOLPATH_SCALE
        (ref,) = parse_markup(f'<toolpath="a.plt" scale={MAX_TOOLPATH_SCALE}>').toolpath_refs
        assert ref.scale == MAX_TOOLPATH_SCALE
        (ref,) = parse_markup(
            f'<toolpath="a.plt" translate_y={TOOLPATH_TRANSLATE_LIMIT}>'
        ).toolpath_refs
        assert ref.translate_y == TOOLPATH_TRANSLATE_LIMIT

    def test_position_in_a_longer_line(self) -> None:
        """The position in the message is the tag's, not the line's."""
        with pytest.raises(MarkupError) as excinfo:
            parse_markup('HELLO <toolpath="a.plt" scale=abc> WORLD')
        assert "at position 6" in str(excinfo.value)

    def test_number_spellings(self) -> None:
        """Integers, decimals, signs and exponents all parse."""
        (ref,) = parse_markup(
            "<toolpath=a.plt scale=2 rotation=-90 translate_y=1e-2>"
        ).toolpath_refs
        assert (ref.scale, ref.rotation_degrees, ref.translate_y) == (2.0, -90.0, 0.01)


class TestToolpathRefValueSemantics:
    """The ref is a frozen, hashable value (the ``SupSub`` contract)."""

    def test_frozen(self) -> None:
        """Assignment is rejected (the ref rides a frozen ``Style``)."""
        ref = ToolpathRef(path="a.plt")
        with pytest.raises(FrozenInstanceError):
            ref.scale = 2.0  # type: ignore[misc]

    def test_value_equality_and_hash(self) -> None:
        """Equal refs compare equal and hash equal (cache keys, digests)."""
        a = ToolpathRef(path="a.plt", scale=0.5)
        b = ToolpathRef(path="a.plt", scale=0.5)
        assert a == b
        assert hash(a) == hash(b)
        assert len({a, b}) == 1
        assert a != ToolpathRef(path="a.plt", scale=0.25)
        assert a != ToolpathRef(path="b.plt", scale=0.5)
        assert a != "a.plt"

    def test_style_value_equality(self) -> None:
        """Two slot styles built apart are equal (the serializer's stack test)."""
        assert slot("a.plt", scale=0.5) == slot("a.plt", scale=0.5)
        assert slot("a.plt", scale=0.5) != slot("a.plt", scale=0.25)

    def test_apply_is_idempotent(self) -> None:
        """Nesting slots is the identity: one marker, one slot."""
        spec = TAG_REGISTRY[TOOLPATH_TAG]
        once = spec.apply(PLAIN, 'toolpath="a.plt" scale=0.5')
        twice = spec.apply(once, 'toolpath="a.plt" scale=0.5')
        assert once == twice

    def test_apply_is_last_write_wins(self) -> None:
        """A nested slot replaces the outer one (no compounding)."""
        spec = TAG_REGISTRY[TOOLPATH_TAG]
        style = spec.apply(PLAIN, 'toolpath="a.plt"')
        assert spec.apply(style, 'toolpath="b.plt"').toolpath == ToolpathRef(path="b.plt")

    def test_from_arg_canonical_only(self) -> None:
        """The canonical payload round-trips; malformed payloads raise."""
        ref = ToolpathRef(path="a.plt", scale=0.5, rotation_degrees=90.0, translate_y=0.1)
        assert ToolpathRef.from_arg(ref.to_arg()) == ref
        with pytest.raises(MarkupError, match="malformed toolpath attributes"):
            ToolpathRef.from_arg("a.plt scale 2")
        with pytest.raises(MarkupError, match="malformed toolpath attributes"):
            ToolpathRef.from_arg("")


class TestCanonicalSerialization:
    """The canonical payload is deterministic, minimal and round-trips."""

    def test_defaults_are_not_spelled(self) -> None:
        """An all-defaults ref never writes numbers the author never wrote."""
        assert ToolpathRef(path="a.plt").to_arg() == 'toolpath="a.plt"'

    def test_key_order_and_numbers(self) -> None:
        """Fixed key order (path, scale, rotation, translate_y) and ``repr`` floats."""
        ref = ToolpathRef(path="a.plt", scale=0.5, rotation_degrees=90.0, translate_y=-0.1)
        assert ref.to_arg() == 'toolpath="a.plt" scale=0.5 rotation=90.0 translate_y=-0.1'

    def test_path_always_quoted(self) -> None:
        """The path always quotes: an unquoted path is ambiguous mid-payload."""
        assert 'toolpath="my logo.plt"' in ToolpathRef(path="my logo.plt").to_arg()

    def test_digest_stability(self) -> None:
        """Equal refs serialize byte-identically; parse -> serialize is a fixed point."""
        text = '<toolpath="a.plt" rotation=90>'
        first = serialize_runs(parse_markup(text).runs)
        second = serialize_runs(parse_markup(first).runs)
        assert first == second == '<toolpath="a.plt" rotation=90.0>'


class TestSerializeRoundTrip:
    """The raw text re-parses to the same plain text, slots and styles."""

    @pytest.mark.parametrize(
        "text",
        [
            "<toolpath=x.plt>",
            'a<toolpath="art/my logo.plt" scale=0.5>b',
            "a<toolpath=x.plt>b<toolpath=y.plt scale=2>c",
            "<b><toolpath=x.plt></b>",
            "<i>a<toolpath=rot.plt rotation=90 translate_y=0.1>b</i>",
            '<scale:2>x<toolpath="a.plt">y</scale>',
            '<tc:red>x<toolpath="a.plt" scale=0.25></tc>',
        ],
    )
    def test_round_trip(self, text: str) -> None:
        """Slot position, pose and enclosing style all survive."""
        styled = parse_markup(text)
        remade = parse_markup(serialize_runs(styled.runs))
        assert remade.plain_text == styled.plain_text
        assert remade.toolpath_refs == styled.toolpath_refs
        assert [run.style for run in remade.runs] == [run.style for run in styled.runs]

    def test_space_size_argument_is_a_pre_existing_quirk(self) -> None:
        """A self-closing tag's ``:args`` is NOT re-emitted (``<space:2>`` -> ``<space>``).

        This is ``<space>``'s long-pinned serialization behaviour, not a
        ``<toolpath>`` regression: an attribute-form tag carries its whole pose
        in the payload, so a slot round-trips exactly while a space marker's
        size collapses to the default. Recorded here so the round-trip tests
        below do not re-discover it.
        """
        text = "a<space:2>b"
        first = parse_markup(text)
        serialized = serialize_runs(first.runs)
        assert serialized == "a<space>b"
        assert parse_markup(serialized).plain_text == first.plain_text

    def test_slot_text_is_not_duplicated(self) -> None:
        """The serializer emits the tag and drops the slot char (the parser re-adds it)."""
        assert serialize_runs(parse_markup("x<toolpath=a.plt>y").runs) == ('x<toolpath="a.plt">y')

    def test_words_keep_the_slot(self) -> None:
        """The word partition keeps a glued slot inside its word."""
        styled = parse_markup('A<toolpath="x.plt"> B')
        words = split_styled_words(styled)
        assert [word.text for word in words] == [f"A{TOOLPATH_MARKER}", "B"]
        assert words[0].pieces[0].style.toolpath is None
        assert words[0].pieces[1].style.toolpath == ToolpathRef(path="x.plt")
        # The slot is glued to its word: it is not a soft break point, so a
        # reflow can never split the path away from the text it sits in.
        assert [piece.text for piece in words[0].pieces] == ["A", TOOLPATH_MARKER]


class TestToolpathResolver:
    """The injected resolver canonicalizes the path at parse time."""

    def test_resolver_canonicalizes_path(self) -> None:
        """The stack carries the canonical path; the pose is untouched."""
        styled = parse_markup(
            '<toolpath="logo.plt" scale=0.5>',
            toolpath_resolver=lambda raw: f"/jobs/{raw}",
        )
        (ref,) = styled.toolpath_refs
        assert ref == ToolpathRef(path="/jobs/logo.plt", scale=0.5)

    def test_resolver_runs_once_per_tag(self) -> None:
        """One call per tag (the stack replays the canonical value for free)."""
        calls: list[str] = []

        def resolve(raw: str) -> str:
            calls.append(raw)
            return f"/abs/{raw}"

        parse_markup('<i><toolpath="a.plt"></i><toolpath="b.plt">', toolpath_resolver=resolve)
        assert calls == ["a.plt", "b.plt"]

    def test_missing_file_fails_loud(self) -> None:
        """A resolver's ValueError becomes a MarkupError naming the position."""

        def resolve(raw: str) -> str:
            raise ValueError(f"no such toolpath: {raw}")

        with pytest.raises(MarkupError) as excinfo:
            parse_markup('<b>a<toolpath="gone.plt"></b>', toolpath_resolver=resolve)
        assert "no such toolpath: gone.plt" in str(excinfo.value)
        assert "at position 4" in str(excinfo.value)

    def test_canonical_path_is_idempotent(self) -> None:
        """Re-resolving a canonical path is the identity (the reflow contract)."""
        first = parse_markup("<toolpath=a.plt>", toolpath_resolver=lambda raw: f"/abs/{raw}")
        text = serialize_runs(first.runs)
        second = parse_markup(
            text, toolpath_resolver=lambda raw: raw if raw.startswith("/") else f"/abs/{raw}"
        )
        assert second.toolpath_refs == first.toolpath_refs
        assert serialize_runs(second.runs) == text

    def test_no_resolver_keeps_the_authored_path(self) -> None:
        """Direct API / digest / reflow callers never touch the file system."""
        (ref,) = parse_markup("<toolpath=../art/a.plt>").toolpath_refs
        assert ref.path == "../art/a.plt"
