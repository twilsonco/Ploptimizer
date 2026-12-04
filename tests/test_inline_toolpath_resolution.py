"""Resolution contract for the inline ``<toolpath>`` tag (markup -> line).

A ``<toolpath="art/logo.plt" scale=0.5 rotation=90 translate_y=0.1>`` tag is a
glyph-width SLOT inside a text line, so resolution owns two things the whole-line
``toolpath`` content item never needed:

* **Path canonicalization at parse time** -- the ``<f:...>``/``<tc:...>`` mirror.
  The job spec's directory is the base (a spec's artwork paths are spec-relative,
  the same rule as a content item's ``path``), so the ref carries the path the
  pipeline will open, a missing file aborts the job with the tag position, and
  the raw text carries the CANONICAL path -- which makes the line-content
  reflow's serialize/re-parse round-trip idempotent.
* **Per-character refs, DERIVED** -- :attr:`ResolvedTextLine.per_char_toolpaths`
  expands from :attr:`~ResolvedTextLine.styled_runs` on demand, so a pre-pass
  that rewrites the line's text (``with_markup``, the reflow) keeps every slot on
  its own pose. A stored positional array goes stale when words move.

Everything here is markup-level: geometry loading, the fit gate and rendering are
pinned by the renderer/export suites.

Run: pytest tests/test_inline_toolpath_resolution.py -v
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

import pytest

from plt_optimizer.generate.markup import (
    TOOLPATH_MARKER,
    MarkupError,
    ToolpathRef,
    parse_markup,
    serialize_runs,
)
from plt_optimizer.generate.resolution import ResolvedTextLine, resolve_job_spec
from plt_optimizer.generate.schema import JobSpec, parse_yaml
from plt_optimizer.generate.toolpath import clear_toolpath_cache

#: A rect small enough to sit inside a 3 x 1.5in label at scale 1.0
#: (1016 device units per inch, so this is 1.0 x 0.5in).
RECT_PLT = "IN;SP9000;PU0,0;PD0,508,1016,508,0;PU;SP;IN;\n"


def _first_line(tmp_path: Path, body: str, *, art: bool = True) -> ResolvedTextLine:
    """Resolve a one-label spec and return its first text line.

    Args:
        tmp_path: Directory for the spec (the resolver's base directory).
        body: The label's ``content:`` block, indented as written.
        art: Write the ``art/rect.plt`` fixture a slot references.

    Returns:
        The first resolved text line of the spec's single label.
    """
    if art:
        art_dir = tmp_path / "art"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "rect.plt").write_text(RECT_PLT, encoding="ascii")
    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(
        "job:\n"
        '  name: "Inline toolpath resolution"\n'
        "  width: 3.0\n"
        "  height: 1.5\n"
        "  margin: 0.15\n"
        "  text_height: 0.375\n"
        "  plates:\n"
        "    - id: p1\n"
        "      width: 24.0\n"
        "      height: 16.0\n"
        "  labels:\n"
        "    - id: L1\n"
        "      content:\n"
        f"{body}",
        encoding="utf-8",
    )
    job: JobSpec = parse_yaml(spec_file)
    clear_toolpath_cache()
    labels = resolve_job_spec(job, spec_dir=spec_file.parent)
    return labels[0].content[0]


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    """Isolate the toolpath parse cache per test (keyed on absolute paths)."""
    clear_toolpath_cache()


class TestPathCanonicalization:
    """The ref carries the path the pipeline will open, resolved from the spec dir."""

    def test_relative_path_resolves_against_the_spec_directory(self, tmp_path: Path) -> None:
        """A spec-relative artwork path becomes absolute in the ref."""
        line = _first_line(tmp_path, "        - text: \"A <toolpath='art/rect.plt'> B\"\n")
        assert line.has_inline_toolpath
        refs = line.inline_toolpath_refs
        assert len(refs) == 1
        assert refs[0].path == str(tmp_path / "art" / "rect.plt")
        assert Path(refs[0].path).is_file()

    def test_the_line_records_its_file_location_context(self, tmp_path: Path) -> None:
        """The renderer loads slot geometry later, from the recorded base."""
        line = _first_line(tmp_path, "        - text: \"<toolpath='art/rect.plt'>\"\n")
        assert line.toolpath_base_dir == str(tmp_path)
        resolver = line.inline_toolpath_resolver
        assert resolver is not None
        assert resolver("art/rect.plt") == str(tmp_path / "art" / "rect.plt")

    def test_absolute_paths_survive_untouched(self, tmp_path: Path) -> None:
        """An absolute path is already canonical: the ref keeps it verbatim."""
        absolute = tmp_path / "art" / "rect.plt"
        line = _first_line(tmp_path, f"        - text: \"<toolpath='{absolute}'>\"\n")
        assert line.inline_toolpath_refs[0].path == str(absolute)

    def test_a_missing_file_aborts_with_the_tag_position(self, tmp_path: Path) -> None:
        """Fail loud (like an unknown ``<f:...>`` font): no silent literal text."""
        with pytest.raises(MarkupError) as excinfo:
            _first_line(
                tmp_path,
                "        - text: \"A <toolpath='gone.plt'> B\"\n",
                art=False,
            )
        message = str(excinfo.value)
        assert "at position 2" in message, message
        assert "gone.plt" in message, message
        assert "toolpath file not found" in message, message

    def test_the_raw_text_carries_the_canonical_path(self, tmp_path: Path) -> None:
        """The reflow round-trip re-resolves a canonical path to identity."""
        line = _first_line(tmp_path, "        - text: \"A <toolpath='art/rect.plt'> B\"\n")
        canonical = str(tmp_path / "art" / "rect.plt")
        serialized = serialize_runs(line.styled_runs)
        assert f'toolpath="{canonical}"' in serialized, serialized
        # Re-parsing the canonical form (what the reflow does) is the identity.
        again = parse_markup(
            serialized,
            "<",
            ">",
            toolpath_resolver=line.inline_toolpath_resolver,
        )
        assert serialize_runs(again.runs) == serialized
        assert [ref for ref in again.toolpath_refs if ref is not None] == list(
            line.inline_toolpath_refs
        )


class TestPerCharacterRefs:
    """The slot is one character of the line, aligned with every other array."""

    def test_slots_align_with_plain_text(self, tmp_path: Path) -> None:
        """Two slots: refs land exactly on the marker characters."""
        line = _first_line(
            tmp_path,
            "        - text: \"A<toolpath='art/rect.plt'>B<toolpath='art/rect.plt' scale=0.5>\"\n",
        )
        refs = line.per_char_toolpaths
        assert len(refs) == len(line.plain_text)
        marker_indexes = [
            index for index, char in enumerate(line.plain_text) if char == TOOLPATH_MARKER
        ]
        assert len(marker_indexes) == 2, repr(line.plain_text)
        assert all(refs[index] is not None for index in marker_indexes)
        assert all(ref is None for index, ref in enumerate(refs) if index not in marker_indexes)
        # Reading order, and the second slot's pose is its own.
        poses = [refs[index] for index in marker_indexes]
        assert poses[0] is not None and poses[1] is not None
        assert poses[0].scale == 1.0
        assert poses[1].scale == 0.5
        # Distinct refs, first-occurrence order (the report/fit-gate view).
        assert line.inline_toolpath_refs == (poses[0], poses[1])

    def test_a_markup_free_line_stays_on_the_fast_path(self, tmp_path: Path) -> None:
        """No markup: empty runs, empty refs, ``plain_text == text``."""
        line = _first_line(tmp_path, '        - text: "PLAIN"\n')
        assert line.per_char_toolpaths == (None, None, None, None, None)
        assert line.inline_toolpath_refs == ()
        assert not line.has_inline_toolpath
        assert line.plain_text == "PLAIN"
        assert all(run.style.toolpath is None for run in line.styled_runs)

    def test_the_slot_keeps_its_span_tags(self, tmp_path: Path) -> None:
        """A slot inside ``<b>`` joins that run's pen/cutter layer."""
        line = _first_line(
            tmp_path,
            "        - text: \"PRE <b><toolpath='art/rect.plt'></b> POST\"\n",
        )
        refs = line.per_char_toolpaths
        bold = line.bold_flags
        marker_index = line.plain_text.index(TOOLPATH_MARKER)
        assert refs[marker_index] is not None
        assert bold[marker_index] is True
        assert refs[0] is None and bold[0] is False

    def test_with_markup_reparse_keeps_the_refs(self, tmp_path: Path) -> None:
        """The pre-passes rebuild lines by swapping raw text: slots must ride."""
        line = _first_line(tmp_path, "        - text: \"A <toolpath='art/rect.plt'> B\"\n")
        updated = line.with_markup('Z <toolpath="art/rect.plt" rotation=90> Y')
        assert updated.plain_text == "Z \x00 Y", repr(updated.plain_text)
        # The re-parse used the line's own base, so the authored relative path
        # canonicalized exactly as the original resolve did.
        canonical = str(tmp_path / "art" / "rect.plt")
        assert updated.per_char_toolpaths == (
            None,
            None,
            ToolpathRef(path=canonical, rotation_degrees=90.0),
            None,
            None,
        )

    def test_with_markup_fails_loud_on_a_missing_slot(self, tmp_path: Path) -> None:
        """A reflow that invents a slot for a missing file aborts the job."""
        line = _first_line(tmp_path, '        - text: "PLAIN"\n')
        with pytest.raises(MarkupError):
            line.with_markup('Z <toolpath="gone.plt"> Y')


class TestHandRolledLines:
    """A line built directly (no spec) keeps the authored path -- no surprises."""

    def test_no_base_means_no_resolver(self) -> None:
        """``toolpath_base_dir=None``: parse keeps the raw path verbatim."""
        line = ResolvedTextLine(
            text='A <toolpath="art/rect.plt"> B',
            nominal_text_height=0.375,
            toolpath_text_height=0.375,
            cutter_diameter=0.0625,
            character_spacing=0.0,
            line_spacing=0.0,
        )
        assert line.inline_toolpath_resolver is None
        # A text swap (not a no-op), so the parse runs with no resolver at all.
        updated = line.with_markup('X <toolpath="art/rect.plt"> Y')
        refs: List[Optional[ToolpathRef]] = list(updated.per_char_toolpaths)
        authored = [ref for ref in refs if ref is not None]
        assert authored == [ToolpathRef(path="art/rect.plt")]


class TestRendererEmitsInlineSlots:
    """A slot is LINE INK: the renderer draws its art into the line's block.

    The composed walker splits the marker out of its neighbours' segments
    (:func:`~plt_optimizer.generate.label_renderer._font_segments`) and places
    the loaded geometry at the running cursor, so the art takes part in the
    kerning chain, joins the line's stroke list (which the descender relief,
    the collision probe, the holes and the packing all read) and consumes its
    own width as the advance.
    """

    def test_a_slot_only_line_is_its_art(self, tmp_path: Path) -> None:
        """The line's block IS the artwork: 1 rect, centred on the baseline."""
        from plt_optimizer.generate.label_renderer import TextChunkMode, _render_line_block

        line = _first_line(tmp_path, "        - text: \"<toolpath='art/rect.plt' scale=2>\"\n")
        block, _words, glyphs = _render_line_block(line, TextChunkMode.LINE)
        assert not block.is_empty()
        bounds = block.bounds()
        assert bounds is not None
        _x_min, y_min, x_max, y_max = bounds
        # The fixture is 1.0 x 0.5in; scale=2 makes it 2.0 x 1.0in.
        assert x_max - bounds[0] == pytest.approx(2.0, abs=1e-6)
        assert y_max - y_min == pytest.approx(1.0, abs=1e-6)
        # Centred on the baseline (y=0), not sat on it like a glyph.
        assert y_min == pytest.approx(-0.5, abs=1e-6)
        assert y_max == pytest.approx(0.5, abs=1e-6)
        # Artwork is not a character: it claims no glyph group.
        assert glyphs == ()

    def test_a_slot_lands_between_its_neighbouring_words(self, tmp_path: Path) -> None:
        """The art sits in the flow: after "A " and before " B", no overlap."""
        from plt_optimizer.generate.label_renderer import (
            TextChunkMode,
            _render_line_block,
            measure_line_natural_width,
        )

        slot = _first_line(tmp_path, "        - text: \"A <toolpath='art/rect.plt' scale=2> B\"\n")
        text_only = _first_line(tmp_path, '        - text: "A  B"\n')
        block, _words, _glyphs = _render_line_block(slot, TextChunkMode.LINE)
        bounds = block.bounds()
        assert bounds is not None
        # The art is 2.0in wide; the words are ordinary glyphs.
        assert bounds[2] - bounds[0] > measure_line_natural_width(text_only) + 1.5

    def test_translate_y_shifts_the_art_down_the_label(self, tmp_path: Path) -> None:
        """``translate_y`` keeps the item content's sign: positive = down."""
        from plt_optimizer.generate.label_renderer import TextChunkMode, _render_line_block

        lifted = _first_line(
            tmp_path, "        - text: \"<toolpath='art/rect.plt' translate_y=-0.25>\"\n"
        )
        block, _words, _glyphs = _render_line_block(lifted, TextChunkMode.LINE)
        bounds = block.bounds()
        assert bounds is not None
        assert bounds[1] == pytest.approx(0.25 - 0.25, abs=1e-6)  # -0.25 + 0.5
        assert bounds[3] == pytest.approx(0.25 + 0.25, abs=1e-6)

    def test_rotation_turns_the_art(self, tmp_path: Path) -> None:
        """A 90-degree slot swaps the art's extents (and its advance)."""
        from plt_optimizer.generate.label_renderer import (
            TextChunkMode,
            _render_line_block,
            measure_line_natural_width,
        )

        # scale=1.5 keeps the 1.0 x 0.5in fixture (0.75 x 1.5in turned
        # upright) inside the 3 x 1.5in label's content area.
        line = _first_line(
            tmp_path, "        - text: \"<toolpath='art/rect.plt' scale=1.5 rotation=90>\"\n"
        )
        block, _words, _glyphs = _render_line_block(line, TextChunkMode.LINE)
        bounds = block.bounds()
        assert bounds is not None
        assert bounds[2] - bounds[0] == pytest.approx(0.75, abs=1e-6)
        assert bounds[3] - bounds[1] == pytest.approx(1.5, abs=1e-6)
        assert measure_line_natural_width(line) == pytest.approx(0.75, abs=1e-6)

    def test_a_slot_line_owns_its_ink_in_the_extents_probe(self, tmp_path: Path) -> None:
        """Packing sees a slot line's ink, not its text bands."""
        from plt_optimizer.generate.label_renderer import measure_line_vertical_extents

        line = _first_line(tmp_path, "        - text: \"<toolpath='art/rect.plt' scale=2>\"\n")
        ascender, descender = measure_line_vertical_extents(line)
        # The probe reports NON-NEGATIVE distances from the baseline (see its
        # contract): the 1.0 x 0.5in art at scale 2 is centred on the baseline,
        # so it rises 0.5in above it AND hangs 0.5in below it -- past every text
        # band, which is exactly what baseline spacing must now charge for.
        assert ascender == pytest.approx(0.5, abs=1e-6)
        assert descender == pytest.approx(0.5, abs=1e-6)

    def test_the_label_renders_the_slot_into_its_plt(self, tmp_path: Path) -> None:
        """End to end: a slot-only label's HPGL carries the art's coordinates."""
        from plt_optimizer.generate.label_renderer import render_label_to_plt
        from plt_optimizer.generate.resolution import resolve_job_spec
        from plt_optimizer.generate.schema import parse_yaml

        (tmp_path / "art").mkdir(parents=True, exist_ok=True)
        (tmp_path / "art" / "rect.plt").write_text(RECT_PLT, encoding="ascii")
        spec_file = tmp_path / "spec.yaml"
        spec_file.write_text(
            "job:\n"
            '  name: "Inline slot render"\n'
            "  width: 3.0\n"
            "  height: 1.5\n"
            "  margin: 0.15\n"
            "  text_height: 0.375\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "  labels:\n"
            "    - id: L1\n"
            "      content:\n"
            "        - text: \"<toolpath='art/rect.plt' scale=2>\"\n",
            encoding="utf-8",
        )
        clear_toolpath_cache()
        label = resolve_job_spec(parse_yaml(spec_file), spec_dir=tmp_path)[0]
        rendered = render_label_to_plt(label)
        plt = rendered.plt_content
        # The rect is 2.0 x 1.0in at scale 2: 2032 x 1016 device units. The
        # emitted plot must span the art's width, not a glyph's few hundred.
        assert "PD" in plt
        numbers = [int(n) for n in re.findall(r"-?\d+", plt)]
        assert max(numbers) - min(numbers) >= 2000


class TestSlotPensAndLayers:
    """The slot engraves on the line's pen and follows its colour layer.

    Pens and layers are a DERIVED view of the line (``per_char_cutters`` /
    ``used_layers`` keyed by :func:`build_cutter_pen_map`), so the marker
    character only has to participate in those arrays - there is no slot-specific
    pen plumbing to keep in sync. The end-to-end half of this contract (the
    slot's ink landing in the coloured cutter's ``_txt_`` file on the colour's
    pen, arcs surviving as ``AA``) is pinned by
    :class:`tests.test_phase3_export.TestInlineToolpathDemoExample`.
    """

    def test_a_plain_slot_engraves_on_the_line_own_layer(self, tmp_path: Path) -> None:
        line = _first_line(tmp_path, "        - text: \"A <toolpath='art/rect.plt'> B\"")
        assert line.used_layers == ((line.cutter_diameter, line.text_color),)

    def test_a_slot_inside_a_coloured_run_joins_that_colour_layer(self, tmp_path: Path) -> None:
        line = _first_line(
            tmp_path, "        - text: \"A <tc:red><toolpath='art/rect.plt'></tc> B\""
        )
        assert line.text_color not in {"red"}
        layers = line.used_layers
        assert (line.cutter_diameter, "red") in layers, layers
        assert layers.index((line.cutter_diameter, "red")) == len(layers) - 1

    def test_per_char_cutters_stay_aligned_with_the_marker(self, tmp_path: Path) -> None:
        line = _first_line(
            tmp_path, "        - text: \"A <c:0.0625><toolpath='art/rect.plt'></c> B\""
        )
        cutters = line.per_char_cutters
        assert len(cutters) == len(line.plain_text)
        marker_at = line.plain_text.index(TOOLPATH_MARKER)
        # The slot takes the run's EXPLICIT tool - an engraved art slot is cut
        # with the tool its run declares, exactly like a glyph in that run.
        assert cutters[marker_at] == pytest.approx(0.0625)

    def test_the_marker_never_adds_a_pen_of_its_own(self, tmp_path: Path) -> None:
        with_slot = _first_line(tmp_path, "        - text: \"A <toolpath='art/rect.plt'> B\"")
        without = _first_line(tmp_path, '        - text: "A B"')
        assert with_slot.used_cutters == without.used_cutters
        assert with_slot.used_layers == without.used_layers

    def test_the_slot_advances_by_its_art_width_with_no_compensation(self, tmp_path: Path) -> None:
        """Imported geometry engraves AS AUTHORED: no cutter-compensation inflate.

        The rect is authored 1.0 x 0.5in. Compensation would widen the ink by
        the tool radius on both sides (0.375in text -> 1.045in here); a slot on
        its own reports its authored width, which is what the advance is built
        from. Neighbour kerning is a separate, already-pinned rule (see
        ``TestRendererEmitsInlineSlots``).
        """
        from plt_optimizer.generate.label_renderer import measure_line_natural_width

        slot = _first_line(tmp_path, "        - text: \"<toolpath='art/rect.plt'>\"")
        width = measure_line_natural_width(slot)
        assert width == pytest.approx(1.0, abs=0.01)
        assert width < 1.0 + slot.cutter_diameter
