"""Inline HTML-like markup parsing for label text lines.

This module is the **framework** for the inline markup syntax described in
``plt_optimizer/generate/markup/AGENTS.md`` ("Inline Markup & Italic"). It
splits a text line's raw ``text`` into :class:`Run` s of (plain text,
:class:`Style`), so each run can be rendered with its own typographic
transform (the first markup being ``<i>...</i>``, italicization).

Design guarantees (mirroring ``descender_adjust.py``):

* **Pure Python** -- matplotlib-free, numpy-free, Python 3.8 compatible
  (Windows 7 import guarantee). No pipeline imports at all.
* **Configurable delimiters** -- the bracket pair comes from the cascading
  ``html_brackets`` field: an even-length string whose first half is the left
  delimiter and second half the right delimiter (default ``"<>"`` -> ``<``
  and ``>``). Multi-character pairs such as ``"«»"`` or ``"<<>>"`` are legal.
* **Literal-first scanning** -- the leftmost left delimiter is scanned; the
  enclosed body is a tag *only* when it matches ``[A-Za-z]+`` (open, with the
  reserved ``name:args`` form) or ``/[A-Za-z]+`` (close) and names a
  registered tag. Everything else -- a lone ``<`` in ``3 < 5``, a chevron, an
  unregistered ``<xyz>`` -- is literal text. The forward slash is special
  *only* inside the delimiters (``</i>``), never elsewhere.
* **Crossing spans** -- a close tag closes the most recent open tag with
  that name, which need not be the innermost one: ``<s>Always <sc>vacuum
  </s> charging line</sc>`` is legal and engraves the per-character
  *intersection* of the spans (HTML-style) -- ``Always `` struck, ``vacuum``
  struck + small caps, `` charging line`` small caps. The close removes its
  opener from the stack and rebuilds the active style by replaying the
  remaining open tags (each tag's ``apply`` is idempotent, so a crossing
  close restores the surrounding spans exactly).
* **Hard errors on broken markup** -- a close tag whose name was never
  opened, a close tag with no open tag at all, or an open tag never closed
  raises :class:`MarkupError` (a ``ValueError`` subclass) so the job aborts
  loudly, consistent with the repo's fail-loud philosophy (unknown font,
  missing glyph).

Tag registry
------------
Markup types are registered in :data:`TAG_REGISTRY` as :class:`TagSpec`
entries (name + an ``apply(style, arg)`` mapping + an ``accepts_args`` flag
for the ``name:args`` syntax, e.g. ``<scale:0.5>``). The ``<f:font name>``
font tag is the one tag whose argument needs pipeline knowledge (the font
catalog): :func:`parse_markup` accepts an injected ``font_resolver``
(raw name -> canonical name, ``ValueError`` for unknown) that canonicalizes
``Style.font`` at open time and on every crossing-close replay, so this
module stays free of pipeline imports (Windows 7 / Python 3.8 guarantee). A tag that accepts args
validates its argument inside ``apply`` (raising :class:`MarkupError` for a
bad value) and supplies an ``arg(style)`` serializer so
:func:`serialize_runs` re-emits the value (the line-content reflow
round-trips raw text through the serializer, so an arg-unaware serializer
would silently drop it). An ``args_optional`` tag (``<sup>``, ``<sub>``)
makes the ``name:args`` argument optional: the bare ``<name>`` IS markup
(``apply`` receives ``""`` and derives its value) and the canonical
serializer returns ``""`` for the bare form so serialization stays
round-trip exact. Adding a markup type (``<b>``, ``<u>``, ...) is a
one-line registry entry plus the render-side handling of the new
:class:`Style` field; the parser, cascade, and serialization need no change.

The shipped tags are ``<i> <u> <b> <scale:N> <sup> <sub> <s> <sc> <f:name>``,
``<c:D>`` (the explicit cutter diameter in inches for the wrapped segment),
``<oc>`` (the original cutter: the wrapped segment keeps the line's own
tool, immune to markup-induced cutter changes), ``<vc>`` (vertical
centering: the wrapped segment's glyphs are raised or lowered so each glyph's
ink is centred between the baseline and the capline), ``<tc:color>`` (the
stroke-color layer of the wrapped segment -- the inline form of the
``text_color`` field; the name is canonicalized by the ``color_resolver``
injected into :func:`parse_markup`) and ``<cb:D>`` (the kerf buffer in inches
for the wrapped segment -- overrides the line's cascaded ``cutter_buffer_text``
per character; ``0.0`` explicitly zeroes the buffer for the span).

Self-closing tags
-----------------
One tag -- ``<space>`` (the inline dynamic-space marker) -- is
:attr:`TagSpec.self_closing`: it has NO content and NO close form, so a bare
``<space>`` IS the complete markup. It takes an OPTIONAL argument, the gap's
minimum width as a fraction of one normal space (``<space:2>`` = at least two
spaces; ``<space>`` = ``<space:1.0>``), which makes it the ``<sup>``
``args_optional`` shape in the self-closing form. A self-closing tag never goes
on the open-tag stack (nothing closes it, so the unclosed-tag check and the
crossing-close replay are untouched) and takes no span argument. It serializes
as ``<name>``/``<name:arg>`` immediately before its own text, one copy per
marker character, and its text is the single **space** character the tag marks
-- so :func:`serialize_runs` suppresses it (``hello<space>world``,
never ``hello<space> world``). ``</space>`` is therefore LITERAL text, exactly
like an unregistered close.

Manual kerning
--------------
The cascading ``kern_pos_string`` / ``kern_neg_string`` fields add
**marker strings** (not tags -- there is no open/close form): every
occurrence of the positive marker in the raw text is stripped and replaced
by a forward cursor shift, every occurrence of the negative marker by a
backward one (the width is the cascading ``kern_width_fraction`` of the cap
height, applied by the pipeline). ``parse_markup`` accepts the two strings
and performs the stripping after the tag scan, so a marker only matches in
**literal** text -- ``<->`` is a legal marker (the body ``-`` is not a
registered tag, so it survives the scan as literal), while ``<s>`` is not
(the strikethrough tag consumes it first; the schema validator rejects a
marker that *is* markup). The count attaches to the character the marker
precedes (:attr:`Style.kern`, a signed int so adjacent markers accumulate),
which keeps ``plain_text`` marker-free and every per-character array
aligned with it. A trailing marker (after the last character) has no
following character and is dropped; a leading marker shifts the line's
first glyph (the line's ink box normalizes the whole-line translate).
:func:`serialize_runs` re-emits the markers before the flagged run's text,
so the line-content reflow round-trips them through the raw text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Optional, Pattern, Sequence, Tuple

# The math-expression evaluator is a stdlib-only leaf of core/ (it imports no
# pipeline module and no third-party package), so importing it leaves this
# package's Windows 7 / Python 3.8 import-safe, pipeline-free contract intact
# -- the same reason the font catalog stays injected via ``font_resolver``.
from plt_optimizer.core.expression import ExpressionError, evaluate_expression

__all__ = [
    "MAX_BUFFER_ARG",
    "MAX_SPACE_ARG",
    "MAX_CUTTER_ARG",
    "MAX_SCALE_ARG",
    "MAX_SHIFT_ARG",
    "MAX_TOOLPATH_SCALE",
    "MIN_BUFFER_ARG",
    "MIN_SPACE_ARG",
    "MIN_CUTTER_ARG",
    "MIN_SCALE_ARG",
    "MIN_SHIFT_ARG",
    "MIN_TOOLPATH_SCALE",
    "MarkupError",
    "PLAIN",
    "Piece",
    "Run",
    "SELF_CLOSING_MARKER",
    "DEFAULT_SPACE_FRACTION",
    "SUB_DIRECTION",
    "SUP_DIRECTION",
    "StyledText",
    "StyledWord",
    "Style",
    "SupSub",
    "TAG_REGISTRY",
    "TagSpec",
    "TOOLPATH_MARKER",
    "describe_marker_text",
    "TOOLPATH_TAG",
    "TOOLPATH_TRANSLATE_LIMIT",
    "ToolpathRef",
    "UNSET_SCALE",
    "UNSET_SPACE_FRACTION",
    "dynamic_space_fraction",
    "parse_markup",
    "register_tag",
    "serialize_runs",
    "serialize_word",
    "split_brackets",
    "split_styled_words",
    "split_styled_words_with_separators",
    "style_boundaries",
]


#: The sentinel of :attr:`Style.dynamic_space` when a run carries NO space
#: marker. NEGATIVE on purpose: ``<space:0>`` is a legal marker whose minimum is
#: ``0.0``, so no non-negative value can double as "unmarked" -- every
#: marker-preserving pipeline test reads :func:`dynamic_space_fraction` (which
#: maps this sentinel to ``None``) or :attr:`Style.has_dynamic_space`. Defined
#: ABOVE :class:`Style` because it IS the field's dataclass default: a ``0.0``
#: default would make every unmarked style look like a ``<space:0>`` marker.
UNSET_SPACE_FRACTION: float = -1.0


class MarkupError(ValueError):
    """Raised when inline markup is malformed (mismatched/unclosed tag).

    Subclass of :class:`ValueError` so the CLI surfaces the abort as a
    non-zero exit, like the other spec-level validation errors.
    """


@dataclass(frozen=True)
class SupSub:
    """The ``<sup>``/``<sub>`` baseline shift active on a markup run.

    Frozen (hashable, value-equal) so :func:`serialize_runs` can recover the
    tag stack from styles like every other :class:`Style` field.

    Attributes:
        direction: ``+1`` (:data:`SUP_DIRECTION`) for a superscript run,
            ``-1`` (:data:`SUB_DIRECTION`) for a subscript run. The tag name
            fixes the direction, so the two tags are mutually exclusive
            (each ``is_active`` reads its own sign) and nesting one inside
            the other composes like the other value tags.
        shift: The explicit baseline shift in cap-height units (``0`` = the
            current baseline, ``1`` = the capline, ``-1`` = one cap height
            below), from the tag's optional argument (``<sup:0.3>``).
            ``None`` marks the bare ``<sup>``/``<sub>`` form: the pipeline
            derives the shift from the cascading
            ``supersubscript_downscale`` ``d``, centering the shrunken
            glyph on the line it belongs to (superscript ``1 - d / 2``,
            subscript ``-d / 2``), so the downscaled glyph's centre lands
            exactly on the capline (sup) / baseline (sub).
    """

    direction: int
    shift: Optional[float] = None

    def __eq__(self, other: object) -> bool:
        """Value equality (the default dataclass comparison compares identity).

        Args:
            other: The object to compare with.

        Returns:
            True for the same ``direction`` and ``shift``; ``NotImplemented``
            for a non-:class:`SupSub` so Python falls back to the normal rules.
        """

        if not isinstance(other, SupSub):
            return NotImplemented
        return self.direction == other.direction and self.shift == other.shift

    def __hash__(self) -> int:
        """Hash consistent with :meth:`__eq__`."""

        return hash((self.direction, self.shift))


#: The imported-toolpath tag name (``<toolpath="file.plt">``); :func:`parse_markup`
#: canonicalizes its path through the injected ``toolpath_resolver``.
TOOLPATH_TAG: str = "toolpath"

#: Lower bound of the ``scale`` attribute (matches the schema's
#: ``toolpath_scale`` floor -- a zero/negative import engraves nothing).
MIN_TOOLPATH_SCALE: float = 0.01

#: Upper bound of the ``scale`` attribute. Generous: 100x a logo is a
#: legitimate full-plate graphic; this only catches a typo'd exponent.
MAX_TOOLPATH_SCALE: float = 100.0

#: Absolute ceiling of the ``translate_y`` attribute in inches. Generous --
#: every real label is smaller -- and only catches a typo; the physical gate
#: is the fit check the pipeline runs against the label's margin box.
TOOLPATH_TRANSLATE_LIMIT: float = 100.0

#: The unit the ``scale``/``rotation``/``translate_y`` values are written in.
#: Documented here because the tag's numbers are ABSOLUTE device measurements
#: (1016 plotter units per inch -- :mod:`plt_optimizer.core.units`), NOT
#: text-height-relative like ``<scale:N>``: an imported drawing keeps the size
#: it was authored at, exactly like a ``toolpath`` content item's ``scale``.

#: The attribute names of the toolpath tag, in the order the canonical
#: serializer emits them (the path first, then the pose in reading order).
#: ``translate_x`` is deliberately ABSENT: an inline slot's horizontal position
#: is owned by the text cursor (where the tag sits in the line), so an authored
#: x offset is a contradiction, not a knob. ``optimize`` is absent too -- an
#: inline slot always takes the stroke-routing pre-pass, like every content
#: item that does not opt out.
_TOOLPATH_ATTRS: Tuple[str, ...] = (TOOLPATH_TAG, "scale", "rotation", "translate_y")

#: Defaults of the toolpath tag's optional attributes. Local literals that
#: mirror ``DEFAULT_TOOLPATH_SCALE`` / ``DEFAULT_TOOLPATH_ROTATION`` /
#: ``DEFAULT_TOOLPATH_TRANSLATE`` in
#: :mod:`plt_optimizer.generate.toolpath` -- this package imports no pipeline
#: module (the Windows 7 / Python 3.8 import-safe contract), so the
#: correspondence is documented, not imported, and pinned by
#: ``tests/test_markup_toolpath.py``.
_TOOLPATH_DEFAULT_SCALE: float = 1.0
_TOOLPATH_DEFAULT_ROTATION: float = 0.0
_TOOLPATH_DEFAULT_TRANSLATE_Y: float = 0.0


def _format_toolpath_number(value: float) -> str:
    """Return the canonical spelling of a toolpath tag number.

    ``repr`` of a float round-trips and is deterministic for a given value, so
    the canonical tag text a :class:`ToolpathRef` serializes to is stable --
    what the resolution digest and the reflow round-trip both need.

    Args:
        value: The number to spell.

    Returns:
        The canonical string (``1.0``, ``0.5``, ``-0.25``).
    """

    return repr(float(value))


def _parse_toolpath_number(raw: str, attribute: str) -> float:
    """Parse one numeric toolpath attribute.

    Args:
        raw: The attribute value as written (quotes already stripped).
        attribute: The attribute name, for the error message.

    Returns:
        The parsed number.

    Raises:
        MarkupError: If the value is not a finite decimal number.
    """

    try:
        value = float(raw)
    except ValueError:
        raise MarkupError(f"toolpath {attribute}={raw!r} is not a number") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise MarkupError(f"toolpath {attribute}={raw!r} is not a finite number")
    return value


@dataclass(frozen=True)
class ToolpathRef:
    """One imported PLT toolpath referenced by the inline ``<toolpath>`` tag.

    Frozen and hashable (the ``SupSub`` contract) so :func:`serialize_runs`
    recovers the tag from a style and a resolved line carrying refs stays a
    render-cache key.

    The geometry itself is NOT carried here: this package imports no pipeline
    module, so the ref is pure data and
    :func:`plt_optimizer.generate.toolpath.load_toolpath_geometry` reads it
    (path + ``scale`` + ``rotation``) at resolution time. The ``path`` rides
    the parser's open-tag stack exactly like a canonical ``<f:...>`` font name
    -- canonicalized ONCE by the injected ``toolpath_resolver``, so every
    close-replay reuses the resolved value and the canonical serializer re-
    emits it for the line-content reflow.

    Attributes:
        path: The toolpath file, as resolved (an absolute path when a
            ``toolpath_resolver`` was injected; the authored string otherwise).
        scale: Uniform multiplier of the file's natural size, in ABSOLUTE
            device inches (1016 units/inch) -- not text-height relative.
        rotation_degrees: Degrees, clockwise positive as viewed, about the
            geometry's bounding-box center (a 90-degree rotation of a wide
            logo is a tall item).
        translate_y: Vertical offset in inches, ``+`` = DOWN on the engraved
            label, applied to the block whose bottom edge sits on the text
            baseline. There is no ``translate_x``: an inline slot's horizontal
            position is the text cursor's business, not the tag's.
    """

    path: str
    scale: float = _TOOLPATH_DEFAULT_SCALE
    rotation_degrees: float = _TOOLPATH_DEFAULT_ROTATION
    translate_y: float = _TOOLPATH_DEFAULT_TRANSLATE_Y

    @staticmethod
    def from_arg(arg: str) -> ToolpathRef:
        """Parse the tag's canonical attribute payload.

        Args:
            arg: ``path[ scale=N][ rotation=N][ translate_y=N]`` -- the bare
                first token is the path (the tag's namesake attribute), the
                rest are ``key=value`` pairs. A quoted value may contain
                spaces; an unquoted value may not.

        Returns:
            The parsed reference (defaults filled in).

        Raises:
            MarkupError: If the path is missing, a key repeats, a key is
                unknown (``translate_x`` among them -- by design), or a number
                is malformed or out of range.
        """

        payload = arg.strip()
        if not _ATTR_LIST_RE.fullmatch(payload):
            raise MarkupError(f"malformed toolpath attributes {arg!r}")
        matches = list(_TOOLPATH_ATTR_RE.finditer(payload))
        values: Dict[str, str] = {}
        path = ""
        for match in matches:
            key = match.group("key")
            value = match.group("dq")
            if value is None:
                value = match.group("sq")
            if value is None:
                value = match.group("bare") or ""
            if key in values:
                raise MarkupError(f"toolpath attribute {key!r} appears twice")
            values[key] = value
        for key in sorted(values):
            if key not in _TOOLPATH_ATTRS:
                supported = ", ".join(_TOOLPATH_ATTRS)
                raise MarkupError(
                    f"unknown toolpath attribute {key!r} "
                    f"(supported: {supported}; values: {values[key]!r})"
                )
        path = values.get(TOOLPATH_TAG, "")
        if not path.strip():
            # A whitespace-only path is a typo, not a file name (a quoted value
            # CAN hold spaces, so ``not path`` alone would accept ``" "``).
            raise MarkupError(f"toolpath tag needs a file path ({TOOLPATH_TAG}=...)")
        scale = _TOOLPATH_DEFAULT_SCALE
        if "scale" in values:
            scale = _parse_toolpath_number(values["scale"], "scale")
            if not MIN_TOOLPATH_SCALE <= scale <= MAX_TOOLPATH_SCALE:
                raise MarkupError(
                    f"toolpath scale {scale!r} outside [{MIN_TOOLPATH_SCALE}, {MAX_TOOLPATH_SCALE}]"
                )
        rotation = _TOOLPATH_DEFAULT_ROTATION
        if "rotation" in values:
            rotation = _parse_toolpath_number(values["rotation"], "rotation")
        translate_y = _TOOLPATH_DEFAULT_TRANSLATE_Y
        if "translate_y" in values:
            translate_y = _parse_toolpath_number(values["translate_y"], "translate_y")
            if abs(translate_y) > TOOLPATH_TRANSLATE_LIMIT:
                raise MarkupError(
                    f"toolpath translate_y {translate_y!r} exceeds {TOOLPATH_TRANSLATE_LIMIT}in"
                )
        return ToolpathRef(
            path=path, scale=scale, rotation_degrees=rotation, translate_y=translate_y
        )

    def to_arg(self) -> str:
        """Return the canonical attribute payload (deterministic, digest-stable).

        The path always emits first, unquoted when it needs no quoting; the
        optional attributes emit ONLY when they differ from their default, so
        ``<toolpath="art/logo.plt">`` round-trips to itself and an
        all-defaults ref never spells numbers the author never wrote.

        Returns:
            The canonical payload string.
        """

        # The path ALWAYS quotes: an unquoted value cannot survive a canonical
        # round-trip once a later attribute follows it (``toolpath=a.plt scale=2``
        # is unambiguous, ``toolpath=my logo.plt scale=2`` is not), and a stable
        # spelling is what the resolution digest pins.
        parts = [f'{TOOLPATH_TAG}="{self.path}"']
        if self.scale != _TOOLPATH_DEFAULT_SCALE:
            parts.append(f"scale={_format_toolpath_number(self.scale)}")
        if self.rotation_degrees != _TOOLPATH_DEFAULT_ROTATION:
            parts.append(f"rotation={_format_toolpath_number(self.rotation_degrees)}")
        if self.translate_y != _TOOLPATH_DEFAULT_TRANSLATE_Y:
            parts.append(f"translate_y={_format_toolpath_number(self.translate_y)}")
        return " ".join(parts)


@dataclass(frozen=True)
class Style:
    """Immutable typographic style carried by a markup run.

    Attributes:
        italic: True when the run is wrapped in a registered italic tag
            (``<i>`` with the default brackets). Renderers shear PLT glyphs
            (or use a native TTF italic) for italic runs.
        underline: True when the run is wrapped in a registered underline tag
            (``<u>`` with the default brackets). Renderers draw a centerline
            underline (the line's own cutter) spanning each maximal
            underlined run's ink width, gap-cut around glyphs whose ink
            descends into the underline's clearance.
        bold: True when the run is wrapped in a registered bold tag (``<b>``
            with the default brackets). The run's glyphs engrave with the
            line's thicker **bold cutter** (the next size up in the
            inventory, or the multi-stroke boldness ladder at the boosted
            factor), scaled uniformly about the baseline so the engraved
            stroke width stays inside the glyph.
        scale: The ``<scale:N>`` factor active on the run (``1.0`` = the
            identity when the run carries no scale tag). The run's glyphs
            engrave an engraved silhouette exactly ``scale`` times the plain
            run's with the same cutter (the centerline contract: the glyph
            geometry scales by ``(scale * nominal - cutter) /
            (nominal - cutter)`` uniformly about the baseline, so ``AA``
            arcs stay native).
        sup_sub: The ``<sup>``/``<sub>`` baseline shift active on the run
            (``None`` = unmarked). The run's glyphs engrave shifted
            vertically by :attr:`SupSub.shift` cap-height units (the bare
            tag derives the shift -- and a uniform downscale by the
            cascading ``supersubscript_downscale`` -- in the pipeline),
            composed multiplicatively with :attr:`scale`.
        strikethrough: True when the run is wrapped in a registered
            strikethrough tag (``<s>`` with the default brackets). Renderers
            draw ONE continuous centerline stroke (the run's own cutter)
            spanning each maximal struck run's ink width at the line's
            strikethrough height -- **no** gap cuts, so a descender punches
            through the stroke instead of breaking it (the underline's
            minimal-break model deliberately does not apply here).
        small_caps: True when the run is wrapped in a registered small-caps
            tag (``<sc>`` with the default brackets). The run's ASCII
            lowercase ``a-z`` engrave as the base font's **uppercase** glyph
            uniformly shrunk to ``sc_scale`` of the cap height, top-down (the
            glyph's own bottom stays in place) -- the exact transform the
            ``<base> SC`` font variant applies to the whole line, selected
            per character. Caseless characters (uppercase, digits,
            punctuation, derived symbols) engrave verbatim at full size, the
            character map stays 1:1, and the nominal/toolpath ``text_height``
            is untouched (no cutter change). Inert on a line whose font is
            already a small-caps variant (the run is *already* in small caps,
            so the tag has no additional effect) and on a symbol font
            (the catalog's ``symbol_font`` flag), which has no lowercase to shrink.
        font: The ``<f:font name>`` font selection active on the run
            (``None`` = the line's own cascaded ``font``). The run's
            characters engrave with the named font -- the same names the
            ``font`` field accepts (PLT catalog key, TTF basename, or a
            ``<base> SC`` variant; case-insensitive, canonicalized by the
            ``font_resolver`` injected into :func:`parse_markup`) -- at the
            line's ``text_height`` and with the cutter that font's own
            ladder gives that height (the ``<scale:N>`` contract). The tag
            argument regex is ``\\S*`` (no whitespace), so ``+`` is the
            canonical space in a multi-word name (``<f:Foo+Bar>``); ``_``
            stays literal. PLT and TTF families mix freely inside one line.
        cutter: The ``<c:0.06>`` explicit cutter diameter (inches) active
            on the run (``None`` = the line's own cascaded cutter). The
            wrapped characters engrave with THIS tool, overriding every
            other cutter setting for the segment (the line's own tool, the
            ``<b>`` bold rung, the ``<scale:N>`` height ladder). The
            argument is in inches (like every other cutter value in the
            repo) and must be positive; the pipeline snaps it to the shop
            inventory and validates it against the line's text height.
        original_cutter: True when the run is wrapped in a registered
            original-cutter tag (``<oc>`` with the default brackets). The
            wrapped characters engrave with the **line's own plain cutter**
            -- the tool unmarked text on the line gets -- and are therefore
            immune to every *markup-induced* cutter change: the
            ``<scale:N>`` height ladder, the ``<b>`` bold rung, the bare
            ``<sup>``/``<sub>`` downscale ladder and the ``<f:...>`` run
            ladder all leave the segment on the line's tool. The line's own
            cutter may still move on its own (the compression-driven
            downsize), and the pinned segment follows it. An explicit
            ``<c:D>`` tool still wins over this tag (an explicit tool is a
            human decision, never overridden automatically).
        v_center: True when the run is wrapped in a registered vertical-
            centering tag (``<vc>`` with the default brackets). The wrapped
            characters engrave **raised or lowered** so each glyph's own ink
            is vertically centred between the line's baseline and capline
            (the cap-band midline ``toolpath_text_height / 2`` above the
            baseline) -- a pure vertical translate riding the renderers'
            ``baseline_shifts`` array (the ``<sup>``/``<sub>`` plumbing),
            composed with the existing shift and the engraved-baseline
            raise. The pipeline also auto-applies the same centering to
            every character of the cascading ``v_center_chars`` set (the
            hyphen, colon, en/em dash, ``=`` ...), so the tag is the manual
            override for any other character. Applying it to an already
            centred run is the identity (a flag tag).
        kern: The signed **manual-kern marker count** attached to the run's
            first character (``0`` = unmarked). One ``kern_pos_string``
            occurrence adds ``+1``, one ``kern_neg_string`` adds ``-1``, and
            adjacent markers accumulate (``<+><+>`` = ``+2``). The marker
            strings never engrave -- ``parse_markup`` strips them from the
            raw text and attaches the count here, so the pipeline converts
            it into a cursor shift of ``kern * kern_width_fraction * cap
            height`` inches before the run's first glyph. The count rides
            the style (never a stored positional array), so a pre-pass that
            rewrites the line's text (``with_markup``, the line-content
            reflow) keeps every marker on its own character.
        text_color: The ``<tc:color>`` stroke-color layer active on the run
            (``None`` = the line's own cascaded ``text_color``). The run's
            characters engrave on the named color's toolpath layer -- the
            same names the ``text_color`` field accepts (full name or
            1-letter abbreviation, case-insensitive, canonicalized to the
            full name by the ``color_resolver`` injected into
            :func:`parse_markup`) -- splitting otherwise-identical text into
            a separate HPGL ``SP`` layer and per-cutter PLT file (the depth
            changes between runs on 3-layer stock). A pure layer tag: no
            geometry, cutter, or height change.
        dynamic_space: The ``<space:X>`` **minimum gap width**, expressed as a
            fraction of one normal space advance (``UNSET_SPACE_FRACTION`` =
            the identity when the run carries no space marker). A run with a
            marker value is a ``<space>`` marker: its characters are ORDINARY
            SPACE characters -- they engrave nothing -- and the pipeline widens
            the gap each marker sits in. The gap never shrinks below ``X`` space
            widths (``<space>`` = ``<space:1.0>``, one normal space; ``<space:
            0.5>`` half a space; ``<space:2>`` double), and on top of that
            minimum it absorbs every inch of horizontal slack its own alignment
            box leaves (``box width - natural text width``), so the words left
            of the marker ride the left margin and the words right of it ride
            the right margin. Several markers split one line's slack evenly. The
            expansion is a pure X translate of the glyph groups around each
            marker: a geometry transform only (the italic/``<scale:N>``
            contract), so it moves no cutter, pen layer, ``text_height``, or
            file name, and it is inert on a line with no box to fill (a
            plain-text line, a non-``dynamic`` h_align, a budget of zero). When
            the box cannot even pay the markers' minima, the minima win over the
            text (the line compresses exactly as an over-long line does today).
            The storage type is ``float`` and the sentinel is NEGATIVE, never
            ``0.0``: ``<space:0>`` is a legal marker with a zero minimum, and a
            ``0.0``-means-unmarked convention would erase its identity (the
            reflow would re-emit a plain space and the 1:1 character/glyph-group
            mapping would silently change the engraved line). Read the flag with
            :attr:`has_dynamic_space` and the width with
            :func:`dynamic_space_fraction`, not by comparing to ``0.0``.
        toolpath: The imported-toolpath reference carried by a ``<toolpath>``
            marker character (``None`` on every other run). Like
            :attr:`dynamic_space` this is a MARKER field, not a span: the tag is
            self-closing, so it scopes nothing -- the single character the
            parser emits in its place IS the slot, and the pipeline loads the
            geometry, kerns it as a wide glyph at the text cursor and draws it
            with its bottom edge on the baseline (shifted by
            :attr:`ToolpathRef.translate_y`). It composes with every span tag
            (a slot inside ``<b>``/``<tc:red>`` joins that run's cutter and pen
            layer), and nesting one slot inside another is the identity -- one
            marker, one slot.
    """

    italic: bool = False
    underline: bool = False
    bold: bool = False
    scale: float = 1.0
    sup_sub: Optional[SupSub] = None
    strikethrough: bool = False
    small_caps: bool = False
    font: Optional[str] = None
    cutter: Optional[float] = None
    original_cutter: bool = False
    v_center: bool = False
    kern: int = 0
    text_color: Optional[str] = None
    cutter_buffer: Optional[float] = None
    dynamic_space: float = UNSET_SPACE_FRACTION
    toolpath: Optional[ToolpathRef] = None

    @property
    def has_dynamic_space(self) -> bool:
        """True when this style is a ``<space>`` marker of any width.

        The test is "set, not at the sentinel" -- :attr:`dynamic_space` stores
        :data:`UNSET_SPACE_FRACTION` when unmarked, so ``<space:0>`` (a legal
        marker with a zero minimum) reads as marked here and its width reads
        through :func:`dynamic_space_fraction`.
        """

        return self.dynamic_space != UNSET_SPACE_FRACTION


#: The style of unmarked text (every field at its default).
PLAIN = Style()

#: Lower bound of the ``<scale:N>`` argument (matches the repo's downscale
#: fields: ``sc_scale``, ``descending_character_v_scale``).
MIN_SCALE_ARG: float = 0.2

#: Upper bound of the ``<scale:N>`` argument (bounds runaway specs).
MAX_SCALE_ARG: float = 4.0

#: The identity scale -- :attr:`Style.scale`'s default, "no scale tag".
UNSET_SCALE: float = 1.0

#: Lower bound of the ``<sup:N>``/``<sub:N>`` shift argument, in cap-height
#: units (``-1`` = one cap height below the baseline).
MIN_SHIFT_ARG: float = -1.0

#: Upper bound of the ``<sup:N>``/``<sub:N>`` shift argument, in cap-height
#: units (``1`` = the capline).
MAX_SHIFT_ARG: float = 1.0

#: :attr:`SupSub.direction` for a superscript run (``<sup>``).
SUP_DIRECTION: int = 1

#: :attr:`SupSub.direction` for a subscript run (``<sub>``).
SUB_DIRECTION: int = -1

#: Lower bound of the ``<c:D>`` argument (exclusive -- a cutter must be
#: positive). The real limit is the line's own text height, which the
#: pipeline checks at resolution time (a ``CutterSizeError``).
MIN_CUTTER_ARG: float = 0.0

#: Upper bound of the ``<c:D>`` argument (inches). Generous: the largest
#: tool in the shop inventory is 0.25in, so 1.0in only bounds a typo.
MAX_CUTTER_ARG: float = 1.0

#: Lower bound of the ``<cb:D>`` argument (inclusive -- 0.0 explicitly
#: overrides the line's buffer to zero, which is a valid "no extra buffer").
MIN_BUFFER_ARG: float = 0.0

#: Upper bound of the ``<cb:D>`` argument (inches). Generous: the same
#: ceiling as ``MAX_CUTTER_ARG`` bounds runaway specs.
MAX_BUFFER_ARG: float = 1.0

#: Lower bound of the ``<space:X>`` argument (inclusive -- ``0.0`` reserves NO
#: minimum, so the gap is pure slack: a separator that opens only as far as
#: the line's own box allows).
MIN_SPACE_ARG: float = 0.0

#: Upper bound of the ``<space:X>`` argument, in **space widths** (not inches:
#: this is a multiplier of one space advance). Generous -- a wide gap is a
#: legitimate layout tool (a signature line, a fill-in blank) -- and only
#: catches clear typos; the physical ceiling is the line's own box, since the
#: gap takes ``max(X spaces, the line's slack)``.
MAX_SPACE_ARG: float = 100.0

#: The canonical bare ``<space>`` width -- one normal space, the value
#: :func:`_format_dynamic_space_arg` spells as the empty argument (the
#: ``<sup>`` bare-form precedent).
DEFAULT_SPACE_FRACTION: float = 1.0


def dynamic_space_fraction(style: Style) -> Optional[float]:
    """Return ``style``'s ``<space>`` minimum width, or ``None`` when unmarked.

    The one sanctioned reader of :attr:`Style.dynamic_space` (the ``None`` =
    "no marker" convention every other value-bearing style field uses --
    :attr:`Style.cutter`, :attr:`Style.cutter_buffer`).

    Args:
        style: The style to read.

    Returns:
        The minimum gap width in space widths (``0.0`` for ``<space:0>``), or
        ``None`` for a run carrying no marker.
    """

    return None if style.dynamic_space == UNSET_SPACE_FRACTION else style.dynamic_space


def _evaluate_number_arg(arg: str, label: str, example: str) -> float:
    """Evaluate a numeric tag argument: a plain number or a math expression.

    Tag arguments are tokenized as a non-whitespace run, so an expression must
    be written without spaces (``<scale:3/2>``, ``<cb:1/64``); ``1/4 + 1/8``
    inside a tag is three tokens, not one argument.

    Args:
        arg: The raw ``name:args`` argument text.
        label: Tag name quoted in the error message (``"scale"``,
            ``"cutter buffer"``, ...).
        example: Canonical arguments quoted in the error message.

    Returns:
        The evaluated value (a literal number evaluates to itself).

    Raises:
        MarkupError: If the text is neither a number nor a valid math
            expression (fail-loud, like an unclosed tag).
    """
    try:
        return evaluate_expression(arg)
    except ExpressionError as exc:
        raise MarkupError(
            f"{label} tag argument {arg!r} is not a number or math expression: "
            f"{exc} (expected e.g. {example})."
        ) from None


def _parse_scale_arg(arg: str) -> float:
    """Parse and validate a ``<scale:N>`` argument.

    Args:
        arg: The raw ``name:args`` argument text.

    Returns:
        The scale factor.

    Raises:
        MarkupError: If the argument is not a number or math expression in
            ``[MIN_SCALE_ARG, MAX_SCALE_ARG]`` (fail-loud, like an
            unclosed tag).
    """
    scale = _evaluate_number_arg(arg, "scale", "<scale:1.2> or <scale:3/2>")
    if not MIN_SCALE_ARG <= scale <= MAX_SCALE_ARG:
        raise MarkupError(
            f"scale tag argument {arg!r} is outside the supported range "
            f"[{MIN_SCALE_ARG}, {MAX_SCALE_ARG}]."
        )
    return scale


def _format_scale_arg(scale: float) -> str:
    """Format :attr:`Style.scale` back into the canonical tag argument."""
    return f"{scale:g}"


def _parse_shift_arg(arg: str) -> Optional[float]:
    """Parse the optional ``<sup:N>``/``<sub:N>`` shift argument.

    Args:
        arg: The raw ``name:args`` argument text; ``""`` for the bare tag.

    Returns:
        The baseline shift in cap-height units, or ``None`` for the bare
        ``<sup>``/``<sub>`` form (the pipeline derives the shift from the
        cascading ``supersubscript_downscale``).

    Raises:
        MarkupError: If the argument is not a number or math expression in
            ``[MIN_SHIFT_ARG, MAX_SHIFT_ARG]`` (fail-loud, like an
            unclosed tag).
    """
    if not arg:
        return None
    shift = _evaluate_number_arg(arg, "sup/sub", "<sup:0.3> or <sup:1/4>")
    if not MIN_SHIFT_ARG <= shift <= MAX_SHIFT_ARG:
        raise MarkupError(
            f"sup/sub tag argument {arg!r} is outside the supported range "
            f"[{MIN_SHIFT_ARG}, {MAX_SHIFT_ARG}]."
        )
    return shift


def _format_sup_sub_arg(sup_sub: Optional[SupSub], direction: int) -> str:
    """Format :attr:`Style.sup_sub` back into the canonical tag argument.

    Returns the empty string for the bare (no-argument) form --
    :func:`serialize_runs` then emits the bare ``<name>``, which re-parses
    to the identical style. The direction guard keeps each tag serializing
    only its own runs (the pair is mutually exclusive by ``is_active``).
    """
    if sup_sub is None or sup_sub.direction != direction:
        return ""
    return "" if sup_sub.shift is None else f"{sup_sub.shift:g}"


def _parse_font_arg(arg: str) -> str:
    """Parse and validate a ``<f:font name>`` argument.

    The tag-argument regex is ``\\S*`` (no whitespace), so ``+`` is the
    canonical space for a font name that contains one (``<f:Foo+Bar>``);
    ``_`` stays literal (catalog file names keep underscores). The name is
    NOT validated here -- markup.py imports no pipeline module -- the
    pipeline's ``font_resolver`` (a :func:`parse_markup` parameter)
    canonicalizes and validates it, raising :class:`MarkupError` for an
    unknown name (fail-loud, like an unclosed tag).

    Args:
        arg: The raw ``name:args`` argument text.

    Returns:
        The decoded font name (``+`` -> space, stripped), unvalidated.

    Raises:
        MarkupError: If the argument is empty (``<f:>``).
    """
    name = arg.replace("+", " ").strip()
    if not name:
        raise MarkupError("font tag argument is empty (expected e.g. <f:Dino>).")
    return name


def _format_font_arg(font: Optional[str]) -> str:
    """Format :attr:`Style.font` back into the canonical tag argument.

    Spaces re-encode as ``+`` (the canonical space of the ``\\S*`` argument
    regex), so the line-content reflow round-trip
    (serialize -> raw text -> re-parse) is exact.
    """
    return "" if font is None else font.replace(" ", "+")


def _parse_cutter_arg(arg: str) -> float:
    """Parse and validate a ``<c:D>`` argument (the cutter diameter, inches).

    The value is in inches, like every other cutter value in the repo
    (``cutter_size``, the ``tools.json`` ``available_cutters`` inventory).
    The syntactic bounds are deliberately loose (a positive diameter up to
    :data:`MAX_CUTTER_ARG`); the real limit is the line's own text height,
    which the pipeline checks at resolution time (a ``CutterSizeError``,
    the same contract an out-of-range line-level ``cutter_size`` obeys).

    Args:
        arg: The raw ``name:args`` argument text.

    Returns:
        The cutter diameter in inches.

    Raises:
        MarkupError: If the argument is not a number or math expression in
            ``(MIN_CUTTER_ARG, MAX_CUTTER_ARG]`` (fail-loud, like an
            unclosed tag).
    """
    cutter = _evaluate_number_arg(arg, "cutter", "<c:0.06> or <c:1/16>")
    if not MIN_CUTTER_ARG < cutter <= MAX_CUTTER_ARG:
        raise MarkupError(
            f"cutter tag argument {arg!r} is outside the supported range "
            f"({MIN_CUTTER_ARG}, {MAX_CUTTER_ARG}]."
        )
    return cutter


def _format_cutter_arg(cutter: Optional[float]) -> str:
    """Format :attr:`Style.cutter` back into the canonical tag argument."""
    return "" if cutter is None else f"{cutter:g}"


def _parse_cutter_buffer_arg(arg: str) -> float:
    """Parse and validate a ``<cb:D>`` argument (the kerf buffer, inches).

    The value is a non-negative width in inches. ``0.0`` is legal: it
    explicitly overrides the line's cascaded buffer to zero for the span.
    The syntactic bounds are deliberately loose (up to :data:`MAX_BUFFER_ARG`
    to catch clear typos); the real limit is that ``cutter + buffer`` must
    leave material to engrave, which the pipeline validates at resolution
    time.

    Args:
        arg: The raw ``name:args`` argument text.

    Returns:
        The kerf buffer in inches.

    Raises:
        MarkupError: If the argument is not a number or math expression in
            ``[MIN_BUFFER_ARG, MAX_BUFFER_ARG]`` (fail-loud, like an
            unclosed tag).
    """
    buffer = _evaluate_number_arg(arg, "cutter buffer", "<cb:0.015> or <cb:3/256>")
    if not MIN_BUFFER_ARG <= buffer <= MAX_BUFFER_ARG:
        raise MarkupError(
            f"cutter buffer tag argument {arg!r} is outside the supported range"
            f" [{MIN_BUFFER_ARG}, {MAX_BUFFER_ARG}]."
        )
    return buffer


def _format_cutter_buffer_arg(cutter_buffer: Optional[float]) -> str:
    """Format :attr:`Style.cutter_buffer` back into the canonical tag argument."""
    return "" if cutter_buffer is None else f"{cutter_buffer:g}"


def _parse_dynamic_space_arg(arg: str) -> float:
    """Parse and validate a ``<space:X>`` argument (the minimum gap width).

    ``X`` is a fraction of ONE normal space advance and must be ``>= 0``: the
    bare ``<space>`` (= the canonical 1.0) reserves a normal space, ``<space:
    0.5>`` half a space, ``<space:2>`` double. ``0.0`` is legal -- the marker
    reserves NO minimum, so the gap is pure slack (a hairline separator that
    opens to fill the line) -- and the argument is unbounded above in the
    physical sense (``<space:10>`` is a tenth of a plate of blank gap), so only
    a loose syntactic ceiling (:data:`MAX_SPACE_ARG`) catches clear typos. The
    real behavior is the pipeline's: the gap takes ``max(X spaces, the line's
    own slack)``, so a big X wins over the text's natural width and compresses
    the line exactly as an over-long line does.

    Args:
        arg: The raw ``name:args`` argument text (``""`` for the bare form).

    Returns:
        The minimum gap width in space widths (1.0 for the bare form -- a bare
        ``<space>`` IS ``<space:1.0>``, never "unmarked": the sentinel is
        :data:`UNSET_SPACE_FRACTION`, which no argument can spell).

    Raises:
        MarkupError: If the argument is not a number or math expression in
            ``[0.0, MAX_SPACE_ARG]`` (fail-loud, like an unclosed tag).
    """
    # The bare form carries the canonical width, NOT the unmarked sentinel:
    # ``<space>`` is the markup, and a self-closing tag's apply() result is what
    # marks its own marker run (a sentinel here would render the bare tag inert
    # -- the ``<sup>`` bare-form precedent, where apply("") derives a value).
    return DEFAULT_SPACE_FRACTION if not arg else _parse_space_fraction(arg)


def _parse_space_fraction(arg: str) -> float:
    """Parse the numeric part of a ``<space:X>`` argument (bounds checked)."""
    fraction = _evaluate_number_arg(
        arg,
        "space",
        "<space:2> for a gap of at least two spaces, or <space:3/2>",
    )
    if not MIN_SPACE_ARG <= fraction <= MAX_SPACE_ARG:
        raise MarkupError(
            f"space tag argument {arg!r} is outside the supported range "
            f"[{MIN_SPACE_ARG}, {MAX_SPACE_ARG}] (a fraction of one space width)."
        )
    return fraction


def _format_dynamic_space_arg(fraction: float) -> str:
    """Format :attr:`Style.dynamic_space` back into the canonical tag argument.

    The canonical 1.0 (a bare ``<space>``) returns ``""`` so
    :func:`serialize_runs` re-emits the bare tag (the ``<sup>`` bare-form
    precedent); every other width round-trips as ``name:arg`` -- ``0.0``
    included (``<space:0>`` must not degrade into a plain space). The
    :data:`UNSET_SPACE_FRACTION` sentinel maps here too (an unmarked style is
    never serialized: :attr:`TagSpec.is_active` is False for it).
    """
    if fraction == UNSET_SPACE_FRACTION:
        return ""
    return "" if fraction == DEFAULT_SPACE_FRACTION else f"{fraction:g}"


def _parse_text_color_arg(arg: str) -> str:
    """Parse and validate a ``<tc:color>`` argument.

    The argument is the stroke-color name -- the full name (``red``) or the
    1-letter abbreviation (``r``) the ``text_color`` field accepts. The
    name is NOT validated here -- markup.py imports no pipeline module --
    the pipeline's ``color_resolver`` (a :func:`parse_markup` parameter)
    canonicalizes and validates it, raising :class:`MarkupError` for an
    unknown name or the implicit ``none`` (fail-loud, like an unclosed tag).

    Args:
        arg: The raw ``name:args`` argument text.

    Returns:
        The stripped color name, unvalidated.

    Raises:
        MarkupError: If the argument is empty (``<tc:>``).
    """
    name = arg.strip()
    if not name:
        raise MarkupError("text color tag argument is empty (expected e.g. <tc:red>).")
    return name


def _format_text_color_arg(color: Optional[str]) -> str:
    """Format :attr:`Style.text_color` back into the canonical tag argument.

    The resolver stores the canonical full name, so serialization never
    re-abbreviates and the line-content reflow round-trip
    (serialize -> raw text -> re-parse) is exact (canonical names resolve
    to identity, the ``<f:...>`` precedent).
    """
    return "" if color is None else color


@dataclass(frozen=True)
class TagSpec:
    """A registered inline markup tag.

    Attributes:
        name: Tag name as written inside the delimiters (``i`` for ``<i>``).
        apply: Maps ``(enclosing style, argument)`` to the style active
            inside the tag (``arg`` is ``""`` for tags that take none).
            Must be idempotent (applying an already-active tag with the
            same argument is a no-op) so :func:`serialize_runs` can recover
            the tag stack from styles, and so :func:`parse_markup` can
            rebuild the active style by replaying the open tags when a
            crossing close removes a non-innermost opener. An
            :attr:`accepts_args` tag validates its argument here, raising
            :class:`MarkupError` for a bad value.
        is_active: True when the tag is active in the given style. Defaults
            to the flag-tag rule ``apply(style, "") == style`` (applying an
            active tag is a no-op); value tags (``<scale:N>``) supply an
            explicit predicate since their ``apply`` needs the argument.
        accepts_args: True when the ``name:args`` open form (e.g.
            ``<scale:0.5>``) is legal for this tag. Without
            :attr:`args_optional`, a bare ``<name>`` on an args tag is
            literal text (the value is mandatory).
        args_optional: True when the argument is OPTIONAL for an
            :attr:`accepts_args` tag: a bare ``<name>`` IS markup (the
            ``apply`` receives ``""`` and derives its value -- ``<sup>``
            derives its shift from ``supersubscript_downscale``) and the
            canonical :attr:`arg` returns ``""`` for the bare form so
            :func:`serialize_runs` re-emits the bare tag. Ignored when
            :attr:`accepts_args` is False.
        arg: Serializes a style back to the tag's canonical argument (used
            by :func::`serialize_runs` to re-emit ``name:arg``). Required
            when :attr:`accepts_args` is True.
        self_closing: True for a tag with NO content and NO close form -- a
            bare ``<name>`` (with its optional ``:arg``) IS the complete
            markup, and the tag applies to the single **marker character** the
            parser emits in its place (see ``<space>``). A self-closing tag is
            never pushed on the open-tag stack (so unclosed-tag validation and
            the crossing-close replay never see it), takes no SPAN argument
            (``accepts_args`` requires ``args_optional`` -- the argument sizes
            the marker, it never scopes a range), and
            :func:`serialize_runs` emits one ``<name>`` (or ``<name:arg>``) per
            marker character immediately before its own text, suppressing the
            marker text itself. ``</name>`` stays literal, like an
            unregistered close.
        accepts_attributes: True when the tag's markup shape is the HTML-style
            ATTRIBUTE LIST ``<name="value" key=value ...>`` (see ``toolpath``).
            The character the parser emits in place of the tag's own text
            (:attr:`TagSpec.slot_marker`): ``<space>`` marks a real space (a gap
            and a legal soft break point), an inline ``<toolpath>`` marks
            :data:`TOOLPATH_MARKER`, a NON-whitespace sentinel the composed line
            walker kerns as ink instead of treating as a space advance.

            Such a tag is self-closing and takes NO ``name:args`` form -- the
            bare ``<name>`` and ``<name:args>`` stay literal text -- and the
            payload reaches :attr:`apply` as the canonical ``key=value`` string
            the tag's own ``arg`` serializer reads (so
            :func:`serialize_runs` round-trips it).
    """

    name: str
    apply: Callable[[Style, str], Style]
    is_active: Callable[[Style], bool]
    accepts_args: bool = False
    args_optional: bool = False
    arg: Optional[Callable[[Style], str]] = None
    self_closing: bool = False
    accepts_attributes: bool = False
    # The literal is the space character, i.e. ``SELF_CLOSING_MARKER`` (defined
    # below with the other tag constants -- the module keeps its constants after
    # the dataclasses, so the default cannot name it).
    slot_marker: str = " "


#: Registered markup tags, keyed by tag name (insertion order = the order
#: :func:`serialize_runs` opens them, keeping round-trips stable).
TAG_REGISTRY: Dict[str, TagSpec] = {}

_TAG_NAME_RE: Pattern[str] = re.compile(r"[A-Za-z]+")
_OPEN_RE: Pattern[str] = re.compile(r"([A-Za-z]+)(?::(\S*))?")
_CLOSE_RE: Pattern[str] = re.compile(r"/([A-Za-z]+)")

#: One ``key=value`` pair of an attribute-form tag (``<name="a" key=b>``): a
#: double-quoted value (spaces allowed), a single-quoted value, or a bare token
#: with no space, quote, ``<`` or ````>``. No whitespace is allowed around the
#: ``=`` (``<toolpath = "a">`` is a non-tag body and engraves literally).
_TOOLPATH_ATTR_RE: Pattern[str] = re.compile(
    r"""(?P<key>[A-Za-z_][A-Za-z0-9_-]*)="""
    r"""(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))"""
)

#: A WHOLE attribute list: the pair grammar, repeated on whitespace.
#: :func:`parse_markup` fullmatches a tag body against this, which is what makes
#: the attribute form unambiguous -- ``<toolpath=a b>`` / ``<toolpath=a, b>``
#: match neither the ``name:args`` grammar nor this one, so they engrave as
#: literal text, while a well-formed list with a bad VALUE (``scale=abc``,
#: ``translate_x=1``) is a tag whose payload raises :class:`MarkupError`
#: (fail-loud: a line that clearly meant a slot never silently engraves text).
_ATTR_LIST_RE: Pattern[str] = re.compile(
    r"""(?P<first>""" + _TOOLPATH_ATTR_RE.pattern + r""")"""
    r"""(?:\s+"""
    # The repeat must NOT re-declare the pair's named groups (``re`` rejects a
    # redefinition), and the FIRST pair's groups are the ones read -- group(1)
    # is the namesake key, so ``attr_match.group("key")`` is the tag name.
    + _TOOLPATH_ATTR_RE.pattern.replace("(?P<key>", "(?:")
    .replace("(?P<dq>", "(?:")
    .replace("(?P<sq>", "(?:")
    .replace("(?P<bare>", "(?:")
    + r""")*"""
)

#: The font-selection tag name (``<f:font name>``); :func:`parse_markup`
#: canonicalizes its argument through the injected ``font_resolver``.
_FONT_TAG = "f"

#: The stroke-color-selection tag name (``<tc:color>``); :func:`parse_markup`
#: canonicalizes its argument through the injected ``color_resolver``.
_TEXT_COLOR_TAG = "tc"

#: The character a self-closing tag marks in place of its own text. The
#: dynamic-space marker is a SPACE: the 1:1 character/glyph-group invariant
#: holds, the character engraves nothing, and the gap stays a legal soft break
#: point for the line-content reflow (which joins words on one space).
SELF_CLOSING_MARKER: str = " "

#: The character a ``<toolpath>`` tag marks in place of its own text. NOT
#: whitespace, and that is the whole point: the composed line walker treats a
#: segment whose ``strip()`` is empty as a SPACE ADVANCE that breaks kerning, so
#: a whitespace sentinel (``\x1f`` and friends ARE whitespace to ``str.isspace``
#: / ``str.strip``) would silently turn a slot into a gap. ``\x00`` is a
#: non-printing control character that is not whitespace, cannot occur in a job
#: spec's text, and survives ``strip()`` -- an unambiguous sentinel. Every
#: consumer that reads a line's ``plain_text`` must treat it as a slot, never as
#: a glyph (the audit pinned by ``tests/test_inline_toolpath_render.py``).
TOOLPATH_MARKER: str = "\x00"


def is_toolpath_marker(text: str) -> bool:
    """Return True when ``text`` is one or more inline-toolpath slot characters.

    Args:
        text: One character of a line's ``plain_text``, or a whole segment (the
            segment test the renderer's walker wants: True only when EVERY
            character is a slot marker).

    Returns:
        True for the slot character / a run of slot characters; False for the
        empty string, so a plain-text segment is never a slot.
    """

    return bool(text) and all(character == TOOLPATH_MARKER for character in text)


def describe_marker_text(
    text: str,
    refs: Tuple[Optional[ToolpathRef], ...] = (),
) -> str:
    """Return ``text`` with every slot character replaced by a readable name.

    The slot character is a control character: right inside the pipeline (it is
    the slot's position in the text flow) and wrong anywhere a human reads - a
    layout report, a JSON payload, a log or error message. Every report-facing
    consumer renders its lines through this helper (see
    :attr:`ResolvedTextLine.plain_text_display`), so no control character ever
    reaches a file.

    Args:
        text: A line's ``plain_text``, slot markers included.
        refs: Per-character refs aligned with ``text`` (``None`` at every
            ordinary character) - the shape ``ResolvedTextLine.per_char_toolpaths``
            returns. Missing entries fall back to the bare tag name.

    Returns:
        The same text with each slot written ``[toolpath: <file name>]`` (or
        ``[toolpath]`` where no ref is known).
    """
    if TOOLPATH_MARKER not in text:
        return text
    parts: List[str] = []
    for index, character in enumerate(text):
        if character != TOOLPATH_MARKER:
            parts.append(character)
            continue
        ref = refs[index] if index < len(refs) else None
        if ref is None:
            parts.append("[toolpath]")
        else:
            # markup/ does no file I/O, so the name is split textually (both
            # separators: the shop's paths are Windows paths).
            name = ref.path.replace("\\", "/").rsplit("/", 1)[-1]
            parts.append(f"[toolpath: {name}]")
    return "".join(parts)


def register_tag(
    name: str,
    apply: Callable[[Style, str], Style],
    accepts_args: bool = False,
    arg: Optional[Callable[[Style], str]] = None,
    is_active: Optional[Callable[[Style], bool]] = None,
    args_optional: bool = False,
    self_closing: bool = False,
    accepts_attributes: bool = False,
    slot_marker: str = " ",
) -> None:
    """Register an inline markup tag (idempotent overwrite by name).

    Args:
        name: Tag name inside the delimiters; ASCII letters only.
        apply: ``(style, arg) -> style`` mapping active inside the tag. Must
            be idempotent (see :attr:`TagSpec.apply`).
        accepts_args: Whether the ``name:args`` open form is legal.
        arg: Style -> canonical argument serializer (required with
            ``accepts_args``).
        is_active: Style -> bool activity predicate. Defaults to the flag-tag
            rule ``apply(style, "") == style``.
        args_optional: Whether the argument is optional on an args tag (the
            bare ``<name>`` is markup, ``apply`` receives ``""``). Ignored
            when ``accepts_args`` is False.
        self_closing: Whether the tag has no content and no close form (see
            :attr:`TagSpec.self_closing`). Such a tag applies to the single
            marker character the parser emits in its place, so an argument is
            always optional (``accepts_args`` requires ``args_optional``).
        accepts_attributes: Whether the tag's markup shape is the HTML-style
            attribute list (see :attr:`TagSpec.accepts_attributes`). Such a tag
            must be self-closing and must not accept the ``name:args`` form.
        arg: Style -> canonical argument serializer (required with
            ``accepts_args`` and with ``accepts_attributes``).

    Raises:
        ValueError: If ``name`` is not one or more ASCII letters, an args tag
            is registered without an ``arg`` serializer, a self-closing tag
            is registered with a MANDATORY argument (a self-closing tag has no
            span, so its bare form must always be the markup), or an
            attribute-form tag is registered as a span tag, with ``accepts_args``
            (it has exactly ONE markup shape) or without an ``arg`` serializer.
    """
    if not _TAG_NAME_RE.fullmatch(name):
        raise ValueError(f"tag name {name!r} must be ASCII letters only")
    if accepts_attributes and (not self_closing or accepts_args):
        raise ValueError(
            f"tag {name!r} accepts_attributes: the attribute list is its ONLY "
            "markup shape, so it must be self_closing=True and accepts_args=False"
        )
    if accepts_attributes and arg is None:
        raise ValueError(f"tag {name!r} accepts_attributes and needs an arg serializer")
    if self_closing and accepts_args and not args_optional:
        raise ValueError(
            f"tag {name!r} is self_closing: its bare form is the markup, so "
            "an argument must be optional (args_optional=True)"
        )
    if accepts_args and arg is None:
        raise ValueError(f"tag {name!r} accepts args and needs an arg serializer")
    if is_active is None:

        def _flag_active(style: Style) -> bool:
            return apply(style, "") == style

        is_active = _flag_active
    TAG_REGISTRY[name] = TagSpec(
        name=name,
        apply=apply,
        is_active=is_active,
        accepts_args=accepts_args,
        args_optional=args_optional,
        arg=arg,
        self_closing=self_closing,
        accepts_attributes=accepts_attributes,
        slot_marker=slot_marker,
    )


register_tag("i", lambda style, arg: replace(style, italic=True))
register_tag("u", lambda style, arg: replace(style, underline=True))
register_tag("b", lambda style, arg: replace(style, bold=True))
# Registered LAST so the i/u/b serialization order stays bit-identical.
register_tag(
    "scale",
    lambda style, arg: replace(style, scale=_parse_scale_arg(arg)),
    accepts_args=True,
    arg=lambda style: _format_scale_arg(style.scale),
    is_active=lambda style: style.scale != UNSET_SCALE,
)
# The first optional-argument tags (registered after "scale" so every
# existing serialization order stays bit-identical): a bare <sup>/<sub>
# derives its baseline shift -- and a uniform downscale -- from the
# cascading supersubscript_downscale (resolved by the pipeline, never the
# parser), while <sup:0.3> sets the shift explicitly and applies no scaling.
# The per-direction is_active makes the pair mutually exclusive, so nesting
# <sup>a<sub>b</sub>c</sup> restores <sup> for c for free (the close pops
# the pre-open Style).
register_tag(
    "sup",
    lambda style, arg: replace(style, sup_sub=SupSub(SUP_DIRECTION, _parse_shift_arg(arg))),
    accepts_args=True,
    args_optional=True,
    arg=lambda style: _format_sup_sub_arg(style.sup_sub, SUP_DIRECTION),
    is_active=lambda style: style.sup_sub is not None and style.sup_sub.direction == SUP_DIRECTION,
)
register_tag(
    "sub",
    lambda style, arg: replace(style, sup_sub=SupSub(SUB_DIRECTION, _parse_shift_arg(arg))),
    accepts_args=True,
    args_optional=True,
    arg=lambda style: _format_sup_sub_arg(style.sup_sub, SUB_DIRECTION),
    is_active=lambda style: style.sup_sub is not None and style.sup_sub.direction == SUB_DIRECTION,
)
# Registered LAST so every existing serialization order stays bit-identical.
# A plain flag tag: applying it to an already-struck run is the identity, so
# nesting <s> inside <s> has no additional effect (and the close pops the
# pre-open style, restoring the outer run for the trailing text).
register_tag("s", lambda style, arg: replace(style, strikethrough=True))
# Registered LAST so every existing serialization order stays bit-identical.
# A plain flag tag (no args -- the factor rides the cascading sc_scale field,
# unlike <scale:N>): applying it to an already-small-caps run is the identity,
# so nesting <sc> inside <sc> has no additional effect. The pipeline also
# renders the tag inert on a <base> SC font (the whole line is already small
# caps) and on a symbol font, which has no lowercase to shrink.
register_tag("sc", lambda style, arg: replace(style, small_caps=True))
# Registered LAST so every existing serialization order stays bit-identical.
# The font-selection tag: a value tag (like <scale:N>) whose argument names
# the run's font. A bare <f> is literal text (the name is mandatory, the
# <scale> rule). apply is set-to-value (idempotent), so a nested <f:B> inside
# <f:A> restores A for the trailing text for free (the close pops the
# pre-open Style), and serialize_runs re-emits name:arg via _format_font_arg
# (the reflow round-trip depends on it). The argument is decoded here
# (+ -> space); canonicalization/validation runs through the font_resolver
# injected into parse_markup -- markup.py imports no pipeline module, so an
# unknown font name raises MarkupError at resolution time (CLI non-zero).
register_tag(
    "f",
    lambda style, arg: replace(style, font=_parse_font_arg(arg)),
    accepts_args=True,
    arg=lambda style: _format_font_arg(style.font),
    is_active=lambda style: style.font is not None,
)
# Registered LAST so every existing serialization order stays bit-identical.
# The cutter-selection tag: a value tag (like <scale:N>) whose argument is
# the cutter diameter in inches. A bare <c> is literal text (the diameter is
# mandatory, the <scale> rule). apply is set-to-value (idempotent), so a
# nested <c:0.06> inside <c:0.09> restores 0.09 for the trailing text for
# free (the close pops the pre-open Style), and serialize_runs re-emits
# name:arg via _format_cutter_arg (the reflow round-trip depends on it).
# The argument is validated here (a bad value raises MarkupError -> the CLI
# aborts); the pipeline snaps the value to the shop inventory and checks it
# against the line's text height at resolution time.
register_tag(
    "c",
    lambda style, arg: replace(style, cutter=_parse_cutter_arg(arg)),
    accepts_args=True,
    arg=lambda style: _format_cutter_arg(style.cutter),
    is_active=lambda style: style.cutter is not None,
)
# Registered LAST so every existing serialization order stays bit-identical.
# The original-cutter tag: a plain flag tag (no args -- the pinned tool is
# the line's own, so there is nothing to spell out). The wrapped characters
# engrave with the line's plain cutter and are immune to every
# markup-induced cutter change (the <scale:N> height ladder, the <b> bold
# rung, the bare <sup>/<sub> downscale ladder, the <f:...> run ladder).
# apply is set-to-True (idempotent), so nesting <oc> inside <oc> has no
# additional effect and the close pops the pre-open Style, restoring the
# outer run for the trailing text. The pipeline resolves the pin against
# the line's own cutter (which the compression-driven downsize may move).
register_tag("oc", lambda style, arg: replace(style, original_cutter=True))
# Registered LAST so every existing serialization order stays bit-identical.
# The vertical-centering tag: a plain flag tag (no args -- the target is the
# line's own cap-band midline, so there is nothing to spell out; <vc:0.5> is
# literal text). apply is set-to-True (idempotent), so nesting <vc> inside
# <vc> has no additional effect and the close pops the pre-open Style,
# restoring the outer run for the trailing text. The pipeline measures each
# flagged glyph's rendered ink box (a two-pass render) and rides the
# existing baseline_shifts array with the raise/lower that centres it
# between the baseline and the capline.
register_tag("vc", lambda style, arg: replace(style, v_center=True))
# Registered LAST so every existing serialization order stays bit-identical.
# The stroke-color-selection tag: a value tag (like <f:...>) whose argument
# names the run's text_color layer (full name or 1-letter abbreviation,
# case-insensitive). A bare <tc> is literal text (the color is mandatory,
# the <scale>/<c:> rule). apply is set-to-value (idempotent), so a nested
# <tc:b> inside <tc:r> restores red for the trailing text for free (the
# close pops the pre-open Style), and serialize_runs re-emits name:arg via
# _format_text_color_arg (the reflow round-trip depends on it). The
# argument is decoded here; canonicalization/validation runs through the
# color_resolver injected into parse_markup -- markup.py imports no pipeline
# module, so an unknown color (or the implicit "none") raises MarkupError at
# resolution time (CLI non-zero). The tag is a PURE LAYER tag: it changes no
# geometry, cutter, or height, only the (cutter, color) toolpath layer its
# strokes engrave on (the line-level text_color contract, per character).
register_tag(
    "tc",
    lambda style, arg: replace(style, text_color=_parse_text_color_arg(arg)),
    accepts_args=True,
    arg=lambda style: _format_text_color_arg(style.text_color),
    is_active=lambda style: style.text_color is not None,
)
# Registered LAST so every existing serialization order stays bit-identical.
# The kerf-buffer tag: a value tag (like <c:D>) whose argument is the kerf
# buffer in inches for the run. A bare <cb> is literal text (the buffer is
# mandatory, the <c:>/<scale> rule). apply is set-to-value (idempotent), so
# a nested <cb:0.02> inside <cb:0.01> restores 0.01 for the trailing text
# for free (the close pops the pre-open Style), and serialize_runs re-emits
# name:arg via _format_cutter_buffer_arg (the reflow round-trip depends on
# it). The argument is validated here (a bad value raises MarkupError ->
# the CLI aborts). Unlike <c:D>, this tag carries NO inventory snap and
# adds NO new pen or PLT file -- it is a pure width modifier: the physical
# tool stays the same, only the effective engraved width (cutter + buffer)
# changes. The pipeline uses it to widen per_char_cutters into
# effective_per_char_cutters (and effective_used_cutters) on a per-character
# basis, overriding the line's cascaded cutter_buffer scalar for each span.
register_tag(
    "cb",
    lambda style, arg: replace(style, cutter_buffer=_parse_cutter_buffer_arg(arg)),
    accepts_args=True,
    arg=lambda style: _format_cutter_buffer_arg(style.cutter_buffer),
    is_active=lambda style: style.cutter_buffer is not None,
)
# Registered LAST so every existing serialization order stays bit-identical.
# The inline dynamic-space tag: the FIRST self-closing tag (no content, no
# close form -- a bare <space> IS the markup, and </space> stays literal). The
# parser emits one space character carrying dynamic_space=True in its place, so
# plain_text and the 1:1 character/glyph-group mapping are preserved and the
# gap is a legal soft break point for the reflow. The pipeline widens each
# marker's gap by the line's own slack (a pure X translate of the glyph groups
# after the marker -- a geometry transform only, the italic/<scale:N> contract:
# no cutter, pen layer, text_height, or file-name change). apply is
# set-to-True (idempotent), so <space><space> is one gap with two slots.
register_tag(
    "space",
    lambda style, arg: replace(style, dynamic_space=_parse_dynamic_space_arg(arg)),
    accepts_args=True,
    args_optional=True,
    arg=lambda style: _format_dynamic_space_arg(style.dynamic_space),
    is_active=lambda style: style.dynamic_space != UNSET_SPACE_FRACTION,
    self_closing=True,
)


# Registered LAST so every existing tag's serialization order stays
# bit-identical. The inline-toolpath tag: the ONLY attribute-form tag, and a
# self-closing one (one attribute list = one slot, ``self_closing`` semantics).
# The payload is the canonical ``key=value`` string :meth:`ToolpathRef.to_arg`
# writes, so ``apply``/``arg`` are exact inverses and the tag is idempotent --
# re-applying the slot a style already carries is the identity (the
# ``serialize_runs`` recovery contract), and nesting slots never compounds.
def _apply_toolpath_tag(style: Style, arg: str) -> Style:
    """Apply the ``<toolpath>`` tag: attach the parsed ref to the style.

    Args:
        style: The enclosing style (span tags ride it).
        arg: The canonical attribute payload (see :meth:`ToolpathRef.from_arg`).

    Returns:
        ``style`` with :attr:`Style.toolpath` set -- unchanged when the style
        already carries exactly this slot (idempotency).

    Raises:
        MarkupError: If the payload is malformed (see
            :meth:`ToolpathRef.from_arg`).
    """

    ref = ToolpathRef.from_arg(arg)
    if style.toolpath == ref:
        return style
    return replace(style, toolpath=ref)


register_tag(
    TOOLPATH_TAG,
    _apply_toolpath_tag,
    arg=lambda style: style.toolpath.to_arg() if style.toolpath is not None else "",
    is_active=lambda style: style.toolpath is not None,
    self_closing=True,
    accepts_attributes=True,
    slot_marker=TOOLPATH_MARKER,
)


@dataclass(frozen=True)
class Run:
    """A contiguous span of plain text sharing one :class:`Style`.

    Attributes:
        text: The plain (markup-free) text of the run.
        style: The style to render the run with.
    """

    text: str
    style: Style = PLAIN


@dataclass(frozen=True)
class StyledText:
    """The parsed form of one text line's raw ``text``.

    Attributes:
        runs: The line's styled runs; always covers exactly ``plain_text``.
        plain_text: The line's text with all markup removed (what reports,
            chunk records, and layout findings should display).
        has_markup: True when the raw text contained at least one parsed tag
            (callers use this to keep markup-free lines on the historical
            render path, bit-identical).
    """

    runs: Tuple[Run, ...]
    plain_text: str
    has_markup: bool = False

    @property
    def italic_flags(self) -> Tuple[bool, ...]:
        """Per-character italic flags, aligned with :attr:`plain_text`."""
        return tuple(style.italic for style in _per_char_styles(self))

    @property
    def underline_flags(self) -> Tuple[bool, ...]:
        """Per-character underline flags, aligned with :attr:`plain_text`."""
        return tuple(style.underline for style in _per_char_styles(self))

    @property
    def strikethrough_flags(self) -> Tuple[bool, ...]:
        """Per-character strikethrough flags, aligned with :attr:`plain_text`."""
        return tuple(style.strikethrough for style in _per_char_styles(self))

    @property
    def bold_flags(self) -> Tuple[bool, ...]:
        """Per-character bold flags, aligned with :attr:`plain_text`."""
        return tuple(style.bold for style in _per_char_styles(self))

    @property
    def scale_values(self) -> Tuple[float, ...]:
        """Per-character ``<scale:N>`` factors, aligned with :attr:`plain_text`.

        ``1.0`` (:data:`UNSET_SCALE`) marks an unscaled character.
        """
        return tuple(style.scale for style in _per_char_styles(self))

    @property
    def sup_sub_values(self) -> Tuple[Optional[SupSub], ...]:
        """Per-character ``<sup>``/``<sub>`` shifts, aligned with :attr:`plain_text`.

        ``None`` marks an unmarked character. Mirrors :attr:`scale_values`
        so the pipeline derives each character's downscale and baseline
        shift from the style (never a stored positional array).
        """
        return tuple(style.sup_sub for style in _per_char_styles(self))

    @property
    def small_caps_flags(self) -> Tuple[bool, ...]:
        """Per-character ``<sc>`` small-caps flags, aligned with :attr:`plain_text`.

        Mirrors :attr:`underline_flags` / :attr:`strikethrough_flags`: the
        selection is DERIVED from the runs, so a pre-pass that rewrites the
        line's text (``with_markup``, the line-content reflow) keeps every
        run on its own style.
        """
        return tuple(style.small_caps for style in _per_char_styles(self))

    @property
    def font_values(self) -> Tuple[Optional[str], ...]:
        """Per-character ``<f:...>`` font names, aligned with :attr:`plain_text`.

        ``None`` at every position the line's own cascaded ``font`` engraves
        (every character outside an ``<f:...>`` span); the canonical font name
        inside one. The per-character sibling of :attr:`italic_flags`, derived
        from the runs like every other flag array, so a pre-pass that rewrites
        the line's text (``with_markup``, the line-content reflow) keeps every
        run on its own font.
        """
        return tuple(style.font for style in _per_char_styles(self))

    @property
    def cutter_values(self) -> Tuple[Optional[float], ...]:
        """Per-character ``<c:...>`` cutter diameters, aligned with :attr:`plain_text`.

        ``None`` at every position the line's own cascaded cutter engraves
        (every character outside an ``<c:...>`` span); the requested cutter
        diameter in inches inside one. The per-character sibling of
        :attr:`font_values`, derived from the runs like every other flag
        array, so a pre-pass that rewrites the line's text (``with_markup``,
        the line-content reflow) keeps every run on its own tool.
        """
        return tuple(style.cutter for style in _per_char_styles(self))

    @property
    def original_cutter_flags(self) -> Tuple[bool, ...]:
        """Per-character ``<oc>`` flags, aligned with :attr:`plain_text`.

        ``True`` at every position the character is wrapped in an
        ``<oc>...</oc>`` span (and therefore engraves with the line's own
        plain cutter, immune to markup-induced cutter changes). Mirrors
        :attr:`bold_flags`: the selection is DERIVED from the runs, so a
        pre-pass that rewrites the line's text (``with_markup``, the
        line-content reflow) keeps every run pinned.
        """
        return tuple(style.original_cutter for style in _per_char_styles(self))

    @property
    def v_center_flags(self) -> Tuple[bool, ...]:
        """Per-character ``<vc>`` vertical-centering flags, aligned with
        :attr:`plain_text`.

        ``True`` at every position the character is wrapped in a
        ``<vc>...</vc>`` span (and therefore engraves raised or lowered so
        its ink is centred between the baseline and the capline). Mirrors
        :attr:`original_cutter_flags`: the selection is DERIVED from the
        runs, so a pre-pass that rewrites the line's text (``with_markup``,
        the line-content reflow) keeps every run centred.
        """
        return tuple(style.v_center for style in _per_char_styles(self))

    @property
    def text_color_values(self) -> Tuple[Optional[str], ...]:
        """Per-character ``<tc:...>`` stroke-color names, aligned with
        :attr:`plain_text`.

        ``None`` at every position the line's own cascaded ``text_color``
        engraves (every character outside a ``<tc:...>`` span); the canonical
        color name inside one. The per-character sibling of
        :attr:`font_values`, derived from the runs like every other flag
        array, so a pre-pass that rewrites the line's text (``with_markup``,
        the line-content reflow) keeps every run on its own layer.
        """
        return tuple(style.text_color for style in _per_char_styles(self))

    @property
    def toolpath_refs(self) -> Tuple[Optional[ToolpathRef], ...]:
        """Per-character ``<toolpath>`` refs, aligned with :attr:`plain_text`.

        ``None`` at every ordinary character; the slot's
        :class:`ToolpathRef` at the marker character
        (:data:`TOOLPATH_MARKER`) the tag emitted in its place. The
        per-character sibling of :attr:`font_values` / :attr:`cutter_values`:
        DERIVED from the runs, so a pre-pass that rewrites the line's text
        (``with_markup``, the line-content reflow) keeps every slot on its own
        ref -- never a stored positional array that goes stale when words move.
        """
        return tuple(style.toolpath for style in _per_char_styles(self))

    @property
    def cutter_buffer_values(self) -> Tuple[Optional[float], ...]:
        """Per-character ``<cb:...>`` kerf buffer overrides, aligned with
        :attr:`plain_text`.

        ``None`` at every position the line's own cascaded buffer applies
        (every character outside a ``<cb:...>`` span); the override value in
        inches inside one. The per-character sibling of :attr:`cutter_values`,
        derived from the runs like every other flag array, so a pre-pass that
        rewrites the line's text (``with_markup``, the line-content reflow)
        keeps every run on its own buffer.
        """
        return tuple(style.cutter_buffer for style in _per_char_styles(self))

    @property
    def dynamic_space_fractions(self) -> Tuple[float, ...]:
        """Per-character ``<space>`` minimum widths, aligned with
        :attr:`plain_text`.

        The value is the gap's minimum width as a fraction of one normal space
        advance at a marker, and :data:`UNSET_SPACE_FRACTION` (negative) at
        every UNMARKED position -- the per-character sibling of
        :attr:`cutter_buffer_values` and :attr:`kern_values`. The sentinel is
        NOT normalised to ``0.0`` here: ``<space:0>`` is a legal marker whose
        minimum IS ``0.0``, so no non-negative value can mean "not a gap", and a
        consumer that read ``0.0`` as "unmarked" would collapse every word space
        of every line that carries one marker. The list is DERIVED from the
        runs, so a pre-pass that rewrites the line's text (``with_markup``, the
        line-content reflow) keeps every marker on its own gap. A marker's
        character is always an ordinary space (the marker
        :data:`SELF_CLOSING_MARKER`), so the array is the exact set of gaps the
        pipeline widens, and consecutive markers stay consecutive
        (``<space><space>`` = one gap, two slots), which preserves the 1:1
        character/glyph-group mapping.
        """
        return tuple(style.dynamic_space for style in _per_char_styles(self))

    @property
    def kern_values(self) -> Tuple[int, ...]:
        """Per-character signed manual-kern marker counts, aligned with
        :attr:`plain_text`.

        ``0`` at every position no ``kern_pos_string`` / ``kern_neg_string``
        marker precedes; ``+1`` per positive marker, ``-1`` per negative
        marker (adjacent markers accumulate). The marker strings themselves
        never appear in :attr:`plain_text` -- :func:`parse_markup` strips
        them -- so this array is the exact per-character cursor-delta the
        pipeline multiplies by ``kern_width_fraction * cap height``. Mirrors
        :attr:`scale_values`: the count rides the runs, so a pre-pass that
        rewrites the line's text (``with_markup``, the line-content reflow)
        keeps every marker on its own character.
        """
        return tuple(style.kern for style in _per_char_styles(self))


@dataclass(frozen=True)
class Piece:
    """A whitespace-free styled fragment of one word (reflow token part)."""

    text: str
    style: Style = PLAIN


@dataclass(frozen=True)
class StyledWord:
    """One whitespace-delimited styled word of a parsed line.

    Attributes:
        pieces: The word's styled fragments (one per style change). A
            single piece means the word is style-uniform.
        text: The word's plain text (all pieces concatenated).
    """

    pieces: Tuple[Piece, ...]
    text: str

    @property
    def style(self) -> Style:
        """The style of the word's first piece.

        Words are style-uniform whenever :func:`style_boundaries` shows no
        style change inside a word, which is the guard the reflow enforces.
        """
        return self.pieces[0].style


def _merge_runs(runs: Sequence[Run]) -> Tuple[Run, ...]:
    """Merge adjacent runs sharing a style and drop empty runs.

    Args:
        runs: Runs in document order (may contain empties / neighbours with
            equal styles produced by the scanner).

    Returns:
        A minimal tuple of runs; never contains empty runs, and no two
        adjacent runs share a style.
    """
    merged: List[Run] = []
    for run in runs:
        if not run.text:
            continue
        if merged and merged[-1].style == run.style:
            merged[-1] = Run(merged[-1].text + run.text, run.style)
        else:
            merged.append(run)
    return tuple(merged)


def _per_char_styles(styled: StyledText) -> Tuple[Style, ...]:
    """Expand :attr:`StyledText.runs` into one style per plain-text character."""
    styles: List[Style] = []
    for run in styled.runs:
        styles.extend([run.style] * len(run.text))
    return tuple(styles)


def _strip_kern_markers(
    runs: Sequence[Run],
    kern_pos: Optional[str],
    kern_neg: Optional[str],
) -> Tuple[Tuple[Run, ...], int]:
    """Strip manual-kern marker strings from runs, attaching signed counts.

    Runs the leftmost-first scan over the runs' concatenated plain text:
    every ``kern_pos`` occurrence counts ``+1`` and every ``kern_neg``
    occurrence counts ``-1`` (checked in that order, so a positive marker
    wins a shared prefix). The marker characters are REMOVED from the text
    and the accumulated count attaches to the style of the next
    NON-SPACE character (``Style.kern``), so ``plain_text`` stays
    marker-free and every per-character array keeps its 1:1 alignment.
    A marker with no following non-space character (end of line, or only
    whitespace to the end) is dropped -- there is nothing to kern.

    Args:
        runs: The merged runs from the tag scan (document order).
        kern_pos: The positive marker string, or ``None`` (off).
        kern_neg: The negative marker string, or ``None`` (off).

    Returns:
        ``(stripped_runs, removed_characters)`` -- the runs rebuilt after
        the removal (adjacent equal styles merged), and the number of
        characters removed (0 means the line carried no markers, so callers
        keep the historical bit-identical path).
    """
    plain = "".join(run.text for run in runs)
    styles: List[Style] = []
    for run in runs:
        styles.extend([run.style] * len(run.text))
    kept_chars: List[str] = []
    kept_styles: List[Style] = []
    pending = 0
    removed = 0
    index = 0
    length = len(plain)
    while index < length:
        if kern_pos and plain.startswith(kern_pos, index):
            pending += 1
            removed += len(kern_pos)
            index += len(kern_pos)
            continue
        if kern_neg and plain.startswith(kern_neg, index):
            pending -= 1
            removed += len(kern_neg)
            index += len(kern_neg)
            continue
        style = styles[index]
        if pending and not plain[index].isspace():
            style = replace(style, kern=style.kern + pending)
            pending = 0
        kept_chars.append(plain[index])
        kept_styles.append(style)
        index += 1
    # A trailing marker (pending != 0) has no following non-space character:
    # dropped, exactly like a marker at the very end of the line.
    merged: List[Run] = []
    for char, style in zip(kept_chars, kept_styles):
        if merged and merged[-1].style == style:
            merged[-1] = Run(merged[-1].text + char, style)
        else:
            merged.append(Run(char, style))
    return tuple(merged), removed


def split_brackets(html_brackets: str) -> Tuple[str, str]:
    """Split an ``html_brackets`` value into its left/right delimiters.

    The value is an even-length string whose first half is the left
    delimiter and second half the right delimiter (the schema validator is
    the authority on well-formedness; this helper only splits).

    Args:
        html_brackets: The configured bracket pair (even length, halves
            differing).

    Returns:
        The ``(left, right)`` delimiter pair.

    Raises:
        ValueError: If the length is odd (direct API callers bypassing the
            schema validator).
    """
    if len(html_brackets) % 2 != 0:
        raise ValueError(
            f"html_brackets must have an even number of characters; got {html_brackets!r}"
        )
    half = len(html_brackets) // 2
    return html_brackets[:half], html_brackets[half:]


def parse_markup(
    text: str,
    left: str = "<",
    right: str = ">",
    font_resolver: Optional[Callable[[str], str]] = None,
    kern_pos: Optional[str] = None,
    kern_neg: Optional[str] = None,
    color_resolver: Optional[Callable[[str], str]] = None,
    toolpath_resolver: Optional[Callable[[str], str]] = None,
) -> StyledText:
    """Parse one text line's raw text into styled runs.

    Delimiters are literal strings (the two halves of ``html_brackets``).
    Scanning is leftmost-first: at each left delimiter, the body up to the
    first right delimiter is a tag only when it matches a registered tag
    name (open) or ``/name`` (close); any other body -- and any left
    delimiter with no right delimiter after it -- is literal text.

    One tag shape has no ``:args`` form: the **attribute list**
    ``<toolpath="art/logo.plt" scale=0.5 rotation=90 translate_y=0.1>``
    (``TagSpec.accepts_attributes``). Its body is a tag only when the name is a
    registered attribute tag AND the whole body fullmatches the ``key=value``
    grammar (pairs separated by whitespace; a value is double-quoted -- spaces
    allowed -- single-quoted, or a bare token with no space, quote, ``<`` or
    ``>``). The bare ``<toolpath>`` and the ``name:args`` form are literal text:
    the attribute list is that tag's ONLY markup shape, so a malformed payload
    can never silently engrave as literal text on a line that clearly meant a
    slot -- it raises :class:`MarkupError` at parse time (fail-loud, like a bad
    ``<scale:abc>``). Like the other value tags it is self-closing: the tag
    marks ONE slot character (see :data:`TOOLPATH_MARKER`), never a span.

    After the tag scan, the manual-kern marker strings (``kern_pos`` /
    ``kern_neg``, the cascading ``kern_pos_string`` / ``kern_neg_string``
    fields) are stripped from the literal text by
    :func:`_strip_kern_markers`: every occurrence is REMOVED and a signed
    count attaches to the following character's :attr:`Style.kern` (the
    pipeline turns the count into a cursor shift). Because stripping runs
    AFTER the scan, a marker only matches literal text -- ``<->`` is a legal
    marker (unregistered body), while a marker that is itself a registered
    tag (``<s>``) is consumed as markup and never strips (the schema
    validator rejects such a marker at spec level).

    Args:
        text: The raw line text (may contain markup).
        left: Left delimiter (first half of ``html_brackets``).
        right: Right delimiter (second half of ``html_brackets``).
        font_resolver: Optional ``(decoded name -> canonical name)`` mapping
            applied to every ``<f:...>`` argument at open time (the stack
            stores the canonical name, so the crossing-close replay reuses it
            for free). The pipeline injects the font-catalog lookup; markup.py
            imports no pipeline module, so an unknown font name raises
            :class:`MarkupError` here (fail-loud, like an unclosed tag). A
            resolver's own :class:`ValueError` is wrapped. ``None`` (direct
            API / test callers) keeps the decoded argument verbatim.
        kern_pos: The positive manual-kern marker string
            (``kern_pos_string``), or ``None`` (disabled).
        kern_neg: The negative manual-kern marker string
            (``kern_neg_string``), or ``None`` (disabled).
        color_resolver: Optional ``(raw color name -> canonical color name)``
            mapping applied to every ``<tc:...>`` argument at open time (the
            stack stores the canonical name, so the crossing-close replay
            reuses it for free). The pipeline injects the ``TextColor``
            lookup (full name or 1-letter abbreviation, case-insensitive);
            markup.py imports no pipeline module, so an unknown color -- or
            the implicit ``none`` -- raises :class:`MarkupError` here
            (fail-loud, like an unclosed tag). A resolver's own
            :class:`ValueError` is wrapped. ``None`` (direct API / test
            ``None`` (direct API / test callers) keeps the raw argument verbatim.
        toolpath_resolver: Optional ``(raw path -> canonical path)`` mapping
            applied to every ``<toolpath>`` payload's path at parse time (the
            ``<f:...>``/``<tc:...>`` resolver mirror). The pipeline injects the
            job-spec-relative lookup
            (:func:`plt_optimizer.generate.toolpath.resolve_toolpath_path`)
            plus an existence check, so the ref carries a file the pipeline can
            actually open, a missing file is a :class:`MarkupError` naming the
            tag position (fail-loud), and :func:`serialize_runs` re-emits the
            canonical path (the reflow round-trip resolves a canonical path to
            identity). ``None`` (direct
            API, the digest canonicalizer, the line-content reflow) keeps the
            authored path verbatim -- the markup package stays free of pipeline
            imports and of file-system access.

    Returns:
        The parsed :class:`StyledText`. A text with no parsed tag returns a
        single plain run with ``has_markup=False``. Stripping at least one
        kern marker sets ``has_markup=True`` (the line's runs carry
        :attr:`Style.kern` counts, so it must route through the exact
        per-character render path, the ``enforce_cap_line`` gate
        precedent).

    Crossing spans are legal: a close tag closes the most recent open tag
    with that name (not necessarily the innermost), and each tag applies to
    its own open..close range, so the style of a character is the
    intersection of the spans covering it (HTML-style).

    Raises:
        MarkupError: If a close tag's name was never opened, a registered
            close tag appears with no open tag at all, or an open tag is
            never closed.
        ValueError: If ``left``/``right`` are empty or identical (schema
            validation is the real gate; this guards direct API callers).
    """
    if not left or not right:
        raise ValueError("markup delimiters must be non-empty strings")
    if left == right:
        raise ValueError("markup left and right delimiters must differ")

    runs: List[Run] = []
    # Open tags (innermost last): (name, argument, open pos). The close
    # branch replays the remaining opens to rebuild the active style, so
    # the argument rides the stack.
    stack: List[Tuple[str, str, int]] = []
    current = PLAIN
    cursor = 0
    length = len(text)
    has_markup = False

    def flush(upto: int, style: Style) -> None:
        if upto > cursor:
            runs.append(Run(text[cursor:upto], style))

    while cursor < length:
        open_at = text.find(left, cursor)
        if open_at < 0:
            break
        close_at = text.find(right, open_at + len(left))
        if close_at < 0:
            break  # No closing delimiter: the remainder is literal text.
        body = text[open_at + len(left) : close_at]

        close_match = _CLOSE_RE.fullmatch(body)
        open_match = _OPEN_RE.fullmatch(body)
        # The attribute-form match (``name="value" key=value``); stays None for
        # every ``name``/``name:args``/``/name`` body, so existing tags scan
        # exactly as before.
        attr_match: Optional[re.Match[str]] = None
        is_close = close_match is not None
        spec: Optional[TagSpec] = None
        if not is_close and open_match is not None:
            spec = TAG_REGISTRY.get(open_match.group(1))
            if spec is not None and open_match.group(2) is not None:
                if not spec.accepts_args:
                    # ``name:args`` on a tag that takes no args is not markup.
                    spec = None
            elif spec is not None and spec.accepts_args and not spec.args_optional:
                # A bare ``<name>`` on a mandatory-arg tag is not markup --
                # the value is mandatory (``<scale>`` engraves literally).
                # An ``args_optional`` tag (``<sup>``) keeps the bare form:
                # ``apply`` receives ``""`` and derives its value.
                spec = None
            elif (
                spec is not None
                and spec.accepts_attributes
                and (open_match.group(2) is None or not spec.args_optional)
            ):
                # An attribute-form tag (``toolpath``) is markup ONLY as an
                # attribute list: the bare ``<toolpath>`` and ``<toolpath:x>``
                # are not markup (``args_optional`` is False by registration,
                # so both shapes land here). A body that merely starts with the
                # name -- ``<toolpath=>``, ``<toolpath = "a">`` -- matches
                # neither grammar and engraves literally like any non-tag body.
                spec = None
        if spec is None and not is_close and open_match is None:
            # The attribute list: ``name="value" key=value ...``. Legal only for
            # a registered attribute tag, so every existing tag's scanning is
            # untouched (their bodies never reach this branch as a match).
            attr_match = _ATTR_LIST_RE.fullmatch(body)
            if attr_match is not None:
                candidate = TAG_REGISTRY.get(attr_match.group("key"))
                if candidate is not None and candidate.accepts_attributes:
                    spec = candidate

        if spec is None and not is_close:
            # Not markup at all (unregistered name, non-tag body): the left
            # delimiter is literal; keep scanning after it (leftmost wins).
            flush(open_at, current)
            runs.append(Run(left, current))
            cursor = open_at + len(left)
            continue

        if (
            spec is None
            and is_close
            and close_match is not None
            and (close_spec := TAG_REGISTRY.get(close_match.group(1))) is not None
            and close_spec.self_closing
        ):
            # ``</space>``: a self-closing tag has no close form, so the tag is
            # LITERAL text (the unregistered-close rule). ``has_markup`` stays
            # untouched -- a literal contributes no markup.
            flush(open_at, current)
            runs.append(Run(text[open_at : close_at + len(right)], current))
            cursor = close_at + len(right)
            continue

        flush(open_at, current)
        if is_close:
            assert close_match is not None
            name = close_match.group(1)
            if name not in TAG_REGISTRY:
                # Close tag for an unregistered name: literal text (its open
                # counterpart was literal too, by the rule above).
                runs.append(Run(text[open_at : close_at + len(right)], current))
                cursor = close_at + len(right)
                continue
            if not stack:
                raise MarkupError(
                    f"Unexpected closing tag {left}/{name}{right} at position "
                    f"{open_at} in text {text!r} (no matching open tag)."
                )
            # The most recent open tag with this name (crossing spans are
            # legal: the close need not meet the innermost opener). The
            # earliest match scanning from the top is the LAST open with
            # the name, so a duplicate open (``<i>a<i>b</i>c</i>``) closes
            # its innermost instance.
            open_index = -1
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0] == name:
                    open_index = index
                    break
            if open_index < 0:
                raise MarkupError(
                    f"Closing tag {left}/{name}{right} at position {open_at} "
                    f"in text {text!r} never opened (no open {left}{name}{right} "
                    f"to close)."
                )
            stack.pop(open_index)
            # Rebuild the active style by replaying the remaining opens onto
            # PLAIN. Invariant: ``current`` is always the replay of the stack
            # (each open composes onto the replay of its prefix), so the
            # replay reproduces the pre-close style minus the closed tag
            # exactly -- for the innermost close AND for crossing closes.
            current = PLAIN
            for open_name, open_arg, _ in stack:
                current = TAG_REGISTRY[open_name].apply(current, open_arg)
        else:
            assert spec is not None
            # The argument is the ``name:args`` payload, or -- for an
            # attribute-form tag -- the whole body (the attribute list, which
            # fullmatched before this branch was reached).
            if spec.accepts_attributes:
                # An attribute spec is ONLY ever set from the fullmatch above, so
                # the payload is the whole body (the attribute list). The
                # assertion states that invariant for the type checker.
                assert attr_match is not None
                open_arg = body
            else:
                open_arg = open_match.group(2) if open_match is not None else ""
            if spec.name == _FONT_TAG and font_resolver is not None:
                # Canonicalize at open time; the stack carries the canonical
                # name, so every replay (crossing closes) reproduces it
                # without re-resolving. Decoding (+ -> space) happens in
                # apply; canonical font names contain no '+', so decoding a
                # canonical name is the identity (idempotency preserved).
                try:
                    open_arg = font_resolver(_parse_font_arg(open_arg))
                except (MarkupError, ValueError) as exc:
                    raise MarkupError(
                        f"Invalid tag {left}{body}{right} at position "
                        f"{open_at} in text {text!r}: {exc}"
                    ) from None
            if spec.name == _TEXT_COLOR_TAG and color_resolver is not None:
                # The <tc:color> mirror of the font resolver: canonicalize
                # (and validate) at open time so the stack carries the
                # canonical full name, every replay reuses it, and
                # serialize_runs re-emits the canonical form (the reflow
                # round-trip resolves a canonical name to identity).
                try:
                    open_arg = color_resolver(_parse_text_color_arg(open_arg))
                except (MarkupError, ValueError) as exc:
                    raise MarkupError(
                        f"Invalid tag {left}{body}{right} at position "
                        f"{open_at} in text {text!r}: {exc}"
                    ) from None
            if spec.name == TOOLPATH_TAG and toolpath_resolver is not None:
                # The <toolpath> mirror of the font/color resolvers: canonicalize
                # the payload's PATH at parse time (validating the whole payload
                # on the way) so the ref carries a file the pipeline can open,
                # a missing file fails loud with the tag position, and
                # serialize_runs re-emits the canonical path for the reflow.
                try:
                    ref = ToolpathRef.from_arg(open_arg)
                    open_arg = replace(ref, path=toolpath_resolver(ref.path)).to_arg()
                except (MarkupError, ValueError) as exc:
                    raise MarkupError(
                        f"Invalid tag {left}{body}{right} at position "
                        f"{open_at} in text {text!r}: {exc}"
                    ) from None
            if spec.self_closing:
                # A self-closing tag has no span: it marks ONE character in
                # place of its own text and never touches the stack (nothing
                # closes it), so the unclosed-tag check and the crossing-close
                # replay are untouched. The style of the marker is the tag
                # applied to the CURRENT style (the enclosing spans ride it),
                # with the tag's own argument (``<space:2>`` sizes the gap;
                # the bare form passes "" and derives its default).
                try:
                    marker_style = spec.apply(current, open_arg)
                except (MarkupError, ValueError) as exc:
                    raise MarkupError(
                        f"Invalid tag {left}{body}{right} at position "
                        f"{open_at} in text {text!r}: {exc}"
                    ) from None
                # A self-closing tag marks ONE character in place of its text.
                # <space> marks a real space (a gap, a legal soft break); an
                # inline <toolpath> marks TOOLPATH_MARKER, a NON-whitespace
                # sentinel, so the composed walker kerns the slot as ink
                # instead of treating it as a space advance.
                runs.append(Run(spec.slot_marker, marker_style))
                has_markup = True
                cursor = close_at + len(right)
                continue
            stack.append((spec.name, open_arg, open_at))
            try:
                current = spec.apply(current, open_arg)
            except MarkupError as exc:
                raise MarkupError(
                    f"Invalid tag {left}{body}{right} at position {open_at} in text {text!r}: {exc}"
                ) from None
        has_markup = True
        cursor = close_at + len(right)

    flush(length, current)

    if stack:
        name, _, open_pos = stack[-1]
        raise MarkupError(
            f"Unclosed tag {left}{name}{right} at position {open_pos} in text {text!r}."
        )

    merged = _merge_runs(runs)
    if kern_pos or kern_neg:
        merged, removed = _strip_kern_markers(merged, kern_pos, kern_neg)
        if removed:
            has_markup = True
    plain = "".join(run.text for run in merged)
    return StyledText(runs=merged, plain_text=plain, has_markup=has_markup)


def serialize_runs(
    runs: Sequence[Run],
    left: str = "<",
    right: str = ">",
    kern_pos: Optional[str] = None,
    kern_neg: Optional[str] = None,
) -> str:
    """Rebuild raw markup text from styled runs (minimal tag nesting).

    Walks the runs with a tag stack: at each style change, registered tags
    whose :attr:`TagSpec.is_active` predicate holds in the target style are
    opened (registry order) and tags no longer active are closed (LIFO,
    newest first). Flag tags emit ``<name>``; an :attr:`accepts_args` tag
    re-emits its canonical value through :attr:`TagSpec.arg`
    (``<scale:0.5>``), so the line-content reflow round-trips the argument
    through the raw text. The nesting order the registry defines re-parses
    to the same runs.

    A run whose style carries a nonzero :attr:`Style.kern` count re-emits
    ``abs(kern)`` copies of the marker string before the run's text (the
    positive string for ``kern > 0``, the negative for ``kern < 0``), so a
    manual-kern marker survives the reflow's raw-text round-trip (the
    ``<scale:N>`` argument-serializer precedent). The markers emit INSIDE
    the run's open tags, immediately before its text: re-parsing strips
    them from the literal span and re-attaches the count to the following
    character, reproducing the runs exactly. ``kern_pos``/``kern_neg``
    ``None`` (the direct-API default) drops a kern count with no marker to
    emit -- callers round-tripping kerned text must pass the strings.

    A run whose style carries :attr:`Style.dynamic_space` is a ``<space>``
    marker: the tag emits ONCE PER MARKER CHARACTER and the run's own space
    text is suppressed (``hello<space>world``, never ``hello<space> world``).
    The self-closing entry stays on the stack after the run (it marks text, it
    does not wrap it), so the span tags opened for the same style close in
    their normal LIFO position, and the final drain skips it -- nothing closes
    a self-closing tag.

    Args:
        runs: The runs to serialize (document order).
        left: Left delimiter to emit.
        right: Right delimiter to emit.
        kern_pos: The positive manual-kern marker string to re-emit.
        kern_neg: The negative manual-kern marker string to re-emit.

    Returns:
        The raw markup text (no tags when every run is :data:`PLAIN`).
    """
    out: List[str] = []
    open_tags: List[str] = []  # LIFO stack of open tag names
    open_styles: List[Style] = []  # style active inside each open tag

    for run in runs:
        if not run.text:
            continue
        # Non-empty when a self-closing tag emitted this run's marker text
        # itself (see the self-closing branch below) -- the run's own text is
        # then suppressed.
        slot_text = ""
        # Close tags (LIFO) whose style is not the target style. A
        # self-closing entry is NOT popped here: it has no close form, and the
        # marker run it was pushed for is always the run right below it on the
        # stack, so the span above it closes first (LIFO) and its own entry is
        # dropped by the pop loop at the end of the run's text.
        while open_tags and open_styles[-1] != run.style:
            top = open_tags.pop()
            open_styles.pop()
            if TAG_REGISTRY[top].self_closing:
                continue
            out.append(f"{left}/{top}{right}")
        # The style active on the stack after the closes above; the opens
        # below compose onto it, so each tag's "already active?" test reads
        # the stack as it stands -- not the style a sibling open just
        # produced (which would hide a tag nested inside an earlier one).
        current = open_styles[-1] if open_styles else PLAIN
        # Open registered tags missing for the target style (registry order).
        for spec in TAG_REGISTRY.values():
            if not spec.is_active(run.style):
                continue  # Tag not active in the target style.
            if spec.is_active(current):
                continue  # Already active on the current stack.
            if spec.self_closing:
                # A self-closing tag has no span to open: emit ONE tag per
                # marker character of this run and suppress the marker text
                # itself (``hello<space>world``, never ``hello<space> world``) --
                # the tag IS the marker. An attribute-form tag (``toolpath``)
                # emits its canonical payload and drops the slot character,
                # which re-parses 1:1 from the tag (the parser re-inserts it), so
                # the slot's position -- the 1:1 glyph-group mapping and every
                # per-character array -- survives the round trip. Pushing the run's style on the stack
                # keeps a later run of the same style from re-emitting the tag
                # (the stack is emptied at the end of every call, so the
                # per-call marker count is exact -- and a self-closing tag can
                # only ever be active on a marker run: the parser emits the
                # flag on nothing else). An attribute-form tag spells its
                # canonical payload (``<toolpath="a.plt" scale=0.5>``) so the
                # slot's whole pose round-trips through the raw text.
                if spec.accepts_attributes and spec.arg is not None:
                    # The canonical payload already spells ``name=value`` pairs
                    # (the tag's namesake attribute IS the path), so it emits
                    # directly between the delimiters, followed by the slot
                    # character: ``<toolpath="a.plt" scale=0.5>\x00``.
                    out.append(f"{left}{spec.arg(run.style)}{right}" * len(run.text))
                    slot_text = spec.slot_marker * len(run.text)
                else:
                    out.append(f"{left}{spec.name}{right}" * len(run.text))
                open_tags.append(spec.name)
                open_styles.append(run.style)
                # The stack style is NOT mutated: a self-closing tag has no
                # span effect, so the tags opened around it keep seeing the
                # surrounding style and are not re-emitted for the marker.
                continue
            arg_text = spec.arg(run.style) if spec.arg is not None else ""
            # An empty canonical arg is the bare form (``<sup>`` derives its
            # value), so no ``:arg`` is emitted -- ``scale``'s canonical arg
            # is never empty while active.
            name = f"{spec.name}:{arg_text}" if spec.accepts_args and arg_text else spec.name
            out.append(f"{left}{name}{right}")
            open_tags.append(spec.name)
            open_styles.append(run.style)
            current = spec.apply(current, arg_text)
        if run.style.kern:
            marker = kern_pos if run.style.kern > 0 else kern_neg
            if marker:
                out.append(marker * abs(run.style.kern))
        if run.style.has_dynamic_space or slot_text:
            continue  # The marker text was spelled by the self-closing tag above.
        # A <toolpath> marker is NOT suppressed the way the <space> marker is:
        # the slot character is what every per-character array (cutters, colors,
        # the 1:1 glyph-group mapping) is aligned to, so it stays in the
        # round-tripped text and re-parses to exactly one slot.
        out.append(run.text)
    while open_tags:
        top = open_tags.pop()
        open_styles.pop()
        if TAG_REGISTRY[top].self_closing:
            continue  # Nothing closes a self-closing tag.
        out.append(f"{left}/{top}{right}")
    return "".join(out)


def serialize_word(
    word: StyledWord,
    left: str = "<",
    right: str = ">",
    kern_pos: Optional[str] = None,
    kern_neg: Optional[str] = None,
) -> str:
    """Serialize one styled word back to raw markup text.

    A style-uniform word becomes ``<i>word</i>`` (italic) or the bare word
    (plain); a multi-piece word serializes each piece with its own tags, so
    the result re-parses to the same pieces. The line-content reflow uses
    this to move styled words between lines as atomic tokens.

    Args:
        word: The styled word to serialize.
        left: Left delimiter to emit.
        right: Right delimiter to emit.
        kern_pos: The positive manual-kern marker string to re-emit.
        kern_neg: The negative manual-kern marker string to re-emit.

    Returns:
        The raw markup text of the word.
    """
    runs = [Run(piece.text, piece.style) for piece in word.pieces]
    return serialize_runs(runs, left, right, kern_pos, kern_neg)


def split_styled_words(styled: StyledText) -> Tuple[StyledWord, ...]:
    """Split a parsed line into whitespace-delimited styled words.

    Whitespace is dropped (the reflow joins words on a single space,
    matching the plain-text ``" ".join(words)`` rebuild). A word carries one
    :class:`Piece` per style change; :func:`style_boundaries` tells callers
    whether any tag span crossed a word boundary.

    Args:
        styled: The parsed line.

    Returns:
        The words in document order (empty when the line is blank).
    """
    styles = _per_char_styles(styled)
    plain = styled.plain_text
    words: List[StyledWord] = []
    index = 0
    length = len(plain)
    while index < length:
        while index < length and plain[index].isspace():
            index += 1
        if index >= length:
            break
        start = index
        pieces: List[Piece] = []
        while index < length and not plain[index].isspace():
            style = styles[index]
            piece_start = index
            while index < length and not plain[index].isspace() and styles[index] == style:
                index += 1
            pieces.append(Piece(plain[piece_start:index], style))
        words.append(StyledWord(pieces=tuple(pieces), text=plain[start:index]))
    return tuple(words)


def split_styled_words_with_separators(
    styled: StyledText,
) -> Tuple[Tuple[StyledWord, ...], Tuple[Style, ...]]:
    """Split a parsed line into styled words plus the styles of their separators.

    The line-content reflow joins words with a single space; a tag span that
    covers a space (``<u>foo bar</u>``) styles that space, and a plain
    ``" ".join`` of per-word serialized tokens would drop it (the joined
    space becomes unstyled, so a ``<u>`` run splits in two). This variant
    returns the separator styles alongside the words so the reflow can rebuild
    the text with a :func:`serialize_runs` pass that keeps the span continuous.

    Separators are runs of whitespace between words, each collapsed to a
    single space (matching the reflow's join): the returned tuple has exactly
    ``len(words) - 1`` entries, the style of the whitespace between
    consecutive words. Leading/trailing whitespace is dropped. Whitespace
    inside a tag span carries that span's style; whitespace between two
    differently styled words carries the PLAIN style.

    Args:
        styled: The parsed line.

    Returns:
        ``(words, separator_styles)`` in document order.
    """
    styles = _per_char_styles(styled)
    plain = styled.plain_text
    words: List[StyledWord] = []
    separators: List[Style] = []
    index = 0
    length = len(plain)
    while index < length:
        while index < length and plain[index].isspace():
            index += 1
        if index >= length:
            break
        if words:
            # The whitespace run just skipped is this word's separator; its
            # style is the style of its first character (a run of whitespace
            # inside one tag span is style-uniform, and a boundary between
            # differently styled words is PLAIN on the space itself).
            separators.append(styles[index - 1])
        start = index
        pieces: List[Piece] = []
        while index < length and not plain[index].isspace():
            style = styles[index]
            piece_start = index
            while index < length and not plain[index].isspace() and styles[index] == style:
                index += 1
            pieces.append(Piece(plain[piece_start:index], style))
        words.append(StyledWord(pieces=tuple(pieces), text=plain[start:index]))
    return tuple(words), tuple(separators)


def style_boundaries(styled: StyledText) -> Tuple[int, ...]:
    """Plain-text indices at which the active style changes.

    The line-content reflow uses this as a scope guard: a style change at
    index ``i`` means a tag span starts (``style[i]`` italic, ``style[i-1]``
    plain) or ends (the reverse) *between* characters ``i-1`` and ``i``. A
    boundary inside a word (no whitespace at ``i-1``/``i``) means a span
    crosses a word boundary, which makes that group's reflow a no-op,
    because words move between lines as atomic tokens.

    Args:
        styled: The parsed line.

    Returns:
        Ascending indices ``i`` where ``style[i] != style[i - 1]``
        (empty for a plain line).
    """
    styles = _per_char_styles(styled)
    return tuple(i for i in range(1, len(styles)) if styles[i] != styles[i - 1])
