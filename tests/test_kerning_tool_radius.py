"""Unit tests for the engraved-tool terms of :func:`kerning_offset`.

The kernel spaces a glyph pair by the ink the tool leaves, not the pen
centreline the font catalog stores. These tests drive ``kerning_offset`` with
its tool kwargs -- ``tool_radius`` / ``right_tool_radius`` /
``pair_floor_design`` -- and pin the contract the change rests on:

* the tool allowance is **structural**: the first pair diameter of penetration
  is charged whatever ``kerning_penetration_scale`` says, and the scale only
  touches the excess (so it can no longer cancel the tool width out of a pair);
* the comparison window is **floored** at the tool diameter, which is what makes
  a perpendicular contact (a hairline stroke against a vertical one) visible at
  all -- the effect ``kerning_window_fraction`` used to approximate;
* the advance grows with the cutter diameter and with the per-character
  ``<cb:D>`` buffer, asymmetrically per glyph;
* the structural pair floor binds, and the no-overlap fallback charges BOTH
  discs.

Geometries are hand-built in the library design frame (1000 design units per
design inch), so a radius is a length in the same units: the shop's engraved
0.0775 in tool (0.0625 in cutter + 0.015 in ``cutter_buffer_text``) is 38.75.
"""

from __future__ import annotations

from typing import Sequence, Tuple

import pytest

from plt_optimizer.generate.plt_font_renderer import (
    _glyph_entry,
    _GlyphGeometry,
    kerning_offset,
)
from plt_optimizer.generate.text_geometry import TextBlock

# The shop's engraved tool radius in design units:
# (0.0625 in cutter + 0.015 in cutter_buffer_text) / 2 * 1000.
SHOP_RADIUS = 38.75
SHOP_TOOL = 2.0 * SHOP_RADIUS  # one pair diameter of engraved tool


def _glyph(
    box: Tuple[float, float, float, float],
    left_envelope: Sequence[Tuple[float, float]] = (),
    right_envelope: Sequence[Tuple[float, float]] = (),
) -> _GlyphGeometry:
    """Build a geometry the kernel can read (no strokes -- kerning reads silhouettes)."""
    return _GlyphGeometry(
        block=TextBlock.empty(),
        bounding_box=box,
        left_envelope=tuple(left_envelope),
        right_envelope=tuple(right_envelope),
    )


def _block(
    x_min: float, x_max: float, y_low: float = 0.0, y_high: float = 1000.0
) -> _GlyphGeometry:
    """A full-height slab: both silhouettes vertical, so penetration is exact at any y."""
    return _glyph(
        (x_min, y_low, x_max, y_high),
        [(x_min, y_low), (x_min, y_high)],
        [(x_max, y_low), (x_max, y_high)],
    )


def _l_foot() -> _GlyphGeometry:
    """A capital ``L`` right silhouette: one hairline foot at y=0, stem above.

    The shipped bug in miniature -- the foot is a single stored band, so a
    centreline comparison gives it no thickness at all.
    """
    return _glyph(
        (0.0, 0.0, 768.0, 1000.0),
        [(0.0, 0.0), (0.0, 1000.0)],
        [(768.0, 0.0), (0.0, 500.0), (0.0, 1000.0)],
    )


def _stem() -> _GlyphGeometry:
    """A vertical stem with its left silhouette at x=0 (the ``4`` stem, a ``1``)."""
    return _glyph(
        (0.0, 0.0, 120.0, 1000.0),
        [(0.0, 0.0), (0.0, 1000.0)],
        [(120.0, 0.0), (120.0, 1000.0)],
    )


class TestToolAllowanceIsStructural:
    """The first pair diameter of penetration survives any look dial."""

    def test_pair_diameter_is_charged_once(self) -> None:
        """A full-height pair separates by exactly one pair diameter more than the centrelines."""
        left, right = _block(0.0, 1000.0), _block(0.0, 500.0)
        centreline = kerning_offset(left, right)
        engraved = kerning_offset(left, right, tool_radius=SHOP_RADIUS)
        assert centreline == pytest.approx(1000.0)
        assert engraved == pytest.approx(centreline + SHOP_TOOL)

    def test_penetration_within_one_diameter_is_never_scaled(self) -> None:
        """A pair whose centrelines merely touch is held at one pair diameter by every scale.

        The dilation turns a touching pair (centreline penetration 0) into a pair
        penetrating by exactly one pair diameter, and that whole diameter is
        structural: the advance is one engraved diameter at ``ps = 0`` as much
        as at ``ps = 1.5``. This is the property the old arithmetic lacked -- a
        0.9 dial used to shave 10% of the tool width off a hairline pair, which
        is what engraved ``L4`` touching.
        """
        touching_left = _glyph(
            (0.0, 0.0, 0.0, 1000.0), [(0.0, 0.0), (0.0, 1000.0)], [(0.0, 0.0), (0.0, 1000.0)]
        )
        right = _stem()
        for scale in (0.0, 0.5, 0.9, 1.0, 1.5):
            assert kerning_offset(
                touching_left, right, tool_radius=SHOP_RADIUS, penetration_scale=scale
            ) == pytest.approx(SHOP_TOOL)

    def test_scale_multiplies_only_the_excess_beyond_the_tool(self) -> None:
        """Beyond one pair diameter the scale acts on the excess, exactly."""
        left, right = _block(0.0, 1000.0), _block(0.0, 500.0)
        penetration = 1000.0 + SHOP_TOOL  # both discs dilated in
        for scale in (0.0, 0.5, 0.9, 1.0, 1.2):
            expected = SHOP_TOOL + (penetration - SHOP_TOOL) * scale
            assert kerning_offset(
                left, right, tool_radius=SHOP_RADIUS, penetration_scale=scale
            ) == pytest.approx(expected)

    def test_scale_below_one_trades_real_clearance(self) -> None:
        """Documented cost of the look knob: ``ps < 1`` engraves ``(1-ps) * (pen - tool)``.

        The shipped default is 1.0 because it is the physical minimum (the
        engraved silhouettes touch). Below it the pair is closed past contact by
        the scaled part of the excess -- a real overlap on the machine, not a
        rounding artefact, which is why the knob is documented as a look dial and
        not as a safety margin.
        """
        left, right = _block(0.0, 1000.0), _block(0.0, 500.0)
        safe = kerning_offset(left, right, tool_radius=SHOP_RADIUS, penetration_scale=1.0)
        tight = kerning_offset(left, right, tool_radius=SHOP_RADIUS, penetration_scale=0.9)
        excess = 1000.0  # penetration (1077.5) minus the tool term (77.5)
        assert safe - tight == pytest.approx(0.1 * excess)
        assert tight < safe

    def test_zero_radius_reduces_to_the_centreline_arithmetic(self) -> None:
        """Radius 0 is bit-parity with the pre-change kernel (all tool terms off)."""
        left, right = _block(0.0, 1000.0), _block(0.0, 500.0)
        assert kerning_offset(left, right) == kerning_offset(
            left, right, tool_radius=0.0, right_tool_radius=0.0, pair_floor_design=0.0
        )


class TestAdvanceGrowsWithTheTool:
    """The acceptance criteria: bigger tool, bigger buffer, wider pair."""

    @pytest.mark.parametrize("radius", [0.0, 10.0, SHOP_RADIUS, 100.0, 250.0])
    def test_hairline_foot_advance_grows_by_the_pair_diameter(self, radius: float) -> None:
        """An ``L`` foot against a stem: the advance grows by exactly 2 * radius."""
        left, right = _l_foot(), _stem()
        assert kerning_offset(left, right, tool_radius=radius) == pytest.approx(
            768.0 + 2.0 * radius
        )

    def test_monotone_in_the_cutter_diameter(self) -> None:
        """Ink gap increases with the cutter diameter -- the property this change exists for."""
        left, right = _l_foot(), _stem()
        advances = [
            kerning_offset(left, right, tool_radius=r) for r in (0.0, 20.0, 38.75, 60.0, 125.0)
        ]
        assert advances == sorted(advances)
        assert all(b > a for a, b in zip(advances, advances[1:]))

    def test_the_left_glyphs_own_radius_dilates_its_own_silhouette(self) -> None:
        """``<b>`` bold: a thicker cutter on the LEFT glyph costs the pair the left radius only."""
        left, right = _l_foot(), _stem()
        plain = kerning_offset(left, right, tool_radius=SHOP_RADIUS, right_tool_radius=SHOP_RADIUS)
        bold_left = kerning_offset(
            left, right, tool_radius=2.0 * SHOP_RADIUS, right_tool_radius=SHOP_RADIUS
        )
        bold_right = kerning_offset(
            left, right, tool_radius=SHOP_RADIUS, right_tool_radius=2.0 * SHOP_RADIUS
        )
        assert bold_left == pytest.approx(plain + SHOP_RADIUS)
        assert bold_right == pytest.approx(plain + SHOP_RADIUS)
        assert bold_left == pytest.approx(bold_right)

    def test_radius_is_measured_from_the_stored_envelope_not_the_bbox(self) -> None:
        """The dilation grows the silhouette; the advance follows the silhouette."""
        left, right = _l_foot(), _stem()
        # A glyph whose bbox is wider than its ink at the facing height must not
        # pay for the empty bbox area: the advance is set by the foot's x reach.
        assert kerning_offset(left, right, tool_radius=SHOP_RADIUS) == pytest.approx(
            768.0 + SHOP_TOOL
        )


class TestWindowFloor:
    """The window must at least span the tool, which is what reveals perpendicular contact."""

    def test_window_below_the_pair_diameter_is_floored(self) -> None:
        """Windows 0 / r / 2r all produce one advance: the kernel floors at the diameter."""
        # The L foot's material ends at y=0 and the stem's lowest material is
        # above it: only a window spanning the disc compares the two.
        foot = _glyph(
            (0.0, 0.0, 768.0, 40.0),
            [(0.0, 0.0), (0.0, 40.0)],
            [(768.0, 0.0), (768.0, 40.0)],
        )
        stem = _glyph(
            (0.0, 40.0, 120.0, 1000.0),
            [(0.0, 40.0), (0.0, 1000.0)],
            [(120.0, 40.0), (120.0, 1000.0)],
        )
        floored = kerning_offset(foot, stem, tool_radius=SHOP_RADIUS)
        for window in (0.0, 20.0, SHOP_TOOL):
            assert kerning_offset(
                foot, stem, window_design=window, tool_radius=SHOP_RADIUS
            ) == pytest.approx(floored)

    def test_a_wider_window_can_only_widen_the_advance(self) -> None:
        """``kerning_window_fraction`` stays functional above the floor (max of maxes)."""
        foot, stem = _l_foot(), _stem()
        narrow = kerning_offset(foot, stem, window_design=0.0, tool_radius=SHOP_RADIUS)
        wide = kerning_offset(foot, stem, window_design=400.0, tool_radius=SHOP_RADIUS)
        assert wide >= narrow

    def test_window_is_inert_without_a_tool(self) -> None:
        """Radius 0 keeps the historical same-height comparison at window 0."""
        left, right = _l_foot(), _stem()
        assert kerning_offset(left, right) == pytest.approx(768.0)
        assert kerning_offset(left, right, window_design=0.0) == pytest.approx(768.0)


class TestPairFloor:
    """The structural floor for recessions a band profile cannot see."""

    def _recessed(self) -> Tuple[_GlyphGeometry, _GlyphGeometry]:
        left = _glyph(
            (0.0, 0.0, 100.0, 1000.0), [(0.0, 0.0), (0.0, 1000.0)], [(100.0, 0.0), (100.0, 1000.0)]
        )
        right = _glyph(
            (300.0, 0.0, 400.0, 1000.0),
            [(300.0, 0.0), (300.0, 1000.0)],
            [(400.0, 0.0), (400.0, 1000.0)],
        )
        return left, right

    def test_floor_binds_on_a_recessed_pair(self) -> None:
        """A gapped pair is held at the floor, which is what the discs must keep."""
        left, right = self._recessed()
        assert kerning_offset(left, right, pair_floor_design=0.0) == pytest.approx(0.0)
        assert kerning_offset(left, right, pair_floor_design=50.0) == pytest.approx(50.0)

    def test_floor_never_overrides_the_silhouette(self) -> None:
        """A pair that must separate further by silhouette pays the silhouette, not the floor."""
        left, right = _block(0.0, 1000.0), _block(0.0, 500.0)
        assert kerning_offset(
            left, right, tool_radius=SHOP_RADIUS, pair_floor_design=500.0
        ) == pytest.approx(1000.0 + SHOP_TOOL)

    def test_floor_is_a_fraction_of_one_pair_diameter(self) -> None:
        """Document the shipped magnitude: 0.05 * pair diameter, capped by character_spacing.

        At the shop's engraved 0.0775 in tool that is 0.0039 in -- a hair, by
        design: the mandated separation (``character_spacing``) owns the gap
        beyond the tool, and the dilation plus the window floor carry the real
        separation. It is the last line for a recession the band profile misses.
        """
        from plt_optimizer.generate.plt_font_renderer import KERN_PAIR_FLOOR_CAP_FRACTION

        pair_clearance = SHOP_TOOL  # 0.5 * (d + d) == one engraved diameter
        assert pair_clearance == pytest.approx(0.0775 * 1000.0)
        floor = min(100.0, KERN_PAIR_FLOOR_CAP_FRACTION * pair_clearance)
        assert floor == pytest.approx(3.875)


class TestNoOverlapFallback:
    """Pairs with no shared height (or no envelopes) fall back to bounding boxes."""

    def _zero_width_left(self, y: Tuple[float, float]) -> _GlyphGeometry:
        x = 0.0
        return _glyph((x, y[0], x, y[1]), [(x, y[0]), (x, y[1])], [(x, y[0]), (x, y[1])])

    def test_fallback_charges_both_discs(self) -> None:
        """A zero-width left glyph with a y-disjoint right glyph separates by a full pair diameter.

        The left glyph's ink is a hairline at x=0 and its disc reaches one radius
        PAST that edge; the right glyph's disc reaches one radius back. The
        silhouette comparison that would have measured both did not happen (no
        shared height -- e.g. a ``<sup>`` raise), so the fallback has to charge
        both. Charging only the right disc engraves the two tools touching.
        """
        left = self._zero_width_left((0.0, 100.0))
        right = _block(0.0, 200.0, y_low=500.0, y_high=1000.0)
        assert kerning_offset(left, right, tool_radius=SHOP_RADIUS) == pytest.approx(SHOP_TOOL)

    def test_fallback_is_symmetric_in_the_radii(self) -> None:
        """A bold left glyph costs the fallback pair exactly as much as a bold right one."""
        left = self._zero_width_left((0.0, 100.0))
        right = _block(0.0, 200.0, y_low=500.0, y_high=1000.0)
        assert kerning_offset(
            left, right, tool_radius=SHOP_RADIUS, right_tool_radius=2.0 * SHOP_RADIUS
        ) == pytest.approx(
            kerning_offset(
                left, right, tool_radius=2.0 * SHOP_RADIUS, right_tool_radius=SHOP_RADIUS
            )
        )

    def test_fallback_without_a_tool_is_the_bbox_width(self) -> None:
        """Radius 0 reproduces the historical fallback (the left glyph's own width)."""
        left = _glyph(
            (0.0, 0.0, 250.0, 100.0), [(0.0, 0.0), (0.0, 100.0)], [(250.0, 0.0), (250.0, 100.0)]
        )
        right = _block(0.0, 200.0, y_low=500.0, y_high=1000.0)
        assert kerning_offset(left, right) == pytest.approx(250.0)

    def test_missing_envelope_uses_the_fallback(self) -> None:
        """A glyph with no stored envelope cannot be silhouette-kerned; discs are still charged."""
        left = _glyph((0.0, 0.0, 300.0, 1000.0), [], [])
        right = _stem()
        assert kerning_offset(left, right, tool_radius=SHOP_RADIUS) == pytest.approx(
            300.0 + SHOP_TOOL
        )


class TestRecessionCap:
    """``max_recession_design``: how far below its un-kerned advance a pair may slide.

    The knob is the shop's ``kerning_max_recession_fraction``: ``0.0`` forbids
    recession, ``1.0`` cap heights is no cap. It bounds a *recession*
    (``ink_advance - advance <= cap``), so it enters as a **floor** on the advance
    -- capping it with ``min()`` would bound a *minimum* recession and engrave
    overlaps (measured: 144 of 288 demo-spec pairs with a negative engraved gap).

    The fixtures give the cap an exact 100-unit recession to work with: a glyph
    whose ink starts 100 units left of its bounding box (a negative side bearing)
    has an ink advance 100 wider than the silhouette term asks for, so the pair
    recedes by exactly 100 units = 0.1 cap heights.
    """

    BEARING = 100.0  # the leading glyph's negative side bearing, in design units

    def _overhanging(self) -> _GlyphGeometry:
        """A slab whose ink overhangs 100 units left of its 0..500 bounding box."""
        return _glyph(
            (0.0, 0.0, 500.0, 1000.0),
            [(-self.BEARING, 0.0), (-self.BEARING, 1000.0)],
            [(500.0, 0.0), (500.0, 1000.0)],
        )

    def test_cap_is_inert_when_unset(self) -> None:
        """No cap (the renderer's default) is byte-identical to omitting the kwarg."""
        left, right = self._overhanging(), _stem()
        assert kerning_offset(
            left, right, tool_radius=SHOP_RADIUS, max_recession_design=None
        ) == kerning_offset(left, right, tool_radius=SHOP_RADIUS)

    def test_cap_zero_switches_recession_off(self) -> None:
        """A 0 cap advances the pair by its full un-kerned ink advance.

        The ink advance counts the overhang (the box's right edge minus where the
        ink starts, plus one pair diameter), which is 100 units more than the
        silhouette term asks for -- the exact recession the cap takes away.
        """
        left, right = self._overhanging(), _stem()
        uncapped = kerning_offset(left, right, tool_radius=SHOP_RADIUS)
        capped = kerning_offset(left, right, tool_radius=SHOP_RADIUS, max_recession_design=0.0)
        assert capped - uncapped == pytest.approx(self.BEARING)
        assert capped == pytest.approx(500.0 + self.BEARING + SHOP_TOOL)

    def test_cap_binds_only_below_the_pairs_recession(self) -> None:
        """A cap at or above the pair's recession (0.1 cap heights here) is inert."""
        left, right = self._overhanging(), _stem()
        uncapped = kerning_offset(left, right, tool_radius=SHOP_RADIUS)
        for cap in (1000.0, 200.0, self.BEARING):  # 1.0, 0.2, 0.1 cap heights
            assert kerning_offset(
                left, right, tool_radius=SHOP_RADIUS, max_recession_design=cap
            ) == pytest.approx(uncapped)
        for cap in (50.0, 0.0):
            advance = kerning_offset(left, right, tool_radius=SHOP_RADIUS, max_recession_design=cap)
            assert advance - uncapped == pytest.approx(self.BEARING - cap)

    def test_cap_is_monotone_in_the_cap(self) -> None:
        """Tightening the cap never lets a pair close further.

        The fixture's recession is 100 units, so every cap at or above it returns
        the same advance and every cap below it returns a larger one: the sequence
        is non-decreasing as the cap tightens, with a plateau above the pair's own
        recession (the cap cannot push a pair wider than its un-kerned advance).
        """
        left, right = self._overhanging(), _stem()
        advances = [
            kerning_offset(left, right, tool_radius=SHOP_RADIUS, max_recession_design=cap)
            for cap in (1000.0, 500.0, 200.0, 100.0, 50.0, 0.0)
        ]
        assert advances == sorted(advances)
        assert advances[0] < advances[-1]

    def test_cap_counts_the_leading_glyphs_negative_bearing(self) -> None:
        """The anchor is ink, not the bounding box: the overhang counts as ink."""
        overhanging, flush, right = self._overhanging(), _block(0.0, 500.0), _stem()
        assert kerning_offset(
            overhanging, right, tool_radius=SHOP_RADIUS, max_recession_design=0.0
        ) - kerning_offset(
            flush, right, tool_radius=SHOP_RADIUS, max_recession_design=0.0
        ) == pytest.approx(self.BEARING)

    def test_cap_floors_the_no_overlap_fallback_too(self) -> None:
        """A pair with no shared height pays the cap on the fallback return.

        The trailing glyph sits entirely above the leading glyph's ink, so the
        silhouette comparison never runs -- the cap has to bound that return as
        well, or a stacked pair escapes it through the fallback.
        """
        left = self._overhanging()
        high = _glyph(
            (0.0, 5000.0, 200.0, 6000.0),
            [(0.0, 5000.0), (0.0, 6000.0)],
            [(200.0, 5000.0), (200.0, 6000.0)],
        )
        uncapped = kerning_offset(left, high, tool_radius=SHOP_RADIUS)
        capped = kerning_offset(left, high, tool_radius=SHOP_RADIUS, max_recession_design=0.0)
        assert capped - uncapped == pytest.approx(self.BEARING)

    def test_cap_is_a_geometry_floor_without_a_tool(self) -> None:
        """With no tool the cap still bounds the slide, anchored on the ink width.

        The cap is not a tool term: it is a bound on how far the centreline model
        may close a pair, so it survives the pen-centreline configuration.
        """
        left, right = self._overhanging(), _stem()
        uncapped = kerning_offset(left, right)
        capped = kerning_offset(left, right, max_recession_design=0.0)
        assert capped - uncapped == pytest.approx(self.BEARING)


class TestEngravedDiameterChain:
    """``cutter_buffer_text`` reaches the kerning through the engraved diameter."""

    def test_buffer_widens_the_engraved_diameter(self) -> None:
        """The kerf buffer is part of the width the tool leaves."""
        from plt_optimizer.generate.resolution import effective_cutter_diameter

        assert effective_cutter_diameter(0.0625, 0.015) == pytest.approx(0.0775)
        assert effective_cutter_diameter(0.0625, 0.0) == pytest.approx(0.0625)

    @pytest.mark.parametrize("text", ["L4", "L-4", "C-3"])
    def test_rendered_text_widens_with_the_engraved_diameter(self, text: str) -> None:
        """Rendered ink spreads as the engraved width grows: the buffer moves the kerning.

        ``render_text_line_plt_font`` is handed the ENGRAVED width (the label
        pipeline resolves ``cutter_diameter + cutter_buffer_text`` upstream), so
        the two numbers below are the same knob the shop tunes: 0.0625 is the
        bare cutter, 0.0775 the cutter plus the job's 0.015 buffer.
        """
        from plt_optimizer.generate.plt_font_renderer import render_text_line_plt_font

        def width(cutter: float) -> float:
            block = render_text_line_plt_font(text, 0.5, "Dino", cutter_diameter=cutter)
            bounds = block.bounds()
            assert bounds is not None
            return bounds[2] - bounds[0]

        assert width(0.0775) > width(0.0625) > width(0.0)

    def test_real_fonts_separate_the_worst_pair_by_a_pair_diameter(self) -> None:
        """Catalog-backed: ``L`` + ``4`` in Dino separates by the tool, not the centreline."""
        left = _glyph_entry("", "Dino", "L")
        right = _glyph_entry("", "Dino", "4")
        centreline = kerning_offset(left, right)
        engraved = kerning_offset(left, right, tool_radius=SHOP_RADIUS)
        assert engraved > centreline
        # The hairline foot is the binding sample: the advance grows by the
        # discs, and the window floor makes the perpendicular contact visible.
        assert engraved - centreline >= SHOP_TOOL * 0.99

    def test_real_font_fallback_pair_charges_the_pair_diameter(self) -> None:
        """A catalog pair with no shared height pays the full tool in the fallback."""
        left = _glyph_entry("", "Dino", "L")
        high = _glyph(
            (0.0, 5000.0, 200.0, 6000.0),
            [(0.0, 5000.0), (0.0, 6000.0)],
            [(200.0, 5000.0), (200.0, 6000.0)],
        )
        assert kerning_offset(left, high, tool_radius=SHOP_RADIUS) - kerning_offset(
            left, high
        ) == pytest.approx(SHOP_TOOL)
