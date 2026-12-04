"""Fit gate, overflow policy, relief rejection and line pitch for inline slots.

An inline ``<toolpath>`` slot is imported artwork exactly like a whole-line
``toolpath`` content item: it is NEVER scaled to fit and never compressed by the
text fitter. So the same three questions have to be answered for it, at resolve
time:

* **Does it fit?** Its ink is measured as the BAND of the line that carries it —
  horizontally the line's natural width (the band the slot sweeps at the cursor,
  summed slot widths when no renderer measurement is available), vertically the
  line's baseline ink ``[-hang, +rise]``. A band wider than the CONTENT AREA
  obeys ``toolpath_overflow_policy`` (``warn`` = engrave and judge the proof,
  ``error`` = fail); ink crossing the label's OUTLINE is a hard error under
  every policy, exactly as for a content item.
* **Can the label render it at all?** Relief engraving raster-fills the whole
  label and has no defined interaction with imported geometry, so a relief
  label with a slot is rejected at resolve.
* **Where does its ink push the lines?** The baseline pitch model charges a gap
  from the band bordering it, so a slot's ink above the baseline is charged to
  the gap ABOVE its line (the way a cap band is) and its ink below to the gap
  BELOW. Both folds only grow a charge, so a slot-free label is the identity.

Run: pytest tests/test_inline_toolpath_fit.py -v
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional, Sequence

import pytest

from plt_optimizer.generate.resolution import (
    ResolvedTextLine,
    inline_ink_deltas,
    inline_slot_bands,
    resolve_job_spec,
    toolpath_pitch_charges,
)
from plt_optimizer.generate.schema import JobSpec, parse_yaml
from plt_optimizer.generate.toolpath import (
    ToolpathError,
    ToolpathFitError,
    clear_toolpath_cache,
)

#: A rect of 1.0 x 0.5 in at scale 1.0 (1016 device units per inch).
RECT_PLT = "IN;SP9000;PU0,0;PD0,508,1016,508,0;PU;SP;IN;\n"


def _resolve(
    tmp_path: Path,
    *,
    width: float,
    height: float,
    margin: float = 0.15,
    text: str = "A <toolpath='art/rect.plt'> B",
    overflow_policy: Optional[str] = None,
    relief: bool = False,
    extra_lines: Sequence[str] = (),
) -> list:
    """Resolve a one-label spec whose first line carries an inline slot.

    Args:
        tmp_path: Directory for the spec and the ``art/rect.plt`` fixture.
        width: Label width in inches.
        height: Label height in inches.
        margin: The label's uniform margin in inches.
        text: The first content line's authored text.
        overflow_policy: A label-level ``toolpath_overflow_policy`` value, or
            ``None`` for the cascaded default (``warn``).
        relief: Resolve ``relief_engraving: true`` (relief rejects slots).
        extra_lines: Additional authored content lines after the first.

    Returns:
        The resolved labels (one label).

    Raises:
        MarkupError: The slot's file does not exist (parse-time gate).
        ToolpathError: Relief rejects the slot.
        ToolpathFitError: The slot's ink overflows under the active policy.
    """
    art_dir = tmp_path / "art"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "rect.plt").write_text(RECT_PLT, encoding="ascii")
    lines: List[str] = [f'        - text: "{text}"', *[f"        - {line}" for line in extra_lines]]
    body = "\n".join(lines)
    spec_lines = [
        "job:",
        '  name: "Inline toolpath fit"',
        f"  width: {width}",
        f"  height: {height}",
        "  text_height: 0.375",
        "  plates:",
        "    - id: p1",
        "      width: 24.0",
        "      height: 16.0",
        "  labels:",
        "    - id: L1",
        f"      margin: {margin}",
    ]
    if overflow_policy is not None:
        spec_lines.append(f"      toolpath_overflow_policy: {overflow_policy}")
    if relief:
        spec_lines.append("      relief_engraving: true")
    spec_lines.append("      content:")
    spec_lines.append(body)
    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text("\n".join(spec_lines) + "\n", encoding="utf-8")
    job: JobSpec = parse_yaml(spec_file)
    clear_toolpath_cache()
    return resolve_job_spec(job, spec_dir=spec_file.parent)


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    """Isolate the toolpath parse cache per test (keyed on absolute paths)."""
    clear_toolpath_cache()


class TestInlineFitGate:
    """A slot's ink band is gated against the content area and the outline."""

    def test_a_fitting_slot_is_silent(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The reference case: a 1.0 x 0.5in slot on a 3 x 1.5in label says nothing."""
        with caplog.at_level(logging.WARNING):
            labels = _resolve(tmp_path, width=3.0, height=1.5)
        assert labels[0].content[0].has_inline_toolpath
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    def test_a_slot_wider_than_the_content_area_warns_by_default(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`warn` (the default): log the overflow and engrave it as authored."""
        with caplog.at_level(logging.WARNING):
            labels = _resolve(tmp_path, width=1.2, height=1.0)
        assert labels, "the label must still resolve and engrave"
        messages = [
            record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING
        ]
        assert any("inline toolpath" in message for message in messages), messages
        assert any("content area" in message for message in messages), messages
        assert any("check the proof" in message for message in messages), messages

    def test_the_overflow_policy_error_setting_fails_the_job(self, tmp_path: Path) -> None:
        """`error`: the same band is a ToolpathFitError naming the fix."""
        with pytest.raises(ToolpathFitError) as excinfo:
            _resolve(tmp_path, width=1.2, height=1.0, overflow_policy="error")
        message = str(excinfo.value)
        assert "line 0" in message, message
        assert "rect.plt" in message, message
        assert "1.000 x 0.500 in" in message, message
        assert "content area" in message, message
        assert "toolpath_overflow_policy: warn" in message, message

    def test_ink_crossing_the_label_outline_fails_under_every_policy(self, tmp_path: Path) -> None:
        """A slot taller than the label engraves off it: a hard error, not a warning."""
        with pytest.raises(ToolpathFitError) as excinfo:
            _resolve(tmp_path, width=3.0, height=1.0, text="<toolpath='art/rect.plt' scale=2.2>")
        message = str(excinfo.value)
        assert "OUTLINE" in message, message
        assert "2.200 x 1.100 in" in message, message

    def test_the_band_is_charged_as_the_line_not_as_a_guessed_placement(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A wide slot on a SHORT line is still charged: a slot is never compressed."""
        with caplog.at_level(logging.WARNING):
            _resolve(tmp_path, width=1.2, height=1.0, text="<toolpath='art/rect.plt'>")
        messages = [
            record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING
        ]
        assert any("inline toolpath" in message for message in messages), messages

    def test_a_slot_that_only_eats_the_margin_does_not_reach_the_outline(
        self, tmp_path: Path
    ) -> None:
        """A margin crossing is a warning; the OUTLINE branch is not triggered."""
        with pytest.raises(ToolpathFitError) as excinfo:
            _resolve(tmp_path, width=1.2, height=1.0, overflow_policy="error")
        assert "OUTLINE" not in str(excinfo.value)


class TestReliefRejection:
    """Relief engraving cannot render imported geometry, inline included."""

    def test_a_relief_label_with_a_slot_is_rejected(self, tmp_path: Path) -> None:
        """The same rejection a whole-line item gets, worded for both forms."""
        with pytest.raises(ToolpathError) as excinfo:
            _resolve(tmp_path, width=3.0, height=1.5, relief=True)
        message = str(excinfo.value)
        assert "relief engraving cannot render imported toolpath geometry" in message, message
        assert "1 item(s)" in message, message
        assert "line 0" in message, message
        assert "relief_engraving" in message, message

    def test_a_relief_label_without_a_slot_is_untouched(self, tmp_path: Path) -> None:
        """No slot, no rejection: relief labels keep resolving as before."""
        labels = _resolve(tmp_path, width=3.0, height=1.5, relief=True, text="PLAIN TEXT")
        assert labels[0].relief_engraving
        assert not labels[0].has_toolpath_item


class TestHasToolpathItemFlag:
    """The label-level flag reporting and relief checks read covers inline too."""

    def test_an_inline_slot_sets_the_flag(self, tmp_path: Path) -> None:
        """Reporting accounts for a line that engraves authored geometry."""
        labels = _resolve(tmp_path, width=3.0, height=1.5)
        assert labels[0].has_toolpath_item

    def test_a_plain_label_leaves_the_flag_clear(self, tmp_path: Path) -> None:
        """The historical flag value is unchanged for markup-free labels."""
        labels = _resolve(tmp_path, width=3.0, height=1.5, text="PLAIN TEXT")
        assert not labels[0].has_toolpath_item


class TestSlotBands:
    """:func:`inline_slot_bands` / :func:`inline_ink_deltas` geometry contract."""

    def test_a_plain_line_costs_nothing(self, tmp_path: Path) -> None:
        """No slot: no bands, no ink deltas (the identity for every existing job)."""
        line = _resolve(tmp_path, width=3.0, height=1.5, text="PLAIN TEXT")[0].content[0]
        assert inline_slot_bands(line) == []
        assert inline_ink_deltas(line) == (0.0, 0.0)

    def test_band_geometry_and_deltas(self, tmp_path: Path) -> None:
        """A 1.0 x 0.5in slot at scale 1.0: rise = height, hang = height."""
        line = _resolve(tmp_path, width=3.0, height=1.5)[0].content[0]
        bands = inline_slot_bands(line, "L1 line 0")
        assert len(bands) == 1
        band = bands[0]
        assert Path(band.source).name == "rect.plt"
        assert band.width_inches == pytest.approx(1.0, abs=1e-9)
        assert band.height_inches == pytest.approx(0.5, abs=1e-9)
        assert (band.rise_inches, band.hang_inches) == (pytest.approx(0.5), pytest.approx(0.5))
        assert band.translate_y == pytest.approx(0.0)
        assert inline_ink_deltas(line) == (pytest.approx(0.5), pytest.approx(0.5))

    def test_translate_y_moves_the_band(self, tmp_path: Path) -> None:
        """`+` = down the label: the rise shrinks and the hang grows."""
        line = _resolve(
            tmp_path, width=3.0, height=1.5, text="<toolpath='art/rect.plt' translate_y=0.2>"
        )[0].content[0]
        (band,) = inline_slot_bands(line)
        assert band.rise_inches == pytest.approx(0.3)
        assert band.hang_inches == pytest.approx(0.7)

    def test_two_slots_report_one_band_each_in_text_order(self, tmp_path: Path) -> None:
        """Two slots on one line are measured independently."""
        line = _resolve(
            tmp_path,
            width=3.0,
            height=1.5,
            text="<toolpath='art/rect.plt' scale=0.5>A<toolpath='art/rect.plt' scale=1.0>",
        )[0].content[0]
        bands = inline_slot_bands(line)
        assert [band.width_inches for band in bands] == [pytest.approx(0.5), pytest.approx(1.0)]
        # The deltas are the line's extremes, and the pitch model takes max().
        assert inline_ink_deltas(line) == (pytest.approx(0.5), pytest.approx(0.5))

    def test_a_file_that_vanished_after_resolve_fails_loud(self, tmp_path: Path) -> None:
        """A slot whose file disappeared before the render names the slot."""
        line = _resolve(tmp_path, width=3.0, height=1.5)[0].content[0]
        (tmp_path / "art" / "rect.plt").unlink()
        clear_toolpath_cache()
        with pytest.raises(ToolpathFitError) as excinfo:
            inline_slot_bands(line, "L1 line 0")
        message = str(excinfo.value)
        assert "Label L1 line 0" in message, message
        # The slot index is its position in the line's plain text ("A <slot> B").
        assert "inline toolpath slot 2" in message, message
        assert "cannot be loaded" in message, message


class TestPitchCharges:
    """A slot's ink is charged to the gaps it borders (never to one side only)."""

    def test_no_inline_measures_are_the_identity(self) -> None:
        """The historical cap-band charges are untouched for slot-free labels."""
        heights = [0.5, 0.5, 0.5]
        assert toolpath_pitch_charges(heights, [False, False, False]) == heights
        assert (
            toolpath_pitch_charges(
                heights,
                [False, False, False],
                inline_above=[0.0, 0.0, 0.0],
                inline_below=[0.0, 0.0, 0.0],
            )
            == heights
        )

    def test_ink_above_a_baseline_grows_the_gap_above_it(self) -> None:
        """A slot rising 1.0in on the middle line opens the gap above it."""
        charges = toolpath_pitch_charges(
            [0.5, 0.5, 0.5],
            [False, False, False],
            inline_above=[0.0, 1.0, 0.0],
            inline_below=[0.0, 0.0, 0.0],
        )
        # Gap i carries the gap between line i and line i+1 (see
        # `toolpath_pitch_charges`), so the slot line's rise is charged to gap 0
        # (the gap ABOVE the slot line). The charge is a MAXIMUM of the inks that
        # border the gap -- ink that fits inside the 0.5 cap band costs nothing,
        # ink that towers over it carries the gap.
        assert charges == [
            pytest.approx(1.0),
            pytest.approx(0.5),
            pytest.approx(0.5),
        ]

    def test_ink_below_a_baseline_grows_the_gap_below_it(self) -> None:
        """A slot hanging 0.3in below the UPPER line is charged to that gap."""
        charges = toolpath_pitch_charges(
            [0.5, 0.5], [False, False], inline_above=[0.0, 0.0], inline_below=[0.3, 0.0]
        )
        assert charges[0] == pytest.approx(0.8)

    def test_a_small_slot_never_stretches_the_cap_band(self) -> None:
        """The fold is a max, so a slot shorter than the text band changes nothing."""
        charges = toolpath_pitch_charges(
            [0.5, 0.5], [False, False], inline_above=[0.2, 0.0], inline_below=[0.0, 0.0]
        )
        assert charges[0] == pytest.approx(0.5)

    def test_a_slot_on_a_whole_line_item_is_charged_too(self) -> None:
        """A slot on an imported item is a maximum against the item's own block."""
        # The slot sits on the item line (index 1): its rise is charged to the
        # gap above the item, where the item's own block is the competing band.
        charges = toolpath_pitch_charges(
            [0.5, 0.3],
            [False, True],
            inline_above=[0.0, 1.0],
            inline_below=[0.0, 0.0],
        )
        assert charges[0] == pytest.approx(1.0)
        # A slot inside the item's block changes nothing, and the slot's ink
        # above the TEXT line above it is ink in that line's own top margin --
        # the fit gate's job (TestInlineFitGate), not the gap below.
        charges = toolpath_pitch_charges(
            [0.5, 0.9],
            [False, True],
            inline_above=[0.0, 0.4],
            inline_below=[0.0, 0.0],
        )
        assert charges[0] == pytest.approx(0.9)

    def test_a_slot_above_the_top_line_grows_the_top_margin(self) -> None:
        """A slot's rise on the first line is ink the block height must carry."""
        # The pitch model cannot see it (no gap above the first line), which is
        # why the inline fit gate measures the ink box directly, and why the
        # renderer folds the slot ink into the line's ascender (T6b).
        charges = toolpath_pitch_charges(
            [0.5, 0.5],
            [False, False],
            inline_above=[2.0, 0.0],
            inline_below=[0.0, 0.0],
        )
        assert charges == [pytest.approx(0.5), pytest.approx(0.5)]


class TestResolvedLineHelpersStayCheap:
    """A markup-free line never touches the filesystem for this feature."""

    def test_has_inline_toolpath_on_a_plain_line(self, tmp_path: Path) -> None:
        """The gate's early return is what keeps existing jobs untouched."""
        line: ResolvedTextLine = _resolve(tmp_path, width=3.0, height=1.5, text="PLAIN")[0].content[
            0
        ]
        assert not line.has_inline_toolpath
        assert line.per_char_toolpaths == (None,) * len(line.plain_text)
