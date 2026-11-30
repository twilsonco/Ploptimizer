"""Imported PLT toolpaths -- the geometry behind a ``toolpath`` content item.

A ``content`` entry may name a pre-existing PLT file instead of text::

    content:
      - text: "SERIAL"
      - toolpath: "art/logo.plt"
        scale: 0.5
        rotation: 90

This module owns the read/parse/transform half of that feature; it never
renders and never touches a label. :func:`load_toolpath_geometry` turns the
authored path into a :class:`ToolpathGeometry` -- arc-preserving inch-space
geometry at its final, engraved size -- which
:func:`plt_optimizer.generate.resolution.resolve_job_spec` attaches to the
resolved line and :func:`plt_optimizer.generate.label_renderer.render_label_to_plt`
draws in place of a font run.

Frame and scale contract
------------------------

* **Device scale.** A PLT file's coordinates are plotter units at
  :data:`~plt_optimizer.core.units.HPGL_UNITS_PER_INCH` (1016 units/inch, the
  scale every file this shop engraves is written in -- see
  :mod:`plt_optimizer.core.units`). They are NOT the font library's 1000-per
  design inch, which is a self-normalizing frame of its own.
* **Device frame, mirrored on import.** Engraved files -- the ones this
  pipeline emits (``label_renderer._flip_y_coordinates_in_plt``) and the
  EngraveLab sheets the font extractor reads
  (``fonts/extract_plt_fonts.py``) -- are in the device convention with ``+y``
  pointing DOWN. The render frame is ``+y`` UP (see
  :class:`plt_optimizer.generate.text_geometry.TextBlock`), so the import
  mirrors Y (which negates every arc sweep). A source file authored with
  ``+y`` up therefore imports upside-down; there is no auto-detection.
* **Transform order.** Mirror, then scale about the origin, then rotate about
  the geometry's own bounding-box center, then translate the bbox minimum to
  the origin. Uniform scale and rotation commute, and the final translation
  makes the item's bottom edge sit on the text baseline exactly like a
  descender-free line, so line stacking, alignment and margin fitting see an
  ordinary fixed-height line.
* **Rotation sign.** The YAML convention is clockwise-positive as viewed (the
  plotter convention, the same one as
  :func:`plt_optimizer.generate.vectorize.rotate_plt_content_90cw`); the
  geometry layer is counter-clockwise-positive, so the angle is negated on the
  way in.

Caching
-------

Every parse is memoized on ``(resolved path, scale, rotation)`` with no
timestamp in the key: a run reads each file once, identical input always
produces identical geometry, and :func:`clear_toolpath_cache` is the explicit
reset (a file edited in place during a long-lived ``watch`` run is picked up
after a clear, never silently mid-job).
"""

from __future__ import annotations

import functools
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Tuple

from plt_optimizer.core.parser import PLTParser
from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.generate.text_geometry import (
    ArcSeg,
    TextBlock,
    block_from_parser_paths,
)
from plt_optimizer.generate.toolpath_optimize import (
    DEFAULT_STRATEGY_NAME,
    ToolpathOptimizationStats,
    optimize_toolpath_block,
)

logger = logging.getLogger(__name__)

#: Code fallback for a ``toolpath`` item with no ``scale`` (no scaling).
DEFAULT_TOOLPATH_SCALE: float = 1.0

#: Code fallback for a ``toolpath`` item with no ``rotation`` (no rotation).
DEFAULT_TOOLPATH_ROTATION: float = 0.0

#: Code fallback for a ``toolpath`` item with no ``translate_x``/``translate_y``
#: (no offset). An offset is additive and stated in inches, so zero means the
#: item stays exactly where the alignment and the baseline ladder put it.
DEFAULT_TOOLPATH_TRANSLATE: float = 0.0

#: Code fallback for a ``toolpath`` item with no ``optimize_toolpath`` (run the
#: full stroke-level pre-pass, the feature's whole point). The schema field is
#: ``Optional[bool]`` defaulting to ``None`` -- "unset" and "explicitly true"
#: must stay distinguishable, because a declared value on a text line is a
#: schema error and a ``False`` default would make the gate reject every text
#: entry that merely inherits the field.
DEFAULT_TOOLPATH_OPTIMIZE: bool = True

#: Slack allowed between an item's size and the label's content area. A file
#: authored to the label's exact inner box lands on the boundary, and float
#: arithmetic on the 1016-unit grid must not fail the job over that.
FIT_TOLERANCE_INCHES: float = 1e-6


class ToolpathError(ValueError):
    """A ``toolpath`` content item cannot be loaded (missing file, unparseable, empty)."""


class ToolpathFitError(ToolpathError):
    """A loaded ``toolpath`` is larger than the label's content area."""


@dataclass(frozen=True)
class ToolpathGeometry:
    """One imported PLT's engraved geometry, in inches, at its final size.

    The block is in the render frame (``+y`` up, arcs native) with its bounding
    box minimum translated to the origin, so its bottom edge sits on the text
    baseline. The record is frozen and hashable: a resolved line carrying it is
    a render-cache key.

    The block is the scaled/rotated geometry ONLY -- the offsets are NOT baked
    into it, so items sharing a file and a ``scale``/``rotation`` share one
    cached parse and one placement. Consumers that measure where the ink lands
    (the fit gate, the line pitch, the renderer) apply ``translate_x`` /
    ``translate_y`` themselves; consumers that only need the shape ignore them.

    Attributes:
        block: The geometry (inches, ``+y`` up, bbox minimum at ``(0, 0)``).
        width_inches: Width AFTER ``scale``/``rotation`` (a 90-degree rotation
            of a wide logo is a tall item).
        height_inches: Height AFTER ``scale``/``rotation``.
        source: The path exactly as authored (reports, error messages).
        resolved_path: The absolute path that was read (error messages).
        stroke_count: Number of non-empty pen-down strokes (reporting).
        translate_x: Authored horizontal offset in inches, ``+`` = right on the
            engraved label (applied after ``scale``/``rotation``).
        translate_y: Authored vertical offset in inches, ``+`` = DOWN on the
            engraved label (the render frame is ``+y`` up, so the renderer
            negates it).
    """

    block: TextBlock
    width_inches: float
    height_inches: float
    source: str
    resolved_path: str
    stroke_count: int
    translate_x: float = 0.0
    translate_y: float = 0.0
    optimization: Optional[ToolpathOptimizationStats] = None

    def as_block(self) -> TextBlock:
        """Return the geometry block positioned at the origin (bbox minimum)."""
        return self.block


def resolve_toolpath_path(raw: str, base_dir: Optional[Path] = None) -> Path:
    """Resolve an authored ``toolpath`` path to the file to read.

    The rule is the one ``replacement_text_file`` uses (see
    :func:`plt_optimizer.generate.substitution._resolve_file_path`): an
    absolute path is taken as-is; a **relative path resolves against the job
    specification's directory** first, then the current working directory.
    A jobset member's toolpaths resolve against that member's own directory
    (each member is prepared from its own spec path), not the jobset's.

    Windows separators are accepted on every platform: ``art\\logo.plt`` is one
    POSIX filename, so a spec authored on the plotter PC would otherwise only
    resolve on Windows. The raw form is always tried first, so a POSIX file
    genuinely named with a backslash keeps winning.

    Args:
        raw: The path exactly as authored in the spec.
        base_dir: Directory of the job specification, or ``None`` (relative
            paths resolve against the current working directory).

    Returns:
        The path to read (existence is checked by the loader, not here).
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    if base_dir is not None:
        spec_relative = Path(base_dir) / candidate
        if spec_relative.exists():
            return spec_relative
        if "\\" in raw:
            normalized = Path(raw.replace("\\", "/"))
            spec_relative = Path(base_dir) / normalized
            if spec_relative.exists():
                return spec_relative
    if "\\" in raw:
        normalized = Path(raw.replace("\\", "/"))
        if normalized.exists():
            return normalized
    return candidate


def load_toolpath_geometry(
    raw: str,
    *,
    scale: float = DEFAULT_TOOLPATH_SCALE,
    rotation_degrees: float = DEFAULT_TOOLPATH_ROTATION,
    translate_x: float = DEFAULT_TOOLPATH_TRANSLATE,
    translate_y: float = DEFAULT_TOOLPATH_TRANSLATE,
    base_dir: Optional[Path] = None,
    label_id: str = "",
    index: int = -1,
    optimize: bool = True,
    strategy: str = DEFAULT_STRATEGY_NAME,
) -> ToolpathGeometry:
    """Read, parse and transform one imported toolpath.

    Args:
        raw: The ``toolpath`` path exactly as authored.
        scale: Uniform multiplier applied to the file's natural size
            (``1.0`` = as authored; the schema floors it at 0.01).
        rotation_degrees: Rotation in degrees, clockwise positive as viewed,
            about the geometry's bounding-box center.
        translate_x: Horizontal offset in inches recorded on the result
            (``+`` = right on the engraved label). Not baked into the block, so
            items differing only in offset share one cached parse.
        translate_y: Vertical offset in inches (``+`` = down on the engraved
            label). Same placement-time semantics as ``translate_x``.
        base_dir: Directory of the job specification (relative-path base).
        label_id: Label id, used to name the item in an error message.
        index: Index of the item in the label's ``content``, used to name it in
            an error message.
        optimize: Run the full stroke-level pre-pass
            (:mod:`plt_optimizer.generate.toolpath_optimize`) on the loaded
            geometry: every stroke becomes one routing node, the tour is
            ordered and oriented, and tip-to-tail junctions are stitched.
            ``False`` (``optimize_toolpath: false``) keeps the file's order.
        strategy: Routing strategy name for the pre-pass; the deterministic
            ``nn2opt`` default.

    Returns:
        The geometry at its final engraved size.

    Raises:
        ToolpathError: The file is missing, unreadable/unparseable, or carries
            no (or degenerate) pen-down geometry.
    """
    path = resolve_toolpath_path(raw, base_dir)
    if not path.exists():
        raise ToolpathError(
            _context(label_id, index, raw) + f" cannot be read: no such file (looked for {path})"
        )
    try:
        block, optimization = _load_transformed(
            str(path),
            float(scale),
            float(rotation_degrees),
            optimize,
            strategy,
        )
    except ToolpathError as exc:
        raise ToolpathError(_context(label_id, index, raw) + " " + str(exc)) from exc
    bounds = block.bounds()
    if bounds is None:  # pragma: no cover - _load_transformed checks first
        raise ToolpathError(_context(label_id, index, raw) + " contains no geometry")
    x_min, y_min, x_max, y_max = bounds
    stroke_count = sum(1 for stroke in block.strokes if not stroke.is_empty)
    geometry = ToolpathGeometry(
        block=block,
        width_inches=x_max - x_min,
        height_inches=y_max - y_min,
        source=raw,
        resolved_path=str(path),
        stroke_count=stroke_count,
        translate_x=float(translate_x),
        translate_y=float(translate_y),
        optimization=optimization,
    )
    logger.debug(
        "Loaded toolpath %s -> %s: %.4f x %.4f in, %d stroke(s)",
        raw,
        path,
        geometry.width_inches,
        geometry.height_inches,
        stroke_count,
    )
    return geometry


def ink_reach_ratio(
    geometry: ToolpathGeometry,
    half_width: float,
    half_height: float,
    *,
    elliptical: bool = False,
    corner_radius: float = 0.0,
    offset_x: Optional[float] = None,
    offset_y: Optional[float] = None,
) -> float:
    """Return the item's farthest ink, in units of a boundary box around it.

    The fit gate compares an item with a *shape*, not only with its bounding
    box: art authored as a circle (a round logo, a medallion) fills its box's
    edges and leaves its corners empty, so charging the box's corner against a
    round label rejects artwork that engraves well inside it. This measures the
    engraved points (arcs flattened) against the boundary itself, so ``1.0`` is
    exactly on the boundary, below is inside and above is outside -- for any of
    the label shapes.

    Args:
        geometry: The loaded item, measured about its own centre (the placement
            a centered item gets on the label).
        half_width: Half the boundary box's width in inches.
        half_height: Half the boundary box's height in inches.
        elliptical: Measure against the ellipse inscribed in the box (an
            `ellipse` label's content area) instead of a rectangle.
        corner_radius: Corner radius of a rounded-rectangle boundary; ``0.0``
            (the default) measures a plain rectangle.
        offset_x: Horizontal shift of the ink in inches, applied before the
            measurement (``+`` = right). ``None`` (the default) reads
            ``geometry.translate_x``, so a nudged item is measured where it
            engraves. The boundary is symmetric about its centre, so only the
            magnitude changes the reach.
        offset_y: Vertical shift in inches (``+`` = down on the label);
            ``None`` reads ``geometry.translate_y``.

    Returns:
        The maximum normalized distance over the ink; ``0.0`` for an item with
        no geometry, and ``0.0` half-widths when a box collapses to a line.
    """
    bounds = geometry.as_block().bounds()
    if bounds is None or half_width <= 0.0 or half_height <= 0.0:
        return 0.0
    x_min, y_min, x_max, y_max = bounds
    shift_x = float(geometry.translate_x if offset_x is None else offset_x)
    shift_y = float(geometry.translate_y if offset_y is None else offset_y)
    center_x = (x_min + x_max) / 2.0 - shift_x
    center_y = (y_min + y_max) / 2.0 + shift_y
    radius = max(0.0, min(corner_radius, half_width, half_height))
    straight_x = half_width - radius
    straight_y = half_height - radius
    reach = 0.0
    for stroke in geometry.as_block().strokes:
        for segment in stroke.segments:
            points: Iterable[complex]
            if isinstance(segment, ArcSeg):
                points = segment.flattened()  # an arc's own swept points
            else:
                points = (segment.start, segment.end)
            for point in points:
                x = abs(point.real - center_x)
                y = abs(point.imag - center_y)
                if elliptical:
                    distance = math.hypot(x / half_width, y / half_height)
                elif radius > 0.0 and x > straight_x and y > straight_y:
                    distance = math.hypot((x - straight_x) / radius, (y - straight_y) / radius)
                else:
                    distance = max(x / half_width, y / half_height)
                reach = max(reach, distance)
    return reach


def assert_fits(
    geometry: ToolpathGeometry,
    *,
    content_width: float,
    content_height: float,
    label_id: str = "",
    index: int = -1,
) -> None:
    """Require an imported item to fit inside the label's content area.

    The content area is the label inside its margins -- the same box the
    renderer aligns text lines in (rounded-rect inset included, by the caller).
    An item that does not fit is a hard error, never a silent overflow: the
    engraving would run off the label.

    Args:
        geometry: The loaded item.
        content_width: Content-area width in inches.
        content_height: Content-area height in inches.
        label_id: Label id for the message.
        index: Content index for the message.

    Raises:
        ToolpathFitError: The item is wider or taller than the content area.
    """
    over_w = geometry.width_inches - content_width
    over_h = geometry.height_inches - content_height
    if over_w <= FIT_TOLERANCE_INCHES and over_h <= FIT_TOLERANCE_INCHES:
        return
    raise ToolpathFitError(
        _context(label_id, index, geometry.source)
        + f" engraves {geometry.width_inches:.3f} x {geometry.height_inches:.3f} in "
        f"(after scale/rotation) and does not fit the label's content area "
        f"{content_width:.3f} x {content_height:.3f} in "
        f"-- it overflows by {max(over_w, 0.0):.3f} in horizontally and "
        f"{max(over_h, 0.0):.3f} in vertically. Reduce 'scale', rotate the item, "
        "enlarge the label, or reduce its margins."
    )


def clear_toolpath_cache() -> None:
    """Drop every cached toolpath parse (a test/reset hook)."""
    _load_transformed.cache_clear()


def _context(label_id: str, index: int, raw: str) -> str:
    """Return the ``Label <id> content item <index> toolpath <path>`` prefix.

    Args:
        label_id: Label id, or ``""`` when the caller has no label context.
        index: Content index, or ``-1`` when unknown.
        raw: The path exactly as authored.

    Returns:
        A message prefix ending in a space (the caller appends the problem).
    """
    parts = []
    if label_id:
        parts.append(f"Label {label_id}:")
    if index >= 0:
        parts.append(f"content item {index}:")
    parts.append(f"toolpath {raw!r}")
    return " ".join(parts)


@functools.lru_cache(maxsize=None)
def _load_transformed(
    resolved: str,
    scale: float,
    rotation_degrees: float,
    optimize: bool = True,
    strategy: str = DEFAULT_STRATEGY_NAME,
) -> Tuple[TextBlock, ToolpathOptimizationStats]:
    """Parse one file, optimize it, and apply mirror, scale, rotation, normalization.

    Memoized on the resolved path, the two transform values, and the pre-pass
    knobs (see the module docstring): identical input always yields identical
    geometry, and every item sharing a file and a transform shares one cached
    optimization. The pre-pass runs INSIDE the cached function, so the cache
    stores post-optimization geometry -- a re-resolve (a cutter-downsize retry
    runs the whole job again at 1.5x and 1.25x) and a second ``toolpath`` line
    pointing at the same file both reuse the saved tour instead of re-routing.

    Args:
        resolved: Absolute path of the file to read.
        scale: Uniform size multiplier.
        rotation_degrees: Clockwise-positive rotation in degrees.
        optimize: Run the stroke-level pre-pass on the fitted block.
        strategy: Routing strategy name for the pre-pass.

    Returns:
        ``(block, stats)`` -- the final block (inches, ``+y`` up, bbox minimum
        at the origin) and what the pre-pass did to it (zeros when declined).

    Raises:
        ToolpathError: The file cannot be parsed, or carries no engraveable
            geometry (empty, or a degenerate zero-area point cloud).
    """
    try:
        document = PLTParser().parse_file(Path(resolved))
    except Exception as exc:  # noqa: BLE001 - every parse failure is one report shape
        raise ToolpathError(f"cannot be parsed as PLT/HPGL: {exc}") from exc

    # Device plotter units -> inches, arcs preserved (never the font library's
    # 1000-per-design-inch frame).
    block = block_from_parser_paths(document.stroke_paths, scale=1.0 / HPGL_UNITS_PER_INCH)
    if block.is_empty():
        raise ToolpathError("contains no pen-down geometry")

    # Device frame (+y down) -> render frame (+y up); arc sweeps negate.
    block = block.mirrored_y(0.0)
    if scale != 1.0:
        block = block.scaled(scale)
    if rotation_degrees:
        bounds = block.bounds()
        if bounds is None:  # pragma: no cover - is_empty checked above
            raise ToolpathError("contains no geometry to rotate")
        x_min, y_min, x_max, y_max = bounds
        pivot = complex((x_min + x_max) / 2.0, (y_min + y_max) / 2.0)
        # Geometry rotates counter-clockwise positive; the item is clockwise.
        block = block.rotated(-rotation_degrees, pivot)

    bounds = block.bounds()
    if bounds is None:  # pragma: no cover - is_empty checked above
        raise ToolpathError("contains no geometry")
    x_min, y_min, x_max, y_max = bounds
    if (x_max - x_min) <= 0.0 and (y_max - y_min) <= 0.0:
        raise ToolpathError("contains no engraveable geometry (every stroke is a point)")
    # The item's bottom-left corner becomes the origin: its bottom edge sits on
    # the text baseline, like a descender-free line.
    block = block.translate(-x_min, -y_min)

    # The full stroke-level pre-pass (docs/TODO.md:194). Deliberately last: the
    # tour is over the geometry the item will actually engrave, and the block
    # bounding box is invariant under it (reversal is direction-only,
    # permutation moves whole strokes), so normalizing first costs nothing.
    # Fail-open by contract -- a routing problem must never fail a job, so any
    # escape from the optimizer degrades to the file's own stroke order.
    try:
        return optimize_toolpath_block(
            block,
            file=resolved,
            enabled=optimize,
            strategy=strategy,
        )
    except Exception as exc:  # noqa: BLE001 - a pre-pass failure is never a job failure
        logger.warning(
            "toolpath pre-pass: skipped for %s (%s); using the saved stroke order",
            resolved,
            exc,
        )
        return block, ToolpathOptimizationStats(
            file=resolved,
            enabled=False,
            strokes_before=len(block.strokes),
            strokes_after=len(block.strokes),
            skipped=("prepass_failed",),
        )
