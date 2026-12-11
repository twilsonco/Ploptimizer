"""Print the proof-panel geometry of a real pipeline run; change nothing.

Activate it by putting this directory on ``PYTHONPATH`` and running the normal
command (do NOT set ``MPLBACKEND`` - the default canvas is the point):

    PYTHONPATH=.probe/proof_obs uv run python scripts/run_integration_test.py \\
        "examples/job_specs/2026-11-23 CES vons 1897.yaml"

Every proof panel prints two lines, and its raster is written to
``.probe/proof_obs/panels/`` as PNG (the pipeline deletes its own panel scratch
directory, so this is the only way to keep them).

Field meanings, and what each one can prove:

    backend/canvas
        The matplotlib backend and the canvas class the plate figure is drawn
        on. The proof path forces Agg only on Windows and in a frozen build, so
        on macOS the canvas is normally ``FigureCanvasMacOSX``.
    dpr / orig / f.dpi
        ``device_pixel_ratio``, ``figure._original_dpi`` and ``figure.get_dpi()``.
        Cocoa sets ``figure.dpi = dpr * _original_dpi``, so the figure's dpi
        carries the Retina scale. The crop box is scaled by
        ``export_dpi / figure.get_dpi()``, so the crop is only right if the
        raster is at ``export_dpi`` too - these numbers are that check.
    log / phys
        ``canvas.get_width_height()`` (logical) vs ``(physical=True)``. The
        pixel buffer matches the physical pair; a mismatch is the HiDPI trap.
    raster + implied
        The buffer that was read, and the dpi that size implies for the figure's
        inch size. ``implied`` must equal the requested dpi, or the crop box and
        the raster are in different resolution spaces.
    box
        ``plotter.tight_content_box(fig, export_dpi)`` - the crop in pixels. For
        a plate whose content fills the canvas it must match the raster size.
    ink / panel_ar / fill / touch
        The panel that goes into the collage: where its ink is, its aspect, how
        much of the panel the ink fills, and which edges the ink reaches.
        ``fill`` well under 1.0 = white padding; ``touch`` containing R or B =
        the plate was cut off; ink missing from the top = the title is clipped.
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = Path(os.environ.get("PLT_PROOF_OBSERVE", str(ROOT / ".probe" / "proof_obs" / "panels")))


def _is_main_process() -> bool:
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

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    original = plotter.figure_to_image
    counter = {"n": 0}

    def probe(fig, dpi=plotter.RASTER_DPI, *, crop_tight=False):  # type: ignore[no-untyped-def]
        canvas = fig.canvas
        size_in = fig.get_size_inches()
        logical = tuple(canvas.get_width_height())
        try:
            physical = tuple(canvas.get_width_height(physical=True))
        except TypeError:  # pragma: no cover - the kwarg exists on matplotlib 3.11
            physical = (-1, -1)
        counter["n"] += 1
        index = counter["n"]
        # The plate's data extent in INCHES: with `size` this pins the geometry
        # the panel SHOULD have, which is what separates a crop that desynced
        # from a plate figure that really is canvas-shaped.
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
        # Measure the geometry the canvas is in DURING the draw: the export
        # raster is the only thing the crop is measured against, and both
        # ``figure_to_image`` and the canvas restore the figure's screen dpi
        # when they finish, so any measurement taken after the call reports the
        # restored canvas, not the raster the panel was cut from.
        seen: dict = {}
        real_draw = canvas.draw

        def timed_draw(*args, **kwargs):  # type: ignore[no-untyped-def]
            real_draw(*args, **kwargs)
            # Record the EXPORT draw only: `tight_content_box` draws the canvas
            # again afterwards, at the restored screen dpi, and that later draw
            # is not the resolution space the panel was cut from.
            if "phys" in seen:
                return
            try:
                seen["phys"] = tuple(canvas.get_width_height(physical=True))
            except TypeError:  # pragma: no cover - matplotlib 3.11 has the kwarg
                seen["phys"] = tuple(canvas.get_width_height())
            seen["dpi"] = fig.get_dpi()
            seen["dpr"] = getattr(canvas, "device_pixel_ratio", "?")
            seen["size_in"] = tuple(float(v) for v in fig.get_size_inches())

        canvas.draw = timed_draw
        try:
            image = original(fig, dpi=dpi, crop_tight=crop_tight)
        finally:
            try:
                del canvas.draw
            except AttributeError:
                pass
        box = plotter.tight_content_box(fig, dpi)
        drawn = tuple(seen.get("phys", (-1, -1)))
        size_in = tuple(seen.get("size_in", size_in))
        implied_x = drawn[0] / size_in[0] if size_in[0] > 0 else 0.0
        implied_y = drawn[1] / size_in[1] if size_in[1] > 0 else 0.0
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
        print(
            f"[observe {index}]   requested={dpi} full_raster={drawn[0]}x{drawn[1]} "
            f"implied={implied_x:.1f}x{implied_y:.1f} at_draw_dpi={seen.get('dpi')} "
            f"at_draw_dpr={seen.get('dpr')} at_draw_size={size_in} "
            f"panel={image.width}x{image.height} "
            f"box={'None' if box is None else f'{box.width:.0f}x{box.height:.0f}'} "
            f"ink=({x0},{y0})-({x1},{y1}) panel_ar={image.width / image.height:.4f} "
            f"ink_ar={(x1 - x0) / max(1, y1 - y0):.4f} "
            f"fill=({(x1 - x0) / image.width:.3f},{(y1 - y0) / image.height:.3f}) "
            f"touch={touch or '-'} crop_tight={crop_tight}",
            flush=True,
        )
        panel_path = OUT_DIR / f"panel{index:02d}.png"
        try:
            image.convert("RGB").save(panel_path)
            print(f"[observe {index}]   wrote {panel_path}", flush=True)
        except OSError as exc:
            print(f"[observe {index}]   panel write failed: {exc}", flush=True)
        return image

    proof_composite.figure_to_image = probe
    print(
        f"[observe] hook installed; backend={matplotlib.get_backend()} "
        f"rc_figure.dpi={matplotlib.rcParams['figure.dpi']}",
        flush=True,
    )


if _is_main_process():
    try:
        _install()
    except Exception:
        traceback.print_exc()
