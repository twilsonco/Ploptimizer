"""Diagnostic plotting functionality for PLT-Optimizer.

This module provides visualization tools to render parsed HPGL/PLT data,
including color-coded path visualization based on cumulative distance traveled.
"""

# Check if matplotlib is available before importing plotter
try:
    import matplotlib  # noqa: F401

    from plt_optimizer.diagnostics.plotter import (
        DEFAULT_FIGURE_SIZE,
        TITLE_CHAR_WIDTH_RATIO,
        PhysicalFillLayer,
        PhysicalStrokeLayer,
        PlotterError,
        close_figure,
        create_path_diagram,
        figure_to_image,
        max_title_chars,
        plot_physical_strokes,
        plot_plt_document,
        plot_stroke_path,
        save_figure,
        set_title_fitted,
        wrap_title,
    )

    __all__ = [
        "DEFAULT_FIGURE_SIZE",
        "TITLE_CHAR_WIDTH_RATIO",
        "PhysicalFillLayer",
        "PhysicalStrokeLayer",
        "PlotterError",
        "close_figure",
        "create_path_diagram",
        "figure_to_image",
        "max_title_chars",
        "plot_physical_strokes",
        "plot_plt_document",
        "plot_stroke_path",
        "save_figure",
        "set_title_fitted",
        "wrap_title",
    ]
except ImportError:
    # Matplotlib not available - diagnostics plotting features unavailable
    __all__ = []
