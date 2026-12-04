"""Unit tests for the word-level line-content reflow pre-pass.

``plt_optimizer.generate.line_content`` finds maximal runs of consecutive text
lines that enable ``optimize_line_content``, measures every candidate word on
every line's typography, and repartitions the group's words (word order kept,
only the line breaks move) so the widest line is as narrow as possible. The
tests inject a fake width probe (no matplotlib), so the grouping, the DP
partition, the space-advance measurement and the scope guards are pinned
directly.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

import pytest

from plt_optimizer.generate.collision.detection import LabelRenderError
from plt_optimizer.generate.cutter_downsize import ScaleProbe
from plt_optimizer.generate.label_renderer import (
    _dynamic_space_fractions,
    _render_text_local_with_bounds,
)
from plt_optimizer.generate.line_content import (
    LineWidthProbe as _LineWidthProbe,
)
from plt_optimizer.generate.line_content import (
    _join_tokens,
    _marked_junctions,
    _measure_space_advance,
    _partition_cost,
    _partition_words,
    _reflow_groups,
    _reflow_label,
    _word_tokens,
    apply_line_content_reflow,
)
from plt_optimizer.generate.markup import (
    PLAIN,
    TOOLPATH_MARKER,
    Style,
    ToolpathRef,
    serialize_runs,
)
from plt_optimizer.generate.resolution import (
    DEFAULT_OPTIMIZE_LINE_CONTENT,
    ResolvedLabel,
    ResolvedTextLine,
)


def _line(
    text: str = "AAA",
    *,
    enabled: bool = True,
    nominal: float = 0.5,
    cutter: float = 0.06,
    character_spacing: float = 0.09,
    space_width_fraction: float = 0.3,
    max_lines: int | None = None,
    max_h_compress: float = 0.0,
    new_line: bool = False,
    html_brackets: str = "<>",
    v_center_chars: str = "",
) -> ResolvedTextLine:
    """Build a resolved line with the reflow permission defaulting to enabled."""
    parsed: Dict[str, object] = {}
    if "<toolpath" in text:
        # A slot line carries the PARSED view (marker characters in
        # plain_text, the runs behind them) exactly as resolution does -- the
        # reflow measures plain_text, so the slot's ink must be visible to it.
        from plt_optimizer.generate.markup import parse_markup

        styled = parse_markup(text, "<", ">")
        parsed["plain_text"] = styled.plain_text
        parsed["styled_runs"] = styled.runs
    return ResolvedTextLine(
        text=text,
        **parsed,
        nominal_text_height=nominal,
        toolpath_text_height=nominal - cutter,
        cutter_diameter=cutter,
        character_spacing=character_spacing,
        line_spacing=0.1,
        space_width_fraction=space_width_fraction,
        max_h_compress=max_h_compress,
        optimize_line_content=enabled,
        optimize_line_content_max_lines=max_lines,
        new_line=new_line,
        html_brackets=html_brackets,
        v_center_chars=v_center_chars,
    )


def _label(label_id: str, *lines: ResolvedTextLine, width: float = 4.0) -> ResolvedLabel:
    """Build a minimal resolved label carrying the given lines."""
    return ResolvedLabel(
        id=label_id,
        count=1,
        width=width,
        height=2.0,
        margin=0.1,
        h_margin=0.1,
        v_margin=0.1,
        content=list(lines),
    )


def _scale_probe(
    char_width: float = 0.1,
    space_width: float = 0.2,
    inner: float = 0.8,
    calls: List[int] | None = None,
) -> ScaleProbe:
    """Build a label-level probe charging the same widths as :func:`_char_probe`.

    A line is reported compressed when its natural width exceeds ``inner``
    (the label's content area), at the scale ``inner / width`` -- the same
    contract :meth:`RenderedLabel.compression_by_line` fulfils.

    Args:
        char_width: Width charged for every character.
        space_width: Width charged for every space.
        inner: The content width a line must fit within uncompressed.
        calls: Optional list recording each render's line count.

    Returns:
        A callable matching
        :data:`plt_optimizer.generate.cutter_downsize.ScaleProbe`.
    """

    def probe(label: ResolvedLabel) -> Dict[int, float]:
        if calls is not None:
            calls.append(len(label.content))
        scales: Dict[int, float] = {}
        for index, line in enumerate(label.content):
            width = char_width * len(line.text) + space_width * line.text.count(" ")
            if width > inner:
                scales[index] = inner / width
        return scales

    return probe


def _char_probe(char_width: float = 0.1, space_width: float = 0.2) -> _LineWidthProbe:
    """Build a probe charging ``char_width`` per character and ``space_width`` per space.

    Args:
        char_width: Width charged for every character.
        space_width: Width charged for every space.

    Returns:
        A callable matching
        :data:`plt_optimizer.generate.line_content.LineWidthProbe`.
    """

    def probe(line: ResolvedTextLine) -> float:
        return char_width * len(line.text) + space_width * line.text.count(" ")

    return probe


class TestDefaultConstant:
    """The shipped default keeps every line's authored text."""

    def test_default_module_constant_is_false(self) -> None:
        """The reflow is opt-in."""
        assert DEFAULT_OPTIMIZE_LINE_CONTENT is False


class TestReflowGroups:
    """Consecutive enabled lines form one independent group."""

    def test_empty_content_yields_no_groups(self) -> None:
        """A label with no lines has nothing to group."""
        assert _reflow_groups([]) == []

    def test_all_disabled_yields_no_groups(self) -> None:
        """A fully disabled label yields no groups at all."""
        content = [_line(enabled=False), _line(enabled=False)]
        assert _reflow_groups(content) == []

    def test_single_run_collects_consecutive_indices(self) -> None:
        """One enabled run yields one group carrying its content indices."""
        content = [_line(enabled=False), _line(), _line(), _line(enabled=False)]
        assert _reflow_groups(content) == [[1, 2]]

    def test_two_runs_split_on_the_disabled_line(self) -> None:
        """A disabled line breaks the group (the TODO's lines 2-3 / 5-8 case)."""
        content = [
            _line(),
            _line(),
            _line(enabled=False),
            _line(),
            _line(),
            _line(),
        ]
        assert _reflow_groups(content) == [[0, 1], [3, 4, 5]]

    def test_trailing_run_is_collected(self) -> None:
        """The run ending on the last line is not dropped."""
        content = [_line(enabled=False), _line(), _line()]
        assert _reflow_groups(content) == [[1, 2]]

    def test_new_line_breaks_the_run_before_the_line(self) -> None:
        """A new_line line starts a fresh group; the lines above it close."""
        content = [_line(), _line(new_line=True), _line()]
        assert _reflow_groups(content) == [[0], [1, 2]]

    def test_new_line_line_joins_the_lines_that_follow_it(self) -> None:
        """The lines after a new_line line reflow with it, not with the lines above."""
        content = [_line(new_line=True), _line(), _line(new_line=True), _line()]
        assert _reflow_groups(content) == [[0, 1], [2, 3]]

    def test_every_new_line_line_is_its_own_group(self) -> None:
        """Four new_line lines form four singleton groups (the TODO's bullets)."""
        content = [_line(new_line=True) for _ in range(4)]
        assert _reflow_groups(content) == [[0], [1], [2], [3]]

    def test_new_line_on_a_disabled_line_forms_no_group(self) -> None:
        """A disabled line is not reflowed at all, new_line or not."""
        content = [_line(), _line(enabled=False, new_line=True)]
        assert _reflow_groups(content) == [[0]]


class TestNewLineReflow:
    """A new_line line keeps its own words; the following line fills its tail."""

    def test_words_flow_forward_into_the_following_line(self) -> None:
        """The new_line line's tail lands on the following line's group.

        The group is ``[new_line line, following line]``; the DP cuts the
        concatenated word sequence so the first (new_line) line keeps its
        leading words and the rest flows down.
        """
        label = _label("lbl", _line("AAA BBB", new_line=True), _line("CCC"))
        result = apply_line_content_reflow([label], probe=_char_probe())
        assert result is not None
        texts = [line.text for line in result[0].content]
        # Word order is preserved across the whole group.
        assert " ".join(texts).split() == "AAA BBB CCC".split()
        # The new_line line still begins its own line (it keeps the first words).
        assert texts[0] == "AAA"
        # The following line carries the rest.
        assert texts[1] == "BBB CCC"

    def test_new_line_line_starts_its_own_block(self) -> None:
        """Two new_line lines never exchange words with each other."""
        label = _label(
            "lbl",
            _line("AAA BBB", new_line=True),
            _line("CCC DDD", new_line=True),
        )
        result = apply_line_content_reflow([label], probe=_char_probe())
        assert result is not None
        texts = [line.text for line in result[0].content]
        # Each singleton group keeps its own words, in order.
        assert " ".join(texts).split() == "AAA BBB CCC DDD".split()
        assert texts[0].startswith("AAA")
        assert texts[1].startswith("CCC")

    def test_grown_clone_lines_never_carry_the_flag(self) -> None:
        """A grown line continues its group, so it never carries new_line.

        A clone carrying the flag would split the group it belongs to on the
        next pass (the grouping is recomputed from the resolved lines).
        """
        label = _label(
            "lbl",
            _line("AAA BBB CCC", new_line=True, max_lines=2, max_h_compress=0.5),
        )
        result = apply_line_content_reflow(
            [label],
            probe=_char_probe(),
            scale_probe=_scale_probe(inner=0.35),
        )
        assert result is not None
        content = result[0].content
        assert len(content) > 1  # The group grew.
        # Only the authored anchor line carries the flag.
        assert [line.new_line for line in content] == [True] + [False] * (len(content) - 1)


class TestPartitionCost:
    """Segment widths join word widths with one space per interior junction."""

    def test_single_word_has_no_space(self) -> None:
        """A one-word segment is the word's own width."""
        assert _partition_cost([0.5, 0.5], 0.2, 0, 1) == pytest.approx(0.5)

    def test_two_words_add_one_space(self) -> None:
        """Two words cost their widths plus one space advance."""
        assert _partition_cost([0.5, 0.4], 0.2, 0, 2) == pytest.approx(1.1)

    def test_three_words_add_two_spaces(self) -> None:
        """Three words cost their widths plus two space advances."""
        assert _partition_cost([0.5, 0.4, 0.3], 0.2, 0, 3) == pytest.approx(1.6)

    def test_offset_window_uses_its_own_slice(self) -> None:
        """A window starting mid-list measures only its own words."""
        assert _partition_cost([9.0, 0.5, 0.4], 0.2, 1, 3) == pytest.approx(1.1)


class TestPartitionWords:
    """The DP partition cuts the word sequence into one segment per line."""

    def test_empty_input_yields_no_segments(self) -> None:
        """No lines means no segments."""
        assert _partition_words([], []) == []

    def test_segments_cover_every_word_in_order(self) -> None:
        """Segments are contiguous, ordered and cover the whole word list."""
        widths = [[0.4] * 6, [0.4] * 6]
        segments = _partition_words(widths, [0.2, 0.2])
        assert segments[0][0] == 0
        assert segments[-1][1] == 6
        for (_start_a, end_a), (start_b, _end_b) in zip(segments, segments[1:]):
            assert end_a == start_b

    def test_every_line_keeps_at_least_one_word(self) -> None:
        """No line is ever emptied by the partition."""
        widths = [[0.4] * 3, [0.4] * 3, [0.4] * 3]
        segments = _partition_words(widths, [0.2, 0.2, 0.2])
        assert all(end > start for start, end in segments)

    def test_balances_a_lopsided_group(self) -> None:
        """One long line and one short line split at the balanced cut point."""
        # Words: 1.0 wide, then three 0.1-wide words. Two lines: the best cut
        # is one word on the first line (1.0) and three on the second
        # (0.3 + 2*0.2 = 0.7); a 2/2 split costs 1.0 + 0.2 + 0.2 = 1.4.
        widths = [[1.0, 0.1, 0.1, 0.1], [1.0, 0.1, 0.1, 0.1]]
        segments = _partition_words(widths, [0.2, 0.2])
        assert segments == [(0, 1), (1, 4)]

    def test_prefers_the_narrowest_widest_line(self) -> None:
        """The objective is the widest line, not the character count."""
        # Four equal words on two lines: the 2/2 split (widest 1.0) beats
        # 1/3 (widest 1.4) and 3/1 (widest 1.4).
        widths = [[0.4] * 4, [0.4] * 4]
        segments = _partition_words(widths, [0.2, 0.2])
        assert segments == [(0, 2), (2, 4)]

    def test_uses_each_line_own_typography(self) -> None:
        """Segment widths measure with the receiving line's own widths."""
        # Line 1 renders every word 10x wider than line 2, so the cheap
        # words belong on line 2: one word on line 1 (1.0) beats putting two
        # of its wide words there (2.2).
        widths = [[1.0, 1.0, 0.1, 0.1], [0.1, 0.1, 0.01, 0.01]]
        segments = _partition_words(widths, [0.2, 0.2])
        assert segments == [(0, 1), (1, 4)]

    def test_single_line_group_keeps_every_word(self) -> None:
        """A one-line partition owns the whole word list."""
        widths = [[0.4] * 3]
        assert _partition_words(widths, [0.2]) == [(0, 3)]

    def test_words_equal_to_lines_gives_one_word_each(self) -> None:
        """With exactly one word per line the partition is forced."""
        widths = [[0.4] * 2, [0.4] * 2]
        assert _partition_words(widths, [0.2, 0.2]) == [(0, 1), (1, 2)]

    def test_more_lines_than_words_is_unreachable(self) -> None:
        """More lines than words has no feasible partition (no crash)."""
        widths = [[0.4], [0.4]]
        assert _partition_words(widths, [0.2, 0.2]) == []


class TestMeasureSpaceAdvance:
    """The space advance is measured from the line's own text when possible."""

    def test_measured_from_a_two_word_line(self) -> None:
        """A two-word line yields pair width minus the two word widths."""
        line = _line("AA BB")
        cache: Dict[Tuple[int, str], float] = {}
        probe = _char_probe(char_width=0.3, space_width=0.25)
        for word in ("AA", "BB"):
            cache[(0, word)] = probe(_line(word))
        advance = _measure_space_advance(line, [("AA", PLAIN), ("BB", PLAIN)], probe, cache, 0)
        # The pair probe charges the space both as a character (0.3) and as
        # the extra space width (0.25), so the measured advance is their sum.
        assert advance == pytest.approx(0.55)

    def test_measured_advance_is_clamped_non_negative(self) -> None:
        """Kerning across a space cannot produce a negative advance."""
        line = _line("AA BB")
        cache: Dict[Tuple[int, str], float] = {(0, "AA"): 1.0, (0, "BB"): 1.0}

        def probe(_line_obj: ResolvedTextLine) -> float:
            return 1.5  # pair narrower than the two words alone

        advance = _measure_space_advance(line, [("AA", PLAIN), ("BB", PLAIN)], probe, cache, 0)
        assert advance == 0.0

    def test_single_word_line_uses_the_formula(self) -> None:
        """A one-word line falls back to the documented PLT formula."""
        line = _line("AA", space_width_fraction=0.4, character_spacing=0.09)
        cache: Dict[Tuple[int, str], float] = {}
        advance = _measure_space_advance(line, [("AA", PLAIN)], _char_probe(), cache, 0)
        assert advance == pytest.approx(0.4 * line.toolpath_text_height + 0.09)


class TestReflowLabel:
    """Per-label reflow: groups, guards, and clone semantics."""

    def test_disabled_label_is_untouched(self) -> None:
        """A label with no enabled line returns None (identity preserved)."""
        label = _label("a", _line("AAA BBB", enabled=False), _line("CCC", enabled=False))
        assert _reflow_label(label, _char_probe()) is None

    def test_single_line_run_is_untouched(self) -> None:
        """A lone enabled line has no sibling to exchange words with."""
        label = _label("a", _line("AAA BBB"), _line("CCC", enabled=False))
        assert _reflow_label(label, _char_probe()) is None

    def test_words_move_to_balance_two_lines(self) -> None:
        """The over-wide line's tail word moves down to its short sibling."""
        label = _label("a", _line("AAAAAA BB CC DD"), _line("E"))
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is not None
        assert [line.text for line in clone.content] == ["AAAAAA BB", "CC DD E"]

    def test_word_order_is_preserved(self) -> None:
        """Reflow only moves line breaks; the word sequence is unchanged."""
        label = _label(
            "a",
            _line("AAAA BBBB CCCC"),
            _line("D"),
            _line("E"),
            _line("F"),
        )
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is not None
        original = " ".join(word for line in label.content for word in line.text.split())
        reflowed = " ".join(word for line in clone.content for word in line.text.split())
        assert reflowed == original

    def test_words_can_travel_across_the_whole_group(self) -> None:
        """A word may move by more than one line inside a deep group."""
        label = _label(
            "a",
            _line("AAAA BBBB CCCC DDDD"),
            _line("E"),
            _line("F"),
            _line("G"),
        )
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is not None
        # The long first line sheds words all the way down to the last line.
        assert clone.content[-1].text.split()[-1] == "G"
        assert clone.content[0].text.split() == ["AAAA"]

    def test_independent_groups_are_optimized_separately(self) -> None:
        """Two runs in one label each balance inside their own words."""
        label = _label(
            "a",
            _line("AAAAAA BB"),
            _line("CC"),
            _line("SOLO", enabled=False),
            _line("DDDDDD EE"),
            _line("FF"),
        )
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is not None
        texts = [line.text for line in clone.content]
        assert texts[2] == "SOLO"  # disabled line untouched
        # Each group balanced within its own words; no cross-group movement.
        assert set(texts[0].split()) | set(texts[1].split()) == {"AAAAAA", "BB", "CC"}
        assert set(texts[3].split()) | set(texts[4].split()) == {"DDDDDD", "EE", "FF"}

    def test_disabled_line_keeps_its_text(self) -> None:
        """A disabled line inside a label never exchanges words."""
        label = _label("a", _line("AAAAAA"), _line("BB", enabled=False))
        clone = _reflow_label(label, _char_probe())
        # The enabled run is a single line, so nothing changes at all.
        assert clone is None

    def test_group_with_fewer_words_than_lines_is_skipped(self) -> None:
        """A group that cannot keep every line non-empty is left alone."""
        label = _label("a", _line("ONEWORD"), _line("TWO"))
        clone = _reflow_label(label, _char_probe())
        assert clone is None
        assert [line.text for line in label.content] == ["ONEWORD", "TWO"]

    def test_blank_line_group_is_skipped(self) -> None:
        """A blank line in the group makes the reflow a no-op."""
        label = _label("a", _line("AAAA BBBB"), _line(""))
        clone = _reflow_label(label, _char_probe())
        assert clone is None

    def test_already_balanced_group_is_untouched(self) -> None:
        """A group whose authored split is already optimal keeps its text."""
        label = _label("a", _line("AAAA BBBB"), _line("CCCC DDDD"))
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is None

    def test_clone_keeps_the_disabled_lines(self) -> None:
        """The clone carries the untouched disabled lines verbatim."""
        label = _label(
            "a",
            _line("AAAAAA BB CC DD"),
            _line("E"),
            _line("SOLO", enabled=False),
        )
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is not None
        assert clone.content[2].text == "SOLO"
        assert clone.content[2].optimize_line_content is False

    def test_reflow_preserves_line_typography(self) -> None:
        """Reflowed lines keep every attribute except their text."""
        label = _label(
            "a",
            _line("AAAAAA BB CC DD", nominal=0.75),
            _line("E", nominal=0.75),
        )
        clone = _reflow_label(label, _char_probe(char_width=0.1, space_width=0.2))
        assert clone is not None
        for original, reflowed in zip(label.content, clone.content):
            assert reflowed.nominal_text_height == original.nominal_text_height
            assert reflowed.cutter_diameter == original.cutter_diameter
            assert reflowed.font == original.font


class TestApplyLineContentReflow:
    """The export pre-pass entry point: identity, guards, and probe injection."""

    def test_no_enabled_label_returns_the_same_objects(self) -> None:
        """A job without the flag is a no-op preserving label identity."""
        labels = [_label("a", _line("AAA", enabled=False))]
        result = apply_line_content_reflow(labels, probe=_char_probe())
        assert result[0] is labels[0]

    def test_empty_job_is_a_no_op(self) -> None:
        """An empty job passes through unchanged."""
        assert apply_line_content_reflow([], probe=_char_probe()) == []

    def test_untouched_labels_keep_their_identity(self) -> None:
        """Only reflowed labels are replaced; the rest keep object identity."""
        untouched = _label("b", _line("AAA", enabled=False))
        reflowed = _label("a", _line("AAAAAA BB CC DD"), _line("E"))
        result = apply_line_content_reflow([untouched, reflowed], probe=_char_probe(0.1, 0.2))
        assert result[0] is untouched
        assert result[1] is not reflowed
        assert result[1].content[0].text == "AAAAAA BB"

    def test_balanced_label_keeps_its_identity(self) -> None:
        """A label whose groups are already optimal is not cloned."""
        label = _label("a", _line("AAAA BBBB"), _line("CCCC DDDD"))
        result = apply_line_content_reflow([label], probe=_char_probe(0.1, 0.2))
        assert result[0] is label

    def test_probe_receives_word_only_lines(self) -> None:
        """The probe measures words standalone (no spaces)."""
        seen: List[str] = []

        def probe(line: ResolvedTextLine) -> float:
            seen.append(line.text)
            return 0.1 * len(line.text)

        # Both lines are single-word, so no pair probe is needed and every
        # measurement is a bare word.
        label = _label("a", _line("AAAAAA"), _line("E"))
        apply_line_content_reflow([label], probe=probe)
        assert all(" " not in text for text in seen)
        assert set(seen) == {"AAAAAA", "E"}

    def test_probe_receives_pair_for_space_measurement(self) -> None:
        """A line with two words contributes a pair measurement for its space."""
        seen: List[str] = []

        def probe(line: ResolvedTextLine) -> float:
            seen.append(line.text)
            return 0.1 * len(line.text) + 0.2 * line.text.count(" ")

        label = _label("a", _line("AA BB"), _line("CCCC"))
        apply_line_content_reflow([label], probe=probe)
        assert "AA BB" in seen

    def test_default_probe_is_used_when_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Omitting the probe routes through the label_renderer measurement."""
        calls: List[str] = []

        def fake_measure(line: ResolvedTextLine) -> float:
            calls.append(line.text)
            return 0.1 * len(line.text)

        monkeypatch.setattr(
            "plt_optimizer.generate.label_renderer.measure_line_natural_width",
            fake_measure,
        )
        label = _label("a", _line("AAAAAA BB CC DD"), _line("E"))
        result = apply_line_content_reflow([label])
        assert result[0].content[0].text == "AAAAAA BB"
        assert calls  # the renderer probe fired


class TestMeasureLineNaturalWidth:
    """The renderer-side natural-width probe (real fonts, no label frame)."""

    def test_width_grows_with_text(self) -> None:
        """A longer word measures wider than a shorter one."""
        from plt_optimizer.generate.label_renderer import measure_line_natural_width

        short = measure_line_natural_width(_line("AB"))
        long = measure_line_natural_width(_line("ABCD"))
        assert long > short > 0.0

    def test_blank_line_measures_zero(self) -> None:
        """A line with no glyphs has no width."""
        from plt_optimizer.generate.label_renderer import measure_line_natural_width

        assert measure_line_natural_width(_line("")) == 0.0

    def test_space_advances_the_line(self) -> None:
        """Two words measure wider than the same words without the space."""
        from plt_optimizer.generate.label_renderer import measure_line_natural_width

        joined = measure_line_natural_width(_line("ABAB"))
        spaced = measure_line_natural_width(_line("AB AB"))
        assert spaced > joined

    def test_unknown_font_raises_label_render_error(self) -> None:
        """An unresolvable font name aborts the measurement loudly."""
        from plt_optimizer.generate.label_renderer import measure_line_natural_width

        line = _line("ABC")
        object.__setattr__(line, "font", "no-such-font-anywhere")
        with pytest.raises(LabelRenderError):
            measure_line_natural_width(line)


class TestPrePassOrdering:
    """The reflow runs before the compression-driven pre-passes."""

    def test_reflowed_text_is_what_the_compression_pre_pass_measures(
        self, tmp_path: object
    ) -> None:
        """An export with reflow enabled compresses less than the authored split.

        The fixture's ``reflowed`` label balances to zero compression while
        its opted-out twin (identical text, flag off) must compress.
        """
        from pathlib import Path

        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml
        from plt_optimizer.generate.vectorize import export_per_cutter_plts

        spec_path = Path("tests_deps/optimize_line_content_job.yaml")
        job = parse_yaml(spec_path)
        labels = resolve_job_spec(job)
        result = export_per_cutter_plts(
            labels,
            job.plates,
            output_dir=Path(str(tmp_path)),
            job_id="olc",
            optimize=False,
            plots=False,
        )
        reflowed = result.rendered_labels["reflowed"]
        opted_out = result.rendered_labels["opted_out"]
        assert reflowed.compression_by_line == {}
        assert opted_out.compression_by_line  # the authored split compresses


class TestGrowthCap:
    """optimize_line_content_max_lines grows a group; it never shrinks one."""

    def test_grows_until_compression_clears(self) -> None:
        """A single long line expands to the first line count that fits."""
        calls: List[int] = []
        label = _label(
            "grow",
            _line("AAAA BBBB CCCC DDDD EEEE FFFF", max_lines=3, max_h_compress=0.5),
            width=1.4,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2, calls=calls),
        )
        assert clone is not None
        assert [line.text for line in clone.content] == ["AAAA BBBB", "CCCC DDDD", "EEEE FFFF"]
        # M=1 (3.0) and M=2 (1.6) compress; M=3 (1.0) fits the 1.2in area.
        assert calls == [1, 2, 3]

    def test_grown_lines_clone_the_group_typography(self) -> None:
        """Inserted lines copy the group's last line attributes verbatim."""
        label = _label(
            "grow",
            _line("AAAA BBBB CCCC DDDD", nominal=0.5, max_lines=3, max_h_compress=0.5),
            _line("E", nominal=0.75, max_lines=3, max_h_compress=0.5),
            width=1.4,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2),
        )
        assert clone is not None
        assert len(clone.content) == 3
        donor = label.content[1]
        inserted = clone.content[2]
        assert inserted.nominal_text_height == donor.nominal_text_height
        assert inserted.toolpath_text_height == donor.toolpath_text_height
        assert inserted.cutter_diameter == donor.cutter_diameter
        assert inserted.font == donor.font
        assert inserted.optimize_line_content is True

    def test_growth_preserves_word_order(self) -> None:
        """Growth moves line breaks only; the word sequence is unchanged."""
        label = _label(
            "grow",
            _line("AAAA BBBB CCCC DDDD", max_lines=3, max_h_compress=0.5),
            _line("E", max_lines=3, max_h_compress=0.5),
            width=1.4,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2),
        )
        assert clone is not None
        original = " ".join(word for line in label.content for word in line.text.split())
        grown = " ".join(word for line in clone.content for word in line.text.split())
        assert grown == original
        assert len(clone.content) >= len(label.content)

    def test_cap_exhausted_keeps_widest_layout_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A group still compressed at N keeps its layout and logs a WARNING."""
        label = _label(
            "tight",
            _line("AAAA BBBB CCCC DDDD EEEE FFFF", max_lines=2, max_h_compress=0.5),
            width=1.4,
        )
        with caplog.at_level("WARNING"):
            clone = _reflow_label(
                label,
                _char_probe(0.1, 0.2),
                _scale_probe(0.1, 0.2, inner=1.2),
            )
        assert clone is not None
        assert len(clone.content) == 2  # capped at N, not grown past it
        assert "optimize_line_content_max_lines cap" in caplog.text

    def test_cap_at_group_size_is_inert(self) -> None:
        """N == G leaves the cap inert: plain reflow, no renders."""
        calls: List[int] = []
        label = _label(
            "inert",
            _line("AAAAAA BB CC DD", max_lines=2, max_h_compress=0.5),
            _line("E", max_lines=2, max_h_compress=0.5),
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2, calls=calls),
        )
        assert clone is not None
        assert len(clone.content) == 2
        assert [line.text for line in clone.content] == ["AAAAAA BB", "CC DD E"]
        assert calls == []  # the probe is never called for an inert cap

    def test_cap_below_group_size_is_inert(self) -> None:
        """N < G never removes lines: the group keeps all of them."""
        label = _label(
            "inert",
            _line("AAAAAA BB", max_lines=2, max_h_compress=0.5),
            _line("CC", max_lines=2, max_h_compress=0.5),
            _line("DDDDDD", max_lines=2, max_h_compress=0.5),
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2),
        )
        assert clone is not None
        assert len(clone.content) == 3  # never collapsed to 2

    def test_uncapped_group_never_renders(self) -> None:
        """A group without the cap keeps the historical probe-free behavior."""
        calls: List[int] = []
        label = _label("plain", _line("AAAAAA BB CC DD"), _line("E"))
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2, calls=calls),
        )
        assert clone is not None
        assert calls == []

    def test_no_budget_group_skips_the_probe(self) -> None:
        """Without a max_h_compress budget the growth loop cannot measure."""
        calls: List[int] = []
        label = _label(
            "nobudget",
            _line("AAAA BBBB CCCC DDDD", max_lines=3, max_h_compress=0.0),
            width=1.4,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2, calls=calls),
        )
        # The full-group pass on a single-line group changes nothing.
        assert clone is None
        assert calls == []

    def test_growth_ceiling_is_the_word_count(self) -> None:
        """A cap above the word count stops at one word per line."""
        calls: List[int] = []
        label = _label(
            "words",
            _line("AAAA BBBB", max_lines=9, max_h_compress=0.5),
            width=0.5,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=0.25, calls=calls),
        )
        assert clone is not None
        assert len(clone.content) == 2  # two words, two lines
        assert [line.text for line in clone.content] == ["AAAA", "BBBB"]
        assert calls == [1, 2]

    def test_growth_shifts_later_lines(self) -> None:
        """Lines after a grown group keep their text and attributes."""
        label = _label(
            "shift",
            _line("AAAA BBBB CCCC DDDD EEEE FFFF", max_lines=3, max_h_compress=0.5),
            _line("TAIL", enabled=False),
            width=1.4,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2),
        )
        assert clone is not None
        assert len(clone.content) == 4
        assert clone.content[-1].text == "TAIL"
        assert clone.content[-1].optimize_line_content is False

    def test_two_groups_grow_independently(self) -> None:
        """Each capped group expands on its own terms."""
        label = _label(
            "two",
            _line("AAAA BBBB CCCC DDDD EEEE FFFF", max_lines=3, max_h_compress=0.5),
            _line("SOLO", enabled=False),
            _line("GGGG HHHH IIII JJJJ KKKK LLLL", max_lines=3, max_h_compress=0.5),
            width=1.4,
        )
        clone = _reflow_label(
            label,
            _char_probe(0.1, 0.2),
            _scale_probe(0.1, 0.2, inner=1.2),
        )
        assert clone is not None
        assert len(clone.content) == 7
        assert clone.content[3].text == "SOLO"
        assert clone.content[3].optimize_line_content is False

    def test_apply_reflow_threads_the_scale_probe(self) -> None:
        """The public entry point forwards the scale probe to the loop."""
        label = _label(
            "grow",
            _line("AAAA BBBB CCCC DDDD EEEE FFFF", max_lines=3, max_h_compress=0.5),
            width=1.4,
        )
        result = apply_line_content_reflow(
            [label],
            probe=_char_probe(0.1, 0.2),
            scale_probe=_scale_probe(0.1, 0.2, inner=1.2),
        )
        assert len(result[0].content) == 3


def _plain_probe(char_width: float = 0.1, space_width: float = 0.2) -> _LineWidthProbe:
    """A probe charging widths by PLAIN text (markup tags cost nothing).

    The production probe renders the line, so a tag contributes no ink; this
    mirrors that for the markup reflow tests (the stock :func:`_char_probe`
    reads ``line.text`` and would charge the tag characters).
    """

    def probe(line: ResolvedTextLine) -> float:
        plain = line.plain_text
        return char_width * len(plain) + space_width * plain.count(" ")

    return probe


class TestMarkupAwareReflow:
    """Inline markup survives the reflow: words move as styled tokens."""

    def test_word_tokens_carry_markup(self) -> None:
        """A styled word serializes with its tags (the atomic reflow token)."""
        line = _line("<i>foo</i> bar")
        assert _word_tokens(line) == [("<i>foo</i>", PLAIN), ("bar", PLAIN)]

    def test_word_tokens_plain_line_is_plain_split(self) -> None:
        """A markup-free line keeps the historical whitespace split."""
        assert _word_tokens(_line("alpha beta")) == [("alpha", PLAIN), ("beta", PLAIN)]

    def test_span_across_words_decomposes_to_per_word_tags(self) -> None:
        """``<i>foo bar</i>`` moves as two words with a styled separator.

        The space between the words sits inside the tag span, so its style is
        the span's -- the rebuild re-joins them into ONE continuous span.
        """
        italic = Style(italic=True)
        assert _word_tokens(_line("<i>foo bar</i>")) == [
            ("<i>foo</i>", italic),
            ("<i>bar</i>", PLAIN),
        ]

    def test_styled_space_survives_the_reflow(self) -> None:
        """A ``<u>`` span covering a space stays ONE underline after reflow.

        The rebuild joins words with their separator styles, so the styled
        space is not dropped and the underline gate sees one continuous run
        (the reported bug: the reflow emitted a plain space, splitting the
        underline per word regardless of ``underline_break_spaces``).
        """
        from plt_optimizer.generate.label_renderer import _underline_render_gate

        label = _label(
            "m",
            _line("<u>AAAA BB</u> CC"),
            _line("DD"),
        )
        result = _reflow_label(label, _plain_probe())
        assert result is not None
        underlined = [line for line in result.content if _underline_render_gate(line)]
        assert underlined
        for line in underlined:
            runs = _underline_render_gate(line)
            # One continuous run, never one per word: the run spans a space
            # and every character it covers (the space included) is underlined.
            assert len(runs) == 1
            first, last = runs[0]
            assert " " in line.plain_text[first : last + 1]
            flags = [run.style.underline for run in line.styled_runs for _ in run.text]
            assert all(flags[first : last + 1])

    def test_reflow_moves_a_styled_word_and_keeps_its_style(self) -> None:
        """A word crossing lines keeps its italic markup in the new line."""
        label = _label(
            "m",
            _line("<i>AAAA</i> BB"),
            _line("CC"),
        )
        result = _reflow_label(label, _plain_probe())
        assert result is not None
        first, second = result.content
        # The italic token is the widest word, so it stays alone on line 1 and
        # the plain 'BB' moves down beside 'CC' (the balanced fill).
        assert first.text == "<i>AAAA</i>"
        assert second.text == "BB CC"
        # Every produced line re-parses: the tags never reach plain_text.
        assert first.plain_text == "AAAA"
        assert [run.style.italic for run in first.styled_runs] == [True]
        assert second.styled_runs[0].style.italic is False

    def test_custom_brackets_survive_the_reflow(self) -> None:
        """A line's own delimiter pair is used to rebuild its text."""
        first = _line("x", html_brackets="\u00ab\u00bb").with_markup(
            "\u00abi\u00bbAAAA\u00ab/i\u00bb BB"
        )
        label = _label("m", first, _line("CC"))
        result = _reflow_label(label, _plain_probe())
        assert result is not None
        assert result.content[0].text == "\u00abi\u00bbAAAA\u00ab/i\u00bb"
        assert result.content[0].plain_text == "AAAA"
        assert result.content[1].text == "BB CC"

    def test_markup_free_reflow_is_unchanged(self) -> None:
        """A markup-free job reflows exactly as before (bit-identical path)."""
        label = _label("m", _line("AAAA BB"), _line("CC"))
        result = _reflow_label(label, _char_probe())
        baseline = _reflow_label(label, _plain_probe())
        assert result is not None and baseline is not None
        assert [line.text for line in result.content] == [line.text for line in baseline.content]


def test_scale_argument_survives_the_reflow() -> None:
    """A ``<scale:N>`` word keeps its factor when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; an arg-unaware serializer would emit a bare ``<scale>`` (which
    is literal text), silently engraving the tags.
    """
    label = _label(
        "m",
        _line("<scale:0.5>AAAA</scale> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    # The scaled token is the widest word, so it stays alone on line 1 and the
    # plain 'BB' moves down beside 'CC' (the balanced fill).
    assert first.text == "<scale:0.5>AAAA</scale>"
    assert first.plain_text == "AAAA"
    assert first.scale_values == (0.5, 0.5, 0.5, 0.5)
    assert second.text == "BB CC"
    assert second.has_scale is False


def test_bare_sup_tag_survives_the_reflow() -> None:
    """A bare ``<sup>`` word keeps its tag when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; an args-optional tag whose canonical argument is empty must
    re-emit the *bare* ``<sup>`` (emitting ``<sup:>`` would engrave literally).
    """
    label = _label(
        "m",
        _line("<sup>AAAA</sup> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    assert first.text == "<sup>AAAA</sup>"
    assert first.plain_text == "AAAA"
    assert first.has_sup_sub is True
    assert first.sup_sub_shifts == (0.75, 0.75, 0.75, 0.75)
    assert second.text == "BB CC"
    assert second.has_sup_sub is False


def test_sup_shift_argument_survives_the_reflow() -> None:
    """An argumented ``<sup:0.3>`` word keeps its explicit shift."""
    label = _label(
        "m",
        _line("<sup:0.3>AAAA</sup> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first = result.content[0]
    assert first.text == "<sup:0.3>AAAA</sup>"
    assert first.sup_sub_shifts == (0.3, 0.3, 0.3, 0.3)


def test_strikethrough_tag_survives_the_reflow() -> None:
    """A ``<s>`` word keeps its tag when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; the strike tag must re-emit (a dropped tag would engrave the
    word unstruck).
    """
    label = _label(
        "m",
        _line("<s>AAAA</s> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    assert first.text == "<s>AAAA</s>"
    assert first.plain_text == "AAAA"
    assert first.has_strikethrough is True
    assert first.strikethrough_flags == (True, True, True, True)
    assert second.text == "BB CC"
    assert second.has_strikethrough is False


def test_small_caps_tag_survives_the_reflow() -> None:
    """A ``<sc>`` word keeps its tag when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; the small-caps tag must re-emit (a dropped tag would engrave
    the word at full height), and the per-character flags must follow the
    moved word (they are derived from the runs, never stored positionally).
    """
    label = _label(
        "m",
        _line("<sc>AAAA</sc> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    assert first.text == "<sc>AAAA</sc>"
    assert first.plain_text == "AAAA"
    assert first.has_small_caps is True
    assert first.small_caps_flags == (True, True, True, True)
    assert second.text == "BB CC"
    assert second.has_small_caps is False


def test_small_caps_span_covering_a_space_stays_one_span() -> None:
    """``<sc>foo bar</sc>`` reflows into ONE continuous small-caps span.

    The space between the words sits inside the tag span, so its style is the
    span's; a plain join would drop it and split the span per word.
    """
    label = _label(
        "m",
        _line("<sc>AAAA BB</sc> CC"),
        _line("DD"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    for line in result.content:
        if not line.has_small_caps:
            continue
        flags = [run.style.small_caps for run in line.styled_runs for _ in run.text]
        # Every character of a small-caps run, spaces included, stays flagged
        # contiguously -- the span never fragments into per-word runs.
        assert any(flags)
        first, last = flags.index(True), len(flags) - 1 - flags[::-1].index(True)
        assert all(flags[first : last + 1])


def test_crossing_spans_survive_the_reflow() -> None:
    """Crossing spans move word-by-word with their per-character intersection.

    ``<s>AAAA <sc>BB CC</s> DD</sc>`` strikes 'AAAA BB CC' and small-caps
    'BB CC DD'; the reflow pulls 'CC DD' down to the second line, so each
    moved word must keep exactly its own flags (strike ends with CC, small
    caps continues through DD) and every produced line must re-parse cleanly.
    """
    label = _label(
        "m",
        _line("<s>AAAA <sc>BB CC</s> DD</sc>"),
        _line("EE"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    # The balanced fill: 'AAAA BB' stays, 'CC DD' moves down beside 'EE'.
    assert first.plain_text == "AAAA BB"
    assert second.plain_text == "CC DD EE"
    # Line 1: the struck span covers 'AAAA BB' (the styled separator space
    # included); small caps covers only 'BB'.
    strike = tuple(run.style.strikethrough for run in first.styled_runs for _ in run.text)
    caps = tuple(run.style.small_caps for run in first.styled_runs for _ in run.text)
    assert strike == (True,) * 7
    assert caps == (False,) * 5 + (True, True)
    # Line 2: 'CC' keeps strike+caps, the separator space keeps caps, 'DD'
    # keeps caps only, 'EE' stays plain (the tags never reach plain_text).
    strike2 = tuple(run.style.strikethrough for run in second.styled_runs for _ in run.text)
    caps2 = tuple(run.style.small_caps for run in second.styled_runs for _ in run.text)
    assert strike2 == (True, True) + (False,) * 6
    assert caps2 == (True,) * 5 + (False,) * 3


def test_font_argument_survives_the_reflow() -> None:
    """A ``<f:font>`` word keeps its font when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; an arg-unaware serializer would emit a bare ``<f>`` (literal
    text), silently engraving the tags. The font run's per-character cutters
    are derived from the runs, so they follow the moved word.
    """
    label = _label(
        "m",
        _line("<f:Wingdings>AAAA</f> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    assert first.text == "<f:Wingdings>AAAA</f>"
    assert first.plain_text == "AAAA"
    assert first.font_runs == ("Wingdings",) * 4
    assert second.text == "BB CC"
    assert second.has_font_runs is False


def test_font_span_covering_a_space_stays_one_span() -> None:
    """``<f:X>foo bar</f>`` reflows into ONE continuous font span.

    The space between the words sits inside the tag span, so its style is the
    span's; a plain join would drop it and split the span per word (the
    underline-space rule).
    """
    label = _label(
        "m",
        _line("<f:Wingdings>AAAA BB</f> CC"),
        _line("DD"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first = result.content[0]
    # The whole first line stays one Wingdings span (font on every char).
    assert first.font_runs == ("Wingdings",) * len(first.plain_text)


class TestReliefFreeScaleProbeEquivalence:
    """The default scale probe renders relief-free; the scales must not move.

    ``_default_scale_probe`` renders a clone with the descending-character
    relief disabled (the relief's swept-ink scan is the probe's dominant
    cost). The probe's contract is the *effective horizontal scales*, which
    the renderer computes in the X phase (collision x margin-overflow)
    before the relief (Y-only) runs. These tests pin that equivalence on a
    label where BOTH levers fire: the probe result must equal the full
    render's ``compression_by_line``, and the full render must actually
    relieve (an empty relief would make the pin vacuous).
    """

    @staticmethod
    def _compressed_relief_label() -> ResolvedLabel:
        """Two long descender lines that compress and collide.

        0.5in text over a 3in-wide label with ``max_h_compress`` budget
        forces margin compression; the tight 0.05in line spacing puts the
        ``p``/``y`` descenders of the first line within the stroke floor of
        the capitals below, so the relief fires.
        """
        lines = [
            ResolvedTextLine(
                text=text,
                nominal_text_height=0.5,
                toolpath_text_height=0.44,
                cutter_diameter=0.06,
                character_spacing=0.09,
                line_spacing=0.05,
                max_h_compress=0.7,
            )
            for text in (
                "Depth purity supply canopy",
                "ROOTS CHARGING SYSTEM TYPE",
            )
        ]
        return ResolvedLabel(
            id="probe_equiv",
            count=1,
            width=3.0,
            height=2.6,
            margin=0.1,
            h_margin=0.1,
            v_margin=0.1,
            content=list(lines),
        )

    def test_probe_scales_equal_full_render_scales(self) -> None:
        """Relief-free probe scales == the full render's compression_by_line."""
        from plt_optimizer.generate.label_renderer import render_label_to_plt
        from plt_optimizer.generate.line_content import _default_scale_probe

        label = self._compressed_relief_label()
        rendered = render_label_to_plt(label)
        # The pin is vacuous unless the relief actually fires on this label.
        assert rendered.descender_adjustments_by_line
        assert rendered.compression_by_line  # ...and the lines compress.
        assert _default_scale_probe(label) == rendered.compression_by_line


def test_v_center_tag_survives_the_reflow() -> None:
    """A ``<vc>`` word keeps its centering when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; the flag tag must re-parse to the centred style (and the
    auto-centred characters must follow the NEW text, not the old positions).
    """
    label = _label(
        "m",
        _line("<vc>AAAA</vc> BB", v_center_chars="-"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    # The centred token is the widest word, so it stays alone on line 1 and
    # the plain 'BB' moves down beside 'CC' (the balanced fill).
    assert first.text == "<vc>AAAA</vc>"
    assert first.plain_text == "AAAA"
    assert first.v_center_flags == (True, True, True, True)
    assert second.text == "BB CC"
    assert second.has_v_center is False


def test_v_center_auto_set_follows_the_reflowed_text() -> None:
    """A hyphen that MOVES into a line is centred there (the staleness rule).

    The flags derive from ``plain_text`` + the set (never a stored positional
    array), so the reflow's ``with_markup`` text swap keeps every centred
    character centred.
    """
    label = _label(
        "m",
        _line("AAAA -BB", v_center_chars="-"),
        _line("CC", v_center_chars="-"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    moved = [line for line in result.content if "-" in line.plain_text]
    assert moved
    for line in moved:
        index = line.plain_text.index("-")
        assert line.v_center_flags[index] is True


def _kern_line(
    text: str,
    *,
    kern_pos: str = "<+>",
    kern_neg: str = "<->",
    kern_width: float = 0.1,
    **kwargs: object,
) -> ResolvedTextLine:
    """Build an enabled resolved line carrying the manual-kern marker strings.

    The line is parsed the way resolution parses it (``plain_text`` /
    ``styled_runs`` marker-free), so ``with_markup`` on an unchanged text
    returns a line whose plain text is already stripped -- the production
    state the reflow's probe measures.
    """
    from dataclasses import replace as _replace

    from plt_optimizer.generate.markup import parse_markup

    base = _replace(
        _line(text, **kwargs),  # type: ignore[arg-type]
        kern_pos_string=kern_pos,
        kern_neg_string=kern_neg,
        kern_width_fraction=kern_width,
    )
    styled = parse_markup(text, "<", ">", kern_pos=kern_pos, kern_neg=kern_neg)
    return _replace(base, plain_text=styled.plain_text, styled_runs=styled.runs)


class TestKernAwareReflow:
    """Manual-kern markers survive the word-level reflow's raw-text round-trip."""

    def test_word_tokens_strip_the_marker_from_plain_and_reemit_it(self) -> None:
        """A marker inside a word tokenizes as a stripped, re-emittable token."""
        tokens = _word_tokens(_kern_line("A<+>B CC"))
        # The first word carries the marker; the token re-parses to it.
        assert tokens[0][0] == "A<+>B"
        assert tokens[1][0] == "CC"

    def test_marker_survives_the_reflow_text_swap(self) -> None:
        """A kerned word that moves to another line keeps its marker count.

        Widths (plain chars x 0.1 + space x 0.2): line 1 'AAAA' (0.4) +
        'A<+>BB' (plain 'ABB' = 0.3), line 2 'C' (0.1). The balanced fill
        moves the kerned word down: [AAAA] / [A<+>BB C] (max 0.6) beats
        [AAAA A<+>BB] / [C] (max 0.9).
        """
        label = _label(
            "m",
            _kern_line("AAAA A<+>BB"),
            _kern_line("C"),
        )
        result = _reflow_label(label, _plain_probe())
        assert result is not None
        first, second = result.content
        assert first.text == "AAAA"
        # The kerned word moved to line 2 with its marker intact.
        assert second.text == "A<+>BB C"
        assert second.plain_text == "ABB C"  # marker stripped from plain text
        assert second.kern_values == (0, 1, 0, 0, 0)  # +1 rides 'B'
        assert second.kern_shifts_inches[1] == pytest.approx(0.1 * second.toolpath_text_height)

    def test_probe_measures_the_marker_free_width(self) -> None:
        """A marker contributes no width: the probe sees the plain glyph count."""
        kerned = _kern_line("A<+>B")
        plain = _kern_line("AB")
        probe = _plain_probe()
        # with_markup strips the marker, so the two measure identically.
        assert probe(kerned.with_markup(kerned.text)) == probe(plain.with_markup(plain.text))

    def test_kern_free_line_reflows_unchanged(self) -> None:
        """A line with the markers configured but absent reflows bit-identically."""
        label = _label("m", _kern_line("AAAA BB"), _kern_line("CC"))
        result = _reflow_label(label, _plain_probe())
        assert result is not None
        for line in result.content:
            assert line.kern_values in ((), (0,) * len(line.plain_text))


def _list_line(
    text: str = "AAA BBB",
    *,
    marker: str = "-",
    group: int = 0,
    indent: float = 0.3,
    enabled: bool = True,
    max_lines: int | None = None,
    nominal: float = 0.5,
    cutter: float = 0.06,
) -> ResolvedTextLine:
    """Build a resolved list-item line for the growth tests."""
    return ResolvedTextLine(
        text=text,
        nominal_text_height=nominal,
        toolpath_text_height=nominal - cutter,
        cutter_diameter=cutter,
        character_spacing=0.09,
        line_spacing=0.1,
        optimize_line_content=enabled,
        optimize_line_content_max_lines=max_lines,
        marker_text=marker,
        align_group_id=group,
        list_item=True,
        indent_left=indent,
    )


class TestListItemGrowth:
    """A list item grows into a hanging-indent block on the WIDTH criterion."""

    def test_fitting_item_stays_one_line(self) -> None:
        """An item whose words fit the text budget is untouched."""
        # budget = width 4.0 - 2*0.1 margin - 0.3 indent = 3.6in.
        # "AAA BBB" = 7 chars * 0.1 + 1 space * 0.2 = 0.9in -- fits.
        label = _label("m", _list_line("AAA BBB"))
        assert _reflow_label(label, _char_probe()) is None

    def test_wide_item_grows_to_fit(self) -> None:
        """An over-wide item partitions into as many lines as it needs."""
        # 30 chars + 5 spaces = 4.0in > 3.6in budget: one extra line fits it.
        label = _label("m", _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF"))
        result = _reflow_label(label, _char_probe())
        assert result is not None
        texts = [line.text for line in result.content]
        assert len(texts) == 2
        # Word order is preserved across the split.
        assert " ".join(texts) == "AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF"

    def test_growth_stops_at_the_first_fitting_line_count(self) -> None:
        """The item grows only as far as the budget requires."""
        # 6 words of 5 chars: 1 line = 4.0in, 2 lines = ~2.1in (fits 3.6).
        label = _label("m", _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF"))
        result = _reflow_label(label, _char_probe())
        assert result is not None
        assert len(result.content) == 2

    def test_cap_limits_the_growth(self) -> None:
        """optimize_line_content_max_lines ceilings the item's line count."""
        # Needs 3 lines to fit; the cap stops it at 2 (the widest layout wins).
        label = _label(
            "m",
            _list_line(
                "AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF GGGGG HHHHH IIIII",
                max_lines=2,
            ),
        )
        result = _reflow_label(label, _char_probe())
        assert result is not None
        assert len(result.content) == 2

    def test_continuation_lines_carry_no_marker(self) -> None:
        """The bullet/counter rides the item's FIRST line only."""
        label = _label("m", _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF"))
        result = _reflow_label(label, _char_probe())
        assert result is not None
        markers = [line.marker_text for line in result.content]
        assert markers[0] == "-"
        assert all(marker == "" for marker in markers[1:])

    def test_continuation_lines_keep_the_group_and_indent(self) -> None:
        """A grown line continues its item: same group, same indent column."""
        label = _label("m", _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF"))
        result = _reflow_label(label, _char_probe())
        assert result is not None
        for line in result.content:
            assert line.align_group_id == 0
            assert line.indent_left == 0.3
            assert line.list_item is True
            assert line.new_line is False

    def test_indent_shrinks_the_budget(self) -> None:
        """A deeper marker column forces an extra line at the same text."""
        # 4 words of 5 chars: 2.0in + 3 spaces * 0.3in = 2.9in natural width.
        text = "AAAAA BBBBB CCCCC DDDDD"
        # Shallow indent: budget 4.0 - 0.2 - 0.3 = 3.5in -- the text fits.
        shallow = _label("m", _list_line(text, indent=0.3))
        assert _reflow_label(shallow, _char_probe()) is None
        # Deep indent: budget 4.0 - 0.2 - 1.2 = 2.6in -- the text must split.
        deep = _label("m", _list_line(text, indent=1.2))
        result = _reflow_label(deep, _char_probe())
        assert result is not None
        assert len(result.content) == 2

    def test_growth_needs_no_compression_budget(self) -> None:
        """The width criterion works with max_h_compress == 0 (no ScaleProbe)."""
        label = _label("m", _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF"))
        # No scale_probe passed at all: the growth loop never renders one.
        result = _reflow_label(label, _char_probe(), scale_probe=None)
        assert result is not None
        assert len(result.content) == 2

    def test_items_never_exchange_words(self) -> None:
        """One item's words never move onto its sibling's lines."""
        label = _label(
            "m",
            _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF", group=0),
            _list_line("XXXXX YYYYY", group=0),
        )
        result = _reflow_label(label, _char_probe())
        assert result is not None
        first_words = set(result.content[0].text.split() + result.content[1].text.split())
        assert first_words == {"AAAAA", "BBBBB", "CCCCC", "DDDDD", "EEEEE", "FFFFF"}

    def test_single_word_item_never_grows(self) -> None:
        """A one-word item cannot split (every line keeps at least one word)."""
        label = _label("m", _list_line("AAAAAAAAAAAAAAAAAAAA", indent=3.7))
        assert _reflow_label(label, _char_probe()) is None

    def test_disabled_item_is_inert(self) -> None:
        """An item opting out of reflow keeps its authored single line."""
        label = _label("m", _list_line("AAAAA BBBBB CCCCC DDDDD EEEEE", enabled=False))
        assert _reflow_label(label, _char_probe()) is None

    def test_plain_group_untouched_by_the_list_rules(self) -> None:
        """A plain (non-list) group keeps the historical compression criterion."""
        # No budget (max_h_compress 0) and no cap: the plain group is a no-op
        # even though its text is over-wide -- only list items grow on width.
        label = _label("m", _line("AAAAA BBBBB CCCCC DDDDD EEEEE FFFFF", max_lines=None))
        assert _reflow_label(label, _char_probe()) is None


def test_text_color_tag_survives_the_reflow() -> None:
    """A ``<tc:color>`` word keeps its layer when it moves between lines.

    The reflow round-trips words through ``serialize_word`` into raw text and
    re-parses; the value tag must re-parse to the same canonical color
    (the resolver stores full names, so the round-trip is idempotent).
    """
    label = _label(
        "m",
        _line("<tc:red>AAAA</tc> BB"),
        _line("CC"),
    )
    result = _reflow_label(label, _plain_probe())
    assert result is not None
    first, second = result.content
    # The colored token is the widest word, so it stays alone on line 1 and
    # the plain 'BB' moves down beside 'CC' (the balanced fill).
    assert first.text == "<tc:red>AAAA</tc>"
    assert first.color_runs == ("red",) * 4
    assert second.text == "BB CC"
    assert second.has_color_runs is False


def test_text_color_canonicalizes_on_reparse() -> None:
    """The line's ``with_markup`` re-parse resolves the color canonically.

    The reflow's token parse has no resolver (keeps the raw argument); the
    line's own ``with_markup`` re-parse runs the resolver, so an
    abbreviation survives as the canonical full name.
    """
    line = _line("A<tc:red>B</tc>")
    moved = line.with_markup("A<tc:red>C</tc>")
    assert moved.color_runs == (None, "red")


# ---------------------------------------------------------------------------
# <space> dynamic-gap markup (Unit 3): the reflow pre-pass is space-aware.
# ---------------------------------------------------------------------------


def _space_line(
    text: str,
    *,
    enabled: bool = True,
    nominal: float = 0.5,
    cutter: float = 0.06,
) -> ResolvedTextLine:
    """Build a resolved line the pipeline builds one: raw text, then markup.

    ``ResolvedTextLine`` parses ``text`` into ``styled_runs``/``plain_text`` at
    construction, so the tag must arrive through :meth:`with_markup` (the same
    route ``_line`` takes for the other markup suites).
    """
    base = _line("placeholder", enabled=enabled, nominal=nominal, cutter=cutter)
    return base.with_markup(text)


def _space_label(
    *lines: ResolvedTextLine,
    width: float = 6.0,
    h_margin: float = 0.1,
) -> ResolvedLabel:
    """A label for the ``<space>`` reflow tests (``width - 2*h_margin`` is the box)."""
    return ResolvedLabel(
        id="space",
        count=1,
        width=width,
        height=2.0,
        margin=h_margin,
        h_margin=h_margin,
        v_margin=h_margin,
        content=list(lines),
    )


class TestSpaceAwareReflow:
    """A ``<space>`` marker rides its gap through the line-content reflow.

    The marker sits on the whitespace character it widens, so tokenizing on
    whitespace yields a marker-carrying separator style; the rebuild route
    (:meth:`ResolvedTextLine.with_markup`) re-derives the per-character
    fraction tuple from ``styled_runs``. These tests pin that round-trip -- and
    that the width probe charges the gap ONE normal space advance, tag
    characters free -- closing the gap the kerning suite pins for ``<+>``.
    """

    # Group fixture: 4 words, 3 lines, box 5.8in. The marker rides the gap
    # between 'BBB' and 'CCCCCCCC' (word junction 2). The width optimum of the
    # MARKER-FREE group breaks at junction 2, which would swallow the gap; with
    # the marker present the break tier pushes the DP to junction 1, which
    # keeps the marked pair together and carries the tag into line 2.
    _PLAIN = ("AA BBB CCCCCCCC", "DDDD", "E")
    _SPACED = ("AA BBB<space>CCCCCCCC", "DDDD", "E")

    def _group(self, first: str) -> ResolvedLabel:
        """Build the 3-line reflow group with ``first`` as line 1's text."""
        line1 = _space_line(first) if "<space>" in first else _line(first)
        return _space_label(line1, _line(self._PLAIN[1]), _line(self._PLAIN[2]), width=6.0)

    def test_protection_is_inert_without_a_marker(self) -> None:
        """The marker-free group keeps the historical partition bit-identically."""
        plain = _reflow_label(self._group(self._PLAIN[0]), _plain_probe())
        assert plain is not None
        # Junction 2 is the width optimum and nothing protects it here.
        assert [line.plain_text for line in plain.content] == [
            "AA BBB",
            "CCCCCCCC",
            "DDDD E",
        ]

    def test_marker_costs_nothing_and_rides_its_gap(self) -> None:
        """The tag adds no width, and it lands on a gap (never a glyph)."""
        spaced = _reflow_label(self._group(self._SPACED[0]), _plain_probe())
        assert spaced is not None
        fractions = [_dynamic_space_fractions(line) for line in spaced.content]
        # Exactly one marker, carried through the reflow.
        assert sum(sum(1 for f in fr if f >= 0.0) for fr in fractions) == 1
        for line, fr in zip(spaced.content, fractions):
            # A marker-free line keeps the historical gate: an empty tuple.
            if not fr:
                continue
            assert len(fr) == len(line.plain_text)
            assert all(f < 0.0 or line.plain_text[i] == " " for i, f in enumerate(fr))
        # The gap is free to the width measure: the marked pair occupies the
        # SAME word partition the marker-free group reaches unprompted.
        assert [line.plain_text for line in spaced.content] == [
            "AA",
            "BBB CCCCCCCC",
            "DDDD E",
        ]

    def test_marker_survives_the_word_swap(self) -> None:
        """A gap-marked word pair that moves to another line keeps its marker."""
        result = _reflow_label(self._group(self._SPACED[0]), _plain_probe())
        assert result is not None
        first, second, third = result.content
        assert first.plain_text == "AA"
        assert second.plain_text == "BBB CCCCCCCC"
        assert third.plain_text == "DDDD E"
        # The marker rode the gap: it sits on the space between 'BBB' and
        # 'CCCCCCCC' (plain index 3) on the line the pair moved to.
        assert _dynamic_space_fractions(second) == (-1.0, -1.0, -1.0, 1.0) + (-1.0,) * 8
        assert _dynamic_space_fractions(first) == ()
        assert _dynamic_space_fractions(third) == ()

    def test_break_never_swallows_the_marker(self) -> None:
        """A partition that fills narrower by breaking ON the gap is refused.

        ``AA`` / ``BBB<space>CCCCCCCC`` / ``DDDD`` / ``E`` (box 1.16): the width
        optimum breaks after ``BBB``, deleting the marked gap. The break tier
        outranks width, so the layout is left alone -- the requested fill
        survives, and the reflow reports no change.
        """
        label = _space_label(_space_line("AA BBB<space>CCCCCCCC"), _line("DDDD E"), width=1.36)
        assert _reflow_label(label, _plain_probe()) is None

    def test_probe_charges_one_space_advance_per_marker(self) -> None:
        """The pair-measure route charges a marked gap one normal advance."""
        calls: List[int] = []

        def probe(line: ResolvedTextLine) -> float:
            calls.append(1)
            return 0.1 * len(line.plain_text)

        line = _space_line("AA<space>BBB")
        words = _word_tokens(line)
        assert [token for token, _style in words] == ["AA", "BBB"]
        cache: Dict[Tuple[int, str], float] = {}
        for token, _style in words:
            cache[(0, token)] = probe(line.with_markup(token))
        advance = _measure_space_advance(line, words, probe, cache, 0)
        # pair 'AA BBB' (0.6) - 'AA' (0.2) - 'BBB' (0.3) = 0.1 = one glyph
        # width per plain char: the tag characters cost NOTHING.
        assert advance == pytest.approx(0.1)

    def test_reflowed_marker_line_fills_the_box(self) -> None:
        """Acceptance: after the words move, the marker's gap fills the box.

        The reflow rebalances the words, the render expands the gap the moved
        pair carries -- ink rides the box. The same partition WITHOUT the tag
        leaves the line at its natural width, which pins that the fill is the
        marker's doing and not the reflow's.
        """
        moved = _reflow_label(self._group(self._SPACED[0]), _plain_probe())
        assert moved is not None
        assert _dynamic_space_fractions(moved.content[1]) != ()
        _lc, entries = _render_text_local_with_bounds(moved)
        assert len(entries) == 3
        min_x, max_x = entries[1].bounds[0], entries[1].bounds[2]
        assert min_x == pytest.approx(0.1, abs=1e-4)
        assert max_x == pytest.approx(5.9, abs=1e-4)
        # The same partition WITHOUT the marker: natural width, no fill.
        _lc2, entries2 = _render_text_local_with_bounds(
            _space_label(_line("AA"), _line("BBB CCCCCCCC"), _line("DDDD E"), width=6.0)
        )
        natural = entries2[1].bounds[2] - entries2[1].bounds[0]
        assert natural < max_x - min_x - 0.5

    def test_marker_is_an_ordinary_space_to_the_tokenizer(self) -> None:
        """A marker gap is a legal soft break, and it re-emits the BARE form.

        ``hello<space>world`` parses to plain text ``hello world``: the tag
        characters are free and the character under the marker IS the whitespace
        the tokenizer breaks on, so the token stream is the plain-text stream
        with the fraction riding the separator style. Rebuilding the tokens by
        the reflow's own route (:func:`_join_tokens`) re-emits the self-closing
        ``<space>`` -- never a ``</space>``, which the tag never has.
        """
        line = _space_line("Hello<space>world")
        assert line.plain_text == "Hello world"
        words = _word_tokens(line)
        assert [token for token, _style in words] == ["Hello", "world"]
        # The gap after 'Hello' carries the marker; nothing follows 'world'.
        assert [style.dynamic_space for _token, style in words] == [1.0, -1.0]
        assert words[-1][1] == PLAIN
        assert _marked_junctions(words) == frozenset({1})
        joined = _join_tokens(words, "<", ">")
        assert joined == "Hello<space>world"
        assert "</space>" not in joined

    def test_moved_line_keeps_the_marker_in_its_raw_text(self) -> None:
        """The reflowed line's markup carries the tag at its gap's index.

        The suite above pins the per-character fraction tuple; the raw markup is
        what a shop writes and what the layout report prints, so the moved
        line's ``text`` is pinned here together with the plain space it marks --
        the tag costs no character, so ``text.index`` and ``plain_text.index``
        agree on the word boundary and the run round-trips through
        :func:`serialize_runs`.
        """
        from plt_optimizer.generate.markup import parse_markup

        result = _reflow_label(self._group(self._SPACED[0]), _plain_probe())
        assert result is not None
        second = result.content[1]
        assert second.text == "BBB<space>CCCCCCCC"
        assert second.plain_text == "BBB CCCCCCCC"
        # The marker sits on the space between 'BBB' and 'CCCCCCCC' (index 3)
        # on the line the marked pair moved to.
        assert second.plain_text.index(" ") == 3
        assert second.text.index("<space>") == len("BBB")
        assert serialize_runs(parse_markup(second.text, "<", ">").runs, "<", ">") == second.text

    def test_break_at_the_marker_splits_the_line_and_keeps_both_tags(self) -> None:
        """Splitting one marked line in two leaves a working tag on each side.

        ``AA<space>BB CC<space>DD`` over ``E`` (box 5.8, 5 words): the width
        optimum ends line 1 after ``BB``, so the break rides the plain junction
        between the two marked gaps and each produced line keeps one marker. The
        serialization round-trip reproduces the tag on both sides.
        """
        from plt_optimizer.generate.markup import parse_markup

        result = _reflow_label(
            _space_label(_space_line("AA<space>BB CC<space>DD"), _line("E"), width=6.0),
            _plain_probe(),
        )
        assert result is not None
        assert [line.text for line in result.content] == ["AA<space>BB", "CC<space>DD E"]
        for line in result.content:
            assert line.text.count("<space>") == 1
            assert "</space>" not in line.text
            assert serialize_runs(parse_markup(line.text, "<", ">").runs, "<", ">") == line.text

    def test_serialize_runs_emits_the_self_closing_form(self) -> None:
        """``serialize_runs`` writes the bare marker; the minimum is dropped.

        X == 1.0 is the default, so a bare ``<space>`` run re-emits bare, and
        ``<space:1.0>`` canonicalizes to it. A NON-default minimum does not come
        back: ``<space:0>`` and ``<space:2.5>`` both serialize to the bare form,
        i.e. 1.0 (the self-closing branch of ``serialize_runs`` never consults
        the tag's argument formatter), so a collapse that the reflow moves to
        another line engraves as a full space. Pinned as production behaves
        today; the divergence from the markup contract is reported.
        """
        from plt_optimizer.generate.markup import parse_markup

        def round_trip(text: str) -> str:
            return serialize_runs(parse_markup(text, "<", ">").runs, "<", ">")

        def fraction_at_one(text: str) -> float:
            return [run.style.dynamic_space for run in parse_markup(text, "<", ">").runs][1]

        assert fraction_at_one("AA<space>BB") == 1.0
        assert round_trip("AA<space>BB") == "AA<space>BB"
        assert round_trip("AA<space:1.0>BB") == "AA<space>BB"
        # The parse side reads the argument; the serialize side loses it.
        assert fraction_at_one("AA<space:0>BB") == 0.0
        assert fraction_at_one("AA<space:2.5>BB") == 2.5
        assert round_trip("AA<space:0>BB") == "AA<space>BB"
        assert round_trip("AA<space:2.5>BB") == "AA<space>BB"


#: The attribute-form inline slot, as authored (quotes are the YAML-safe kind).
SLOT = '<toolpath="art/rect.plt">'


def _slot_round_trip(text: str) -> str:
    """Canonical serialization of ``text`` (the reflow rebuild's re-parse)."""
    from plt_optimizer.generate.markup import parse_markup as _parse

    return serialize_runs(_parse(text, "<", ">").runs, "<", ">")


def _slot_refs_of(text: str) -> List[ToolpathRef]:
    """The slot references carried by ``text``'s runs, in order."""
    from plt_optimizer.generate.markup import parse_markup as _parse

    runs = _parse(text, "<", ">").runs
    return [run.style.toolpath for run in runs if run.style.toolpath is not None]


class TestInlineToolpathTokens:
    """The inline ``<toolpath>`` slot is ONE reflow token.

    A path is a filename: a break inside ``<toolpath="art/my rect.plt">``
    would silently destroy the reference, and the marker character is
    deliberately non-whitespace so a slot glued between glyphs is not a break
    opportunity either.
    """

    def test_a_standalone_slot_is_one_token(self) -> None:
        assert _word_tokens(_line(SLOT)) == [(SLOT, PLAIN)]

    def test_a_slot_glued_between_glyphs_stays_one_token(self) -> None:
        """The marker is not whitespace, so it is not a break point."""
        assert [token for token, _style in _word_tokens(_line(f"LOGO{SLOT}TAIL"))] == [
            f"LOGO{SLOT}TAIL"
        ]

    def test_a_path_with_a_space_never_splits(self) -> None:
        """The quote keeps the path in one attribute, so one token."""
        text = 'a <toolpath="art/my rect.plt"> b'
        assert [token for token, _style in _word_tokens(_line(text))] == [
            "a",
            '<toolpath="art/my rect.plt">',
            "b",
        ]

    def test_every_optional_survives_the_token_round_trip(self) -> None:
        text = 'X <toolpath="art/rect.plt" scale=2 rotation=90 translate_y=0.25> Y'
        tokens = [token for token, _style in _word_tokens(_line(text))]
        refs = _slot_refs_of(tokens[1])
        assert len(refs) == 1
        assert refs[0].scale == pytest.approx(2.0)
        assert refs[0].rotation_degrees == pytest.approx(90.0)
        assert refs[0].translate_y == pytest.approx(0.25)

    def test_a_slot_inside_a_span_travels_with_its_style(self) -> None:
        """``<b>`` wraps each word of the span; the slot's own style rides along."""
        serialized = [token for token, _style in _word_tokens(_line(f"<b>bold {SLOT} end</b>"))]
        assert len(serialized) == 3
        refs = _slot_refs_of(serialized[1])
        assert len(refs) == 1, f"the slot payload was lost: {serialized[1]!r}"
        assert refs[0].path.endswith("art/rect.plt")

    def test_no_token_carries_the_marker_character(self) -> None:
        """The control character is a parse product, never token text."""
        for text in (SLOT, f"A {SLOT} B", f"LOGO{SLOT}TAIL", f"<b>x {SLOT}</b>"):
            for token, _style in _word_tokens(_line(text)):
                assert TOOLPATH_MARKER not in token, token


class TestInlineToolpathReflow:
    """Reflowing a slot-bearing line keeps the reference and the true width."""

    def test_slots_survive_a_real_reflow(self) -> None:
        label = _label("lbl", _line(f"AAA BBB {SLOT} CCC"), _line("DDD EEE"))
        result = apply_line_content_reflow([label], probe=_char_probe())
        assert result is not None
        content = result[0].content
        rebuilt = " ".join(line.text for line in content)
        assert _slot_round_trip(rebuilt) == _slot_round_trip(f"AAA BBB {SLOT} CCC DDD EEE")
        # The marker is a parse product: it lives in plain_text (the layout
        # view), and exactly one line still owns the slot.
        assert sum(line.plain_text.count(TOOLPATH_MARKER) for line in content) == 1

    def test_a_moved_slot_still_names_its_file(self) -> None:
        label = _label("lbl", _line(f"AAA BBB {SLOT} CCC"), _line("DDD EEE"))
        result = apply_line_content_reflow([label], probe=_char_probe())
        assert result is not None
        carriers = [line for line in result[0].content if line.has_inline_toolpath]
        assert len(carriers) == 1
        refs = carriers[0].inline_toolpath_refs
        assert len(refs) == 1
        assert refs[0].path.endswith("art/rect.plt")

    def test_a_slot_width_is_charged_to_the_layout(self) -> None:
        """The slot is wide ink: the reflow partitions around its true width."""

        def probe(line: ResolvedTextLine) -> float:
            plain = line.plain_text
            # One slot = 1.0in of art, replacing the 0.1in of a plain character.
            return 0.1 * len(plain) + 0.2 * plain.count(" ") + 0.9 * plain.count(TOOLPATH_MARKER)

        label = _label("lbl", _line(f"{SLOT} AAAA BBBB"), _line("CCCC"), width=1.6)
        source_widest = max(probe(line) for line in label.content)
        result = apply_line_content_reflow([label], probe=probe)
        assert result is not None
        result_widest = max(probe(line) for line in result[0].content)
        # The source shape charges the slot's whole inch to the first line; a
        # plain glyph of the same character count would not have forced a move.
        assert source_widest == pytest.approx(2.4)
        assert result_widest < source_widest
        assert any(line.has_inline_toolpath for line in result[0].content)

    def test_a_slot_line_keeps_the_plain_line_shape_when_untouched(self) -> None:
        """One short slot line is returned untouched (no clone churn)."""
        label = _label("lbl", _line(SLOT))
        result = apply_line_content_reflow([label], probe=_char_probe())
        assert result is None or result[0].content[0].text == SLOT
