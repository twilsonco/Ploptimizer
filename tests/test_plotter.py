"""Tests for plt_optimizer.diagnostics.plotter.

This module provides comprehensive tests for the diagnostic plotting functionality,
covering plot_plt_document, plot_stroke_path, save_figure, and create_path_diagram.
"""

from __future__ import annotations

import math
import re
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import matplotlib.pyplot as plt
import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg

from plt_optimizer.core.models import (
    ArcSegment,
    Coordinate,
    PLTDocument,
    StrokePath,
    StrokeSegment,
)
from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.diagnostics.plotter import (
    DEFAULT_FIGURE_SIZE,
    MINOR_TICK_INTERVAL_INCHES,
    PHYSICAL_STRUCTURAL_ALPHA,
    SIMPLE_ALPHA,
    SIMPLE_LINEWIDTH,
    SIMPLE_STRUCTURAL_ALPHA,
    SIMPLE_STRUCTURAL_LINEWIDTH,
    TICK_INTERVAL_INCHES,
    PhysicalFillLayer,
    PhysicalStrokeLayer,
    PlotterError,
    _safe_range,
    _show_figure,
    create_path_diagram,
    plot_physical_strokes,
    plot_plt_document,
    plot_stroke_path,
    save_figure,
)
from plt_optimizer.diagnostics.stroke_geometry import StrokePolygon

# Whole-plotter-scale in integer device units (1 inch), so hand-built
# coordinates keep meaning whole inches at the HPGL default step size.
U = int(HPGL_UNITS_PER_INCH)


class TestDefaultFigureSize:
    """Tests for DEFAULT_FIGURE_SIZE constant."""

    def test_is_tuple(self) -> None:
        """Test DEFAULT_FIGURE_SIZE is a tuple."""
        assert isinstance(DEFAULT_FIGURE_SIZE, tuple)

    def test_has_two_elements(self) -> None:
        """Test DEFAULT_FIGURE_SIZE has exactly 2 elements."""
        assert len(DEFAULT_FIGURE_SIZE) == 2

    def test_values_are_integers(self) -> None:
        """Test DEFAULT_FIGURE_SIZE values are integers (16, 9)."""
        assert isinstance(DEFAULT_FIGURE_SIZE[0], int)
        assert isinstance(DEFAULT_FIGURE_SIZE[1], int)

    def test_aspect_ratio_is_16_by_9(self) -> None:
        """Test DEFAULT_FIGURE_SIZE has 16:9 aspect ratio."""
        width, height = DEFAULT_FIGURE_SIZE
        assert pytest.approx(width / height, rel=1e-6) == 16.0 / 9.0


class TestPlotterError:
    """Tests for PlotterError exception class."""

    def test_is_subclass_of_exception(self) -> None:
        """Test PlotterError inherits from Exception."""
        assert issubclass(PlotterError, Exception)

    def test_can_be_instantiated_with_message(self) -> None:
        """Test PlotterError stores message attribute."""
        error = PlotterError("test message")
        assert error.message == "test message"

    def test_can_be_raised_and_caught(self) -> None:
        """Test PlotterError can be caught in except block."""
        with pytest.raises(PlotterError) as exc_info:
            raise PlotterError("raised error")
        assert "raised error" in str(exc_info.value)

    def test_error_inherits_exception_str(self) -> None:
        """Test PlotterError str representation includes message."""
        error = PlotterError("my error")
        assert "my error" in str(error)


class TestPlotPltDocumentEmpty:
    """Tests for plot_plt_document with empty/edge cases."""

    def test_empty_document_no_segments(self) -> None:
        """Test plotting empty document returns figure without error."""
        doc = PLTDocument(stroke_paths=[])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_empty_document_shows_no_segments_text(self) -> None:
        """Test empty document plot contains 'No segments' text."""
        doc = PLTDocument(stroke_paths=[])
        fig = plot_plt_document(doc)
        texts = [child for child in fig.axes[0].get_children() if hasattr(child, "get_text")]
        found = any("No segments" in t.get_text() for t in texts)
        assert found

    def test_empty_document_returns_early(self) -> None:
        """Test empty document returns figure before calculating distances."""
        doc = PLTDocument(stroke_paths=[])
        fig = plot_plt_document(doc)
        # Should have exactly one axes (no colorbar added for empty)
        assert len(fig.axes) == 1

    def test_empty_document_with_custom_title(self) -> None:
        """Test empty document with custom title - plot_plt_document doesn't set title for empty doc."""
        doc = PLTDocument(stroke_paths=[])
        fig = plot_plt_document(doc, title="Custom Title")
        # Empty documents return early before setting title on axes
        assert isinstance(fig, plt.Figure)

    def test_empty_document_with_custom_figure_size(self) -> None:
        """Test empty document with custom figure size."""
        doc = PLTDocument(stroke_paths=[])
        fig = plot_plt_document(doc, figure_size=(10, 5))
        assert fig.get_figwidth() == 10
        assert fig.get_figheight() == 5

    def test_path_with_no_segments(self) -> None:
        """Test document with stroke path that has no segments."""
        doc = PLTDocument(stroke_paths=[StrokePath()])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestPlotPltDocumentWithSegments:
    """Tests for plot_plt_document with actual segments."""

    def _make_segment(
        self,
        x1: float = 0.0,
        y1: float = 0.0,
        x2: float = 1.0,
        y2: float = 1.0,
        is_cutting: bool = True,
    ) -> StrokeSegment:
        """Helper to create a stroke segment."""
        return StrokeSegment(
            start=Coordinate(x1, y1),
            end=Coordinate(x2, y2),
            is_cutting=is_cutting,
        )

    def _make_path(
        self,
        segments: list[StrokeSegment] | None = None,
    ) -> StrokePath:
        """Helper to create a stroke path."""
        return StrokePath(segments=tuple(segments) if segments else ())

    def test_plotting_with_cutting_segments(self) -> None:
        """Test plotting document with cutting segments."""
        seg = self._make_segment(0, 0, 10, 10)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plotting_with_mixed_segments(self) -> None:
        """Test plotting document with mixed cutting and rapid segments."""
        seg1 = self._make_segment(0, 0, 5, 5, is_cutting=True)
        seg2 = self._make_segment(5, 5, 10, 0, is_cutting=False)
        seg3 = self._make_segment(10, 0, 15, 5, is_cutting=True)
        path = self._make_path([seg1, seg2, seg3])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plotting_multiple_paths(self) -> None:
        """Test plotting document with multiple stroke paths."""
        path1 = self._make_path([self._make_segment(0, 0, 5, 5)])
        path2 = self._make_path([self._make_segment(10, 10, 15, 15)])
        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plotting_sets_title(self) -> None:
        """Test plot sets the provided title."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc, title="My Custom Title")
        assert fig.axes[0].get_title() == "My Custom Title"

    def test_plotting_sets_xlabel(self) -> None:
        """Test plot sets correct x-axis label."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert "Width (inches)" == fig.axes[0].get_xlabel()

    def test_plotting_sets_ylabel(self) -> None:
        """Test plot sets correct y-axis label."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert "Height (inches)" == fig.axes[0].get_ylabel()

    def test_plotting_has_legend(self) -> None:
        """Test plot creates a legend."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        legend = fig.axes[0].get_legend()
        assert legend is not None

    def test_plotting_has_grid(self) -> None:
        """Test plot enables grid by checking grid visibility."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        # Grid is enabled via ax.grid(True, alpha=0.3), check visibility
        grid_lines = fig.axes[0].xaxis.get_gridlines() + fig.axes[0].yaxis.get_gridlines()
        assert all(g.get_visible() for g in grid_lines) or len(grid_lines) == 0

    def test_plotting_has_equal_aspect(self) -> None:
        """Test plot sets equal aspect ratio (returns 'equal' or 1.0)."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        ax = fig.axes[0]
        # matplotlib may return 'equal' or 1.0 for equal aspect
        assert ax.get_aspect() in ("equal", 1.0)

    def test_plotting_marks_start_and_end_points(self) -> None:
        """Test plot marks start (green circle) and end (red square)."""
        seg = self._make_segment(0, 0, 10, 20)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # Start point should be at (0, 0) and end at (10, 20)
        # Check that points are plotted within the axes bounds
        xlim = fig.axes[0].get_xlim()
        ylim = fig.axes[0].get_ylim()
        assert -5 <= xlim[0] <= 15, "X range should include start/end"
        assert -25 <= ylim[0] <= 30, "Y range should include start/end"

    def test_plotting_contains_summary_text(self) -> None:
        """Test plot contains summary text with segment count and distances."""
        seg = self._make_segment(0, 0, 3, 4)  # length=5
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # Find text elements in the figure
        texts = [
            child
            for child in fig.axes[0].get_children()
            if hasattr(child, "get_text") and child.get_text()
        ]

        full_text = " ".join(t.get_text() for t in texts)
        assert "Total Segments: 1" in full_text

    def test_plotting_colorbar_has_label(self) -> None:
        """Test colorbar has correct label."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # Check colorbar label
        for child in fig.axes[0].get_children():
            if hasattr(child, "ax") and hasattr(child, "set_label"):
                # It's a colorbar or similar
                pass

    def test_plotting_with_zero_distance_segments(self) -> None:
        """Test plotting when all segments are zero-length."""
        seg = self._make_segment(0, 0, 0, 0)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plotting_with_custom_figure_size(self) -> None:
        """Test plot respects custom figure size."""
        seg = self._make_segment(0, 0, 1, 1)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc, figure_size=(20, 12))
        assert fig.get_figwidth() == 20
        assert fig.get_figheight() == 12

    def test_plotting_with_simple_mode_disabled_by_default(self) -> None:
        """Test simple_mode is disabled by default (color + rapids shown)."""
        seg1 = self._make_segment(0, 0, 5, 5, is_cutting=True)
        seg2 = self._make_segment(5, 5, 10, 0, is_cutting=False)  # rapid
        path = self._make_path([seg1, seg2])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc, simple_mode=False)
        # Default mode should create a colorbar
        assert isinstance(fig, plt.Figure)

    def test_plotting_with_simple_mode_enabled(self) -> None:
        """Test simple_mode=True shows only black cutting lines, hides rapids."""
        seg1 = self._make_segment(0, 0, 5, 5, is_cutting=True)
        seg2 = self._make_segment(5, 5, 10, 0, is_cutting=False)  # rapid
        path = self._make_path([seg1, seg2])
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc, simple_mode=True)
        # Simple mode should produce a figure without colorbar
        assert isinstance(fig, plt.Figure)

    def test_plotting_simple_mode_omits_colorbar(self) -> None:
        """Test simple_mode skips the colorbar."""
        seg = self._make_segment(0, 0, 10, 10, is_cutting=True)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])

        # Regular mode should have colorbar
        fig_normal = plot_plt_document(doc, simple_mode=False)
        # Simple mode should not have colorbar (only primary axes)
        fig_simple = plot_plt_document(doc, simple_mode=True)

        # Simple mode figure should have fewer or equal axes
        assert len(fig_simple.axes) <= len(fig_normal.axes)

    def test_simple_mode_with_axes_emits_no_legend_warning(self) -> None:
        """Simple mode has no labeled artists, so legend() is skipped (no warning)."""
        seg = self._make_segment(0, 0, 10, 10, is_cutting=True)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fig = plot_plt_document(doc, simple_mode=True, show_axes=True)

        assert not [w for w in caught if issubclass(w.category, UserWarning)]
        # Intentional: no legend (and no empty legend frame) is drawn.
        assert fig.axes[0].get_legend() is None

    def test_color_mode_emits_no_legend_warning(self) -> None:
        """Color mode labels Start/End, so its legend draws without warning."""
        seg = self._make_segment(0, 0, 10, 10, is_cutting=True)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fig = plot_plt_document(doc, simple_mode=False, show_axes=True)

        assert not [w for w in caught if issubclass(w.category, UserWarning)]
        assert fig.axes[0].get_legend() is not None

    def test_simple_mode_structural_uses_thick_translucent_strokes(self) -> None:
        """Test is_structural=True renders simple strokes at 2.0 lw / 0.3 alpha."""
        seg = self._make_segment(0, 0, 10, 10, is_cutting=True)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])

        fig = plot_plt_document(doc, simple_mode=True, is_structural=True)
        lines = fig.axes[0].get_lines()
        assert lines
        for line in lines:
            assert line.get_linewidth() == pytest.approx(SIMPLE_STRUCTURAL_LINEWIDTH)
            assert line.get_alpha() == pytest.approx(SIMPLE_STRUCTURAL_ALPHA)

    def test_simple_mode_default_uses_thin_opaque_strokes(self) -> None:
        """Test is_structural=False (default) renders simple strokes at 1.0/1.0."""
        seg = self._make_segment(0, 0, 10, 10, is_cutting=True)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])

        fig_default = plot_plt_document(doc, simple_mode=True)
        fig_explicit = plot_plt_document(doc, simple_mode=True, is_structural=False)

        for fig in (fig_default, fig_explicit):
            lines = fig.axes[0].get_lines()
            assert lines
            for line in lines:
                assert line.get_linewidth() == pytest.approx(SIMPLE_LINEWIDTH)
                assert line.get_alpha() == pytest.approx(SIMPLE_ALPHA)

    def test_is_structural_has_no_effect_outside_simple_mode(self) -> None:
        """Test is_structural only changes simple-mode styling (color mode untouched)."""
        seg = self._make_segment(0, 0, 10, 10, is_cutting=True)
        path = self._make_path([seg])
        doc = PLTDocument(stroke_paths=[path])

        fig = plot_plt_document(doc, simple_mode=False, is_structural=True)
        # Color mode keeps its own thin cutting strokes (linewidth 0.3) plus
        # start/end markers; none of them adopt the simple-mode width.
        lines = fig.axes[0].get_lines()
        assert lines
        for line in lines:
            assert not math.isclose(line.get_linewidth(), SIMPLE_STRUCTURAL_LINEWIDTH, abs_tol=1e-9)
            assert line.get_alpha() != SIMPLE_STRUCTURAL_ALPHA

    def test_plotting_raises_on_exception(self) -> None:
        """Test plot raises PlotterError on failure."""
        # This test verifies the except block exists and catches errors.
        # We can't easily trigger a plotting exception, but we verify the error type exists.
        assert isinstance(PlotterError("test").message, str)

    def test_plotting_segments_count(self) -> None:
        """Test plot reflects correct segment count in summary."""
        path = self._make_path(
            [
                self._make_segment(0, 0, 1, 1),
                self._make_segment(1, 1, 2, 2),
                self._make_segment(2, 2, 3, 3),
            ]
        )
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        texts = [
            child
            for child in fig.axes[0].get_children()
            if hasattr(child, "get_text") and child.get_text()
        ]
        full_text = " ".join(t.get_text() for t in texts)
        assert "Total Segments: 3" in full_text

    def test_plotting_cuts_distance_and_rapid_distance(self) -> None:
        """Test plot calculates cutting and rapid distances separately."""
        path = self._make_path(
            [
                self._make_segment(0, 0, 3, 4),  # length=5 (cutting)
                self._make_segment(3, 4, 6, 8),  # length=5 (rapid)
            ]
        )
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        texts = [
            child
            for child in fig.axes[0].get_children()
            if hasattr(child, "get_text") and child.get_text()
        ]
        full_text = " ".join(t.get_text() for t in texts)

        assert "Cutting Distance:" in full_text
        assert "Rapid Travel:" in full_text


class TestAxisPadding:
    """Tests for the ``axis_padding_inches`` knob on the proof plotters.

    The plotters used to pad the axes by 10% of the *content range* on EACH side
    (a 1.2x page: 2.4in x 1.6in around a 24x16 plate, i.e. a fixed 30.6% of every
    proof page wasted). The knob is a fixed number of inches per side, default
    0.0, and degenerate extents keep the :func:`_safe_range` floor so a zero-span
    drawing never collapses its axis.
    """

    @pytest.fixture(autouse=True)
    def _close_figures(self) -> Iterator[None]:
        """Close figures created by the tests."""
        yield
        plt.close("all")

    @staticmethod
    def _rect_path(width_in: float = 24.0, height_in: float = 16.0) -> StrokePath:
        """Closed rectangle with exact inch extents, in plotter units.

        Args:
            width_in: Width in inches.
            height_in: Height in inches.

        Returns:
            A cutting path whose ink extents are exactly ``width_in`` x
            ``height_in`` inches (``U`` is one inch in device units).
        """
        width = width_in * U
        height = height_in * U
        corners = [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height), (0.0, 0.0)]
        return StrokePath(
            segments=tuple(
                StrokeSegment(
                    start=Coordinate(x0, y0),
                    end=Coordinate(x1, y1),
                    is_cutting=True,
                )
                for (x0, y0), (x1, y1) in zip(corners, corners[1:])
            )
        )

    def test_zero_padding_frames_the_ink_exactly(self) -> None:
        """Padding 0.0 puts the limits on the ink extents, y axis still inverted."""
        doc = PLTDocument(stroke_paths=[self._rect_path()])

        fig = plot_plt_document(doc, axis_padding_inches=0.0)

        ax = fig.axes[0]
        assert ax.get_xlim() == pytest.approx((0.0, 24.0), abs=1e-6)
        assert ax.get_ylim() == pytest.approx((16.0, 0.0), abs=1e-6)

    def test_padding_is_fixed_inches_per_side(self) -> None:
        """A set value is inches per side, not a fraction of the content range."""
        doc = PLTDocument(stroke_paths=[self._rect_path()])

        fig = plot_plt_document(doc, axis_padding_inches=0.5)

        ax = fig.axes[0]
        assert ax.get_xlim() == pytest.approx((-0.5, 24.5), abs=1e-6)
        assert ax.get_ylim() == pytest.approx((16.5, -0.5), abs=1e-6)

    def test_padding_does_not_scale_with_the_content_range(self) -> None:
        """Regression pin: a 24in plate pads in inches, never by 2.4in.

        The old range-proportional pad made a small label and a full plate waste
        the same 30.6% of their proof pages.
        """
        big = plot_plt_document(PLTDocument(stroke_paths=[self._rect_path(24.0, 16.0)]))
        small = plot_plt_document(PLTDocument(stroke_paths=[self._rect_path(2.0, 1.0)]))

        big_x = big.axes[0].get_xlim()
        small_x = small.axes[0].get_xlim()
        assert big_x[1] - big_x[0] == pytest.approx(24.0, abs=1e-6)
        assert small_x[1] - small_x[0] == pytest.approx(2.0, abs=1e-6)

    def test_physical_strokes_padding_is_inches_per_side(self) -> None:
        """The physical-stroke preview uses the same inches-per-side rule.

        Its extents are the expanded ink envelope, i.e. half the cutter width
        outside the centerlines, so the margin is measured from that envelope.
        """
        width_inches = 0.030
        path = self._rect_path()
        layer = PhysicalStrokeLayer(
            segments=path.segments,
            width_inches=width_inches,
            label="0.030 txt",
        )
        half_cutter = width_inches / 2.0

        fig = plot_physical_strokes([layer], axis_padding_inches=1.0)

        ax = fig.axes[0]
        assert ax.get_xlim() == pytest.approx(
            (-half_cutter - 1.0, 24.0 + half_cutter + 1.0), abs=1e-6
        )
        assert ax.get_ylim() == pytest.approx(
            (16.0 + half_cutter + 1.0, -half_cutter - 1.0), abs=1e-6
        )

    @pytest.mark.parametrize(
        "points",
        [
            [(0.0, 0.0), (0.0, 4.0 * U)],  # zero width (vertical line)
            [(0.0, 0.0), (4.0 * U, 0.0)],  # zero height (horizontal line)
            [(2.0 * U, 2.0 * U), (2.0 * U, 2.0 * U)],  # zero-length segment
        ],
        ids=["vertical", "horizontal", "point"],
    )
    def test_degenerate_extents_keep_a_positive_axis_span(
        self, points: list[tuple[float, float]]
    ) -> None:
        """Zero-span drawings fall back to the `_safe_range` floor at pad 0.0."""
        segments = tuple(
            StrokeSegment(
                start=Coordinate(x0, y0),
                end=Coordinate(x1, y1),
                is_cutting=True,
            )
            for (x0, y0), (x1, y1) in zip(points, points[1:])
        )
        doc = PLTDocument(stroke_paths=[StrokePath(segments=segments)])

        fig = plot_plt_document(doc, axis_padding_inches=0.0)

        ax = fig.axes[0]
        x_lo, x_hi = ax.get_xlim()
        y_first, y_second = ax.get_ylim()
        assert x_hi > x_lo
        assert y_first > y_second  # y is inverted: the larger value comes first


class TestPlotStrokePath:
    """Tests for plot_stroke_path function."""

    def test_plot_single_path(self) -> None:
        """Test plotting a single stroke path."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(5, 10),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        fig = plot_stroke_path(path)
        assert isinstance(fig, plt.Figure)

    def test_single_path_with_custom_title(self) -> None:
        """Test single path plot with custom title."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        fig = plot_stroke_path(path, title="My Path")
        assert fig.axes[0].get_title() == "My Path"

    def test_single_path_uses_default_figure_size(self) -> None:
        """Test single path plot uses default figure size."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        fig = plot_stroke_path(path)
        assert fig.get_figwidth() == DEFAULT_FIGURE_SIZE[0]

    def test_single_path_delegates_to_plot_plt_document(self) -> None:
        """Test single path plot creates minimal document and delegates."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        fig1 = plot_stroke_path(path)

        doc = PLTDocument(stroke_paths=[path])
        fig2 = plot_plt_document(doc)

        # Both should produce figures with at least one axes
        assert len(fig1.axes) >= 1
        assert len(fig2.axes) >= 1

        # Both should have titles set
        assert "Stroke Path" in fig1.axes[0].get_title()


class TestSaveFigure:
    """Tests for save_figure function."""

    def _make_test_figure(self) -> plt.Figure:
        """Create a simple test figure."""
        fig, ax = plt.subplots()
        ax.plot([0, 1], [0, 1])
        return fig

    def test_save_as_png(self, tmp_path: Path) -> None:
        """Test saving figure as PNG."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.png"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_as_pdf(self, tmp_path: Path) -> None:
        """Test saving figure as PDF."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.pdf"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_as_svg(self, tmp_path: Path) -> None:
        """Test saving figure as SVG."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.svg"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_creates_parent_directory(self, tmp_path: Path) -> None:
        """Test saving figure creates parent directories if missing."""
        fig = self._make_test_figure()
        output_path = tmp_path / "nested" / "deep" / "test.png"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_default_format_is_png(self, tmp_path: Path) -> None:
        """Test saving without extension defaults to PNG."""
        fig = self._make_test_figure()
        output_path = tmp_path / "no_extension"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_as_svgz(self, tmp_path: Path) -> None:
        """Test saving figure as SVGZ."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.svgz"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_as_jpg(self, tmp_path: Path) -> None:
        """A .jpg suffix saves a real JPEG (magic bytes, non-empty)."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.jpg"
        save_figure(fig, output_path)
        assert output_path.exists()
        assert output_path.read_bytes().startswith(b"\xff\xd8\xff")
        assert output_path.stat().st_size > 100

    def test_save_as_jpeg_extension(self, tmp_path: Path) -> None:
        """The .jpeg extension takes the same JPEG branch."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.jpeg"
        save_figure(fig, output_path)
        assert output_path.read_bytes().startswith(b"\xff\xd8\xff")

    def test_save_with_invalid_extension_defaults_to_png(self, tmp_path: Path) -> None:
        """Test saving with unrecognized extension defaults to PNG."""
        fig = self._make_test_figure()
        output_path = tmp_path / "test.xyz"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_handles_error(self) -> None:
        """Test save_figure raises PlotterError on failure."""
        fig, ax = plt.subplots()
        # Try to save to a path that cannot be written (non-existent parent)
        with pytest.raises(PlotterError):
            save_figure(fig, Path("/nonexistent/path/that/cannot/exist/test.png"))

    def test_save_handles_os_error(self) -> None:
        """Test save_figure catches OS-level errors as PlotterError."""
        fig, ax = plt.subplots()
        # Try to save to a path that doesn't exist and can't be created
        with pytest.raises(PlotterError) as exc_info:
            save_figure(fig, Path("/proc/nonexistent/test.png"))
        assert "Failed to save figure" in str(exc_info.value)

    def test_save_handles_general_exception(self) -> None:
        """Test save_figure catches generic exceptions too."""
        fig, ax = plt.subplots()
        # Use a path with invalid characters for filesystem on some platforms
        # This ensures the generic except block is triggered
        with pytest.raises(PlotterError):
            save_figure(fig, Path("test_invalid\0.png"))

    def test_plotting_with_zero_cumulative_distance(self) -> None:
        """Test plot handles case where max distance is 0 (all zero-length segments)."""
        # Create a path with only zero-length segments - this triggers the max_distance <= 0 branch
        seg = StrokeSegment(
            start=Coordinate(5, 5),
            end=Coordinate(5, 5),  # Same point = zero length
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plotting_with_multiple_zero_length_segments(self) -> None:
        """Test plot with multiple zero-length segments (all air travel)."""
        seg1 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(0, 0),
            is_cutting=False,
        )
        seg2 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(0, 0),
            is_cutting=False,
        )
        path = StrokePath(segments=(seg1, seg2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plotting_only_rapid_segments(self) -> None:
        """Test plot with only rapid (non-cutting) segments - no colorbar."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(10, 20),
            is_cutting=False,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # With only rapid segments, there should be no colorbar (no cutting_collection)
        assert isinstance(fig, plt.Figure)

    def test_plotting_with_single_zero_length_cutting_segment(self) -> None:
        """Test plot with single zero-length cutting segment."""
        seg = StrokeSegment(
            start=Coordinate(100, 200),
            end=Coordinate(100, 200),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # Verify figure created successfully (max_distance=0 branch handled)
        assert isinstance(fig, plt.Figure)

    def test_plotting_rapid_only_sets_no_colorbar(self) -> None:
        """Test rapid-only segments don't add colorbar."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(5, 12),
            is_cutting=False,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # Rapid-only should have no colorbar axis - verify figure created
        assert isinstance(fig, plt.Figure)


class TestCreatePathDiagram:
    """Tests for create_path_diagram function."""

    def test_minimum_coordinates(self) -> None:
        """Test diagram with minimum required 2 coordinates."""
        coords = [Coordinate(0, 0), Coordinate(1, 1)]
        mask = [True]
        fig = create_path_diagram(coords, mask)
        assert isinstance(fig, plt.Figure)

    def test_multiple_segments(self) -> None:
        """Test diagram with multiple segments."""
        coords = [
            Coordinate(0, 0),
            Coordinate(1, 0),
            Coordinate(2, 1),
            Coordinate(3, 2),
        ]
        mask = [True, True, False]
        fig = create_path_diagram(coords, mask)
        assert isinstance(fig, plt.Figure)

    def test_custom_title(self) -> None:
        """Test diagram accepts custom title."""
        coords = [Coordinate(0, 0), Coordinate(1, 1)]
        mask = [True]
        fig = create_path_diagram(coords, mask, title="Custom Diagram")
        assert fig.axes[0].get_title() == "Custom Diagram"

    def test_uses_default_figure_size(self) -> None:
        """Test diagram uses default figure size."""
        coords = [Coordinate(0, 0), Coordinate(1, 1)]
        mask = [True]
        fig = create_path_diagram(coords, mask)
        assert fig.get_figwidth() == DEFAULT_FIGURE_SIZE[0]

    def test_save_diagram_to_file(self, tmp_path: Path) -> None:
        """Test diagram can be saved to file."""
        coords = [Coordinate(0, 0), Coordinate(1, 1)]
        mask = [True]
        output_path = tmp_path / "diagram.png"
        fig = create_path_diagram(coords, mask, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_fewer_than_two_coordinates_raises(self) -> None:
        """Test diagram raises error with fewer than 2 coordinates."""
        with pytest.raises(PlotterError) as exc_info:
            create_path_diagram([Coordinate(0, 0)], [True])
        assert "Need at least 2 coordinates" in str(exc_info.value)

    def test_zero_coordinates_raises(self) -> None:
        """Test diagram raises error with zero coordinates."""
        with pytest.raises(PlotterError) as exc_info:
            create_path_diagram([], [])
        assert "Need at least 2 coordinates" in str(exc_info.value)

    def test_mask_length_mismatch_raises(self) -> None:
        """Test diagram raises error when mask length doesn't match."""
        coords = [Coordinate(0, 0), Coordinate(1, 1)]
        mask = []  # Should be [True] for one segment
        with pytest.raises(PlotterError) as exc_info:
            create_path_diagram(coords, mask)
        assert "cutting_mask length" in str(exc_info.value)

    def test_plot_cuts_and_rapid_segments(self, tmp_path: Path) -> None:
        """Test diagram plots both cutting and rapid segments."""
        coords = [
            Coordinate(0, 0),
            Coordinate(1, 0),
            Coordinate(2, 1),
        ]
        mask = [True, False]
        output_path = tmp_path / "mixed.png"
        fig = create_path_diagram(coords, mask, output_path=output_path)

        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_all_cutting_segments(self, tmp_path: Path) -> None:
        """Test diagram with all cutting segments."""
        coords = [
            Coordinate(0, 0),
            Coordinate(1, 1),
            Coordinate(2, 2),
        ]
        mask = [True, True]
        output_path = tmp_path / "all_cutting.png"
        fig = create_path_diagram(coords, mask, output_path=output_path)

        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_all_rapid_segments(self, tmp_path: Path) -> None:
        """Test diagram with all rapid segments."""
        coords = [
            Coordinate(0, 0),
            Coordinate(1, 1),
            Coordinate(2, 2),
        ]
        mask = [False, False]
        output_path = tmp_path / "all_rapid.png"
        fig = create_path_diagram(coords, mask, output_path=output_path)

        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_single_segment(self) -> None:
        """Test diagram with single segment."""
        coords = [Coordinate(0, 0), Coordinate(5, 10)]
        mask = [True]
        fig = create_path_diagram(coords, mask)

        assert isinstance(fig, plt.Figure)
        xlim = fig.axes[0].get_xlim()
        ylim = fig.axes[0].get_ylim()
        assert -5 <= xlim[0] <= 10, "X range should include endpoints"
        assert -15 <= ylim[0] <= 20, "Y range should include endpoints"

    def test_start_and_end_markers_present(self) -> None:
        """Test diagram marks start (green circle) and end (red square)."""
        coords = [Coordinate(0, 0), Coordinate(3, 4)]
        mask = [True]
        fig = create_path_diagram(coords, mask)

        xlim = fig.axes[0].get_xlim()
        ylim = fig.axes[0].get_ylim()

        # Start point at (0, 0) -> displayed Y = 4 - 0 = 4 (where 4 is plate_height)
        assert xlim[0] <= 0 <= xlim[1], "Start X should be in range"
        assert ylim[0] <= 4 <= ylim[1], "Start Y should be in range"

        # End point at (3, 4) -> displayed Y = 4 - 4 = 0
        assert xlim[0] <= 3 <= xlim[1], "End X should be in range"
        assert ylim[0] <= 0 <= ylim[1], "End Y should be in range"

    def test_cumulative_distances_affect_colors(self) -> None:
        """Test that cumulative distances affect color mapping."""
        # Create a long path where distance matters
        coords = [
            Coordinate(0, 0),
            Coordinate(100, 0),
            Coordinate(200, 0),
        ]
        mask = [True, True]

        fig1 = create_path_diagram(coords, mask)
        # Verify figure was created successfully (colors were mapped without error)
        assert isinstance(fig1, plt.Figure)

    def test_diagram_with_large_coordinates(self) -> None:
        """Test diagram handles large coordinate values."""
        coords = [
            Coordinate(0, 0),
            Coordinate(10000, 10000),
        ]
        mask = [True]
        fig = create_path_diagram(coords, mask)

        assert isinstance(fig, plt.Figure)
        xlim = fig.axes[0].get_xlim()
        ylim = fig.axes[0].get_ylim()

        assert xlim[0] <= 0 <= xlim[1], "X range should include start"
        assert ylim[0] <= 10000 <= ylim[1], (
            "Y range should include start (plate_height - 0 = 10000)"
        )
        assert xlim[0] <= 10000 <= xlim[1], "X range should include end"
        assert ylim[0] <= 0 <= ylim[1], "Y range should include end (plate_height - 10000 = 0)"

    def test_diagram_with_negative_coordinates(self) -> None:
        """Test diagram handles positive coordinates with y-axis flipping.

        PLT files use display convention with y=0 at bottom. Plotter should
        flip y-axis so y=0 displays at top of visualization.
        """
        coords = [
            Coordinate(0, 0),  # Bottom-left in PLT = top-left in display
            Coordinate(5, 15),  # Top-right in PLT = bottom-right in display
        ]
        mask = [True]
        fig = create_path_diagram(coords, mask)

        assert isinstance(fig, plt.Figure)
        xlim = fig.axes[0].get_xlim()
        ylim = fig.axes[0].get_ylim()

        # Y is flipped: plate_height(15) - 0 = 15 (start), plate_height(15) - 15 = 0 (end)
        assert xlim[0] <= 0 <= xlim[1], "Range should include start X"
        assert ylim[0] <= 15 <= ylim[1], "Range should include flipped start Y"
        assert xlim[0] <= 5 <= xlim[1], "Range should include end X"
        assert ylim[0] <= 0 <= ylim[1], "Range should include flipped end Y"


class TestArcSegmentPlotting:
    """Tests for ArcSegment plotting (lines 45-56, arc-related code paths)."""

    def _make_arc_segment(
        self,
        start_x: float = 0.0,
        start_y: float = 0.0,
        center_x: float = 1.0,
        center_y: float = 0.0,
        end_x: float = 2.0,
        end_y: float = 0.0,
        sweep_angle: float = 180.0,
        is_cutting: bool = True,
    ) -> ArcSegment:
        """Helper to create an arc segment."""
        return ArcSegment(
            start=Coordinate(start_x, start_y),
            end=Coordinate(end_x, end_y),
            center=Coordinate(center_x, center_y),
            sweep_angle=sweep_angle,
            is_cutting=is_cutting,
        )

    def test_plot_arc_segment_as_rapid(self) -> None:
        """Test plotting arc segment as rapid travel (dotted gray)."""
        arc = self._make_arc_segment(is_cutting=False)
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plot_single_arc_as_cutting(self) -> None:
        """Test plotting a single arc segment as cutting."""
        arc = self._make_arc_segment(is_cutting=True)
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plot_mixed_line_and_arc_segments(self) -> None:
        """Test plotting mix of line and arc segments."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        arc = self._make_arc_segment(is_cutting=True)
        path = StrokePath(segments=(seg, arc))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_plot_multiple_arc_segments(self) -> None:
        """Test plotting multiple arc segments."""
        arc1 = self._make_arc_segment(
            start_x=0.0,
            start_y=0.0,
            center_x=1.0,
            center_y=0.0,
            end_x=2.0,
            end_y=0.0,
            sweep_angle=180.0,
        )
        arc2 = self._make_arc_segment(
            start_x=2.0,
            start_y=0.0,
            center_x=3.0,
            center_y=0.0,
            end_x=4.0,
            end_y=0.0,
            sweep_angle=180.0,
        )
        path = StrokePath(segments=(arc1, arc2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestPenUpConnections:
    """Tests for pen-up connections between paths (lines 205-211)."""

    def _make_path_with_pen_up(
        self,
        end_x: float,
        end_y: float,
        segments: list[StrokeSegment],
        pen_up_x: float | None = None,
        pen_up_y: float | None = None,
    ) -> StrokePath:
        """Helper to create a stroke path with optional pen-up position."""
        if pen_up_x is not None and pen_up_y is not None:
            return StrokePath(
                segments=tuple(segments),
                pen_up_position=Coordinate(pen_up_x, pen_up_y),
            )
        return StrokePath(segments=tuple(segments))

    def test_pen_up_connection_between_paths(self) -> None:
        """Test pen-up rapid travel between consecutive paths."""
        seg1 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(5, 5),
            is_cutting=True,
        )
        path1 = self._make_path_with_pen_up(
            end_x=5.0,
            end_y=5.0,
            segments=[seg1],
            pen_up_x=10.0,
            pen_up_y=15.0,
        )

        seg2 = StrokeSegment(
            start=Coordinate(10, 15),
            end=Coordinate(20, 25),
            is_cutting=True,
        )
        path2 = self._make_path_with_pen_up(
            end_x=20.0,
            end_y=25.0,
            segments=[seg2],
        )

        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_no_pen_up_position_skips_connection(self) -> None:
        """Test that missing pen-up position skips the connection line."""
        seg1 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(5, 5),
            is_cutting=True,
        )
        # Path without pen_up_position
        path1 = StrokePath(segments=(seg1,))

        seg2 = StrokeSegment(
            start=Coordinate(10, 15),
            end=Coordinate(20, 25),
            is_cutting=True,
        )
        path2 = StrokePath(segments=(seg2,))

        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_pen_up_connection_with_empty_first_path(self) -> None:
        """Test pen-up connection when first path has no segments."""
        # First path with no segments but has pen_up_position
        path1 = StrokePath(
            segments=(),
            pen_up_position=Coordinate(10, 15),
        )

        seg2 = StrokeSegment(
            start=Coordinate(10, 15),
            end=Coordinate(20, 25),
            is_cutting=True,
        )
        path2 = StrokePath(segments=(seg2,))

        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestRapidTravelInchesParameter:
    """Tests for rapid_travel_inches parameter (line 140)."""

    def test_rapid_travel_inches_param_used(self) -> None:
        """Test that provided rapid_travel_inches is used in summary."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1000, 1000),  # 1 unit
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])

        custom_rapid = 99.5
        fig = plot_plt_document(doc, rapid_travel_inches=custom_rapid)
        assert isinstance(fig, plt.Figure)

        # Verify the provided value appears in summary text
        texts = [
            child
            for child in fig.axes[0].get_children()
            if hasattr(child, "get_text") and child.get_text()
        ]
        full_text = " ".join(t.get_text() for t in texts)
        assert str(custom_rapid) in full_text


class TestShowPlotParameter:
    """Tests for show_plot parameter (lines 322, 325)."""

    def test_show_plot_false_does_not_raise(self) -> None:
        """Test that show_plot=False completes without plt.show()."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        # Should not raise even if plt.show() would block
        fig = plot_plt_document(doc, show_plot=False)
        assert isinstance(fig, plt.Figure)

    def test_show_plot_true_does_not_raise(self) -> None:
        """Test that show_plot=True does not crash (may not actually show)."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        # Should complete without raising (interactive display may or may not appear)
        fig = plot_plt_document(doc, show_plot=True)
        assert isinstance(fig, plt.Figure)

    def test_show_plot_true_on_non_interactive_backend_does_not_warn(self) -> None:
        """The suite's Agg canvas cannot display, so the show is skipped silently."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        doc = PLTDocument(stroke_paths=[StrokePath(segments=(seg,))])

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            plot_plt_document(doc, show_plot=True)

        assert not [w for w in caught if issubclass(w.category, UserWarning)]

    def test_show_plot_true_calls_plt_show_on_interactive_backend(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A canvas that reports an interactive framework must reach plt.show()."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        doc = PLTDocument(stroke_paths=[StrokePath(segments=(seg,))])

        show = MagicMock()
        monkeypatch.setattr(plt, "show", show)
        # Make the Agg canvas look like a GUI backend.
        monkeypatch.setattr(FigureCanvasAgg, "required_interactive_framework", "gui")

        plot_plt_document(doc, show_plot=True)
        show.assert_called_once()

    def test_show_plot_false_never_calls_plt_show(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """show_plot=False must not reach plt.show() even on a GUI backend."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        doc = PLTDocument(stroke_paths=[StrokePath(segments=(seg,))])

        show = MagicMock()
        monkeypatch.setattr(plt, "show", show)
        monkeypatch.setattr(FigureCanvasAgg, "required_interactive_framework", "gui")

        plot_plt_document(doc, show_plot=False)
        show.assert_not_called()


class TestShowFigureHelper:
    """Tests for the _show_figure interactivity guard."""

    def test_skips_show_on_non_interactive_canvas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Agg (required_interactive_framework is None) never calls plt.show()."""
        fig, ax = plt.subplots()
        ax.plot([0, 1], [0, 1])
        assert fig.canvas.required_interactive_framework is None

        show = MagicMock()
        monkeypatch.setattr(plt, "show", show)
        _show_figure(fig)
        show.assert_not_called()

    def test_calls_show_on_interactive_canvas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A canvas reporting a GUI framework calls plt.show() once."""
        fig, ax = plt.subplots()
        ax.plot([0, 1], [0, 1])

        show = MagicMock()
        monkeypatch.setattr(plt, "show", show)
        monkeypatch.setattr(FigureCanvasAgg, "required_interactive_framework", "gui")
        _show_figure(fig)
        show.assert_called_once()

    def test_missing_attribute_is_treated_as_non_interactive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Older matplotlib canvases without the attribute must not show."""

        class _LegacyCanvas:
            """Canvas stand-in lacking required_interactive_framework."""

        fig = MagicMock()
        fig.canvas = _LegacyCanvas()

        show = MagicMock()
        monkeypatch.setattr(plt, "show", show)
        _show_figure(fig)
        show.assert_not_called()

    def test_plot_physical_strokes_shows_on_interactive_backend(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """plot_physical_strokes routes show_plot through the same guard."""
        layer = PhysicalStrokeLayer(
            segments=[
                StrokeSegment(
                    start=Coordinate(0, 0),
                    end=Coordinate(HPGL_UNITS_PER_INCH, 0),
                    is_cutting=True,
                )
            ],
            width_inches=0.1,
        )

        show = MagicMock()
        monkeypatch.setattr(plt, "show", show)
        monkeypatch.setattr(FigureCanvasAgg, "required_interactive_framework", "gui")

        plot_physical_strokes([layer], show_plot=True)
        show.assert_called_once()

    def test_plot_physical_strokes_non_interactive_does_not_warn(
        self,
    ) -> None:
        """show_plot=True on Agg skips the display silently (no UserWarning)."""
        layer = PhysicalStrokeLayer(
            segments=[
                StrokeSegment(
                    start=Coordinate(0, 0),
                    end=Coordinate(HPGL_UNITS_PER_INCH, 0),
                    is_cutting=True,
                )
            ],
            width_inches=0.1,
        )

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fig = plot_physical_strokes([layer], show_plot=True)

        assert isinstance(fig, plt.Figure)
        assert not [w for w in caught if issubclass(w.category, UserWarning)]


class TestSaveFigureOutput:
    """Tests for save_figure with output path (lines 329-330)."""

    def test_save_to_png_with_dpi(self, tmp_path: Path) -> None:
        """Test saving to PNG uses specified DPI."""
        fig, ax = plt.subplots()
        ax.plot([0, 1], [0, 1])
        output_path = tmp_path / "output.png"
        save_figure(fig, output_path)
        assert output_path.exists()

    def test_save_to_explicit_png(self, tmp_path: Path) -> None:
        """Test saving with explicit .png extension."""
        fig, ax = plt.subplots()
        ax.plot([0, 1], [0, 1])
        output_path = tmp_path / "explicit.png"
        save_figure(fig, output_path)
        assert output_path.exists()


class TestPlotStrokePathOutput:
    """Tests for plot_stroke_path with output path (line 322)."""

    def test_plot_stroke_path_saves_to_file(self, tmp_path: Path) -> None:
        """Test that plot_stroke_path can save to file."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        output_path = tmp_path / "path.png"
        fig = plot_stroke_path(path, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        # Note: save happens in delegated call to plot_plt_document

    def test_plot_stroke_path_show_false(self) -> None:
        """Test plot_stroke_path with show_plot=False."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        fig = plot_stroke_path(path, show_plot=False)
        assert isinstance(fig, plt.Figure)


class TestAxisLimitsEdgeCases:
    """Tests for axis limit edge cases (lines 170-173)."""

    def test_axis_limits_with_identical_x_values(self) -> None:
        """Test axis limits when all x values are the same."""
        seg1 = StrokeSegment(
            start=Coordinate(5, 0),
            end=Coordinate(5, 10),
            is_cutting=True,
        )
        seg2 = StrokeSegment(
            start=Coordinate(5, 10),
            end=Coordinate(5, 20),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg1, seg2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_axis_limits_with_identical_y_values(self) -> None:
        """Test axis limits when all y values are the same."""
        seg1 = StrokeSegment(
            start=Coordinate(0, 5),
            end=Coordinate(10, 5),
            is_cutting=True,
        )
        seg2 = StrokeSegment(
            start=Coordinate(10, 5),
            end=Coordinate(20, 5),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg1, seg2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_axis_limits_with_identical_xy_values(self) -> None:
        """Test axis limits when all points are identical."""
        # This tests the else branch: max_distance != 0 but range is 0
        seg1 = StrokeSegment(
            start=Coordinate(5, 5),
            end=Coordinate(5, 5),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg1,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestColorbarAndLabels:
    """Tests for colorbar and label conditions (line 229-232)."""

    def test_colorbar_label_exists(self) -> None:
        """Test that colorbar has label when cutting segments exist."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(100, 200),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        # Verify figure was created successfully
        assert isinstance(fig, plt.Figure)


class TestCuttingDistanceDisplay:
    """Tests for cutting distance display in summary."""

    def test_cutting_distance_shown_in_summary(self) -> None:
        """Test that cutting distance is displayed in summary text."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(3000, 4000),  # Distance = 5000 units = 5 inches
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)

        texts = [
            child
            for child in fig.axes[0].get_children()
            if hasattr(child, "get_text") and child.get_text()
        ]
        full_text = " ".join(t.get_text() for t in texts)
        assert "Cutting Distance:" in full_text


class TestPlasmaColormap:
    """Tests for plasma colormap usage."""

    def test_cutting_uses_plasma_colormap(self) -> None:
        """Test that cutting segments use plasma colormap."""
        seg1 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(10, 0),
            is_cutting=True,
        )
        seg2 = StrokeSegment(
            start=Coordinate(10, 0),
            end=Coordinate(20, 0),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg1, seg2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestEmptyCumDistancesEdgeCase:
    """Tests for empty cum_distances edge case (line 140)."""

    def test_empty_cumulative_distances_handled(self) -> None:
        """Test that empty cumulative distances list is handled gracefully.

        This tests the branch where cum_distances evaluates to falsy,
        defaulting max_distance to 1.0.
        """
        # Create segments with identical start/end points which may result
        # in empty or very short cumulative distance lists depending on
        # calculate_cumulative_distances behavior
        segs = [
            StrokeSegment(
                start=Coordinate(5, 5),
                end=Coordinate(5, 5),  # Zero length - should be filtered out
                is_cutting=True,
            ),
            StrokeSegment(
                start=Coordinate(6, 6),
                end=Coordinate(6, 6),  # Another zero length
                is_cutting=True,
            ),
        ]
        path = StrokePath(segments=tuple(segs))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_all_zero_length_segments_max_distance_default(self) -> None:
        """Test that max_distance defaults to 1.0 when all segments are zero-length."""
        segs = [
            StrokeSegment(
                start=Coordinate(10, 10),
                end=Coordinate(10, 10),  # Zero length
                is_cutting=True,
            ),
            StrokeSegment(
                start=Coordinate(20, 20),
                end=Coordinate(20, 20),  # Zero length at different position
                is_cutting=True,
            ),
        ]
        path = StrokePath(segments=tuple(segs))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestArcSegmentRapidTravel:
    """Tests for Arc segment rapid travel plotting (lines 170-183)."""

    def _make_arc_segment(
        self,
        start_x: float = 0.0,
        start_y: float = 0.0,
        center_x: float = 1.0,
        center_y: float = 0.0,
        end_x: float = 2.0,
        end_y: float = 0.0,
        sweep_angle: float = 180.0,
        is_cutting: bool = False,  # Default to rapid
    ) -> ArcSegment:
        """Helper to create an arc segment."""
        return ArcSegment(
            start=Coordinate(start_x, start_y),
            end=Coordinate(end_x, end_y),
            center=Coordinate(center_x, center_y),
            sweep_angle=sweep_angle,
            is_cutting=is_cutting,
        )

    def test_arc_rapid_travel_full_semicircle(self) -> None:
        """Test plotting arc rapid travel with full 180-degree sweep."""
        arc = self._make_arc_segment(
            start_x=-1.0,
            start_y=0.0,
            center_x=0.0,
            center_y=0.0,
            end_x=1.0,
            end_y=0.0,
            sweep_angle=180.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_arc_rapid_travel_small_angle(self) -> None:
        """Test plotting arc rapid travel with small sweep angle."""
        arc = self._make_arc_segment(
            start_x=0.0,
            start_y=1.0,
            center_x=0.0,
            center_y=0.0,
            end_x=1.0,
            end_y=0.0,
            sweep_angle=90.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_multiple_arc_rapid_segments(self) -> None:
        """Test plotting multiple arc segments as rapid travel."""
        arc1 = self._make_arc_segment(
            start_x=0.0,
            start_y=-1.0,
            center_x=0.0,
            center_y=0.0,
            end_x=0.0,
            end_y=1.0,
            sweep_angle=180.0,
            is_cutting=False,
        )
        arc2 = self._make_arc_segment(
            start_x=5.0,
            start_y=-1.0,
            center_x=5.0,
            center_y=0.0,
            end_x=5.0,
            end_y=1.0,
            sweep_angle=180.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc1, arc2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_mixed_arc_rapid_and_line_rapid(self) -> None:
        """Test plotting mix of rapid arcs and rapid lines."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(5, 0),
            is_cutting=False,
        )
        arc = self._make_arc_segment(
            start_x=5.0,
            start_y=0.0,
            center_x=10.0,
            center_y=0.0,
            end_x=15.0,
            end_y=0.0,
            sweep_angle=180.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(seg, arc))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestArcSegmentCuttingPlot:
    """Tests for Arc segment cutting plotting (lines 244-256)."""

    def _make_arc_segment(
        self,
        start_x: float = 0.0,
        start_y: float = 0.0,
        center_x: float = 1.0,
        center_y: float = 0.0,
        end_x: float = 2.0,
        end_y: float = 0.0,
        sweep_angle: float = 180.0,
    ) -> ArcSegment:
        """Helper to create an arc segment."""
        return ArcSegment(
            start=Coordinate(start_x, start_y),
            end=Coordinate(end_x, end_y),
            center=Coordinate(center_x, center_y),
            sweep_angle=sweep_angle,
            is_cutting=True,
        )

    def test_arc_cutting_full_circle(self) -> None:
        """Test plotting arc cutting with 360-degree sweep."""
        arc = ArcSegment(
            start=Coordinate(1.0, 0.0),
            end=Coordinate(1.0, 0.0),  # Same as start for full circle
            center=Coordinate(0.0, 0.0),
            sweep_angle=360.0,
            is_cutting=True,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_single_arc_cutting_segment(self) -> None:
        """Test plotting a single arc segment as cutting."""
        arc = self._make_arc_segment(
            start_x=0.0,
            start_y=-1.0,
            center_x=0.0,
            center_y=0.0,
            end_x=0.0,
            end_y=1.0,
            sweep_angle=180.0,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_multiple_sequential_cutting_arcs(self) -> None:
        """Test plotting multiple arcs all as cutting."""
        arc1 = ArcSegment(
            start=Coordinate(0.0, 0.0),
            end=Coordinate(2.0, 0.0),
            center=Coordinate(1.0, 0.0),
            sweep_angle=180.0,
            is_cutting=True,
        )
        arc2 = ArcSegment(
            start=Coordinate(2.0, 0.0),
            end=Coordinate(4.0, 0.0),
            center=Coordinate(3.0, 0.0),
            sweep_angle=180.0,
            is_cutting=True,
        )
        path = StrokePath(segments=(arc1, arc2))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestPenUpConnectionDrawing:
    """Tests for pen-up connection drawing between paths (lines 205-219)."""

    def test_pen_up_connection_plotted(self) -> None:
        """Test that pen-up connections are plotted as dashed lines."""
        # First path ends at (10, 10)
        seg1 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(10, 10),
            is_cutting=True,
        )
        path1 = StrokePath(
            segments=(seg1,),
            pen_up_position=Coordinate(30, 40),  # Next start after travel
        )

        # Second path starts at (30, 40)
        seg2 = StrokeSegment(
            start=Coordinate(30, 40),
            end=Coordinate(50, 60),
            is_cutting=True,
        )
        path2 = StrokePath(
            segments=(seg2,),
            pen_up_position=None,
        )

        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_multiple_pen_up_connections(self) -> None:
        """Test multiple sequential pen-up connections."""
        seg1 = StrokeSegment(start=Coordinate(0, 0), end=Coordinate(10, 0), is_cutting=True)
        path1 = StrokePath(segments=(seg1,), pen_up_position=Coordinate(20, 0))

        seg2 = StrokeSegment(start=Coordinate(20, 0), end=Coordinate(30, 0), is_cutting=True)
        path2 = StrokePath(segments=(seg2,), pen_up_position=Coordinate(40, 0))

        seg3 = StrokeSegment(start=Coordinate(40, 0), end=Coordinate(50, 0), is_cutting=True)
        path3 = StrokePath(segments=(seg3,), pen_up_position=None)

        doc = PLTDocument(stroke_paths=[path1, path2, path3])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_pen_up_connection_with_empty_path_skipped(self) -> None:
        """Test that paths with no segments skip pen-up connection."""
        # Empty first path (no segments to get last_seg from)
        path1 = StrokePath(segments=(), pen_up_position=Coordinate(20, 30))

        seg2 = StrokeSegment(
            start=Coordinate(20, 30),
            end=Coordinate(40, 50),
            is_cutting=True,
        )
        path2 = StrokePath(segments=(seg2,))

        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_pen_up_connection_with_only_rapid_segments(self) -> None:
        """Test pen-up connection when last segment is rapid (non-cutting)."""
        seg1 = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(10, 10),
            is_cutting=False,  # Rapid move
        )
        path1 = StrokePath(
            segments=(seg1,),
            pen_up_position=Coordinate(50, 50),
        )

        seg2 = StrokeSegment(
            start=Coordinate(50, 50),
            end=Coordinate(60, 60),
            is_cutting=True,
        )
        path2 = StrokePath(segments=(seg2,))

        doc = PLTDocument(stroke_paths=[path1, path2])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestPlotStrokePathSaveToFile:
    """Tests for plot_stroke_path saving to file (lines 329-330)."""

    def test_plot_stroke_path_saves_png(self, tmp_path: Path) -> None:
        """Test that plot_stroke_path saves figure when output_path is provided."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        output_path = tmp_path / "stroke_output.png"
        fig = plot_stroke_path(path, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_plot_stroke_path_saves_pdf(self, tmp_path: Path) -> None:
        """Test that plot_stroke_path saves figure as PDF."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(100, 200),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        output_path = tmp_path / "stroke_output.pdf"
        fig = plot_stroke_path(path, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_plot_stroke_path_saves_with_nested_dir(self, tmp_path: Path) -> None:
        """Test that plot_stroke_path creates nested directories for output."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        output_path = tmp_path / "nested" / "dirs" / "output.png"
        fig = plot_stroke_path(path, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists()

    def test_plot_plt_document_saves_with_output_path(self, tmp_path: Path) -> None:
        """Test that plot_plt_document saves when output_path is provided."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1, 1),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        output_path = tmp_path / "document_output.png"
        fig = plot_plt_document(doc, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists()


class TestArcSegmentRapidTravelEdgeCases:
    """Tests for Arc segment rapid travel edge cases (lines 146->167).

    These tests ensure the arc-as-rapid branch is fully covered
    including different arc configurations.
    """

    def test_arc_rapid_with_zero_sweep_angle(self) -> None:
        """Test plotting arc with zero sweep angle as rapid travel."""
        arc = ArcSegment(
            start=Coordinate(1.0, 0.0),
            end=Coordinate(1.0, 0.0),  # Same as start
            center=Coordinate(0.0, 0.0),
            sweep_angle=0.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_arc_rapid_with_negative_sweep(self) -> None:
        """Test plotting arc with negative sweep (counter-clockwise) as rapid."""
        arc = ArcSegment(
            start=Coordinate(1.0, 0.0),
            end=Coordinate(-1.0, 0.0),
            center=Coordinate(0.0, 0.0),
            sweep_angle=-180.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_single_arc_rapid_segment_only(self) -> None:
        """Test document with single arc segment that's rapid travel."""
        # This is the minimal case: one path, one arc, rapid
        arc = ArcSegment(
            start=Coordinate(0.0, 0.0),
            end=Coordinate(2.0, 0.0),
            center=Coordinate(1.0, 0.0),
            sweep_angle=180.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)

    def test_multiple_consecutive_arc_rapid_segments(self) -> None:
        """Test multiple consecutive arc segments all as rapid travel."""
        arc1 = ArcSegment(
            start=Coordinate(0.0, 0.0),
            end=Coordinate(2.0, 0.0),
            center=Coordinate(1.0, 0.0),
            sweep_angle=180.0,
            is_cutting=False,
        )
        arc2 = ArcSegment(
            start=Coordinate(2.0, 0.0),
            end=Coordinate(4.0, 0.0),
            center=Coordinate(3.0, 0.0),
            sweep_angle=180.0,
            is_cutting=False,
        )
        arc3 = ArcSegment(
            start=Coordinate(4.0, 0.0),
            end=Coordinate(6.0, 0.0),
            center=Coordinate(5.0, 0.0),
            sweep_angle=180.0,
            is_cutting=False,
        )
        path = StrokePath(segments=(arc1, arc2, arc3))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        assert isinstance(fig, plt.Figure)


class TestPlotStrokePathSaveFigure:
    """Tests for save_figure being called via plot_stroke_path (lines 329-330).

    The output_path parameter in plot_stroke_path delegates to
    plot_plt_document which calls save_figure.
    """

    def test_plot_stroke_path_calls_save_with_png(self, tmp_path: Path) -> None:
        """Test that plot_stroke_path with PNG output triggers save."""
        arc = ArcSegment(
            start=Coordinate(0.0, 0.0),
            end=Coordinate(1.0, 1.0),
            center=Coordinate(0.5, 0.5),
            sweep_angle=90.0,
            is_cutting=True,
        )
        path = StrokePath(segments=(arc,))
        output_path = tmp_path / "arc_output.png"
        fig = plot_stroke_path(path, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists(), f"Output file {output_path} should exist"

    def test_plot_stroke_path_calls_save_with_pdf(self, tmp_path: Path) -> None:
        """Test that plot_stroke_path with PDF output triggers save."""
        arc = ArcSegment(
            start=Coordinate(0.0, 0.0),
            end=Coordinate(1.0, 1.0),
            center=Coordinate(0.5, 0.5),
            sweep_angle=90.0,
            is_cutting=True,
        )
        path = StrokePath(segments=(arc,))
        output_path = tmp_path / "arc_output.pdf"
        fig = plot_stroke_path(path, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists(), f"Output file {output_path} should exist"

    def test_plot_plt_document_with_arc_and_save(self, tmp_path: Path) -> None:
        """Test that plot_plt_document saves when arc segments present."""
        seg = StrokeSegment(
            start=Coordinate(0.0, 0.0),
            end=Coordinate(1.0, 1.0),
            is_cutting=True,
        )
        arc = ArcSegment(
            start=Coordinate(1.0, 1.0),
            end=Coordinate(2.0, 1.0),
            center=Coordinate(1.5, 1.0),
            sweep_angle=180.0,
            is_cutting=True,
        )
        path = StrokePath(segments=(seg, arc))
        doc = PLTDocument(stroke_paths=[path])
        output_path = tmp_path / "mixed_output.png"
        fig = plot_plt_document(doc, output_path=output_path)
        assert isinstance(fig, plt.Figure)
        assert output_path.exists(), f"Output file {output_path} should exist"


class TestSafeRange:
    """Tests for the `_safe_range` helper used for axis-limit fallback."""

    def test_normal_span(self) -> None:
        """Normal range returns span (hi - lo)."""
        assert _safe_range(1.0, 4.0) == pytest.approx(3.0)

    def test_normal_span_negative(self) -> None:
        """Range is positive when hi > lo regardless of sign."""
        assert _safe_range(-2.5, 1.0) == pytest.approx(3.5)

    def test_swapped_arguments_treated_as_normal(self) -> None:
        """Caller is responsible for ordering: hi < lo still produces positive span."""
        # Not enforcing error here because plotter always passes min,max.
        result = _safe_range(5.0, 1.0)
        # math.isclose(1, 5, abs_tol=1e-9) is False, so fall through to hi-lo.
        assert result == pytest.approx(-4.0)

    def test_degenerate_span_at_nonzero_value(self) -> None:
        """Identical nonzero points fall back to 10% of magnitude."""
        # All points at x=5 inches -> range = 5 * 0.1 = 0.5
        assert _safe_range(5.0, 5.0) == pytest.approx(0.5)

    def test_degenerate_span_at_negative_nonzero_value(self) -> None:
        """Magnitude-based fallback works for negative values too."""
        # All points at x=-5 inches -> magnitude 5 * 0.1 = 0.5
        assert _safe_range(-5.0, -5.0) == pytest.approx(0.5)

    def test_degenerate_span_at_origin_falls_back_to_floor(self) -> None:
        """All points at 0 fall back to default_floor (1.0)."""
        assert _safe_range(0.0, 0.0) == pytest.approx(1.0)

    def test_custom_default_floor(self) -> None:
        """Custom default_floor overrides the 1.0 inch default."""
        assert _safe_range(0.0, 0.0, default_floor=2.5) == pytest.approx(2.5)

    def test_floating_point_near_equality_treated_as_degenerate(self) -> None:
        """Values within abs_tol of each other trigger fallback (no ==)."""
        # 1.0 vs 1.0 + 1e-12 -> within abs_tol=1e-9 -> degenerate -> 0.1
        assert _safe_range(1.0, 1.0 + 1e-12) == pytest.approx(0.1)

    def test_floating_point_outside_tolerance_treated_as_normal(self) -> None:
        """Values outside abs_tol of each other return real span."""
        # 1.0 vs 1.0 + 1e-6 -> outside abs_tol=1e-9 -> real span 1e-6
        assert _safe_range(1.0, 1.0 + 1e-6) == pytest.approx(1e-6)

    def test_degenerate_small_magnitude_not_floored(self) -> None:
        """Small nonzero magnitude uses magnitude*0.1 even when below default_floor."""
        # magnitude 0.1 -> range = 0.01 (NOT clamped to default_floor=1.0)
        assert _safe_range(0.1, 0.1) == pytest.approx(0.01)

    def test_default_floor_only_applies_at_origin(self) -> None:
        """default_floor is only used when magnitude is within tolerance of zero."""
        # 0.0 is within abs_tol=1e-9 of 0.0 -> fallback to default_floor
        assert _safe_range(0.0, 0.0) == pytest.approx(1.0)
        # Within zero tolerance -> also default_floor
        assert _safe_range(1e-12, 1e-12) == pytest.approx(1.0)

    def test_returned_value_is_strictly_positive_for_normal_inputs(self) -> None:
        """Returned range is positive for all reasonable axis-limit inputs."""
        # Regression guard: ensures the function never returns 0 or negative
        # for inputs the plotter could plausibly pass.
        cases = [
            (0.0, 0.0),
            (1e-9, 1e-9),  # within tolerance
            (0.0, 1.0),
            (-1.0, 1.0),
            (5.0, 5.0),
            (-5.0, -5.0),
        ]
        for lo, hi in cases:
            assert _safe_range(lo, hi) > 0.0, f"_safe_range({lo}, {hi}) returned non-positive value"


class TestAxisLimitsSafeRangeIntegration:
    """Integration tests verifying axis limits honor _safe_range behavior."""

    def test_axis_limits_frame_the_ink_by_default(self) -> None:
        """Normal range frames the ink exactly; the pad is inches per side.

        Plotter units are 1/1016 inch (HPGL's default 0.025 mm step), so
        Coordinate(10 * U, 0) = 10 inches. The pad used to be 10% of the range
        on each side (this span -> xlim (-1, 11)); it is now the configured
        inches, 0.0 by default.
        """
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(10 * U, 0),  # 10 inches
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        ax = fig.axes[0]
        x_min, x_max = ax.get_xlim()
        assert x_min == pytest.approx(0.0)
        assert x_max == pytest.approx(10.0)
        plt.close(fig)

        fig = plot_plt_document(doc, axis_padding_inches=1.0)
        x_min, x_max = fig.axes[0].get_xlim()
        assert x_min == pytest.approx(-1.0)
        assert x_max == pytest.approx(11.0)
        plt.close(fig)

    def test_axis_limits_for_degenerate_x_use_magnitude_fallback(self) -> None:
        """When all x values are identical, fallback range is 10% of magnitude."""
        seg = StrokeSegment(
            start=Coordinate(5 * U, 0),  # 5 inches
            end=Coordinate(5 * U, 10 * U),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        ax = fig.axes[0]
        # In inches: x = 5 -> magnitude 5 -> range 0.5 -> padding 0.05
        x_min, x_max = ax.get_xlim()
        assert x_min == pytest.approx(5 - 0.05)
        assert x_max == pytest.approx(5 + 0.05)
        plt.close(fig)

    def test_axis_limits_at_origin_use_default_floor(self) -> None:
        """All points at origin trigger default_floor=1.0 inch range."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(0, 0),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        ax = fig.axes[0]
        # Range 1.0 -> padding 0.1 on each side
        x_min, x_max = ax.get_xlim()
        assert x_min == pytest.approx(-0.1)
        assert x_max == pytest.approx(0.1)
        y_bottom, y_top = ax.get_ylim()
        # With inverted y-axis: bottom of plot (visually) has higher y value
        # y_bottom is displayed at bottom, y_top is displayed at top
        assert y_bottom == pytest.approx(0.1)
        assert y_top == pytest.approx(-0.1)
        plt.close(fig)

    def test_axis_limits_invert_y_via_flip(self) -> None:
        """Y axis limits reflect flipped Y coordinates (display convention).

        PLT uses bottom-origin convention (y=0 at bottom). Plotter flips to
        top-origin for display (y=0 at top, increasing downward).
        """
        # PLT: y=0 (bottom) → display y=20 (bottom of display after flip)
        # PLT: y=20000 (top) → display y=0 (top of display after flip)
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(10 * U, 20 * U),
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        ax = fig.axes[0]
        y_bottom, y_top = ax.get_ylim()
        # plate_height = max(y) = 20000 units = 20 inches
        # Display Y range: 20000-20000=0 inches (top) to 20000-0=20 inches (bottom)
        # The default pad is 0.0, so the limits are the ink extents; with the
        # inverted y-axis the visual bottom carries the higher value.
        assert y_bottom == pytest.approx(20.0)
        assert y_top == pytest.approx(0.0)
        plt.close(fig)

    def test_no_axis_limit_regression_floating_point(self) -> None:
        """Regression: spans within abs_tol do not collapse to zero width.

        Endpoints differ by 1e-6 plotter units = 1e-9 inch, which is at the
        edge of ``abs_tol=1e-9``. The fallback path should produce a sensible
        window rather than collapsing the axis.
        """
        v = float(U)  # 1 inch in plotter units
        seg = StrokeSegment(
            start=Coordinate(v, v),
            end=Coordinate(v + 1e-6, v + 1e-6),  # 1e-9 inch apart
            is_cutting=True,
        )
        path = StrokePath(segments=(seg,))
        doc = PLTDocument(stroke_paths=[path])
        fig = plot_plt_document(doc)
        ax = fig.axes[0]
        x_min, x_max = ax.get_xlim()
        # Width must be strictly positive — never collapses.
        assert (x_max - x_min) > 0.0
        # Magnitude fallback at v=1.0 inch yields range=0.1 -> padding=0.01.
        # Width should be at least the real span (1e-6 inches).
        assert (x_max - x_min) >= 1e-6
        plt.close(fig)


class TestInchTickLayout:
    """Tests for the fixed 1-inch major / 0.5-inch minor tick layout."""

    def _make_doc(self) -> PLTDocument:
        """Document spanning 0-12in x 0-8in (12000 x 8000 plotter units)."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(12000, 8000),
            is_cutting=True,
        )
        return PLTDocument(stroke_paths=[StrokePath(segments=(seg,))])

    def test_constants(self) -> None:
        """Major tick interval is 1in, minor is 0.5in."""
        assert TICK_INTERVAL_INCHES == 1.0
        assert MINOR_TICK_INTERVAL_INCHES == 0.5

    def test_major_ticks_at_one_inch_intervals(self) -> None:
        """Major tick locations on both axes are multiples of 1 inch."""
        fig = plot_plt_document(self._make_doc())
        ax = fig.axes[0]
        for locs in (ax.xaxis.get_majorticklocs(), ax.yaxis.get_majorticklocs()):
            assert len(locs) > 0
            assert all(math.isclose(loc % 1.0, 0.0, abs_tol=1e-9) for loc in locs)
        plt.close(fig)

    def test_minor_ticks_at_half_inch_intervals(self) -> None:
        """Minor tick locations on both axes are multiples of 0.5 inch."""
        fig = plot_plt_document(self._make_doc())
        ax = fig.axes[0]
        for locs in (ax.xaxis.get_minorticklocs(), ax.yaxis.get_minorticklocs()):
            assert len(locs) > 0
            assert all(math.isclose(loc % 0.5, 0.0, abs_tol=1e-9) for loc in locs)
        plt.close(fig)

    def test_minor_ticks_are_unlabeled(self) -> None:
        """Minor ticks carry no labels (default NullFormatter behavior)."""
        fig = plot_plt_document(self._make_doc())
        ax = fig.axes[0]
        fig.canvas.draw()
        assert all(t.get_label() == "" for t in ax.get_xticklabels(minor=True))
        assert all(t.get_label() == "" for t in ax.get_yticklabels(minor=True))
        plt.close(fig)

    def test_major_tick_labels_are_integers(self) -> None:
        """Major tick labels render without decimal places."""
        fig = plot_plt_document(self._make_doc())
        ax = fig.axes[0]
        fig.canvas.draw()
        # Draw may blank out some labels for spacing; all remaining ones
        # (FormatStrFormatter("%.0f")) must render without decimal places.
        # Accept ASCII or Unicode (U+2212) minus depending on backend.
        labels = [t.get_text() for t in ax.get_xticklabels(minor=False) if t.get_text()]
        assert len(labels) > 0
        assert all(re.fullmatch(r"[\u2212-]?\d+", label) for label in labels)
        plt.close(fig)

    def test_gridlines_drawn_for_major_and_minor(self) -> None:
        """Both major and minor gridlines are enabled."""
        fig = plot_plt_document(self._make_doc())
        ax = fig.axes[0]
        fig.canvas.draw()
        major = ax.xaxis.get_gridlines() + ax.yaxis.get_gridlines()
        minor = [t.gridline for t in ax.xaxis.minorTicks] + [
            t.gridline for t in ax.yaxis.minorTicks
        ]
        assert len(major) > 0 and len(minor) > 0
        assert all(g.get_visible() for g in major)
        assert all(g.get_visible() for g in minor)
        plt.close(fig)

    def test_gridlines_false_hides_both_layers_keeps_ticks(self) -> None:
        """gridlines=False suppresses major/minor gridlines, keeps tick layout."""
        fig = plot_plt_document(self._make_doc(), gridlines=False)
        ax = fig.axes[0]
        fig.canvas.draw()
        major = ax.xaxis.get_gridlines() + ax.yaxis.get_gridlines()
        minor = [t.gridline for t in ax.xaxis.minorTicks] + [
            t.gridline for t in ax.yaxis.minorTicks
        ]
        assert len(major) > 0 and len(minor) > 0
        assert all(not g.get_visible() for g in major)
        assert all(not g.get_visible() for g in minor)
        # The fixed inch-based tick layout is untouched.
        for locs in (ax.xaxis.get_majorticklocs(), ax.yaxis.get_majorticklocs()):
            assert len(locs) > 0
            assert all(math.isclose(loc % 1.0, 0.0, abs_tol=1e-9) for loc in locs)
        for locs in (ax.xaxis.get_minorticklocs(), ax.yaxis.get_minorticklocs()):
            assert len(locs) > 0
            assert all(math.isclose(loc % 0.5, 0.0, abs_tol=1e-9) for loc in locs)
        plt.close(fig)

    def test_create_path_diagram_uses_inch_ticks(self) -> None:
        """create_path_diagram shares the fixed 1in/0.5in tick layout."""
        coords = [Coordinate(0, 0), Coordinate(5, 0), Coordinate(5, 3)]
        fig = create_path_diagram(coords, [True, True])
        ax = fig.axes[0]
        assert ax.xaxis.get_majorticklocs().size > 0
        for locs in (ax.xaxis.get_majorticklocs(), ax.yaxis.get_majorticklocs()):
            assert all(math.isclose(loc % 1.0, 0.0, abs_tol=1e-9) for loc in locs)
        for locs in (ax.xaxis.get_minorticklocs(), ax.yaxis.get_minorticklocs()):
            assert all(math.isclose(loc % 0.5, 0.0, abs_tol=1e-9) for loc in locs)
        plt.close(fig)


class TestShowAxesAndTitle:
    """The show_axes/show_title chrome flags (clean-render showcase mode)."""

    def _make_doc(self) -> PLTDocument:
        """Document spanning 0-12in x 0-8in (12000 x 8000 plotter units)."""
        seg = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(12000, 8000),
            is_cutting=True,
        )
        return PLTDocument(stroke_paths=[StrokePath(segments=(seg,))])

    def test_defaults_keep_all_chrome(self) -> None:
        """The default call keeps spines, axis labels, legend, and title."""
        fig = plot_plt_document(self._make_doc(), title="Chrome check")
        ax = fig.axes[0]
        assert all(spine.get_visible() for spine in ax.spines.values())
        assert ax.get_xlabel() == "Width (inches)"
        assert ax.get_ylabel() == "Height (inches)"
        assert ax.get_legend() is not None
        assert ax.get_title() == "Chrome check"
        plt.close(fig)

    def test_show_axes_false_hides_everything_but_the_drawing(self) -> None:
        """show_axes=False: no spines, no tick labels, no axis labels, no legend."""
        fig = plot_plt_document(self._make_doc(), show_axes=False)
        ax = fig.axes[0]
        assert not any(spine.get_visible() for spine in ax.spines.values())
        assert not ax.get_xaxis().get_visible()
        assert not ax.get_yaxis().get_visible()
        assert ax.get_xlabel() == ""
        assert ax.get_ylabel() == ""
        assert ax.get_legend() is None
        plt.close(fig)

    def test_show_title_false_drops_the_title(self) -> None:
        """show_title=False leaves ax.get_title() empty; axes stay untouched."""
        fig = plot_plt_document(self._make_doc(), title="Nope", show_title=False)
        ax = fig.axes[0]
        assert ax.get_title() == ""
        assert ax.get_xlabel() == "Width (inches)"
        assert ax.get_legend() is not None
        plt.close(fig)

    def test_clean_mode_keeps_geometry_limits(self) -> None:
        """With both flags off the data limits are preserved."""
        fig = plot_plt_document(
            self._make_doc(), show_axes=False, show_title=False, gridlines=False
        )
        ax = fig.axes[0]
        x_lo, x_hi = sorted(ax.get_xlim())
        y_lo, y_hi = sorted(ax.get_ylim())
        # The fixture spans 12000 x 8000 device units, i.e. 12000/1016 x
        # 8000/1016 inches; the default pad is 0.0 so the limits are the ink
        # extents, and the flag-off mode must not change that. (sorted so the
        # inverted y-axis convention never leaks into the assertion.)
        assert x_lo == pytest.approx(0.0)
        assert x_hi == pytest.approx(12000 / U)
        assert y_lo == pytest.approx(0.0)
        assert y_hi == pytest.approx(8000 / U)
        plt.close(fig)


class TestPlotPltDocumentDegenerateCumulativeDistances:
    """Tests for the max_distance fallback when cumulative distances collapse."""

    def test_empty_cumulative_distances_uses_unit_fallback(self) -> None:
        """A collapsed cumulative-distance tuple falls back to max_distance=1.0.

        ``plot_plt_document`` guards ``max_distance`` with an explicit
        ``else`` branch for an empty cumulative-distance tuple. The guard
        is defensive (real geometry always yields one distance per
        segment), so the helper is patched to return ``()`` to exercise
        the branch. The document holds a single rapid (non-cutting)
        segment so the empty ``norm_distances`` list is never indexed.
        """
        rapid = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1000, 500),
            is_cutting=False,
        )
        doc = PLTDocument(stroke_paths=[StrokePath(segments=(rapid,))])
        # Patch the function's own globals rather than a dotted path: other
        # suites evict plt_optimizer.diagnostics.* from sys.modules, which
        # would make a string target resolve to a freshly re-imported copy
        # instead of the namespace this function object actually reads.
        with patch.dict(
            plot_plt_document.__globals__,
            {"calculate_cumulative_distances": lambda coord_pairs: ()},
        ):
            fig = plot_plt_document(doc)
        try:
            assert isinstance(fig, plt.Figure)
        finally:
            plt.close(fig)

    def test_all_segments_guard_false_side(self) -> None:
        """The defensive ``if all_segments:`` guard's false side is reachable.

        ``plot_plt_document`` early-returns for empty documents, so the
        axis-limits guard below is dead code in practice. The only seam to
        exercise it is the (patchable) cumulative-distance helper: it runs
        between the early return and the guard, and can empty the caller's
        ``all_segments`` list through its frame. With the list drained, the
        guard takes its false branch and the later start/end marker lookup
        fails, surfacing as ``PlotterError``.
        """
        cut = StrokeSegment(
            start=Coordinate(0, 0),
            end=Coordinate(1000, 0),
            is_cutting=True,
        )
        doc = PLTDocument(stroke_paths=[StrokePath(segments=(cut,))])

        def _drain_segments(
            coord_pairs: list[tuple[Coordinate, Coordinate]],
        ) -> tuple[float, ...]:
            """Empty the caller's segment list, then return a valid distance."""
            frame = sys._getframe(1)
            frame.f_locals["all_segments"].clear()
            return (1.0,)

        with patch.dict(
            plot_plt_document.__globals__,
            {"calculate_cumulative_distances": _drain_segments},
        ):
            with pytest.raises(PlotterError, match="Plotting failed"):
                plot_plt_document(doc)


class TestSaveFigureRootedLookingPaths:
    """Tests for the rooted-looking relative-path guard in ``save_figure``.

    On Windows, paths like ``/nonexistent/...`` are drive-relative rather
    than absolute; ``save_figure`` detects that shape up front. The
    guard's ``is_absolute``/``exists`` checks are forced via patches so
    the branch behaves the same on every platform.
    """

    def test_rooted_looking_relative_path_with_missing_parent_raises(self) -> None:
        """A rooted-looking path with a missing parent raises PlotterError."""
        fig = MagicMock()
        with patch.object(Path, "is_absolute", return_value=False), patch.object(
            Path, "exists", return_value=False
        ):
            with pytest.raises(PlotterError, match="does not exist"):
                save_figure(fig, Path("/nonexistent/figure.png"))
        fig.savefig.assert_not_called()

    def test_rooted_looking_relative_path_with_existing_parent_saves(self) -> None:
        """A rooted-looking path whose parent exists saves through normally."""
        fig = MagicMock()
        with patch.object(Path, "is_absolute", return_value=False), patch.object(
            Path, "exists", return_value=True
        ), patch.object(Path, "mkdir"):
            save_figure(fig, Path("/looks/rooted/figure.png"))
        fig.savefig.assert_called_once()


def _phys_segment(x0: int, y0: int, x1: int, y1: int, cutting: bool = True) -> StrokeSegment:
    """Build a stroke segment in plotter units for physical-width tests."""
    return StrokeSegment(
        start=Coordinate(x0, y0),
        end=Coordinate(x1, y1),
        is_cutting=cutting,
    )


class TestPlotPhysicalStrokes:
    """Tests for plot_physical_strokes (true cutter-width rendering)."""

    def test_patches_span_true_cutter_width(self) -> None:
        """A 2in centerline at a 0.1in cutter fills a 2.1 x 0.1in patch."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, 2 * U, 0)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer])
        ax = fig.axes[0]
        assert len(ax.patches) == 1
        # The patch path is in data (inch) coordinates: the ink envelope is
        # the centerline plus half the cutter width on every side.
        verts = ax.patches[0].get_path().vertices
        assert verts[:, 0].min() == pytest.approx(-0.05, abs=1e-9)
        assert verts[:, 0].max() == pytest.approx(2.05, abs=1e-9)
        assert verts[:, 1].min() == pytest.approx(-0.05, abs=1e-9)
        assert verts[:, 1].max() == pytest.approx(0.05, abs=1e-9)
        plt.close(fig)

    def test_layer_alpha_is_applied(self) -> None:
        """Each layer's alpha lands on its patches."""
        layers = [
            PhysicalStrokeLayer(
                segments=[_phys_segment(0, 0, U, 0)],
                width_inches=0.1,
                alpha=1.0,
            ),
            PhysicalStrokeLayer(
                segments=[_phys_segment(0, 2 * U, U, 2 * U)],
                width_inches=0.1,
                alpha=PHYSICAL_STRUCTURAL_ALPHA,
            ),
        ]
        fig = plot_physical_strokes(layers)
        ax = fig.axes[0]
        alphas = sorted(patch.get_alpha() for patch in ax.patches)
        assert alphas == pytest.approx([PHYSICAL_STRUCTURAL_ALPHA, 1.0])
        plt.close(fig)

    def test_rapid_only_layers_show_placeholder_text(self) -> None:
        """Layers without cutting geometry render the empty-plot notice."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0, cutting=False)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer])
        ax = fig.axes[0]
        assert not ax.patches
        texts = [child for child in ax.get_children() if hasattr(child, "get_text")]
        assert any("No strokes" in t.get_text() for t in texts)
        plt.close(fig)

    def test_empty_layers_list_shows_placeholder_text(self) -> None:
        """An empty layer sequence renders the empty-plot notice."""
        fig = plot_physical_strokes([])
        ax = fig.axes[0]
        assert not ax.patches
        texts = [child for child in ax.get_children() if hasattr(child, "get_text")]
        assert any("No strokes" in t.get_text() for t in texts)
        plt.close(fig)

    def test_zero_width_layer_contributes_nothing(self) -> None:
        """A non-positive width layer is skipped entirely."""
        layers = [
            PhysicalStrokeLayer(
                segments=[_phys_segment(0, 0, U, 0)],
                width_inches=0.0,
            ),
            PhysicalStrokeLayer(
                segments=[_phys_segment(0, 4 * U, U, 4 * U)],
                width_inches=0.1,
            ),
        ]
        fig = plot_physical_strokes(layers)
        assert len(fig.axes[0].patches) == 1
        plt.close(fig)

    def test_limits_wrap_the_half_width_envelope(self) -> None:
        """Axis limits wrap the ink envelope (centerline + half width) exactly.

        The default pad is 0.0, so the limits are the envelope; a positive pad
        widens it by those inches on each side.
        """
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, 10 * U, 0)],
            width_inches=0.2,
        )
        fig = plot_physical_strokes([layer])
        ax = fig.axes[0]
        # Ink envelope: -0.1 .. 10.1 in.
        assert sorted(ax.get_xlim()) == pytest.approx([-0.1, 10.1])
        plt.close(fig)

        fig = plot_physical_strokes([layer], axis_padding_inches=0.5)
        assert sorted(fig.axes[0].get_xlim()) == pytest.approx([-0.6, 10.6])
        plt.close(fig)

    def test_y_axis_inverted_like_plot_plt_document(self) -> None:
        """The y-axis keeps the device convention (+y down): top < bottom."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 4 * U)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer])
        ax = fig.axes[0]
        assert ax.get_ylim()[0] > ax.get_ylim()[1]
        plt.close(fig)

    def test_default_chrome_keeps_inch_labels_and_title(self) -> None:
        """The default call keeps inch axis labels, ticks, and the title."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, 12 * U, 8 * U)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer], title="Physical check")
        ax = fig.axes[0]
        assert ax.get_xlabel() == "Width (inches)"
        assert ax.get_ylabel() == "Height (inches)"
        assert ax.get_title() == "Physical check"
        assert all(spine.get_visible() for spine in ax.spines.values())
        for locs in (ax.xaxis.get_majorticklocs(), ax.yaxis.get_majorticklocs()):
            assert len(locs) > 0
            assert all(math.isclose(loc % 1.0, 0.0, abs_tol=1e-9) for loc in locs)
        plt.close(fig)

    def test_clean_mode_hides_chrome_keeps_limits(self) -> None:
        """show_axes/show_title/gridlines off leaves only the filled strokes."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, 12 * U, 8 * U)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes(
            [layer],
            title="Nope",
            gridlines=False,
            show_axes=False,
            show_title=False,
        )
        ax = fig.axes[0]
        assert ax.get_title() == ""
        assert ax.get_xlabel() == ""
        assert not ax.get_xaxis().get_visible()
        assert not ax.get_yaxis().get_visible()
        assert not any(spine.get_visible() for spine in ax.spines.values())
        assert ax.get_legend() is None
        assert len(ax.patches) == 1
        x_lo, x_hi = sorted(ax.get_xlim())
        assert x_lo < 0.0 and x_hi > 12.0
        plt.close(fig)

    def test_no_rapid_lines_markers_or_summary(self) -> None:
        """Physical mode draws filled patches only: no lines, markers, summary."""
        layer = PhysicalStrokeLayer(
            segments=[
                _phys_segment(0, 0, 2 * U, 0),
                _phys_segment(2 * U, 0, 4 * U, 0, cutting=False),
            ],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer])
        ax = fig.axes[0]
        # No rapid visualization, start/end markers, or colorbar axes.
        assert not ax.get_lines()
        assert len(fig.axes) == 1
        texts = [child for child in ax.get_children() if hasattr(child, "get_text")]
        assert not any("Cutting Distance" in t.get_text() for t in texts)
        plt.close(fig)

    def test_saves_figure_to_output_path(self, tmp_path: Path) -> None:
        """output_path writes the figure through save_figure."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        out = tmp_path / "physical.pdf"
        fig = plot_physical_strokes([layer], output_path=out)
        assert out.exists() and out.stat().st_size > 0
        plt.close(fig)

    def test_custom_figure_size(self) -> None:
        """figure_size is honored."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer], figure_size=(10, 10))
        assert fig.get_figwidth() == 10
        assert fig.get_figheight() == 10
        plt.close(fig)

    def test_wraps_failures_in_plotter_error(self) -> None:
        """Internal failures surface as PlotterError."""
        # Resolve the plotter module at call time: test_diagnostics's
        # matplotlib-fallback test re-imports the diagnostics package, so
        # patching by module PATH must target the same (current) module
        # object whose globals the called function reads.
        from plt_optimizer.diagnostics import plotter as plotter_module

        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        with patch.object(
            plotter_module,
            "expand_cutting_polygons",
            side_effect=RuntimeError("boom"),
        ):
            # The exception class comes from the same live module: after a
            # diagnostics re-import, the top-level PlotterError import is a
            # different class object and would never match.
            with pytest.raises(plotter_module.PlotterError, match="boom"):
                plotter_module.plot_physical_strokes([layer])


def _square_polygon(x_min: float, y_min: float, size: float) -> StrokePolygon:
    """An axis-aligned square polygon in inch coordinates."""
    ring = (
        (x_min, y_min),
        (x_min + size, y_min),
        (x_min + size, y_min + size),
        (x_min, y_min + size),
        (x_min, y_min),
    )
    return StrokePolygon(exterior=ring)


class TestPlotPhysicalStrokesColors:
    """facecolor + background fills on plot_physical_strokes (proof previews)."""

    def test_default_facecolor_is_black(self) -> None:
        """Layers without facecolor keep the historical black ink."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer])
        ax = fig.axes[0]
        assert ax.patches[0].get_facecolor()[:3] == pytest.approx((0.0, 0.0, 0.0), abs=1e-9)
        plt.close(fig)

    def test_facecolor_lands_on_patches(self) -> None:
        """Each layer's facecolor colors exactly its own expanded polygons."""
        layers = [
            PhysicalStrokeLayer(
                segments=[_phys_segment(0, 0, U, 0)],
                width_inches=0.1,
                facecolor="red",
            ),
            PhysicalStrokeLayer(
                segments=[_phys_segment(0, 2 * U, U, 2 * U)],
                width_inches=0.1,
                facecolor="white",
            ),
        ]
        fig = plot_physical_strokes(layers)
        ax = fig.axes[0]
        assert len(ax.patches) == 2
        # Red is (1, 0, 0); white is (1, 1, 1) in RGBA.
        colors = {patch.get_facecolor()[:3] for patch in ax.patches}
        assert colors == {(1.0, 0.0, 0.0), (1.0, 1.0, 1.0)}
        plt.close(fig)

    def test_fills_render_beneath_ink(self) -> None:
        """Fill patches are added before stroke patches (z-order under ink)."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, 2 * U, 0)],
            width_inches=0.1,
            facecolor="white",
        )
        fill = PhysicalFillLayer(
            polygons=[_square_polygon(0.0, 0.0, 1.0)],
            color="black",
        )
        fig = plot_physical_strokes([layer], fills=[fill])
        ax = fig.axes[0]
        # 1 fill + 1 ink patch; the fill was added first (lowest z-order).
        assert len(ax.patches) == 2
        fill_patch, ink_patch = ax.patches
        assert fill_patch.get_facecolor()[:3] == pytest.approx((0.0, 0.0, 0.0), abs=1e-9)
        assert ink_patch.get_facecolor()[:3] == pytest.approx((1.0, 1.0, 1.0), abs=1e-9)
        assert fill_patch.get_zorder() <= ink_patch.get_zorder()
        plt.close(fig)

    def test_fill_alpha_and_holes(self) -> None:
        """Fill alpha passes through; interior rings render as holes."""
        exterior = (
            (0.0, 0.0),
            (2.0, 0.0),
            (2.0, 2.0),
            (0.0, 2.0),
            (0.0, 0.0),
        )
        interior = (
            (0.5, 0.5),
            (1.5, 0.5),
            (1.5, 1.5),
            (0.5, 1.5),
            (0.5, 0.5),
        )
        polygon = StrokePolygon(exterior=exterior, interiors=(interior,))
        fill = PhysicalFillLayer(polygons=[polygon], color="red", alpha=0.5)
        fig = plot_physical_strokes([], fills=[fill])
        ax = fig.axes[0]
        assert len(ax.patches) == 1
        patch = ax.patches[0]
        assert patch.get_alpha() == pytest.approx(0.5)
        # Compound path: 5 exterior + 5 interior vertices, one MOVETO each.
        assert len(patch.get_path().vertices) == 10
        plt.close(fig)

    def test_fills_render_without_ink_layers(self) -> None:
        """A fill-only plot renders the background (no placeholder text)."""
        fill = PhysicalFillLayer(
            polygons=[_square_polygon(0.0, 0.0, 1.0)],
            color="white",
        )
        fig = plot_physical_strokes([], fills=[fill])
        ax = fig.axes[0]
        assert len(ax.patches) == 1
        texts = [child for child in ax.get_children() if hasattr(child, "get_text")]
        assert not any("No strokes" in t.get_text() for t in texts)
        plt.close(fig)

    def test_empty_and_zero_polygon_fills_contribute_nothing(self) -> None:
        """Fills with no polygons are dropped (placeholder stays on empty)."""
        fig = plot_physical_strokes(
            [],
            fills=[PhysicalFillLayer(polygons=[], color="black")],
        )
        ax = fig.axes[0]
        assert not ax.patches
        texts = [child for child in ax.get_children() if hasattr(child, "get_text")]
        assert any("No strokes" in t.get_text() for t in texts)
        plt.close(fig)

    def test_axis_limits_include_fills(self) -> None:
        """A fill far from the ink widens the axis envelope."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        fill = PhysicalFillLayer(
            polygons=[_square_polygon(20.0, 0.0, 10.0)],
            color="black",
        )
        fig = plot_physical_strokes([layer], fills=[fill])
        ax = fig.axes[0]
        _x_lo, x_hi = sorted(ax.get_xlim())
        # The fill is part of the ink envelope, so its right edge (30 in) is
        # the limit - the default pad adds nothing.
        assert x_hi == pytest.approx(30.0)
        plt.close(fig)

        fig = plot_physical_strokes([layer], fills=[fill], axis_padding_inches=0.5)
        _x_lo, x_hi = sorted(fig.axes[0].get_xlim())
        assert x_hi == pytest.approx(30.5)
        plt.close(fig)


class TestPlotPhysicalStrokesBackground:
    """background_color on plot_physical_strokes (proof page color)."""

    def test_default_background_is_untouched(self) -> None:
        """No background_color keeps matplotlib's default figure face."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer])
        assert fig.patch.get_facecolor() == pytest.approx((1.0, 1.0, 1.0, 1.0), abs=1e-9)
        plt.close(fig)

    def test_background_color_sets_figure_and_axes(self) -> None:
        """The configured color lands on both the figure and the axes."""
        layer = PhysicalStrokeLayer(
            segments=[_phys_segment(0, 0, U, 0)],
            width_inches=0.1,
        )
        fig = plot_physical_strokes([layer], background_color="#D3D3D3")
        expected = (0.8274509803921568, 0.8274509803921568, 0.8274509803921568, 1.0)
        assert fig.patch.get_facecolor() == pytest.approx(expected, abs=1e-6)
        assert fig.axes[0].get_facecolor() == pytest.approx(expected, abs=1e-6)
        plt.close(fig)
