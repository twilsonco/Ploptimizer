"""Render-, fit- and export-level tests for the imported ``toolpath`` item.

:mod:`tests.test_toolpath` pins the geometry loader and
:mod:`tests.test_toolpath_schema` the spec surface; this file pins what the
pipeline does with the geometry:

* the resolved line carries a frozen, hashable payload and behaves like a
  line with no text (so substitution, reflow, markup and the glyph passes all
  skip it);
* the fit gate and the relief rejection run at resolve time on the FINAL label
  (its resolved size and margins), not on the authored numbers;
* the renderer stacks the item on its own line, aligns it, engraves it on its
  cutter's pen, preserves its arcs, and never compresses it;
* the exported per-cutter PLT carries it upright in the text layer, so the
  import mirror and the export flip cancel out on the plate.

Run: pytest tests/test_toolpath_render.py -v
"""

# pyright: reportAttributeAccessIssue=false
# `plt_optimizer.generate.resolution` is 6.6k lines, over the language server's
# 5000-line parse cap, so NONE of its exports resolve for the type checker (the
# same finding fires on untouched files, e.g. tests/test_relief_export.py:31).
# mypy --strict resolves them fine; that is the gate this repo runs.
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from plt_optimizer.core.parser import PLTParser
from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.generate.label_renderer import (
    RenderedLabel,
    measure_line_natural_width,
    measure_line_vertical_extents,
    render_label_to_plt,
)
from plt_optimizer.generate.resolution import (
    baseline_pitch,
    resolve_job_spec,
    toolpath_pitch_charges,
)
from plt_optimizer.generate.schema import JobSpec
from plt_optimizer.generate.text_geometry import ArcSeg, TextBlock, block_from_parser_paths
from plt_optimizer.generate.toolpath import ToolpathError, ToolpathFitError
from plt_optimizer.generate.vectorize import export_per_cutter_plts

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests_deps" / "toolpath_logo.plt"

#: The fixture's natural size, inches (3048 x 2032 device units).
NATURAL: Tuple[float, float] = (3.0, 2.0)

#: The label used by the render tests: 4.0 x 3.0 in, 0.25 in margins.
LABEL_WIDTH_INCHES = 4.0
LABEL_HEIGHT_INCHES = 3.0
MARGIN_INCHES = 0.25
TEXT_HEIGHT_INCHES = 0.5

SIZE_TOL_INCHES = 1e-6

#: The fixture's arc radius in device units (508 = 0.5 in), for emitted files.
ARC_RADIUS_DEVICE_UNITS = 508.0

Bounds = Tuple[float, float, float, float]


def spec(content: List[Dict[str, Any]], **overrides: Any) -> JobSpec:
    """Build a one-label job spec carrying ``content``.

    Args:
        content: The label's ``content`` entries (validated by the schema).
        overrides: Extra job-level fields (e.g. ``relief_engraving``).

    Returns:
        The validated spec.
    """
    payload: Dict[str, Any] = {
        "name": "toolpath-render",
        "width": LABEL_WIDTH_INCHES,
        "height": LABEL_HEIGHT_INCHES,
        "margin": MARGIN_INCHES,
        "text_height": TEXT_HEIGHT_INCHES,
        "content": content,
    }
    payload.update(overrides)
    return JobSpec.model_validate(payload)


def toolpath_item(**fields: Any) -> Dict[str, Any]:
    """A ``toolpath`` content entry pointing at the frozen fixture.

    Args:
        fields: Extra item fields (``scale``, ``rotation``, ``path`` to
            override the fixture).

    Returns:
        The content entry payload.
    """
    entry: Dict[str, Any] = {"toolpath": str(fields.pop("path", FIXTURE))}
    entry.update(fields)
    return entry


def resolve(job: JobSpec, *, spec_dir: Optional[Path] = None) -> Any:
    """Resolve a one-label job to its :class:`ResolvedLabel`.

    Args:
        job: The spec to resolve.
        spec_dir: Relative-path base for a ``toolpath`` entry.

    Returns:
        The single resolved label.
    """
    labels = resolve_job_spec(job, spec_dir=REPO_ROOT if spec_dir is None else spec_dir)
    assert len(labels) == 1
    return labels[0]


def chunk_bounds(rendered: RenderedLabel, line_index: int) -> Bounds:
    """The union bounding box of one content line's rendered chunks.

    Args:
        rendered: The rendered label.
        line_index: Index of the line in ``ResolvedLabel.content``.

    Returns:
        ``(x_min, y_min, x_max, y_max)`` in label-local inches (``+y`` up).
    """
    boxes = [chunk.bounds for chunk in rendered.text_chunks if chunk.line_index == line_index]
    assert boxes, f"line {line_index} produced no rendered chunk"
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


def ink_of(plt_text: str) -> TextBlock:
    """Parse emitted HPGL (device units) into an inch-space block.

    Args:
        plt_text: The emitted PLT content.

    Returns:
        The arc-preserving block, inches, in the emitted frame.
    """
    document = PLTParser().parse_string(plt_text)
    return block_from_parser_paths(document.stroke_paths, scale=1.0 / HPGL_UNITS_PER_INCH)


def text_layer(plt_paths: List[Path]) -> Path:
    """The single exported per-cutter text layer file.

    Args:
        plt_paths: ``PerCutterExport.plt_paths``.

    Returns:
        The ``*_txt_*.plt`` path.
    """
    matches = [path for path in plt_paths if "_txt_" in path.name]
    assert len(matches) == 1, f"expected one text layer, got {[p.name for p in matches]}"
    return matches[0]


class TestResolvedItem:
    """The resolved line: a geometry payload on a line with no text."""

    def test_line_carries_the_transformed_geometry(self) -> None:
        """``scale``/``rotation`` land on the resolved line, rotated box."""
        label = resolve(spec([{"text": "SERIAL"}, toolpath_item(scale=0.5, rotation=90)]))
        line = label.content[1]
        assert line.toolpath is not None
        assert line.toolpath.width_inches == pytest.approx(NATURAL[1] * 0.5, abs=1e-9)
        assert line.toolpath.height_inches == pytest.approx(NATURAL[0] * 0.5, abs=1e-9)
        assert label.has_toolpath_item is True

    def test_the_item_line_carries_no_text(self) -> None:
        """No text, no placeholder: substitution/reflow/markup all skip it."""
        label = resolve(spec([toolpath_item()]))
        line = label.content[0]
        assert line.text == ""
        assert line.plain_text == ""

    def test_defaults_engrave_the_file_at_its_natural_size(self) -> None:
        """No ``scale``/``rotation`` means 1.0 / 0.0."""
        label = resolve(spec([toolpath_item()]))
        assert label.content[0].toolpath is not None
        assert label.content[0].toolpath.width_inches == pytest.approx(NATURAL[0], abs=1e-9)
        assert label.content[0].toolpath.height_inches == pytest.approx(NATURAL[1], abs=1e-9)

    def test_text_only_label_reports_no_toolpath(self) -> None:
        """The flag is False for every existing spec (zero regression surface)."""
        label = resolve(spec([{"text": "PLAIN"}]))
        assert label.has_toolpath_item is False
        assert all(line.toolpath is None for line in label.content)

    def test_resolved_line_is_hashable(self) -> None:
        """The resolved line is a render-cache key, geometry included."""
        first = resolve(spec([toolpath_item(scale=0.4, rotation=17.5)])).content[0]
        second = resolve(spec([toolpath_item(scale=0.4, rotation=17.5)])).content[0]
        assert hash(first) == hash(second)

    def test_the_measurement_probes_report_the_geometry(self) -> None:
        """Width and baseline extents come from the item, not from a font."""
        label = resolve(spec([toolpath_item(scale=0.5, rotation=90)]))
        line = label.content[0]
        geometry = line.toolpath
        assert geometry is not None
        assert measure_line_natural_width(line) == pytest.approx(
            geometry.width_inches, abs=SIZE_TOL_INCHES
        )
        # The item is a descender-free line: it rises its full height above its
        # baseline and hangs nothing below, so baseline stacking and margin
        # fitting size its line from the artwork (not from the font).
        ascender, descender = measure_line_vertical_extents(line)
        assert ascender == pytest.approx(geometry.height_inches, abs=SIZE_TOL_INCHES)
        assert descender == pytest.approx(0.0, abs=SIZE_TOL_INCHES)


class TestResolutionGates:
    """Fit and relief are checked against the FINAL label, and fail loudly."""

    def test_oversize_item_warns_and_engraves_under_the_default_policy(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A content-area overflow is a WARNING by default, not an abort.

        The shop judges authored artwork by the proof image, so the default
        `toolpath_overflow_policy` records the overflow and keeps the job. The
        message carries the sizes, the overflow and the remedies. (3.75 x 2.5 in
        on a 4.0 x 3.0 label with 0.25 in margins: past the 3.5 x 2.5 content
        area, inside the label.)
        """
        job = spec([toolpath_item(scale=1.25)])
        with caplog.at_level(logging.WARNING):
            label = resolve(job)
        assert label.content[0].toolpath is not None
        message = "\n".join(record.message for record in caplog.records)
        assert "content item 0" in message
        assert "toolpath_logo.plt" in message
        assert "content area" in message
        assert "scale" in message

    def test_the_error_policy_restores_the_hard_failure(self) -> None:
        """`toolpath_overflow_policy: error` aborts the job at resolve time."""
        job = spec([toolpath_item(scale=1.25)], toolpath_overflow_policy="error")
        with pytest.raises(ToolpathFitError, match="content item 0"):
            resolve(job)

    def test_ink_that_crosses_the_label_outline_always_fails(self) -> None:
        """Off-the-label artwork aborts under the warn policy too.

        Crossing the margin box is a proof-review judgment; crossing the label
        itself engraves on nothing, so no policy forgives it. The fixture is
        3.0 x 2.0 in, so `scale: 2.0` is 6.0 x 4.0 in on a 4.0 x 3.0 label.
        """
        job = spec([toolpath_item(scale=2.0)], toolpath_overflow_policy="warn")
        with pytest.raises(ToolpathFitError, match="OUTLINE"):
            resolve(job)

    def test_round_art_is_gated_by_its_ink_not_its_box(self, tmp_path: Path) -> None:
        """A circular item on a round label is measured by its ink, not its box.

        Art authored as a circle fills its bounding box's edges and leaves its
        corners empty, so the box's corner is empty air. Charging that corner
        against a round label rejects artwork that engraves inside it; the gate
        charges the ink's own reach, so this item warns instead of failing.
        """
        units = int(round(2.9 * HPGL_UNITS_PER_INCH))  # a 2.9 in disc
        centre = units // 2
        radius = units // 2
        disc = tmp_path / "disc.plt"
        disc.write_text(
            f"IN;SP1;PU{centre - radius},{centre};PD;AA{centre},{centre},360;PU;SP0;IN;\n",
            encoding="ascii",
        )
        job = spec(
            [toolpath_item(path=str(disc))],
            width=3.0,
            height=3.0,
            margin=0.0,
            type="round",
            toolpath_overflow_policy="warn",
        )
        label = resolve(job)  # its box corner (2.05 in) is past the 1.5 in label
        geometry = label.content[0].toolpath
        assert geometry is not None
        corner = ((geometry.width_inches / 2) ** 2 + (geometry.height_inches / 2) ** 2) ** 0.5
        assert corner > 1.5

    def test_round_art_past_the_label_outline_still_fails(self, tmp_path: Path) -> None:
        """The ink measure is not a licence: a disc wider than the label fails."""
        units = int(round(3.4 * HPGL_UNITS_PER_INCH))
        centre = units // 2
        disc = tmp_path / "big_disc.plt"
        disc.write_text(
            f"IN;SP1;PU0,{centre};PD;AA{centre},{centre},360;PU;SP0;IN;\n", encoding="ascii"
        )
        job = spec(
            [toolpath_item(path=str(disc))],
            width=3.0,
            height=3.0,
            margin=0.0,
            type="round",
            toolpath_overflow_policy="warn",
        )
        with pytest.raises(ToolpathFitError, match="OUTLINE"):
            resolve(job)

    def test_rotation_is_measured_before_the_fit_check(self) -> None:
        """A wide item turned upright is rejected by its rotated height."""
        job = spec(
            [toolpath_item(scale=1.0, rotation=90)],
            width=4.0,
            height=6.0,
        )
        # 3.0 x 2.0 -> rotated 2.0 x 3.0, inside a 3.5 x 5.5 content area.
        label = resolve(job)
        assert label.content[0].toolpath is not None
        assert label.content[0].toolpath.height_inches == pytest.approx(NATURAL[0], abs=1e-9)

    def test_rotated_item_that_only_fits_unrotated_overflows(self) -> None:
        """The same file fits flat and overflows the box at 90 degrees."""
        job = spec([toolpath_item(rotation=90)], toolpath_overflow_policy="error")
        with pytest.raises(ToolpathFitError, match="2.000 x 3.000"):
            resolve(job)

    def test_relief_label_rejects_the_item(self) -> None:
        """Relief has no defined interaction with imported artwork."""
        job = spec([toolpath_item()], relief_engraving=True)
        with pytest.raises(ToolpathError, match="relief engraving cannot render"):
            resolve(job)

    def test_relative_path_resolves_against_the_spec_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The spec's own directory is the base, not the process cwd."""
        art = tmp_path / "art"
        art.mkdir()
        copied = art / "logo.plt"
        copied.write_bytes(FIXTURE.read_bytes())
        monkeypatch.chdir(REPO_ROOT)  # the repo has no art/logo.plt
        label = resolve(spec([toolpath_item(path="art/logo.plt")]), spec_dir=tmp_path)
        geometry = label.content[0].toolpath
        assert geometry is not None
        assert geometry.resolved_path == str(copied)

    def test_missing_path_names_the_label_and_index(self, tmp_path: Path) -> None:
        """A missing file is a located, hard failure."""
        job = spec([{"text": "TOP"}, toolpath_item(path="art/gone.plt")])
        with pytest.raises(ToolpathError, match=r"content item 1: toolpath .*art/gone\.plt"):
            resolve(job, spec_dir=tmp_path)


class TestRenderPlacement:
    """The renderer stacks, aligns and emits the item like any other line."""

    def test_item_engraves_below_the_text_line(self) -> None:
        """The item is its own line, under the entry above it.

        The air gap below a text line is ``line_spacing`` measured from that
        baseline to the next line's ink top, so an item taller than the line
        above spends part of that gap on its own height -- how much is left
        depends on the spacing the label resolves to (see
        :meth:`test_tall_item_spends_the_auto_spacing_gap`). Pinned here on the
        tight declared margin, where the gap stays open: the item's top edge is
        below the text's bottom edge, at its full declared size.
        """
        job = spec([{"text": "SERIAL"}, toolpath_item(scale=0.5)], v_margin=0.25)
        rendered = render_label_to_plt(resolve(job))
        text = chunk_bounds(rendered, 0)
        item = chunk_bounds(rendered, 1)
        assert item[3] < text[1]  # the item's top edge is below the text's bottom
        assert item[2] - item[0] == pytest.approx(NATURAL[0] * 0.5, abs=1e-3)
        assert item[3] - item[1] == pytest.approx(NATURAL[1] * 0.5, abs=1e-3)

    def test_tall_item_spends_the_auto_spacing_gap(self) -> None:
        """A taller item keeps its size and its own line under an auto margin.

        The label resolves its own ``v_margin``/``line_spacing`` to fill the
        plate, so the numbers depend on the label; what is pinned is that the
        item's declared size is engraved (never squeezed to close a gap) and
        that it stays stacked below the line above -- the geometry is charged
        to the pitch, not scaled away.
        """
        job = spec([{"text": "SERIAL"}, toolpath_item(scale=0.5)])
        rendered = render_label_to_plt(resolve(job))
        text = chunk_bounds(rendered, 0)
        item = chunk_bounds(rendered, 1)
        assert item[3] < text[3]  # below the text's cap line
        assert item[1] < text[1]  # its body sits on the line below
        # Its full declared size is engraved (never squeezed to close the gap).
        assert item[2] - item[0] == pytest.approx(NATURAL[0] * 0.5, abs=1e-3)
        assert item[3] - item[1] == pytest.approx(NATURAL[1] * 0.5, abs=1e-3)

    @pytest.mark.parametrize(
        ("alignment", "expected"),
        [
            ("left", (MARGIN_INCHES, None)),
            ("center", (None, None)),
            ("right", (None, LABEL_WIDTH_INCHES - MARGIN_INCHES)),
        ],
    )
    def test_alignment_positions_the_item(
        self, alignment: str, expected: Tuple[Optional[float], Optional[float]]
    ) -> None:
        """The item aligns by ``text_h_alignment`` inside the content box."""
        job = spec([toolpath_item(scale=0.5, text_h_alignment=alignment)])
        rendered = render_label_to_plt(resolve(job))
        x_min, _y_min, x_max, _y_max = chunk_bounds(rendered, 0)
        if expected[0] is not None:
            assert x_min == pytest.approx(expected[0], abs=1e-3)
        if expected[1] is not None:
            assert x_max == pytest.approx(expected[1], abs=1e-3)
        if alignment == "center":
            content_width = LABEL_WIDTH_INCHES - 2 * MARGIN_INCHES
            item_width = NATURAL[0] * 0.5
            assert x_min == pytest.approx(
                MARGIN_INCHES + (content_width - item_width) / 2, abs=1e-3
            )

    def test_item_is_one_whole_line_chunk_with_no_glyphs(self) -> None:
        """No word partition, no glyph groups: the glyph sweep skips it."""
        job = spec([{"text": "SERIAL"}, toolpath_item(scale=0.5)])
        label = resolve(job)
        rendered = render_label_to_plt(label)
        chunks = [chunk for chunk in rendered.text_chunks if chunk.line_index == 1]
        assert len(chunks) == 1
        chunk = chunks[0]
        assert chunk.word_index is None
        assert chunk.word_text == ""
        assert chunk.glyph_groups == ()
        # Same pen as the text line: the item engraves on the text cutter.
        text_pen = next(c.pen for c in rendered.text_chunks if c.line_index == 0)
        assert chunk.pen == text_pen

    def test_arcs_survive_the_render(self) -> None:
        """The item's ``AA`` arc reaches the emitted label as a true arc.

        The chunk records carry the post-processed view (pen-width compensation
        and the compression passes work on flattened ink), so the arc is pinned
        where it is engraved: the label's emitted HPGL, at the fixture's radius.
        """
        job = spec([toolpath_item()])
        rendered = render_label_to_plt(resolve(job))
        arcs = [
            token
            for token in rendered.plt_content.replace(";", " ").replace("\n", " ").split()
            if token.upper().startswith("AA")
        ]
        assert arcs, "the imported arc was flattened before the emission"
        # AA is emitted as centre x, centre y, sweep: the fixture has one arc.
        assert len(arcs) == 1
        assert abs(float(arcs[0][2:].split(",")[2])) == pytest.approx(180.0, abs=1e-6)
        reloaded = ink_of(rendered.plt_content)
        assert any(
            isinstance(segment, ArcSeg)
            for stroke in reloaded.strokes
            for segment in stroke.segments
        ), "the emitted arc does not parse back as an arc"

    def test_item_is_emitted_at_its_authored_size(self) -> None:
        """The geometry box is translated, never resized, by the placement."""
        job = spec([toolpath_item(scale=0.5, line_spacing=1.0)], height=4.0)
        label = resolve(job)
        rendered = render_label_to_plt(label)
        geometry = label.content[0].toolpath
        assert geometry is not None
        x_min, y_min, x_max, y_max = chunk_bounds(rendered, 0)
        # The chunk box is the geometry box, translated (never resized).
        assert (x_max - x_min, y_max - y_min) == pytest.approx(
            (geometry.width_inches, geometry.height_inches), abs=1e-6
        )


class TestTranslation:
    """``translate_x``/``translate_y`` ride the placed item, in label axes."""

    def test_no_offset_is_the_baseline(self) -> None:
        """An explicit zero offset engraves exactly the unplaced item.

        The offset is additive and defaults to ``0.0``, so a spec that names it
        must not move anything -- the guard against a sign or frame slip.
        """
        plain = render_label_to_plt(resolve(spec([toolpath_item(scale=0.5)])))
        explicit = render_label_to_plt(
            resolve(spec([toolpath_item(scale=0.5, translate_x=0.0, translate_y=0.0)]))
        )
        assert chunk_bounds(explicit, 0) == chunk_bounds(plain, 0)

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            pytest.param({"translate_x": 0.5}, (0.5, 0.0), id="right"),
            pytest.param({"translate_x": -0.5}, (-0.5, 0.0), id="left"),
            pytest.param({"translate_y": 0.5}, (0.0, -0.5), id="down"),
            pytest.param({"translate_y": -0.5}, (0.0, 0.5), id="up"),
            pytest.param({"translate_x": 0.25, "translate_y": -0.25}, (0.25, 0.25), id="diagonal"),
        ],
    )
    def test_the_offset_moves_the_ink_by_exactly_that_much(
        self, fields: Dict[str, float], expected: Tuple[float, float]
    ) -> None:
        """Positive x is right, positive y is DOWN; the size is untouched.

        The label frame here is the emitted one (``+y`` up), so a downward
        offset lowers the box. The box's extent must not change: the item is
        shifted, never resized.
        """
        base = render_label_to_plt(resolve(spec([toolpath_item(scale=0.5)])))
        moved = render_label_to_plt(resolve(spec([toolpath_item(scale=0.5, **fields)])))
        base_box = chunk_bounds(base, 0)
        moved_box = chunk_bounds(moved, 0)
        assert moved_box[0] - base_box[0] == pytest.approx(expected[0], abs=1e-3)
        assert moved_box[2] - base_box[2] == pytest.approx(expected[0], abs=1e-3)
        assert moved_box[1] - base_box[1] == pytest.approx(expected[1], abs=1e-3)
        assert moved_box[3] - base_box[3] == pytest.approx(expected[1], abs=1e-3)
        assert (moved_box[2] - moved_box[0], moved_box[3] - moved_box[1]) == pytest.approx(
            (base_box[2] - base_box[0], base_box[3] - base_box[1]), abs=1e-6
        )

    def test_the_offset_is_applied_in_label_axes_after_rotation(self) -> None:
        """A rotated item still shifts right, not along its own axis.

        Transform order is scale, rotation, translation, and the translation is
        stated in the LABEL's axes: spinning the artwork 90 degrees must not
        turn ``translate_x`` into a vertical move.
        """
        rotated = render_label_to_plt(resolve(spec([toolpath_item(scale=0.5, rotation=90)])))
        nudged = render_label_to_plt(
            resolve(spec([toolpath_item(scale=0.5, rotation=90, translate_x=0.4)]))
        )
        base_box = chunk_bounds(rotated, 0)
        moved_box = chunk_bounds(nudged, 0)
        assert moved_box[0] - base_box[0] == pytest.approx(0.4, abs=1e-3)
        assert moved_box[1] - base_box[1] == pytest.approx(0.0, abs=1e-3)

    def test_the_offset_rides_on_top_of_the_alignment(self) -> None:
        """Alignment places the line; the offset is added after it.

        A left-aligned item starts at the margin; ``translate_x`` shifts it from
        there. Baking the shift into the geometry before alignment would be
        undone by centering, which anchors on the ink -- pinned for the
        centered case, where an early shift cancels exactly.
        """
        width = NATURAL[0] * 0.5
        content = LABEL_WIDTH_INCHES - 2 * MARGIN_INCHES
        cases = (
            ("left", MARGIN_INCHES + 0.4),
            ("right", LABEL_WIDTH_INCHES - MARGIN_INCHES - width + 0.4),
            ("center", MARGIN_INCHES + (content - width) / 2 + 0.4),
        )
        for alignment, expected_left in cases:
            job = spec([toolpath_item(scale=0.5, text_h_alignment=alignment, translate_x=0.4)])
            box = chunk_bounds(render_label_to_plt(resolve(job)), 0)
            assert box[0] == pytest.approx(expected_left, abs=1e-3), alignment

    def test_a_downward_offset_moves_ink_across_both_gaps(self) -> None:
        """The item's ink is charged where it lands, on both sides.

        The item owns its line, so the pitch charges the gap above with the ink
        rising toward the line over it and the gap below with the ink hung below
        the baseline. Nudging the artwork ``0.3`` in down moves its box down:
        the gap above no longer has to clear the top of the box (it gives that
        room back) and the gap below has to clear what now hangs under the
        baseline, so the line under the item is pushed down by exactly what the
        line above is pulled toward it.
        """
        heights = [0.5, 1.0, 0.5]  # text, the imported item, text
        spacings = [0.2, 0.2]
        lines = [False, True, False]
        plain = baseline_pitch(heights, spacings, toolpath_lines=lines)
        nudged = baseline_pitch(
            heights, spacings, toolpath_lines=lines, toolpath_offsets=[0.0, 0.3, 0.0]
        )
        assert nudged[0] == pytest.approx(plain[0] - 0.3)
        assert nudged[1] == pytest.approx(plain[1] + 0.3)

    def test_an_upward_offset_asks_for_room_above_instead(self) -> None:
        """The charge is signed: lifting asks for room above, not below.

        Pulling the artwork ``0.2`` in up moves the top of its box toward the
        line over it, so that gap grows by the lift. Nothing hangs below the
        baseline, so the gap below stays exactly what a plain line of the same
        height would leave it -- the two sides are charged separately.
        """
        heights = [0.5, 1.0, 0.5]
        spacings = [0.2, 0.2]
        lines = [False, True, False]
        plain = baseline_pitch(heights, spacings, toolpath_lines=lines)
        lifted = baseline_pitch(
            heights, spacings, toolpath_lines=lines, toolpath_offsets=[0.0, -0.2, 0.0]
        )
        assert lifted[0] == pytest.approx(plain[0] + 0.2)
        assert lifted[1] == pytest.approx(plain[1])

    def test_the_item_box_itself_moves_on_the_label(self) -> None:
        """The offset reaches the engraving, not just the reports."""
        base = render_label_to_plt(resolve(spec([toolpath_item(scale=0.5)])))
        nudged = render_label_to_plt(
            resolve(spec([toolpath_item(scale=0.5, translate_x=0.3, translate_y=0.2)]))
        )
        assert chunk_bounds(nudged, 0)[0] - chunk_bounds(base, 0)[0] == pytest.approx(0.3, abs=1e-3)

    def test_a_shift_off_the_content_area_is_reported(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The fit gate measures the ink where the offset puts it.

        The same artwork fits centered; slid ``1.1`` in right it crosses the
        margin box, and the warning says so and names the offset. (The fixture
        at ``scale: 0.5`` is 1.5 x 1.0 in: centered its right edge sits 0.75 in
        from the label's centre, and the 3.5 in content area's edge is 1.75 in
        -- so the nudge pushes the ink 0.1 in past it, inside the label.)
        """
        with caplog.at_level(logging.WARNING):
            resolve(spec([toolpath_item(scale=0.5, translate_x=1.1)]))
        message = "\n".join(record.message for record in caplog.records)
        assert "content area" in message
        assert "translate_x +1.100 in" in message

    def test_a_shift_off_the_label_always_fails(self) -> None:
        """An offset that runs off the label outline is a hard error."""
        with pytest.raises(ToolpathFitError, match="OUTLINE"):
            resolve(
                spec(
                    [toolpath_item(scale=1.5, translate_x=2.0)],
                    toolpath_overflow_policy="warn",
                )
            )


class TestCompressionExemption:
    """An imported item is never squashed, whatever the text lines do."""

    def test_horizontal_compression_leaves_the_item_at_full_size(self) -> None:
        """The text line compresses to fit; the item keeps its authored width."""
        job = spec(
            [
                {"text": "A VERY LONG LINE THAT CANNOT FIT THE LABEL AT ALL"},
                toolpath_item(scale=0.5),
            ],
            max_h_compress=0.5,
        )
        label = resolve(job)
        rendered = render_label_to_plt(label)
        geometry = label.content[1].toolpath
        assert geometry is not None
        text_box = chunk_bounds(rendered, 0)
        item_box = chunk_bounds(rendered, 1)
        natural_text = measure_line_natural_width(label.content[0])
        assert (text_box[2] - text_box[0]) < natural_text - 1e-3  # text compressed
        assert (item_box[2] - item_box[0]) == pytest.approx(
            geometry.width_inches, abs=SIZE_TOL_INCHES
        )


class TestExportLayer:
    """The item reaches the plate in its cutter's text layer, upright."""

    def _export(self, tmp_path: Path, job: JobSpec) -> List[Path]:
        """Resolve and export one label to per-cutter files (no rotation)."""
        result = export_per_cutter_plts(
            resolve_job_spec(job, spec_dir=REPO_ROOT),
            output_dir=tmp_path,
            optimize=False,
            plots=False,
            allow_rotation=False,
            job_id="tp",
        )
        return list(result.plt_paths)

    def test_item_lands_in_the_text_layer_not_the_border_layer(self, tmp_path: Path) -> None:
        """Per-cutter export files the item with the text cutter."""
        paths = self._export(tmp_path, spec([toolpath_item(scale=0.5)]))
        layer = text_layer(paths)
        block = ink_of(layer.read_text(encoding="utf-8"))
        bounds = block.bounds()
        assert bounds is not None
        width = bounds[2] - bounds[0]
        height = bounds[3] - bounds[1]
        assert (width, height) == pytest.approx((NATURAL[0] * 0.5, NATURAL[1] * 0.5), abs=1e-3)
        # The fixture's ink is 6 segments; the border layer carries no ink.
        border_layers = [path for path in paths if "_txt_" not in path.name]
        for path in border_layers:
            border_bounds = ink_of(path.read_text(encoding="utf-8")).bounds()
            if border_bounds is None:
                continue
            # A border box is the label outline (4.0 x 3.0), never the item.
            assert (border_bounds[2] - border_bounds[0]) > width + 1e-3

    def test_no_item_ink_outside_the_label(self, tmp_path: Path) -> None:
        """Nothing of the item engraves past the label's own outline.

        Measured on the exported plate, where the label outline (the border
        layer) and the item (the text layer) share one plate frame: the rule is
        that no element on a label may exceed the label.
        """
        paths = self._export(tmp_path, spec([{"text": "SERIAL"}, toolpath_item(scale=0.5)]))
        item_bounds = ink_of(text_layer(paths).read_text(encoding="utf-8")).bounds()
        assert item_bounds is not None
        outlines = [
            ink_of(path.read_text(encoding="utf-8")).bounds()
            for path in paths
            if "_txt_" not in path.name
        ]
        boxes = [box for box in outlines if box is not None]
        assert boxes, "the label outline layer is missing"
        label_box = (
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        )
        assert item_bounds[0] >= label_box[0] - 1e-6
        assert item_bounds[1] >= label_box[1] - 1e-6
        assert item_bounds[2] <= label_box[2] + 1e-6
        assert item_bounds[3] <= label_box[3] + 1e-6

    def test_round_trip_through_the_exported_file_is_upright(self, tmp_path: Path) -> None:
        """The import mirror and the export flip cancel: artwork stays upright.

        The exported text layer is a device-frame file (+y downward), so reading
        it back through the same loader reproduces the item's geometry: same box,
        and the fixture's mark ends up near the TOP of the box both times.
        """
        from plt_optimizer.generate.toolpath import load_toolpath_geometry

        paths = self._export(tmp_path, spec([toolpath_item()]))
        layer = text_layer(paths)
        reloaded = load_toolpath_geometry(str(layer))
        original = load_toolpath_geometry(str(FIXTURE))

        assert reloaded.width_inches == pytest.approx(original.width_inches, abs=1e-3)
        assert reloaded.height_inches == pytest.approx(original.height_inches, abs=1e-3)

        def mark_height(block: TextBlock) -> Optional[float]:
            """The fixture's horizontal mark's height above the box's bottom.

            The mark is the only horizontal segment between half and 90 percent
            of the box width: the rectangle's own horizontal edges span it all.
            """
            bounds = block.bounds()
            assert bounds is not None
            box_width = bounds[2] - bounds[0]
            heights = [
                segment.start.imag
                for stroke in block.strokes
                for segment in stroke.segments
                if abs(segment.start.imag - segment.end.imag) < 1e-6
                and 0.5 * box_width < abs(segment.start.real - segment.end.real) < 0.9 * box_width
            ]
            return max(heights) if heights else None

        original_bounds = original.as_block().bounds()
        reloaded_bounds = reloaded.as_block().bounds()
        assert original_bounds is not None and reloaded_bounds is not None
        original_mark = mark_height(original.as_block())
        reloaded_mark = mark_height(reloaded.as_block())
        assert original_mark is not None and reloaded_mark is not None
        # The mark sits at 80% of the height (0.4 in below the top of 2.0 in).
        assert original_mark == pytest.approx(NATURAL[1] * 0.8, abs=1e-3)
        assert reloaded_mark == pytest.approx(original_mark, abs=1e-3)


class TestStackingSpacing:
    """The item's bounding box drives the air gaps on both sides of it.

    The baseline ladder charges each gap with the band that borders it, so an
    imported item -- whose ink rises its full height above its baseline and
    hangs nothing below -- gets the requested spacing above AND below. The
    legacy cap-height charge spent the item's height on the gap below (a doubled
    gap) and left the gap above short by the same amount (an engraved overlap).
    """

    @staticmethod
    def _gaps(rendered: RenderedLabel, line_count: int) -> List[float]:
        """The ink-box air gap after each line except the last.

        Args:
            rendered: The rendered label.
            line_count: Number of content lines.

        Returns:
            ``gap[i]`` = the ink gap between line ``i`` and line ``i + 1``, in
            inches (negative when the ink overlaps).
        """
        boxes = [chunk_bounds(rendered, index) for index in range(line_count)]
        return [boxes[i][1] - boxes[i + 1][3] for i in range(line_count - 1)]

    def test_gaps_above_and_below_the_item_are_symmetric(self) -> None:
        """Text / item / text: the item is not crowded above, gapped below."""
        job = spec(
            [{"text": "SERIAL"}, toolpath_item(scale=0.5), {"text": "1-888-473-3715"}],
            v_margin=0.25,
        )
        rendered = render_label_to_plt(resolve(job))
        gaps = self._gaps(rendered, 3)
        assert all(gap > 0.0 for gap in gaps), f"the item's ink overlaps: {gaps}"
        # Both sides carry the same air gap, within the descender of the line
        # above (the baseline model lets a descender intrude by its depth).
        assert max(gaps) - min(gaps) < 0.10, f"asymmetric gaps: {gaps}"

    def test_short_line_above_a_tall_item_does_not_overlap(self) -> None:
        """The production shape that regressed: a small tagline over a big logo.

        A 0.375 in text line over an item more than twice its height, with the
        label's margins resolved automatically. Under the legacy cap-height
        charge the gap above the item measured -0.44 in (overlapping strokes)
        and the gap below grew to +1.16 in.
        """
        job = JobSpec.model_validate(
            {
                "name": "tall-item",
                "width": 6.0,
                "height": 6.0,
                "margin": 0.125,
                "text_height": 0.375,
                "font": "helv1",
                "content": [
                    {"text": "Coolsys"},
                    {"toolpath": str(FIXTURE), "scale": 0.5},
                    {"text": "1-888-473-3715"},
                ],
            }
        )
        label = resolve(job)
        rendered = render_label_to_plt(label)
        gaps = self._gaps(rendered, 3)
        assert all(gap > 0.0 for gap in gaps), f"the item's ink overlaps: {gaps}"
        assert max(gaps) - min(gaps) < 0.10, f"asymmetric gaps: {gaps}"
        # The item is engraved at its full declared size (1.5 x 1.0 in).
        item = chunk_bounds(rendered, 1)
        assert item[2] - item[0] == pytest.approx(NATURAL[0] * 0.5, abs=1e-3)
        assert item[3] - item[1] == pytest.approx(NATURAL[1] * 0.5, abs=1e-3)

    def test_pitch_charges_are_the_identity_for_text_only(self) -> None:
        """A label with no item stacks exactly as it always did."""
        heights = [0.33, 0.5, 0.33]
        assert toolpath_pitch_charges(heights, [False, False, False]) == heights
        assert toolpath_pitch_charges(heights, []) == heights

    def test_pitch_charges_charge_the_item_its_full_height(self) -> None:
        """A gap touching an item is carried by the LOWER line's band."""
        # text (0.33) over item (1.0) over text (0.33): the gap above the item
        # carries the item's full height, the gap below carries the next line.
        charges = toolpath_pitch_charges([0.33, 1.0, 0.33], [False, True, False])
        assert charges[0] == pytest.approx(1.0)
        assert charges[1] == pytest.approx(0.33)
        # Item over item: each gap is carried by the lower item's height.
        stacked = toolpath_pitch_charges([1.0, 2.0], [True, True])
        assert stacked[0] == pytest.approx(2.0)
        # A trailing item has no gap below it, so its charge is never read; the
        # helper leaves the nominal height in that slot.
        assert toolpath_pitch_charges([1.0], [True]) == [1.0]

    def test_baseline_pitch_applies_the_charges(self) -> None:
        """The pitch function's default is the legacy model, flags opt in."""
        heights = [0.33, 1.0]
        spacings = [0.2]
        assert baseline_pitch(heights, spacings) == pytest.approx([0.53])
        assert baseline_pitch(heights, spacings, toolpath_lines=[False, True]) == pytest.approx(
            [1.2]
        )


class TestSpecDirectoryThreaded:
    """Every pipeline entry resolves a spec-relative path from the spec dir.

    A spec-authored ``toolpath`` path is relative to the YAML beside it. Only
    :func:`resolve_job_spec`'s ``spec_dir`` argument decides that, so the
    library entry point used by every caller (the CLI, ``prepare_job``, the
    jobset path and the dev scripts) is pinned here: through
    :func:`prepare_job` it finds the file next to the spec, and without a
    ``spec_dir`` the current-directory fallback still loads but warns.
    """

    def test_prepare_job_resolves_a_path_next_to_the_spec(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``prepare_job`` passes the spec file's directory down."""
        import shutil

        import yaml

        from plt_optimizer.generate.job_prep import prepare_job

        spec_dir = tmp_path / "job"
        spec_dir.mkdir()
        shutil.copyfile(FIXTURE, spec_dir / "logo.plt")
        monkeypatch.chdir(tmp_path)  # the working directory holds no copy
        spec_file = spec_dir / "job.yaml"
        spec_file.write_text(
            yaml.safe_dump(
                {
                    "job": spec([toolpath_item(path="logo.plt")]).model_dump(
                        mode="json", exclude_none=True
                    )
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        ctx = prepare_job(
            spec_file,
            job_config=None,
            inventory=[0.04, 0.06, 0.08, 0.125],
            boundary_hole_cutter=0.0625,
        )

        label = next(iter(label for label in ctx.resolved_labels if label.has_toolpath_item))
        assert label.content[0].toolpath is not None
        assert label.content[0].toolpath.resolved_path == str(spec_dir / "logo.plt")

    def test_resolution_without_a_spec_dir_warns(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The cwd fallback works, and says so."""
        import shutil

        monkeypatch.chdir(tmp_path)
        shutil.copyfile(FIXTURE, tmp_path / "logo.plt")

        with caplog.at_level(logging.WARNING):
            labels = resolve_job_spec(
                spec([toolpath_item(path="logo.plt")]),
                spec_dir=None,
            )

        assert labels[0].has_toolpath_item  # the fallback loaded it
        assert "spec_dir" in caplog.text
        assert "current working directory" in caplog.text
