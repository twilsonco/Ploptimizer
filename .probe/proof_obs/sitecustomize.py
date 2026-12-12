"""Print the proof-panel geometry of a real pipeline run; change nothing.

Activate it by putting this directory on ``PYTHONPATH`` and running the normal
command. Do **not** set ``MPLBACKEND`` on macOS - the default canvas is the
point of the run (this repo's shell aborts on a display canvas, so the Agg
control below is the sandbox form of the same probe):

    PYTHONPATH=.probe/proof_obs .venv/bin/python scripts/run_integration_test.py \
        "examples/job_specs/2026-11-23 CES vons 1897.yaml"

    MPLBACKEND=Agg PYTHONPATH=.probe/proof_obs .venv/bin/python \
        scripts/run_integration_test.py "examples/job_specs/2026-11-23 CES vons 1897.yaml"

Every proof panel prints two lines, and its raster is written to
``.probe/proof_obs/panels/`` as PNG (the pipeline deletes its own panel scratch
directory, so this is the only way to keep them).

It wraps ``plotter.figure_to_image_tight``, the export path the panels are
rendered through (``figure.savefig(format="raw", bbox_inches=<tight box>)``, the
machinery that writes the plate PDFs). Before this probe wrapped
``figure_to_image``, the canvas-buffer path - which stopped being the proof path
when panels moved to the export path.

Field meanings, and what each one can prove:

    backend/canvas
        The matplotlib backend and the canvas class the plate figure is drawn
        on. The proof path forces Agg only on Windows and in a frozen build, so
        on macOS the canvas is normally ``FigureCanvasMacOSX``. Seeing the live
        canvas class and its ratio is the single measurement this repo cannot
        make headlessly.
    dpr / orig / f.dpi
        ``device_pixel_ratio``, ``figure._original_dpi`` and ``figure.get_dpi()``
        on the LIVE canvas at entry. Cocoa sets ``figure.dpi = dpr *
        _original_dpi`` and re-asserts it from ``resize()``; the export path must
        be immune, which is what ``export_*`` below checks.
    size / log / phys
        The figure's inch size, ``canvas.get_width_height()`` (logical) and
        ``(physical=True)``. A canvas at ratio 2 reports 1600x900 logical and
        3200x1800 physical for a 16x9 inch figure.
    data_in
        The plate's data extent in INCHES: with ``size`` this pins the geometry
        the panel SHOULD have, which separates a crop that desynced from a plate
        figure that really is canvas-shaped.
    export_canvas / export_dpr / export_f.dpi
        The canvas matplotlib built for the export draw (``print_figure`` swaps
        ``fig.canvas`` for the duration) and the ratio/dpi it drew at. The
        export path pins the ratio to 1 and sets ``figure.dpi`` to the requested
        dpi, so ``export_dpr`` must be 1.0 and ``export_f.dpi`` must equal
        ``requested`` whatever the live canvas said. If they do not, the export
        path is not canvas-proof on this machine and the panel inherits the
        display - the defect class this whole thread is about.
    requested / raster / implied
        The dpi asked for, the raster that came back, and the dpi that size
        implies for the figure's inch size. ``implied`` must equal
        ``requested``, or the box and the raster are in different resolution
        spaces.
    box
        ``plotter.tight_figure_box(fig, requested)`` in pixels - the box the
        export was cropped to. Measured AFTER the call (the export restores the
        figure's dpi), which is safe here: the box is defined not to read
        ``figure.dpi``. It must match ``raster``.
    ink / panel_ar / ink_ar / fill / touch
        The panel that goes into the collage: where its ink is, the panel and ink
        aspects, how much of the panel the ink fills, and which edges the ink
        reaches. ``fill`` well under 1.0 = white padding; ``touch`` containing R
        or B = the plate was cut off; ink missing from the top = the title is
        clipped. On a Retina-shaped panel ``panel_ar`` drifts toward the
        *canvas* aspect (16x9 = 1.7778) instead of the plate's content aspect.
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = Path(os.environ.get("PLT_PROOF_OBSERVE", str(ROOT / ".probe" / "proof_obs" / "panels")))


def _is_main_process() -> bool:
    """Honour ``PLT_PROOF_OBSERVE_ALL``: install in worker processes too.

    The proof panels are rendered in multiprocessing workers, so a main-process
    hook never sees them. The guard exists because a display (Cocoa) canvas
    aborts a forked child on macOS - install this with ``MPLBACKEND=Agg`` (or on
    a machine where the display canvas is fine) when observing workers.
    """
    if os.environ.get("PLT_PROOF_OBSERVE_ALL"):
        return True
    try:
        import multiprocessing

        return multiprocessing.parent_process() is None
    except Exception:
        return True


def _ink_box(image: object) -> tuple[int, int, int, int]:
    import numpy as np

    arr = np.asarray(image.convert("L"))  # type: ignore[union-attr]
    ys, xs = np.nonzero(arr < 150)
    if len(xs) == 0:
        return (0, 0, 0, 0)
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


def _install() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    import matplotlib

    from plt_optimizer.diagnostics import plotter
    from plt_optimizer.generate import proof_composite

    if not hasattr(plotter, "figure_to_image_tight"):
        print("[observe] plotter.figure_to_image_tight is missing; hook NOT installed", flush=True)
        return

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    original = plotter.figure_to_image_tight
    counter = {"n": 0}

    def probe(fig, dpi=plotter.RASTER_DPI, **kwargs):  # type: ignore[no-untyped-def]
        canvas = fig.canvas
        size_in = tuple(float(v) for v in fig.get_size_inches())
        logical = tuple(canvas.get_width_height())
        try:
            physical = tuple(canvas.get_width_height(physical=True))
        except TypeError:  # pragma: no cover - the kwarg exists on matplotlib 3.11
            physical = (-1, -1)
        counter["n"] += 1
        index = counter["n"]
        ax = fig.axes[0] if fig.axes else None
        data = "-" if ax is None else f"{ax.get_xlim()}x{ax.get_ylim()}"
        print(
            f"[observe {index}] canvas={type(canvas).__name__} "
            f"dpr={getattr(canvas, 'device_pixel_ratio', '?')} "
            f"orig={getattr(fig, '_original_dpi', '?')} f.dpi={fig.get_dpi():g} "
            f"size={size_in[0]:.3f}x{size_in[1]:.3f}in log={logical} phys={physical} "
            f"data_in={data}",
            flush=True,
        )
        # Record the canvas matplotlib actually exported with: `print_figure`
        # swaps `fig.canvas` for the duration of the draw, so the export's ratio
        # and dpi are only observable from inside a draw.
        seen: dict = {}

        def record() -> None:
            live = fig.canvas
            seen.setdefault("cls", type(live).__name__)
            seen["dpr"] = getattr(live, "device_pixel_ratio", "?")
            seen["dpi"] = fig.get_dpi()

        real_draw = fig.canvas.draw

        def timed_draw(*args, **kwargs):  # type: ignore[no-untyped-def]
            record()
            return real_draw(*args, **kwargs)

        fig.canvas.draw = timed_draw  # type: ignore[method-assign]
        try:
            image = original(fig, dpi=dpi, **kwargs)
        finally:
            try:
                del fig.canvas.draw
            except AttributeError:
                pass

        box = plotter.tight_figure_box(fig, dpi)
        implied_x = image.width / size_in[0] if size_in[0] > 0 else 0.0
        implied_y = image.height / size_in[1] if size_in[1] > 0 else 0.0
        x0, y0, x1, y1 = _ink_box(image)
        touch = "".join(
            letter
            for letter, hit in (
                ("L", x0 <= 0),
                ("R", x1 >= image.width - 1),
                ("T", y0 <= 0),
                ("B", y1 >= image.height - 1),
            )
            if hit
        )
        box_px = (
            "None"
            if box is None
            else f"{int(box.width * dpi)}x{int(box.height * dpi)}"
            f"({box.width:.3f}x{box.height:.3f}in)"
        )
        print(
            f"[observe {index}]   requested={dpi} export_canvas={seen.get('cls', '-')} "
            f"export_dpr={seen.get('dpr', '-')} export_f.dpi={seen.get('dpi', '-')} "
            f"raster={image.width}x{image.height} implied={implied_x:.1f}x{implied_y:.1f} "
            f"box={box_px} ink=({x0},{y0})-({x1},{y1}) "
            f"panel_ar={image.width / image.height:.4f} "
            f"ink_ar={(x1 - x0) / max(1, y1 - y0):.4f} "
            f"fill=({(x1 - x0) / image.width:.3f},{(y1 - y0) / image.height:.3f}) "
            f"touch={touch or '-'}",
            flush=True,
        )
        panel_path = OUT_DIR / f"panel{index:02d}.png"
        try:
            image.convert("RGB").save(panel_path)
            print(f"[observe {index}]   wrote {panel_path}", flush=True)
        except OSError as exc:
            print(f"[observe {index}]   panel write failed: {exc}", flush=True)
        return image

    plotter.figure_to_image_tight = probe  # type: ignore[assignment]
    proof_composite.figure_to_image_tight = probe  # type: ignore[assignment]
    print(
        f"[observe] hook installed on figure_to_image_tight; "
        f"backend={matplotlib.get_backend()} rc_figure.dpi={matplotlib.rcParams['figure.dpi']}",
        flush=True,
    )


if _is_main_process():
    try:
        _install()
    except Exception:
        traceback.print_exc()
