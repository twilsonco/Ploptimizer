"""Simple grid-fill layout engine (no ``rectpack``) for ``*-simple`` modes.

``layout: columns-simple`` / ``layout: rows-simple`` reproduce the VisionPro
"Multiples" (EngraveLab "Badges") behavior: labels are placed one at a time
in strict content order on a flush grid, never rotated, with no bin-packing
optimization. ``columns-simple`` fills each column top-to-bottom before
extending rightward; ``rows-simple`` fills each row left-to-right before
extending downward.

The only "optimization" is the overlap guard: a column spans the widest
label placed in it (a row spans the tallest), fixed for the column's whole
length, so a column mixing 1x3 and 1x4 labels starts the next column at
x=4 for every label in it. The first label that no longer fits the current
column (resp. row) opens a new one; a label that no longer fits the plate
opens the next plate (leftover entries surface through the caller's
:class:`~plt_optimizer.generate.packing.layout.LayoutFitError` paths).

Round labels are exempt from this engine: :mod:`plt_optimizer.generate.packing.layout`
routes them to the ellipse pipeline regardless of the fill-order mode.

A label may declare ``order`` to take over the head of that sequence (see
:attr:`plt_optimizer.generate.schema.LabelSpec.order`): entries are ranked by
their label's declared ``order`` ascending, then by content order, so the
lowest rank takes the plate's first slot and labels that declare nothing keep
the historical behavior. ``order`` is honoured here and nowhere else, which is
why the schema rejects it on a bin-packed job.

The engine consumes the same ``_RectEntry`` tuples the ``rectpack`` passes
build (real space, no transposition) and emits the same
:class:`~plt_optimizer.generate.packing.layout.PackedPlate` /
``PackedLabel`` objects, so plate assembly, pinning, material partitioning
and clearance shifting are unchanged downstream.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence

from plt_optimizer.generate.packing.layout import (
    PackedLabel,
    PackedPlate,
    _RectEntry,
)
from plt_optimizer.generate.schema import LayoutMode
from plt_optimizer.generate.tool_options import ToolOptionBlock

# Float-noise tolerance for fit comparisons, inches. Placements accumulate
# cursor offsets, so an exact stack of e.g. 16 x 1.0in labels can sum to
# 16.000000000000002; a strict ">" would then open a phantom column.
_FIT_EPS: float = 1e-9


def _placement_rank(entry: _RectEntry) -> tuple[int, int, int]:
    """Build the fill-order rank of one entry (see ``LabelSpec.order``).

    Labels declaring ``order`` fill the plate first, ascending; labels that
    omit it follow in content order, so a job that declares nothing reproduces
    the historical pure content order exactly. Equal ranks keep content order.

    Args:
        entry: The ``(width, height, rid)`` tuple being ranked. The rid
            payload carries the source label (for its declared ``order``) and
            the pre-pack content index, which is why a label's own ``count`` /
            ``replacement_text_file`` instances keep their expansion order.
            The source label is optional — synthetic entries built straight in
            tests (and any future caller that only needs geometry) carry no
            label, so they read as undeclared.

    Returns:
        A ``(declared, order, content_index)`` key: declared ranks sort
        ahead of undeclared ones, declared ranks by value, everything else by
        content index.
    """
    _width, _height, (_rect_id, source_label, _pack_width, seq) = entry
    order = source_label.order if source_label is not None else None
    if order is None:
        return (1, 0, seq)
    return (0, order, seq)


def _place(
    plate: PackedPlate,
    entry: _RectEntry,
    x: float,
    y: float,
    left_clearance: float,
    top_clearance: float,
) -> None:
    """Append one unrotated placement to a plate.

    Args:
        plate: The plate receiving the label.
        entry: The ``(width, height, rid)`` tuple being placed.
        x: Usable-area x offset of the label's top-left corner, inches.
        y: Usable-area y offset (y-down device frame), inches.
        left_clearance: Plate left-edge clearance added to every placement.
        top_clearance: Plate top-edge clearance added to every placement.
    """
    width, height, (rect_id, source_label, _pack_width, _seq) = entry
    plate.labels.append(
        PackedLabel(
            label_id=rect_id,
            x=x + left_clearance,
            y=y + top_clearance,
            width=width,
            height=height,
            rotated=False,
            source_label=source_label,
        )
    )


def pack_simple_grid(
    entries: Sequence[_RectEntry],
    bin_specs: Sequence[tuple[float, float, str]],
    layout: LayoutMode,
    clearances: Optional[Mapping[str, tuple[float, float]]] = None,
    material: Optional[str] = None,
    materials: Optional[Mapping[str, Optional[str]]] = None,
    tool_options: Optional[ToolOptionBlock] = None,
    tool_options_map: Optional[Mapping[str, Optional[ToolOptionBlock]]] = None,
    label_spacing: float = 0.0,
) -> list[PackedPlate]:
    """Grid-fill entries onto plates in strict content order.

    Mirrors the contract of
    :func:`~plt_optimizer.generate.packing.layout._pack_group`: one
    declaration-ordered group of same-mode plates is filled greedily;
    labels that no plate can host are left unpacked (the caller reports
    the leftover). Coordinates are the packer-space usable-area frame
    (origin at the usable area's top-left, y-down), shifted by each
    plate's clearances exactly like ``_extract_packed_plates``.

    Args:
        entries: Real-space ``(pack_width, pack_height, rid)`` tuples in
            content order. Re-ranked by :func:`_placement_rank` before the
            first placement, so a label declaring ``order`` reaches the head
            of the sequence (see :attr:`LabelSpec.order`).
        bin_specs: ``(width, height, bid)`` plates sharing this simple
            fill mode, declaration order.
        layout: :attr:`LayoutMode.COLUMNS_SIMPLE` (fill each column
            top-to-bottom, then rightward) or :attr:`LayoutMode.ROWS_SIMPLE`
            (fill each row left-to-right, then downward).
        clearances: Optional bin-id to ``(left_clearance,
            top_clearance)`` mapping (see
            :func:`~plt_optimizer.generate.packing.layout._plate_clearances`).
        material: Stock material stamped onto every produced plate.
        materials: Optional bin-id to declared-material-spelling mapping
            (falls back to ``material``).
        tool_options: Tool-option block stamped onto every produced plate (see
            :attr:`~plt_optimizer.generate.packing.layout.PackedPlate.tool_options`).
        tool_options_map: Optional bin-id to plate block mapping (falls back to
            ``tool_options``).
        label_spacing: Minimum air, inches, to keep between labels and between
            labels and the plate edge (see
            :attr:`plt_optimizer.generate.schema.JobSpec.label_spacing`). See
            the Note below for the geometry. ``0.0`` (the default) keeps the
            historical flush grid bit-identical.

    Note:
        **Spacing.** The grid runs in a grown frame, matching the convention of
        the ``rectpack`` path (see
        :func:`~plt_optimizer.generate.packing.layout._pack_best`): every
        label's cell gains the spacing on both axes, the plate's limits gain
        HALF a spacing (exactly what the packer's bin gains), and every
        placement is pulled back by half a spacing. A band therefore holds ``k``
        labels while ``k * (size + spacing) <= plate + spacing / 2``, the last
        label's ink ends inside the plate, and the engraved result is the same
        convention on both engines -- full spacing between neighbouring ink, at
        least half a spacing at the plate edge -- so a job's spacing survives a
        ``layout`` change and both engines fill the same number of labels per
        band.

    Returns:
        The non-empty ``PackedPlate`` objects, in bin declaration order,
        each carrying its placements in content order (which is the
        reader's fill order in the device frame).

    Raises:
        ValueError: If ``layout`` is not a simple mode.
    """
    if layout not in (LayoutMode.COLUMNS_SIMPLE, LayoutMode.ROWS_SIMPLE):
        raise ValueError(f"not a simple layout mode: {layout!r}")
    column_major = layout is LayoutMode.COLUMNS_SIMPLE

    clearance_map: Mapping[str, tuple[float, float]] = clearances or {}
    material_map: Mapping[str, Optional[str]] = materials or {}
    tool_options_by_bin: Mapping[str, Optional[ToolOptionBlock]] = tool_options_map or {}
    # Cell padding, the placement inset it implies, and the plate-limit growth
    # that keeps the grid's per-band count equal to the packer's (see the Note
    # above).
    pad = max(label_spacing, 0.0)
    half_pad = pad / 2.0
    limit_pad = pad / 2.0
    # Content order is the fill order, with declared ranks jumping the queue.
    remaining: list[_RectEntry] = sorted(entries, key=_placement_rank)
    plates: list[PackedPlate] = []

    for plate_width, plate_height, bin_id in bin_specs:
        if not remaining:
            break
        left_clearance, top_clearance = clearance_map.get(bin_id, (0.0, 0.0))
        plate = PackedPlate(
            plate_id=bin_id,
            width=plate_width,
            height=plate_height,
            left_clearance=left_clearance,
            top_clearance=top_clearance,
            material=material_map.get(bin_id, material),
            tool_options=tool_options_by_bin.get(bin_id, tool_options),
        )

        # `main` is the cross-axis start of the current band (column x for
        # columns mode, row y for rows mode); `secondary` is the cursor
        # along the band (y within the column, x within the row); `extent`
        # is the widest (columns) / tallest (rows) label placed in the
        # current band, fixing its size for the whole band.
        main = 0.0
        secondary = 0.0
        extent = 0.0

        index = 0
        while index < len(remaining):
            width, height, _rid = remaining[index]
            # A label larger than the usable area never fits this plate.
            # Stop the plate here (do NOT skip ahead): content order is
            # sacred in the simple modes, so this label and every later
            # one cascade to the next plate (and finally to the caller's
            # leftover / LayoutFitError path).
            if width > plate_width + _FIT_EPS or height > plate_height + _FIT_EPS:
                break

            # `band_size` is the label's extent along the fill (secondary)
            # axis -- its height in columns mode, its width in rows mode;
            # `cross_size` is its extent along the band-start (main) axis
            # -- the width that fixes a column's size, the height that
            # fixes a row's size.
            if column_major:
                band_size, band_limit = height + pad, plate_height + limit_pad
                cross_size, cross_limit = width + pad, plate_width + limit_pad
            else:
                band_size, band_limit = width + pad, plate_width + limit_pad
                cross_size, cross_limit = height + pad, plate_height + limit_pad

            if secondary + band_size > band_limit + _FIT_EPS:
                # The label no longer fits the current band: close it
                # (fixed at the widest/tallest label it received) and
                # start the next one.
                main += extent
                secondary = 0.0
                extent = 0.0
            if main + cross_size > cross_limit + _FIT_EPS:
                # The next band itself would overflow the plate: this
                # plate is full, remaining labels cascade to the next.
                break

            x, y = (
                (main + half_pad, secondary + half_pad)
                if column_major
                else (secondary + half_pad, main + half_pad)
            )
            _place(plate, remaining[index], x, y, left_clearance, top_clearance)
            secondary += band_size
            extent = max(extent, cross_size)
            del remaining[index]

        if plate.labels:
            plates.append(plate)

    return plates
