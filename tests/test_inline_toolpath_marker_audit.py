"""The slot marker character must never leak into a text-semantics consumer.

An inline ``<toolpath>`` slot occupies ONE character of
``ResolvedTextLine.plain_text``: :data:`~plt_optimizer.generate.markup.TOOLPATH_MARKER`
(``\\x00``). That is the design -- the slot needs a position in the text flow so
kerning, alignment, reflow and the pitch model treat it as a wide glyph -- and it
is also a control character, which is:

* **unrenderable** by a font (a PLT/TTF font has no glyph for it, and feeding it
  one warns and engraves garbage),
* **unreadable** in a report (a layout report, a JSON payload, a log line),
* **not a glyph** for the per-character consumers: decorations, glyph counts,
  collision/relief glyph walking.

So the pipeline keeps the marker in ``plain_text`` (geometry, index-aligned
per-character arrays) and every HUMAN-facing surface renders
:meth:`~plt_optimizer.generate.resolution.ResolvedTextLine.plain_text_display`
(``[toolpath: star.plt]``). This module audits each consumer named by that rule,
plus a repo-wide pin that no report surface emits a control character.

Run: pytest tests/test_inline_toolpath_marker_audit.py -v
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Sequence

import pytest

from plt_optimizer.generate.collision.detection import LabelRenderError, _check_shift_fits
from plt_optimizer.generate.generation_report import build_report
from plt_optimizer.generate.label_renderer import (
    _font_segments,
    _split_runs_at_markers,
    _underline_render_gate,
    render_label_to_plt,
)
from plt_optimizer.generate.layout_report import (
    collect_line_findings,
    format_layout_report,
    line_display_text,
)
from plt_optimizer.generate.markup import (
    TOOLPATH_MARKER,
    ToolpathRef,
    describe_marker_text,
    is_toolpath_marker,
)
from plt_optimizer.generate.resolution import ResolvedLabel, ResolvedTextLine, resolve_job_spec
from plt_optimizer.generate.schema import parse_yaml
from plt_optimizer.generate.toolpath import clear_toolpath_cache
from plt_optimizer.generate.usage_stats import (
    _characters_usage,
    _countable_indices,
    _countable_markers,
    _countable_text,
    _line_char_bands,
)

#: 1.0 x 0.5in of art (1016 device units per inch).
RECT_PLT = "IN;SP9000;PU0,0;PD0,508,1016,508,0;PU;SP;IN;\n"

#: The markup's single-quoted attribute form, so a text line embeds in a
#: double-quoted YAML scalar without escaping.
SLOT = "<toolpath='art/rect.plt'>"


def _resolve(tmp_path: Path, texts: Sequence[str]) -> List[ResolvedLabel]:
    """Resolve a one-label job whose content lines are ``texts``.

    Args:
        tmp_path: Directory for the spec (the resolver's base directory) and the
            ``art/rect.plt`` fixture every slot references.
        texts: One entry per ``content:`` text line (markup allowed).

    Returns:
        The job's resolved labels, in spec order.
    """
    (tmp_path / "art").mkdir(parents=True, exist_ok=True)
    (tmp_path / "art" / "rect.plt").write_text(RECT_PLT, encoding="ascii")
    clear_toolpath_cache()
    body = "      content:\n" + "".join(f'        - text: "{text}"\n' for text in texts)
    spec = tmp_path / "spec.yaml"
    spec.write_text(
        "job:\n"
        '  name: "Inline toolpath marker audit"\n'
        "  width: 8.0\n"
        "  height: 3.0\n"
        "  margin: 0.2\n"
        "  text_height: 0.375\n"
        "  plates:\n"
        "    - id: p1\n"
        "      width: 24.0\n"
        "      height: 16.0\n"
        "  labels:\n"
        "    - id: L1\n"
        f"{body}",
        encoding="utf-8",
    )
    return resolve_job_spec(parse_yaml(spec), spec_dir=tmp_path)


def _line(tmp_path: Path, text: str) -> ResolvedTextLine:
    """Return the single content line of a one-line job."""
    return _resolve(tmp_path, [text])[0].content[0]


def _assert_no_control_character(text: str, surface: str) -> None:
    """Fail with the offending surface named when ``text`` carries a control char."""
    offenders = sorted({repr(char) for char in text if ord(char) < 32 and not char.isspace()})
    assert not offenders, f"{surface} emitted control character(s) {offenders}: {text[:120]!r}"


class TestMarkupDisplayHelper:
    """The single place that turns a slot character into readable text."""

    def test_a_slot_becomes_its_file_name(self) -> None:
        refs = (
            None,
            None,
            ToolpathRef(
                path="C:\\shop\\art\\5-sided-star.plt",
                scale=1.0,
                rotation_degrees=0.0,
                translate_y=0.0,
            ),
        )
        assert (
            describe_marker_text(f"AB{TOOLPATH_MARKER}", refs) == "AB[toolpath: 5-sided-star.plt]"
        )

    def test_a_slot_without_a_ref_still_names_the_tag(self) -> None:
        assert describe_marker_text(f"A{TOOLPATH_MARKER}B") == "A[toolpath]B"

    def test_marker_free_text_is_returned_unchanged(self) -> None:
        # The identity pin: a markup-free line pays nothing (same object).
        text = "PLAIN TEXT 1234"
        assert describe_marker_text(text) is text

    def test_no_control_character_survives(self) -> None:
        out = describe_marker_text(f"  {TOOLPATH_MARKER}{TOOLPATH_MARKER} x")
        _assert_no_control_character(out, "describe_marker_text")


class TestResolvedLineDisplay:
    """The line offers both views: the marker for geometry, names for humans."""

    def test_display_names_every_slot_in_order(self, tmp_path: Path) -> None:
        line = _line(tmp_path, f"A {SLOT} B {SLOT}")
        assert line.plain_text == f"A {TOOLPATH_MARKER} B {TOOLPATH_MARKER}"
        assert line.plain_text_display == "A [toolpath: rect.plt] B [toolpath: rect.plt]"

    def test_plain_text_stays_the_geometry_view(self, tmp_path: Path) -> None:
        line = _line(tmp_path, f"A {SLOT}")
        # Index alignment with the per-character arrays is what the renderer,
        # the fit gate and the pitch model read -- the display form has a
        # DIFFERENT length and must never be used for that.
        assert len(line.plain_text) == len(line.per_char_toolpaths)
        assert len(line.plain_text_display) > len(line.plain_text)

    def test_a_text_line_displays_as_itself(self, tmp_path: Path) -> None:
        line = _line(tmp_path, "NO SLOTS HERE")
        assert line.plain_text_display == line.plain_text == "NO SLOTS HERE"


class TestLayoutReport:
    """The per-line finding names the art; the report stays printable."""

    def test_line_display_text_names_the_slot(self, tmp_path: Path) -> None:
        line = _line(tmp_path, f"ID-7 {SLOT}")
        assert line_display_text(line) == "ID-7 [toolpath: rect.plt]"

    def test_line_display_text_falls_back_for_a_bare_object(self) -> None:
        class _Duck:
            plain_text = "ducked"

        assert line_display_text(_Duck()) == "ducked"  # type: ignore[arg-type]

    def test_every_finding_text_is_printable(self, tmp_path: Path) -> None:
        labels = _resolve(tmp_path, [f"AB {SLOT}", "PLAIN LINE"])
        rendered = render_label_to_plt(labels[0])
        for finding in collect_line_findings(rendered):
            _assert_no_control_character(finding.text, "LineFinding.text")

    def test_the_formatted_report_is_printable(self, tmp_path: Path) -> None:
        # A ``<scale>`` run: the markup-scale finding prints the line's text,
        # which is where a raw slot character used to surface.
        labels = _resolve(tmp_path, [f"<scale:1.5>AB{SLOT}</scale>"])
        rendered = render_label_to_plt(labels[0])
        report = "\n".join(format_layout_report(labels, {labels[0].id: rendered}, full=True))
        _assert_no_control_character(report, "layout report")
        assert "[toolpath: rect.plt]" in report, report


class TestGenerationReport:
    """The JSON payload's per-line text is the display form."""

    def test_the_json_payload_has_no_control_character(self, tmp_path: Path) -> None:
        labels = _resolve(tmp_path, [f"AB {SLOT}"])
        rendered = {labels[0].id: render_label_to_plt(labels[0])}
        report = build_report(
            name="marker audit",
            job_id="audit",
            spec_path=tmp_path / "spec.yaml",
            output_dir=tmp_path,
            report_dir=tmp_path,
            resolved_labels=labels,
            rendered_by_id=rendered,
        )
        _assert_no_control_character(json.dumps(report), "generation report JSON")


class TestUsageStats:
    """A slot engraves art, so it is counted as NEITHER a glyph nor a space."""

    def test_a_slot_is_not_counted_as_a_glyph(self, tmp_path: Path) -> None:
        labels = _resolve(tmp_path, [f"AB {SLOT}"])
        usage = _characters_usage(labels)
        assert usage["total"] == 2, "A and B only -- a slot is art, not a glyph"

    def test_a_slot_is_not_counted_as_a_space(self, tmp_path: Path) -> None:
        labels = _resolve(tmp_path, [f"A {SLOT}"])
        usage = _characters_usage(labels)
        assert usage["total"] == 1
        assert usage["spaces_excluded"] == 1, (
            "the one real space; a slot is neither a glyph nor a space"
        )

    def test_a_slot_only_line_counts_nothing(self, tmp_path: Path) -> None:
        labels = _resolve(tmp_path, [SLOT])
        assert _characters_usage(labels)["total"] == 0

    def test_scale_bands_stay_aligned_across_a_slot(self, tmp_path: Path) -> None:
        # <scale:2>AB then a slot: dropping the slot must not shift the factor of
        # any later character, so the bands match the same text without the slot.
        with_slot = dict(_line_char_bands(_line(tmp_path, f"<scale:2>AB{SLOT}</scale>")))
        without_slot = dict(_line_char_bands(_line(tmp_path, "<scale:2>AB</scale>")))
        assert with_slot == without_slot
        assert sum(with_slot.values()) == 2

    def test_countable_helpers_drop_the_marker(self, tmp_path: Path) -> None:
        line = _line(tmp_path, f"A {SLOT}B")
        assert _countable_text(line) == "AB"
        assert _countable_indices(line) == [0, 3]  # 'A', space, slot, 'B'
        assert TOOLPATH_MARKER not in _countable_markers(line)


class TestFontRenderersNeverSeeTheMarker:
    """The composed walk splits the slot out of every font segment."""

    def test_no_font_segment_carries_the_marker(self, tmp_path: Path) -> None:
        line = _line(tmp_path, f"AB {SLOT} CD")
        segments = _font_segments(line)
        assert segments, "a slot line still produces segments for its glyphs"
        for font, start, end in segments:
            text = line.plain_text[start:end]
            # Each segment is EITHER the slot (its own segment, which the
            # composer answers with artwork) or marker-free text a font can
            # render -- never a text segment carrying a control character.
            assert is_toolpath_marker(text) or TOOLPATH_MARKER not in text, (
                f"marker rode inside a font segment: {text!r} (font={font!r})"
            )

    def test_a_marker_only_line_produces_no_text_segment(self, tmp_path: Path) -> None:
        line = _line(tmp_path, SLOT)
        texts = [line.plain_text[start:end] for _font, start, end in _font_segments(line)]
        assert texts and all(is_toolpath_marker(text) for text in texts)


class TestDecorationsBreakAtASlot:
    """Underline/strikethrough spans are measured from glyph bboxes a slot lacks."""

    def test_the_split_drops_the_slot_character(self) -> None:
        text = f"A{TOOLPATH_MARKER}B"
        assert _split_runs_at_markers(text, ((0, 2),)) == ((0, 0), (2, 2))

    def test_a_slot_only_run_engraves_no_decoration(self) -> None:
        assert _split_runs_at_markers(TOOLPATH_MARKER, ((0, 0),)) == ()

    def test_a_plain_run_is_untouched(self) -> None:
        # The identity pin: no slot, no change (every existing <u>/<s> label).
        assert _split_runs_at_markers("AB CD", ((0, 4),)) == ((0, 4),)

    def test_the_underline_gate_excludes_the_slot(self, tmp_path: Path) -> None:
        line = _line(tmp_path, f"<u>A{SLOT}B</u>")
        assert line.plain_text == f"A{TOOLPATH_MARKER}B"
        assert _underline_render_gate(line) == ((0, 0), (2, 2))


class TestCollisionMessages:
    """The collision failure message names the art, not a control character."""

    def test_the_overflow_error_names_the_slot(self, tmp_path: Path) -> None:
        label = _resolve(tmp_path, [f"AB {SLOT}"])[0]
        with pytest.raises(LabelRenderError) as excinfo:
            # A slide far wider than the label: the budget check must fail, and
            # its message is built from the line's DISPLAY text.
            _check_shift_fits(label, 0, (0.0, 0.0, 4.0, 0.4), "left", 12.0, 0.2, 5.0)
        message = str(excinfo.value)
        _assert_no_control_character(message, "collision overflow message")
        assert "[toolpath: rect.plt]" in message
