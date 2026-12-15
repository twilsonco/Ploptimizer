"""Unit tests for the 2D (straight-line) kerning metric.

The kernel in :func:`kerning_offset` can space a pair two ways:

``flat`` (the rectilinear model, the kernel's own default)
    Grow the facing silhouettes with :func:`dilate_envelope` and take the
    windowed x-separation -- every band inside the vertical look is charged as
    if it sat at the same height as the band it is compared with.

``distance`` (the 2D metric, the production default)
    The ink is the pen centrelines swept by a disc of the glyph's engraved
    radius, so ``dist(ink_L, ink_R) >= G`` is exactly ``dist(L, R) >= G + rL +
    rR``. The kernel therefore slides a disc of radius ``D = G + rL + rR``
    along the left silhouette and asks how far past the right silhouette it
    reaches (the look ``reach`` floors at ``D`` and saturates there, so the
    window can never be narrower than the disc's own reach):

        penetration = max_y [ max_{|t-y| <= D} ( L(t) + sqrt(D^2 - (t-y)^2) )
                              - R(y) ] - G

    At an equal-height contact (``dy = 0``) ``sqrt(D^2 - 0) = D`` and that
    reduces to the rectilinear penetration bit-for-bit, so only oblique pairs
    move -- and they move to the straight-line target, which is what
    ``character_spacing`` + ``kerning_min_gap_fraction`` now means.

    WHICH heights get swept is part of the contract as well: the grid runs over
    the OVERLAP of the two envelopes' y SUPPORTS (each envelope's own
    ``min(y)..max(y)``, intersected, then widened by half a band step) -- not
    their bounding boxes, and not each curve's own reach-extended range. A pair
    whose boxes overlap at disjoint ink heights therefore has no contact at all
    and falls through to the bounding-box fallback, and a right-glyph height
    whose ``[y - D, y + D]`` window holds no left sample charges nothing. The
    grid is tool-independent, which is the production monotonicity property: a
    wider engraved diameter never narrows the rendered string (pinned at render
    level in
    ``tests/test_kerning_tool_radius.py::TestProductionMonotonicityByMetric``).

Geometries are hand-built in the library design frame (1000 design units per
design inch, so a radius is a length in the same units, exactly as
``tests/test_kerning_tool_radius.py`` does). ``G`` below is
``target_gap_design``, the value the call site passes as
``(character_spacing + min_gap) / scale``. ``G`` is charged exactly ONCE, as
the penetration's target, and the structural rule is the identity for a
penetration above one pair diameter at ``penetration_scale = 1.0``
(``(pen - tool) * 1 + tool == pen``), so every expectation below IS the
penetration the formula above computes. The cursor adds ``G`` back in the
output frame, which is why the checks on the *achieved* separation use
``offset + G``.
"""

from __future__ import annotations

import inspect
import math
from typing import List, Sequence, Tuple

import pydantic
import pytest

from plt_optimizer.generate.plt_font_renderer import (
    KERNING_METRIC_DISTANCE,
    KERNING_METRIC_FLAT,
    _GlyphGeometry,
    _walk_line,
    dilate_envelope,
    envelope_band_step,
    kerning_offset,
    render_text_line_plt_font,
    render_text_line_plt_font_with_glyphs,
    render_text_line_plt_font_with_words,
)
from plt_optimizer.generate.schema import TextLine
from plt_optimizer.generate.text_geometry import TextBlock

# Design-frame lengths. SHOP_RADIUS is the shop's engraved 0.0775 in tool
# (0.0625 in cutter + 0.015 in cutter_buffer_text) at 1000 units per design inch.
SHOP_RADIUS = 38.75
SHOP_TOOL = 2.0 * SHOP_RADIUS
G = 200.0  # target straight-line air between the inks, design units
D = G + SHOP_TOOL  # the disc radius the 2D metric sweeps
BOX = (0.0, 0.0, 1000.0, 1000.0)

Point = Tuple[float, float]


def _glyph(
    box: Tuple[float, float, float, float],
    left_envelope: Sequence[Point] = (),
    right_envelope: Sequence[Point] = (),
) -> _GlyphGeometry:
    """Build a geometry the kernel can read (no strokes -- kerning reads silhouettes)."""
    return _GlyphGeometry(
        block=TextBlock.empty(),
        bounding_box=box,
        left_envelope=tuple(left_envelope),
        right_envelope=tuple(right_envelope),
    )


def _band(x: float, low: float, high: float, bands: int = 16) -> List[Point]:
    """A silhouette at ``x`` spanning only ``low..high`` (one edge of a bar)."""
    if bands < 2:
        return [(x, low)]
    step = (high - low) / (bands - 1)
    return [(x, low + i * step) for i in range(bands)]


def _bar(x: float, y: float, bands: int = 64) -> List[Point]:
    """A degenerate silhouette: every sample at one height, like the hyphen."""
    return [(x, y)] * bands


def _slab(x_min: float, x_max: float, bands: int = 64) -> _GlyphGeometry:
    """A full-height slab: both silhouettes vertical, exact at any y."""
    return _glyph(BOX, _band(x_min, 0.0, 1000.0, bands), _band(x_max, 0.0, 1000.0, bands))


def _left(right_edge: Sequence[Point]) -> _GlyphGeometry:
    """A glyph whose facing (right) silhouette is ``right_edge``."""
    return _glyph(BOX, _band(0.0, 0.0, 1000.0), right_edge)


def _right(left_edge: Sequence[Point]) -> _GlyphGeometry:
    """A glyph whose facing (left) silhouette is ``left_edge``."""
    return _glyph(BOX, left_edge, _band(1000.0, 0.0, 1000.0))


def _edge(base: float, poke: float, low: float, high: float, step: float = 50.0) -> List[Point]:
    """A full-height (0..1000) silhouette at ``base`` with a rectangular poke.

    The poke sticks out to ``poke`` between ``low`` and ``high``. Every glyph in
    the 2D tests is built this way so its envelope support spans the whole
    height: the metric's y-overlap gate is the ENVELOPE support, so a bare band
    beside a band at a disjoint height has no contact to measure at all (see
    ``TestFloorsScalesAndFallback::test_the_fallback_charges_both_discs_when_the_boxes_miss``).
    """
    n = int(round(1000.0 / step))
    return [(poke if low <= i * step <= high else base, i * step) for i in range(n + 1)]


def _call(
    left: _GlyphGeometry,
    right: _GlyphGeometry,
    *,
    metric: str = KERNING_METRIC_DISTANCE,
    window_fraction: float = 0.0,
    target_gap: float = G,
    scale: float = 1.0,
    recession: float = 1.0,
    pair_floor: float = 0.0,
    min_width: float = 0.0,
    fallback: float = 1.0,
) -> float:
    """One kernel call with the shop's tool radii and the target gap wired in."""
    return kerning_offset(
        left,
        right,
        min_width,
        0.5 * window_fraction * 1000.0,
        scale,
        recession,
        fallback,
        tool_radius=SHOP_RADIUS,
        right_tool_radius=SHOP_RADIUS,
        pair_floor_design=pair_floor,
        metric=metric,
        target_gap_design=target_gap,
    )


class TestMetricSelection:
    """The knob is a real two-way switch, validated at the seam."""

    def test_the_2d_metric_is_the_default(self) -> None:
        """Production defaults to ``distance``; the kernel's own default is ``flat``.

        The two defaults sit on purpose on opposite sides of the seam. The
        kernel is a library entry point: its signature keeps the low-level,
        behaviour-preserving default (``KERNING_METRIC_FLAT``) so a caller that
        imports ``kerning_offset`` directly keeps the shipped rectilinear model
        until it asks for the new one. The PRODUCTION default is set one level
        up, at the renderer wrappers' ``kerning_metric`` parameter (which is
        also what the shop's ``job-config.json`` selects), and that seam is
        pinned here.
        """
        assert KERNING_METRIC_DISTANCE == "distance"
        assert KERNING_METRIC_FLAT == "flat"
        # The production seam: every public renderer entry -- and the private
        # walk that does the kerning -- defaults to the 2D metric.
        for wrapper in (
            render_text_line_plt_font,
            render_text_line_plt_font_with_words,
            render_text_line_plt_font_with_glyphs,
            _walk_line,
        ):
            default = inspect.signature(wrapper).parameters["kerning_metric"].default
            assert default == KERNING_METRIC_DISTANCE, wrapper.__name__
        # The kernel's own default stays rectilinear (library-safe)...
        kernel_default = inspect.signature(kerning_offset).parameters["metric"].default
        assert kernel_default == KERNING_METRIC_FLAT
        # ... which is observable: an oblique pair measured at the kernel's
        # default pays the flattened charge (x_left - x_right) + tool, strictly
        # more than the disc's demand at the pokes' closest stations.
        left = _left(_edge(100.0, 900.0, 600.0, 700.0))
        right = _right(_edge(950.0, 50.0, 500.0, 550.0))
        default = kerning_offset(
            left,
            right,
            0.0,
            450.0,
            1.0,
            1.0,
            1.0,
            tool_radius=SHOP_RADIUS,
            right_tool_radius=SHOP_RADIUS,
            pair_floor_design=0.0,
            target_gap_design=G,
        )
        assert default == pytest.approx(
            _call(left, right, metric=KERNING_METRIC_FLAT, window_fraction=0.9), abs=1e-12
        )
        assert default > _call(left, right, window_fraction=0.9)

    def test_an_unknown_metric_is_rejected_at_the_call(self) -> None:
        """Validation lives at the schema seam; the kernel falls through to ``flat``.

        ``schema.py`` owns the two spellings -- ``KerningMetric =
        Literal["flat", "distance"]`` -- and pydantic enforces them at
        ``parse_yaml()``, so a spec can never carry a third one. The kernel
        deliberately does not re-validate: it branches on
        ``metric == KERNING_METRIC_DISTANCE``, so a hand-built call (a probe, a
        benchmark, a config-only rollback) with an unrecognised string takes
        the flattened scan and is bit-for-bit the shipped call shape -- never
        an exception, and never a silent 2D run.
        """
        left, right = _slab(0.0, 500.0), _slab(0.0, 1000.0)
        for window in (0.0, 0.45, 0.9):
            for pair_floor in (0.0, 12.5):
                assert _call(
                    left, right, metric="optical", window_fraction=window, pair_floor=pair_floor
                ) == _call(
                    left,
                    right,
                    metric=KERNING_METRIC_FLAT,
                    window_fraction=window,
                    pair_floor=pair_floor,
                )
        # The seam that does reject it, with the schema's own words.
        with pytest.raises(pydantic.ValidationError, match="'flat' or 'distance'"):
            TextLine(text="AB", kerning_metric="optical")  # type: ignore[arg-type]

    def test_the_flat_metric_ignores_the_target_gap(self) -> None:
        """The rectilinear path is byte-identical to the shipped call shape."""
        left, right = _slab(0.0, 500.0), _slab(0.0, 1000.0)
        shipped = kerning_offset(
            left,
            right,
            0.0,
            225.0,
            1.0,
            1.0,
            1.0,
            tool_radius=SHOP_RADIUS,
            right_tool_radius=SHOP_RADIUS,
            pair_floor_design=12.5,
        )
        assert shipped == pytest.approx(
            _call(left, right, metric=KERNING_METRIC_FLAT, window_fraction=0.45, pair_floor=12.5),
            abs=1e-12,
        )
        # ... and a target gap changes nothing on that path.
        assert shipped == pytest.approx(
            _call(
                left,
                right,
                metric=KERNING_METRIC_FLAT,
                window_fraction=0.45,
                pair_floor=12.5,
                target_gap=999.0,
            ),
            abs=1e-12,
        )


class TestEqualHeightIdentity:
    """Where the two metrics must agree exactly, they agree bit-for-bit."""

    def test_a_vertical_contact_is_the_stored_separation(self) -> None:
        """dy = 0 reduces sqrt(D^2 - dy^2) to D, i.e. to the rectilinear charge."""
        left, right = _slab(0.0, 500.0), _slab(0.0, 1000.0)
        # penetration = (500 + D) - 0 - G = 500 + tool: at dy = 0 the disc term is
        # D = G + tool, so the pair pays the stored separation plus BOTH discs --
        # the same number the dilated flat path charges, (500 + r) - (0 - r).
        # Above one tool the structural rule is the identity at scale 1.0, so the
        # offset IS the penetration (the cursor adds the G of air back on top).
        assert _call(left, right) == pytest.approx(500.0 + SHOP_TOOL, abs=1e-9)
        for window in (0.0, 0.3, 0.9, 1.0):
            assert _call(left, right, window_fraction=window) == pytest.approx(
                _call(left, right, metric=KERNING_METRIC_FLAT, window_fraction=window),
                abs=1e-9,
            )

    def test_the_tool_is_charged_once(self) -> None:
        """No x-dilation plus a disc radius of G + rL + rR is the exact allowance."""
        left, right = _slab(0.0, 500.0), _slab(0.0, 1000.0)
        small = kerning_offset(
            left,
            right,
            0.0,
            0.0,
            1.0,
            1.0,
            1.0,
            tool_radius=10.0,
            right_tool_radius=10.0,
            pair_floor_design=0.0,
            metric=KERNING_METRIC_DISTANCE,
            target_gap_design=G,
        )
        big = kerning_offset(
            left,
            right,
            0.0,
            0.0,
            1.0,
            1.0,
            1.0,
            tool_radius=200.0,
            right_tool_radius=200.0,
            pair_floor_design=0.0,
            metric=KERNING_METRIC_DISTANCE,
            target_gap_design=G,
        )
        # An equal-height contact charges the pair diameter linearly, once.
        assert big - small == pytest.approx(2.0 * (200.0 - 10.0), abs=1e-9)


class TestStraightLineTarget:
    """The oblique contract: charge the hypotenuse, not the flattened leg."""

    def test_an_oblique_pair_pays_the_hypotenuse(self) -> None:
        """A top bar against a lower bar is charged sqrt(D^2 - dy^2), not D."""
        x_left, x_right = 900.0, 50.0
        # Full-height silhouettes with rectangular pokes: the left's ink reaches
        # x = 900 between y = 600 and 700, the right's reaches x = 50 between
        # y = 500 and 550, so the closest stations sit 50 units apart in y.
        left = _left(_edge(100.0, x_left, 600.0, 700.0))
        right = _right(_edge(950.0, x_right, 500.0, 550.0))
        dy = 50.0
        # The contract line: penetration = L + sqrt(D^2 - dy^2) - R - G, the
        # disc's reach past the lower silhouette at the closest pair of
        # stations. It exceeds one pair diameter, so the structural rule is the
        # identity at penetration_scale = 1.0 and the offset IS the penetration.
        penetration = x_left + math.sqrt(D * D - dy * dy) - x_right - G
        got = _call(left, right, window_fraction=0.9)
        assert got == pytest.approx(penetration, rel=1e-9)
        # The straight-line target is what the pair ends up with: the cursor
        # adds G back, so the centrelines land sqrt(D^2 - dy^2) apart at the
        # worst stations -- a straight-line centreline distance of exactly D,
        # i.e. exactly G of air between the engraved inks.
        separation = got + G + x_right - x_left
        assert separation == pytest.approx(math.sqrt(D * D - dy * dy), rel=1e-9)
        assert math.hypot(separation, dy) == pytest.approx(D, rel=1e-9)

    def test_the_2d_metric_is_strictly_tighter_than_the_flat_one(self) -> None:
        """The rectilinear model charges an oblique contact as if it were flat."""
        x_left, x_right = 900.0, 50.0
        left = _left(_edge(100.0, x_left, 600.0, 700.0))
        right = _right(_edge(950.0, x_right, 500.0, 550.0))
        dy = 50.0
        flat = _call(left, right, metric=KERNING_METRIC_FLAT, window_fraction=0.9)
        distance = _call(left, right, window_fraction=0.9)
        assert distance < flat
        # Flat dilates each facing silhouette by its own radius, so the deepest
        # point in any window is the constant (x_right - r) and the charge is
        # (x_left + r) - (x_right - r) = (x_left - x_right) + tool: the disc
        # demand at dy = 0. Distance charges the disc demand at the closest
        # stations, sqrt(D^2 - dy^2) past the left silhouette, so the gap
        # between the two is exactly the vertical leg the rectilinear model
        # ignores -- the leg the straight-line target allows.
        assert flat == pytest.approx(x_left - x_right + SHOP_TOOL, abs=1e-9)
        assert distance == pytest.approx(
            x_left + math.sqrt(D * D - dy * dy) - x_right - G, rel=1e-9
        )
        assert flat - distance == pytest.approx(D - math.sqrt(D * D - dy * dy), rel=1e-9)

    def test_a_pair_beyond_the_discs_reach_needs_nothing(self) -> None:
        """No contact inside the reach: the sweep charges nothing, so the pair is free.

        Two gates keep a pair the discs cannot touch out of the charge. The
        sweep's sliding window drops every right-glyph height whose
        ``[y - D, y + D]`` band holds no left sample: it contributes nothing,
        where the pre-fix kernel kept the window's first candidate above
        ``y - D`` and charged the bare ``x_left - x_right`` (a pair 850 apart in
        x and 797 in y paid 650 for contact that does not exist). And when the
        two envelopes share no ink height at all the metric returns ``None`` and
        the caller takes its bounding-box fallback -- see
        ``TestFloorsScalesAndFallback::test_the_fallback_charges_both_discs_when_the_boxes_miss``.
        """
        x_left, x_right = 100.0, 900.0
        left = _left(_band(x_left, 900.0, 1000.0))
        right = _right(_band(x_right, 0.0, 1000.0))
        # The two share heights, so the disc term is the full D = G + tool and
        # the penetration is (x_left - x_right) = -800 of overlap past nothing:
        # 800 units of AIR against a 200-unit target, i.e. -722.5. A negative
        # penetration is a recede, and the kernel floors its return at
        # max(scaled, advance_floor, pair_floor) -- all zero under _call's
        # defaults -- so it returns exactly 0.0. (The recede itself lands in the
        # caller's advance_used, pinned at render level in
        # tests/test_plt_font_renderer.py.)
        assert _call(left, right, window_fraction=1.0) == pytest.approx(0.0, abs=1e-12)
        # The same guard, visible as a number: a left silhouette sampled at only
        # two stations (y = 0 and y = 1000) faces a full-height right silhouette
        # with a poke to x = 50 at y = 480..520. No left sample lies within D of
        # that poke, so those heights charge NOTHING -- the pre-fix kernel kept
        # the window's first candidate above ``y - D``, where
        # ``sqrt(max(0.0, D^2 - dy^2))`` is 0.0, and charged the bare horizontal
        # gap (900 - 50) - 200 = 650 for a contact that does not exist. What is
        # left is the one contact inside the reach, the two silhouettes' shared
        # top (x = 900 against x = 950 at equal height):
        # penetration = (900 - 950) + tool.
        sparse_left = _left([(900.0, 0.0), (900.0, 1000.0)])
        poked_right = _right(_edge(950.0, 50.0, 480.0, 520.0, step=10.0))
        assert _call(sparse_left, poked_right, window_fraction=0.9) == pytest.approx(
            (900.0 - 950.0) + SHOP_TOOL, abs=1e-12
        )


class TestSamplingDomain:
    """A band is only sampled at heights where the glyph has ink there."""

    def test_a_degenerate_envelope_does_not_become_a_full_height_silhouette(self) -> None:
        """The hyphen stores every sample at one height; it must stay a bar.

        ``interpolate_envelope`` clamps outside the sampled range, so sampling
        the whole overlap range would invent a silhouette from x = -infinity to
        x = +infinity and charge an oblique pair as an equal-height one. The
        metric samples each curve at the heights it actually stores inside the
        support overlap, so a hyphen far below a top bar is measured at the
        hyphen's own height.
        """
        x_left, x_right, y_hyphen = 900.0, 50.0, 100.0
        left = _left(_edge(100.0, x_left, 900.0, 1000.0))
        right = _right(_bar(x_right, y_hyphen))
        # A bar's band step is 0.0, so its sampling grid collapses to the one
        # height it stores (and the range endpoints inside the overlap):
        assert envelope_band_step(_bar(x_right, y_hyphen)) == 0.0
        # The shared height is the hyphen's, so dy = 0 and the disc term is the
        # full D = G + tool: penetration = (100 - 50) + tool, charged as a
        # contact AT THE HYPHEN. The full-height wall's own top (x = 900) is
        # 800 units above in y, past the reach D = 277.5, so it is never swept
        # and contributes nothing.
        assert _call(left, right, window_fraction=1.0) == pytest.approx(
            (100.0 - x_right) + SHOP_TOOL, abs=1e-9
        )
        # ... and it is NOT the charge the phantom silhouette gave: sampling the
        # wall at the hyphen's height (dy = 0 at x = 900) would add the full disc
        # on top of the 850 horizontal overlap, which is strictly more.
        phantom_full_height = (x_left - x_right) + SHOP_TOOL
        assert _call(left, right, window_fraction=1.0) < phantom_full_height

    def test_a_degenerate_envelope_still_kerns_at_its_own_height(self) -> None:
        """Two bars at one shared height behave like a vertical contact."""
        left = _left(_bar(900.0, 333.7))
        right = _right(_bar(50.0, 333.7))
        # A bar's band step is 0.0, so its sampling domain collapses to the one
        # stored height (half-band pad 0) on both sides: dy = 0, the disc term is
        # the full D = G + tool, and penetration = (900 - 50) + tool -- the
        # vertical-contact charge, identical under both metrics.
        assert _call(left, right) == pytest.approx(900.0 - 50.0 + SHOP_TOOL, abs=1e-9)


class TestWindowSemantics:
    """The knob keeps its documented shape; it can no longer blind the kernel."""

    def test_the_window_is_floored_at_the_target_distance(self) -> None:
        """A disc of radius D sweeps +/- D in y, so a narrower look is incoherent."""
        left = _left(_edge(100.0, 900.0, 600.0, 700.0))
        right = _right(_edge(950.0, 50.0, 500.0, 550.0))
        at_zero = _call(left, right, window_fraction=0.0)
        at_full = _call(left, right, window_fraction=1.0)
        assert at_zero == pytest.approx(at_full, rel=1e-12)
        assert at_zero > 0.0  # the constraint is found even with window 0.0

    def test_a_wider_window_never_narrows_the_advance(self) -> None:
        """Monotone, exactly as the rectilinear kernel's test pins it.

        The sampling grid is the support overlap, which does not depend on the
        tool, so widening the look can only ADD contacts; and because the grid
        is tool-independent the same monotonicity holds as the engraved
        diameter grows (pinned at render level in
        ``tests/test_kerning_tool_radius.py::TestProductionMonotonicityByMetric``).
        """
        pairs = [
            (_slab(0.0, 500.0), _slab(0.0, 1000.0)),
            (_left(_edge(100.0, 900.0, 600.0, 700.0)), _right(_edge(950.0, 50.0, 500.0, 550.0))),
            (_left(_edge(100.0, 900.0, 0.0, 200.0)), _right(_edge(950.0, 50.0, 700.0, 1000.0))),
            (_left(_edge(100.0, 900.0, 300.0, 400.0)), _right(_edge(950.0, 50.0, 300.0, 360.0))),
        ]
        for left, right in pairs:
            advances = [_call(left, right, window_fraction=w) for w in (0.0, 0.25, 0.5, 0.75, 1.0)]
            assert advances == sorted(advances), (left.bounding_box, advances)

    def test_the_2d_metric_never_charges_more_than_the_flat_one(self) -> None:
        """The 2D metric is a relaxation of the rectilinear scan, never an addition."""
        pairs = [
            (_slab(0.0, 500.0), _slab(0.0, 1000.0)),
            (_left(_edge(100.0, 900.0, 600.0, 700.0)), _right(_edge(950.0, 50.0, 500.0, 550.0))),
            (_left(_edge(100.0, 900.0, 0.0, 400.0)), _right(_edge(950.0, 50.0, 0.0, 1000.0))),
            (_left(_edge(200.0, 700.0, 200.0, 800.0)), _right(_edge(800.0, 300.0, 100.0, 900.0))),
            (_left(_edge(100.0, 900.0, 300.0, 400.0)), _right(_edge(950.0, 50.0, 300.0, 360.0))),
            (_left(_edge(100.0, 900.0, 900.0, 1000.0)), _right(_bar(50.0, 100.0))),
        ]
        for left, right in pairs:
            for window in (0.0, 0.3, 0.6, 0.9):
                assert (
                    _call(left, right, window_fraction=window)
                    <= _call(left, right, metric=KERNING_METRIC_FLAT, window_fraction=window)
                    + 1e-12
                )


class TestFloorsScalesAndFallback:
    """Everything downstream of the metric is untouched by it."""

    def test_the_structural_pair_floor_still_wins(self) -> None:
        left = _left(_edge(100.0, 400.0, 600.0, 700.0))
        right = _right(_edge(950.0, 50.0, 500.0, 560.0))
        bare = _call(left, right, window_fraction=0.9)
        assert bare < 600.0
        assert _call(left, right, window_fraction=0.9, pair_floor=600.0) == pytest.approx(600.0)

    def test_the_minimum_glyph_width_floor_still_wins(self) -> None:
        left, right = _slab(0.0, 100.0), _slab(0.0, 1000.0)
        assert _call(left, right, min_width=700.0) == pytest.approx(700.0)

    def test_a_loose_oblique_pair_recedes(self) -> None:
        """The recede is scaled, then floored -- so it is invisible in the return.

        A gapped pair's penetration is negative; the kernel multiplies it by
        ``recession_scale`` and returns ``max(scaled, advance_floor, pair_floor)``.
        With ``_call``'s zero floors that return is ``0.0`` at EVERY recession
        scale: the recede is not observable at the kernel boundary, it is dialled
        where the renderer subtracts it from the cursor's ``advance_used``, which
        is what ``kerning_recession_scale`` tunes (pinned at render level in
        ``tests/test_plt_font_renderer.py``). What IS observable here is that the
        floors apply to the scaled recede: a non-zero advance floor replaces the
        clamped-to-zero recede outright.
        """
        left = _left(_band(450.0, 600.0, 700.0))
        right = _right(_band(1000.0, 560.0, 620.0))
        # The two bands share the station y = 600, so the disc term is the full
        # D and the penetration is the equal-height shortfall
        # (450 - 1000) + tool = -472.5 < 0: the pair recedes, and every scale
        # floors to the advance floor (0.0) / pair floor (0.0).
        for recession in (0.0, 0.5, 1.0, 2.0):
            assert _call(left, right, window_fraction=0.9, recession=recession) == pytest.approx(
                0.0
            )
        # The advance floor is min(left_width, min_glyph_width) = min(1000, 120),
        # and it is a floor on the scaled recede, so it wins at every scale too.
        for recession in (0.0, 0.5, 1.0, 2.0):
            assert _call(
                left, right, window_fraction=0.9, recession=recession, min_width=120.0
            ) == pytest.approx(120.0)

    def test_the_tool_allowance_is_structural_under_the_new_metric(self) -> None:
        """Penetration below one pair diameter is charged in full, scale or no scale.

        Under ``distance`` the quantity handed to the structural rule is
        ``pen = S - G``, which at equal heights equals the shipped flat
        penetration ``L - R + tool`` (``S = L + G + tool`` by construction,
        the disc radius ``D`` carrying the target and both radii). A
        sub-diameter ``pen`` is therefore charged whole at every
        ``penetration_scale``; above one diameter the excess is what scales.
        The oblique pair below gets its sub-diameter penetration from the
        hypotenuse: the pokes sit 250 units apart in y, so the disc reaches
        ``sqrt(D^2 - 250^2) = 146.07`` past the left poke, against a 100-unit
        overlap plus the 200-unit target.
        """
        left = _left(_edge(100.0, 400.0, 800.0, 1000.0))
        right = _right(_edge(800.0, 300.0, 500.0, 550.0))
        dy = 250.0  # left poke starts at y = 800, right poke ends at y = 550
        pen = 400.0 + math.sqrt(D * D - dy * dy) - 300.0 - G
        assert 0.0 < pen < SHOP_TOOL
        full = _call(left, right, window_fraction=0.9)
        assert full == pytest.approx(pen, rel=1e-9)
        for scale in (0.0, 0.5, 2.0):
            assert _call(left, right, window_fraction=0.9, scale=scale) == pytest.approx(
                pen, rel=1e-9
            )
        # Above one diameter the excess scales: dy = 0 gives
        # pen = L - R + tool = 177.5, so scaled = 100 * scale + 77.5.
        tight_left = _left(_band(400.0, 0.0, 1000.0))
        tight_right = _right(_band(300.0, 0.0, 1000.0))
        for scale, want in ((0.0, 77.5), (0.5, 127.5), (2.0, 277.5)):
            assert _call(
                tight_left, tight_right, window_fraction=1.0, scale=scale
            ) == pytest.approx(want, rel=1e-9)

    def test_the_fallback_charges_both_discs_when_the_boxes_miss(self) -> None:
        """No overlapping height: the fallback is geometry-agnostic, as shipped.

        The kernel's no-overlap fallback is gated on the *facing envelopes'*
        y ranges, not on the x bounding boxes, and its value is the left
        glyph's bounding-box width scaled by the fallback fraction plus the
        pair diameter (both discs: the silhouette comparison that would have
        measured the facing ink never happened). The same number must come out
        of both metrics.
        """
        left = _glyph((0.0, 0.0, 400.0, 400.0), _band(0.0, 0.0, 400.0), _band(400.0, 0.0, 400.0))
        right = _glyph(
            (600.0, 600.0, 1000.0, 1000.0),
            _band(600.0, 600.0, 1000.0),
            _band(1000.0, 600.0, 1000.0),
        )
        expected = max(400.0, 0.0) * 0.5 + SHOP_TOOL  # bbox width x fraction + pair diameter
        got = kerning_offset(
            left,
            right,
            0.0,
            0.0,
            1.0,
            1.0,
            0.5,
            tool_radius=SHOP_RADIUS,
            right_tool_radius=SHOP_RADIUS,
            pair_floor_design=0.0,
            metric=KERNING_METRIC_DISTANCE,
            target_gap_design=G,
        )
        assert got == pytest.approx(expected, abs=1e-9)
        flat = kerning_offset(
            left,
            right,
            0.0,
            0.0,
            1.0,
            1.0,
            0.5,
            tool_radius=SHOP_RADIUS,
            right_tool_radius=SHOP_RADIUS,
            pair_floor_design=0.0,
        )
        assert flat == pytest.approx(got, abs=1e-9)
        # The gate is the ENVELOPE support, not the bounding boxes: a full-height
        # glyph whose facing ink sits at y = 900..1000, opposite a bar at y = 100,
        # shares no ink height, so the metric returns None and the same fallback
        # applies (bounding-box width 1000 x 0.5 + tool). The rectilinear metric,
        # whose gate is still the boxes, measures that pair normally -- clamped to
        # a shared height, it charges (1000 - 50) + tool.
        wall = _left(_band(1000.0, 900.0, 1000.0))
        bar = _right(_bar(50.0, 100.0))
        assert _call(wall, bar, fallback=0.5) == pytest.approx(
            max(1000.0, 0.0) * 0.5 + SHOP_TOOL, abs=1e-9
        )
        assert _call(wall, bar, metric=KERNING_METRIC_FLAT) == pytest.approx(
            (1000.0 - 50.0) + SHOP_TOOL, abs=1e-9
        )


class TestDilationIsNotInTheWay:
    """The 2D metric reads the stored silhouette; the rectilinear grow does not apply."""

    def test_the_disc_metric_ignores_the_dilation_it_would_have_needed(self) -> None:
        """Dilating then sweeping a disc would charge the tool twice."""
        x_left, x_right = 900.0, 50.0
        plain = (_left(_band(x_left, 0.0, 1000.0)), _right(_band(x_right, 0.0, 1000.0)))
        grown = (
            _glyph(
                BOX,
                dilate_envelope(_band(0.0, 0.0, 1000.0), "left", SHOP_RADIUS),
                dilate_envelope(_band(x_left, 0.0, 1000.0), "right", SHOP_RADIUS),
            ),
            _glyph(
                BOX,
                dilate_envelope(_band(x_right, 0.0, 1000.0), "left", SHOP_RADIUS),
                dilate_envelope(_band(1000.0, 0.0, 1000.0), "right", SHOP_RADIUS),
            ),
        )
        # Equal heights, so the plain pair pays the equal-height charge
        # (x_left - x_right) + tool. The pre-dilated pair's facing silhouettes
        # sit at x_left + r and x_right - r -- a pair diameter further apart in
        # x -- and the disc rides on THOSE, so it pays that 2r a second time:
        # (x_left - x_right) + 2 * tool. Growing the outline the disc is swept
        # along is exactly the double charge the 2D metric removes.
        assert _call(*plain, window_fraction=0.9) == pytest.approx(
            (x_left - x_right) + SHOP_TOOL, abs=1e-9
        )
        assert _call(*grown, window_fraction=0.9) == pytest.approx(
            (x_left - x_right) + 2.0 * SHOP_TOOL, abs=1e-9
        )
        assert _call(*grown, window_fraction=0.9) - _call(*plain, window_fraction=0.9) == (
            pytest.approx(SHOP_TOOL, abs=1e-9)
        )
