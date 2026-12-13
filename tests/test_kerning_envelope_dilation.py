"""Unit tests for :func:`dilate_envelope` (tool-width-aware profile envelopes).

Pure geometry tests -- no catalog files, no rendering. The behaviour under test
is the silhouette grow used by tool-aware kerning: x outward by the tool radius,
y beyond the stored band extremes by ``radius + half the band step``, with the
result y-sorted and the input never mutated.
"""

from __future__ import annotations

import math
from typing import List, Tuple

import pytest

from plt_optimizer.generate.plt_font_renderer import (
    dilate_envelope,
    envelope_band_step,
    interpolate_envelope,
)

Point = Tuple[float, float]


def _grid(xs: List[float], low: float = 0.0, high: float = 1000.0) -> List[Point]:
    """Build an envelope from one x per band, bands evenly spaced low..high."""
    count = len(xs)
    if count == 1:
        return [(xs[0], low)]
    step = (high - low) / (count - 1)
    return [(xs[i], low + i * step) for i in range(count)]


class TestEnvelopeBandStep:
    """The band pitch recovered from a stored envelope's own geometry."""

    def test_exact_for_a_uniform_grid(self) -> None:
        """30 bands over 0..1000 step by 1000/29, exactly as extracted."""
        assert envelope_band_step(_grid([0.0] * 30)) == pytest.approx(1000.0 / 29.0)
        assert envelope_band_step(_grid([0.0] * 64)) == pytest.approx(1000.0 / 63.0)

    def test_degenerate_envelopes(self) -> None:
        """Empty, single-sample and flat envelopes have no pitch."""
        assert envelope_band_step([]) == 0.0
        assert envelope_band_step([(1.0, 5.0)]) == 0.0
        assert envelope_band_step([(1.0, 5.0), (2.0, 5.0), (3.0, 5.0)]) == 0.0

    def test_uses_the_height_span_not_the_order(self) -> None:
        """A shuffled envelope reports the same pitch (span / (n - 1))."""
        env = _grid([float(i) for i in range(10)])
        assert envelope_band_step(list(reversed(env))) == pytest.approx(envelope_band_step(env))


class TestDilateEnvelopeHorizontal:
    """The x term: every sample moves outward by the tool radius."""

    def test_zero_radius_is_the_stored_envelope(self) -> None:
        """radius 0 reproduces the input exactly (parity with today's kernel)."""
        env = _grid([1.0, 2.0, 3.0, 4.0])
        assert dilate_envelope(env, "right", 0.0) == tuple(env)
        assert dilate_envelope(env, "left", 0.0) == tuple(env)

    def test_negative_radius_is_the_stored_envelope(self) -> None:
        """A caller with no cutter knowledge passes radius 0-equivalents."""
        env = _grid([1.0, 2.0, 3.0])
        assert dilate_envelope(env, "right", -0.5) == tuple(env)

    def test_right_envelope_grows_toward_plus_x(self) -> None:
        """Each right-silhouette x moves out by exactly the radius."""
        env = _grid([10.0, 20.0, 30.0])
        dilated = dilate_envelope(env, "right", 2.5)
        core = [point for point in dilated if point[1] >= env[0][1] and point[1] <= env[-1][1]]
        assert core == pytest.approx([(12.5, 0.0), (22.5, 500.0), (32.5, 1000.0)])

    def test_left_envelope_grows_toward_minus_x(self) -> None:
        """Each left-silhouette x moves out (down) by exactly the radius."""
        env = _grid([10.0, 20.0, 30.0])
        dilated = dilate_envelope(env, "left", 2.5)
        core = [point for point in dilated if env[0][1] <= point[1] <= env[-1][1]]
        assert core == pytest.approx([(7.5, 0.0), (17.5, 500.0), (27.5, 1000.0)])

    def test_monotone_in_radius(self) -> None:
        """A bigger tool never produces a narrower silhouette."""
        env = _grid([100.0, 40.0, 100.0])
        small = dilate_envelope(env, "right", 10.0)
        large = dilate_envelope(env, "right", 30.0)
        assert max(x for x, _ in large) >= max(x for x, _ in small)
        assert min(x for x, _ in dilate_envelope(env, "left", 30.0)) <= min(
            x for x, _ in dilate_envelope(env, "left", 10.0)
        )


class TestDilateEnvelopeVertical:
    """The y term: the silhouette covers its bands plus the disc overhang."""

    def test_extent_grows_by_radius_plus_half_step(self) -> None:
        """The new extremes are exactly ``radius + step / 2`` beyond the old."""
        env = _grid([10.0] * 30)  # 30 bands over 0..1000
        step = 1000.0 / 29.0
        radius = 25.0
        dilated = dilate_envelope(env, "right", radius)
        ys = [y for _, y in dilated]
        assert min(ys) == pytest.approx(0.0 - (radius + step / 2.0))
        assert max(ys) == pytest.approx(1000.0 + (radius + step / 2.0))

    def test_corner_columns_carry_the_edge_band_x(self) -> None:
        """The grown extremes keep the x of the band they grow out of.

        The bottom/top columns stand for the swept extent of the *edge* band
        only, so they must not inherit a wider x from the glyph's widest band.
        """
        env = _grid([0.0, 900.0, 0.0])  # widest in the middle
        radius = 10.0
        dilated = dilate_envelope(env, "right", radius)
        ys = [y for _, y in dilated]
        bottom = min(dilated, key=lambda point: point[1])
        top = max(dilated, key=lambda point: point[1])
        assert bottom[1] < ys[1]
        assert top[1] > ys[-2]
        assert bottom[0] == pytest.approx(10.0)  # 0.0 + radius, not 900 + radius
        assert top[0] == pytest.approx(10.0)

    def test_flat_envelope_uses_the_radius_alone(self) -> None:
        """A degenerate glyph (one height) grows by the disc, no pitch term."""
        dilated = dilate_envelope([(5.0, 100.0), (6.0, 100.0)], "right", 3.0)
        ys = sorted({y for _, y in dilated})
        assert ys[0] == pytest.approx(97.0)
        assert ys[-1] == pytest.approx(103.0)

    def test_single_sample_glyph(self) -> None:
        """One stored sample dilates to x + r at y +/- r."""
        dilated = dilate_envelope([(4.0, 2.0)], "right", 1.0)
        assert sorted(dilated) == pytest.approx([(5.0, 1.0), (5.0, 2.0), (5.0, 3.0)])

    def test_empty_envelope(self) -> None:
        """A glyph-less character has no silhouette to grow."""
        assert dilate_envelope([], "right", 5.0) == ()
        assert dilate_envelope([], "left", 5.0) == ()


class TestDilateEnvelopeContract:
    """Ordering, purity and validation the kernel relies on."""

    def test_result_is_sorted_by_height(self) -> None:
        """The kernel's interpolation requires ascending y."""
        env: List[Point] = _grid([5.0, 9.0, 1.0, 7.0, 3.0])
        dilated = dilate_envelope(env, "right", 2.0)
        assert [y for _, y in dilated] == sorted(y for _, y in dilated)

    def test_insertion_order_independent(self) -> None:
        """Shuffling the input bands cannot change the silhouette."""
        env = _grid([5.0, 9.0, 1.0, 7.0, 3.0])
        forward = dilate_envelope(env, "right", 2.0)
        shuffled = dilate_envelope(list(reversed(env)), "right", 2.0)
        assert forward == shuffled

    def test_input_is_never_mutated(self) -> None:
        """Catalog-backed geometry is shared with relief, holes and export.

        A geometry transform that wrote through to the stored envelope would
        dilate the cached glyph in place -- kerning, relief regions, drill-hole
        placement and packing would then disagree about the same glyph.
        """
        env = _grid([5.0, 9.0, 1.0])
        snapshot = list(env)
        dilate_envelope(env, "right", 33.0)
        dilate_envelope(env, "left", 33.0)
        assert env == snapshot

    def test_invalid_side_rejected(self) -> None:
        """A typo cannot silently produce an undilated silhouette."""
        with pytest.raises(ValueError, match="side"):
            dilate_envelope([(0.0, 0.0)], "top", 1.0)

    def test_non_finite_values_do_not_silently_shift(self) -> None:
        """A NaN sample stays NaN (a NaN reach is never treated as a number)."""
        dilated = dilate_envelope([(float("nan"), 0.0), (10.0, 500.0)], "right", 1.0)
        xs = [x for x, _ in dilated]
        assert math.isnan(xs[0])
        assert 11.0 in xs

    def test_dilated_reaches_are_wider_than_stored(self) -> None:
        """Dilation is a superset: max right grows, min left shrinks."""
        env = _grid([100.0, 20.0, 100.0])
        assert max(x for x, _ in dilate_envelope(env, "right", 5.0)) > max(x for x, _ in env)
        assert min(x for x, _ in dilate_envelope(env, "left", 5.0)) < min(x for x, _ in env)

    def test_interpolation_at_the_new_extremes_carries_the_disc(self) -> None:
        """A perpendicular contact sees the tip plus the full tool radius.

        The miniature of the shipped bug: an ``L`` foot is one horizontal
        stroke, stored as a single bottom band. Its engraved extent is that
        band's x plus the disc, which is what the glyph above it must clear.
        """
        foot = [(768.0, 0.0), (0.0, 500.0), (0.0, 1000.0)]  # L right envelope
        radius = 38.75  # 0.0775 in cutter, design units
        dilated = dilate_envelope(foot, "right", radius)
        low_y = min(y for _, y in dilated)
        step = envelope_band_step(foot)
        at_toe = interpolate_envelope(dilated, low_y)
        assert at_toe == pytest.approx(768.0 + radius)
        # The silhouette now also covers the band slack below the stored grid.
        assert low_y == pytest.approx(0.0 - (radius + step / 2.0))
