"""Title fitting in the diagnostic/proof plots.

A proof title names the job, the plate, the cutter, the material and - for a
plate that exists because of a tool-option split - the commands it engraves
with. Titles wrap to the width of the axes they sit above, at every plot, so a
long name never runs off the drawing.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
import pytest  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

from plt_optimizer.diagnostics.plotter import (  # noqa: E402
    DEFAULT_FIGURE_SIZE,
    TITLE_CHAR_WIDTH_RATIO,
    max_title_chars,
    set_title_fitted,
    wrap_title,
)


def _title_width(fig: Figure, artist: Any) -> float:
    """Draw the figure and measure a text artist in display units.

    Args:
        fig: The figure the artist belongs to.
        artist: The title artist to measure.

    Returns:
        The drawn width of the artist.
    """
    fig.canvas.draw()
    renderer = cast(Any, fig.canvas).get_renderer()
    return float(artist.get_window_extent(renderer).width)


def _axes_width(fig: Figure, ax: Any) -> float:
    """Draw the figure and measure the axes box in display units.

    Args:
        fig: The figure the axes belongs to.
        ax: The axes to measure.

    Returns:
        The drawn width of the axes.
    """
    fig.canvas.draw()
    return float(ax.get_window_extent().width)


@pytest.fixture
def figure() -> Iterator[Figure]:
    """One disposable 16x9 figure, closed after the test."""
    fig = plt.figure(figsize=DEFAULT_FIGURE_SIZE)
    fig.add_subplot(111)
    yield fig
    plt.close(fig)


class TestWrapTitle:
    """The pure wrapper: word boundaries, explicit newlines, over-long words."""

    def test_a_short_title_is_left_alone(self) -> None:
        assert wrap_title("My Job borders and holes", 40) == "My Job borders and holes"

    def test_the_break_is_at_a_word_boundary(self) -> None:
        wrapped = wrap_title("alpha beta gamma delta", 12)
        assert wrapped == "alpha beta\ngamma delta"
        assert all(len(line) <= 12 for line in wrapped.split("\n"))

    def test_no_word_is_cut(self) -> None:
        """An over-long word keeps a line to itself rather than being split."""
        assert wrap_title("alpha supercalifragilistic beta", 10) == (
            "alpha\nsupercalifragilistic\nbeta"
        )

    def test_explicit_newlines_survive(self) -> None:
        assert wrap_title("first\nsecond", 40) == "first\nsecond"
        assert wrap_title("first\n\nsecond", 40) == "first\n\nsecond"

    def test_an_empty_title_is_returned_as_written(self) -> None:
        assert wrap_title("", 40) == ""
        assert wrap_title("   ", 40) == "   "

    def test_a_budget_that_cannot_be_measured_wraps_nothing(self) -> None:
        """A figure with no width is not a licence to break every word apart."""
        assert wrap_title("alpha beta", 0) == "alpha beta"
        assert wrap_title("alpha beta", -1) == "alpha beta"


class TestMaxTitleChars:
    """The budget comes from the figure's geometry, not a fixed constant."""

    def test_the_default_figure_fits_a_full_sentence(self) -> None:
        fig = plt.figure(figsize=DEFAULT_FIGURE_SIZE)
        fig.add_subplot(111)
        try:
            budget = max_title_chars(fig, fontsize=12.0)
            # 16in * the axes' share / (12pt * 0.62em / 72pt-per-in), less the
            # safety margin, is ~114 characters on the default 16x9 figure.
            assert 100 <= budget <= 130
        finally:
            plt.close(fig)

    def test_a_narrower_figure_fews_characters(self) -> None:
        wide = plt.figure(figsize=(16, 9))
        narrow = plt.figure(figsize=(8, 6))
        wide.add_subplot(111)
        narrow.add_subplot(111)
        try:
            assert max_title_chars(narrow, fontsize=12.0) < max_title_chars(wide, fontsize=12.0)
        finally:
            plt.close(wide)
            plt.close(narrow)

    def test_a_larger_font_fews_characters(self, figure: Figure) -> None:
        assert max_title_chars(figure, fontsize=20.0) < max_title_chars(figure, fontsize=10.0)

    def test_the_active_title_style_is_used_when_none_is_passed(self, figure: Figure) -> None:
        """``axes.titlesize`` is a name (``"large"``), not a number."""
        assert max_title_chars(figure) >= 1

    def test_the_ratio_is_a_documented_constant(self) -> None:
        assert 0.3 < TITLE_CHAR_WIDTH_RATIO < 0.8


class TestCombinedProofTitle:
    """The proof title: job, plate, stock, tool options - nothing else.

    A proof is the sheet a human signs, and the stock in hand is the fact they
    re-check against it, so the material rides INSIDE the plate parentheses
    (``"My Job (plate 1, ACM)"``) - it qualifies the sheet, not the job.
    Per-member jobset proofs use this same title, so a member's proof reads
    exactly like its own standalone job's proof would (no sharing caption).
    """

    @staticmethod
    def _title(*args: Any, **kwargs: Any) -> str:
        """Call the proof writer's title builder (imported lazily: plot-only module)."""
        from plt_optimizer.generate.vectorize import _combined_title

        return _combined_title(*args, **kwargs)

    def test_the_material_sits_next_to_the_plate_name(self) -> None:
        assert self._title("My Job", 1, material="ACM") == "My Job (plate 1, ACM)"

    def test_a_material_agnostic_plate_keeps_the_bare_plate(self) -> None:
        """An unstocked (or unset) plate names no material: title unchanged."""
        assert self._title("My Job", 2) == "My Job (plate 2)"
        assert self._title("My Job", 2, material=None) == "My Job (plate 2)"
        assert self._title("My Job", 2, material="") == "My Job (plate 2)"

    def test_a_member_title_is_the_standalone_shape(self) -> None:
        """A jobset member's title names the job, plate and stock only."""
        title = self._title("Member", 3, "", "wk(uv)")
        assert title == "Member (plate 3, wk(uv))"

    def test_the_tool_option_note_stays_outside_the_parentheses(self) -> None:
        title = self._title("My Job", 1, "VS 0.5 (borders/holes)", "ACM")
        assert title == "My Job (plate 1, ACM) -- tool options: VS 0.5 (borders/holes)"

    def test_an_unnamed_job_falls_back_and_still_names_the_stock(self) -> None:
        assert self._title("", 1, material="ACM") == "PLT Toolpath Visualization (plate 1, ACM)"

    def test_a_material_bearing_plate_proof_title_fits_a_narrow_figure(self) -> None:
        """The real string a mixed-stock jobset plate produces, on a small render."""
        fig = plt.figure(figsize=(8, 6))
        ax = fig.add_subplot(111)
        title = self._title("CoolSys Lift Tags", 2, "VS 0.5 (borders/holes)", "wk(uv)")

        set_title_fitted(ax, fig, title)

        assert _title_width(fig, ax.title) <= _axes_width(fig, ax) * 1.02
        plt.close(fig)


class TestSetTitleFitted:
    """Every plot goes through the fitter, so a title stays inside its axes."""

    def test_a_long_title_wraps_and_stays_inside_the_axes(self, figure: Figure) -> None:
        ax = figure.axes[0]
        title = " ".join(f"word{index}" for index in range(40))  # ~300 characters

        set_title_fitted(ax, figure, title)

        assert "\n" in ax.title.get_text()
        assert _title_width(figure, ax.title) <= _axes_width(figure, ax) * 1.02

    def test_a_short_title_is_not_wrapped(self, figure: Figure) -> None:
        ax = figure.axes[0]

        set_title_fitted(ax, figure, "My Job")

        assert ax.title.get_text() == "My Job"

    def test_a_split_plate_title_fits_a_narrow_figure(self) -> None:
        """The real string a tool-option split produces, on a small render."""
        fig = plt.figure(figsize=(8, 6))
        ax = fig.add_subplot(111)
        title = (
            "CoolSys Lift Tags borders and holes (0.015 cutter) [wk_uv] "
            "-- tool options: VS 0.5 (borders/holes)"
        )

        set_title_fitted(ax, fig, title)

        assert _title_width(fig, ax.title) <= _axes_width(fig, ax) * 1.02
        plt.close(fig)

    def test_the_plot_functions_title_their_own_figures(self) -> None:
        """The three plot entry points wrap, they do not call ``set_title`` raw."""
        import inspect

        from plt_optimizer.diagnostics import plotter

        source = inspect.getsource(plotter)
        assert source.count("set_title_fitted(ax, fig, title)") == 3
        # The only raw set_title() left in the module is inside the fitter itself.
        assert source.count("ax.set_title(title)") == 1
