r"""Job usage metrics for the ``generate`` pipeline's production report.

The generation report (:mod:`plt_optimizer.generate.generation_report`) answers
*what the pipeline decided* (compression, cutter downsizes, warnings). This
module answers the shop-floor question the same run leaves behind: *what did the
job consume* -- how many labels, characters, drill holes, how much material, and
how far the tool actually travelled.

One entry point, :func:`build_usage_stats`, turns the objects the export already
leaves behind into the ``usage`` block of ``report.json`` (and the ``Job usage``
section of ``summary.txt``). It measures, it does not model: nothing here is
emitted, so generated PLT/PDF bytes stay byte-identical.

Metric sources
--------------

* **Counts** (labels, characters, holes, cutters, sizes, materials) come from
  the resolved specs -- design intent, so every multi-up copy is counted --
  together with the packed placements and the per-line scale factors.
* **Material** is the plate area consumed: the plate's usable size plus its
  clearances, i.e. the sheet the shop cuts, grouped by the plate's stock
  material. The labels' nominal (spec ``width x height``) area is reported
  alongside; the gap between the two is the packer's waste, and for round
  labels the corners the packer cannot use. Every ``total`` / ``by_material``
  row also carries the **sheet decomposition** (:func:`_sheet_terms`:
  ``sheet_sq_in`` / ``sheet_dims`` for the one sheet size, ``usable_sq_in``,
  ``clearance_sq_in`` / ``clearance_pct``, ``coverage_pct``,
  ``usable_coverage_pct``) next to its ``plates`` count, so a per-sheet area can
  never be read as a job total (see the multi-plate note on
  :func:`_material_usage`).
* **Weight is estimated, not measured**: each label instance's nominal area
  times the ``material_weight_per_square_inch`` (lb/in\u00b2) of the plate it sits
  on, so it answers "what do the labels I just engraved weigh". The density is
  opt-in (``job-config.json`` default -> job -> plate); unconfigured it reports
  ``available: false`` with ``null`` numbers, never a zero weight.
* **Tool distance is measured from the emitted per-cutter PLT files** with the
  production HPGL parser, so it is exact machine truth: post-optimization rapid
  travel, relief passes, borders, and drill holes all included. Plan-derived
  distances would report pre-optimization air travel (overstated) and miss the
  relief passes, which are injected into the plate content *after* the render
  and pack stages.
* **Run time is estimated from the same tool options the headers were written
  with**, per file: a file that declares its own ``tool_options`` block (a content
  line engraved at its own speed is written to a file of its own) is billed at
  the rates that block resolves to, above its plate's block, above the job's, and
  every file whose model differs from its plate's is printed in
  ``time.model_by_file`` so its seconds stay reproducible.

Per-label attribution
---------------------

The packer records every placement as a ``PackedLabel`` rect in inches, and
:func:`~plt_optimizer.generate.vectorize.assemble_plt_from_rendered_labels`
lands that label on the plate with a plain **additive** translate of the
placement offset - no mirror, no Y flip (``[x, x + H] x [y, y + W]`` for a
sideways placement) - so a placement's slot is exactly
``[x, x + width] x [y, y + height]`` in the same device plotter-unit frame the
written files use. Rotation, the plate origin shift and the plate's Y direction
are applied by production code; nothing here re-derives a coordinate transform.

Distance is attributed **per segment**, not per path: the sweep and merge
optimizers routinely join contours that were laid out apart, so one parsed path
can carry geometry belonging to several labels, and a label whose content
overruns its reserved box straddles its neighbours. A cutting segment follows
the slot containing its midpoint, a rapid lead follows its destination (that is
the label the tool is travelling TO), and the inter-path gap the point the tool
arrived at. A segment no slot explains is reported under ``unattributed`` --
never silently dropped - so the per-label rows always sum to the file totals.

The border/hole split of a ``bh`` file comes from the combined content's pen
layers (:data:`LAYER_BOUNDARY` / :data:`LAYER_HOLES`), keyed by stroke
signature, because the per-cutter files carry no ``SP`` pen selects.

Determinism
-----------

Every bucket list is ordered by count (descending) then key (ascending), and
every float is rounded to :data:`USAGE_FLOAT_DECIMALS`, so two identical runs
produce byte-comparable JSON.

Key identity
------------

Two label keys appear throughout, and both are stable across runs of an
unchanged spec, which is what lets the shop diff one job's ``usage`` blocks
plot per-label distance over time:

* **spec id** - the resolved label's ``id``, the design. A label that declares
  ``id`` in the YAML keeps it; one that does not (a root-level job, ``JobSpec``
  has no ``id`` field) gets ``label_{sha256}`` from
  :func:`plt_optimizer.generate.resolution.generate_label_id`, a digest of the
  label's own content. Provenance is ``ResolvedLabel.key_source``. It is the row
  key of ``characters.by_label``, ``holes.by_label`` and ``weight.by_label``, it
  is ``label_id`` on a ``time.by_spec`` row, and ``distance.by_label`` /
  ``time.by_label`` carry it as ``spec_id``.
* **placement id** (``label_id`` on a ``distance`` / ``time`` row) - one
  ``PackedLabel`` instance, ``"{spec_id}_{i}"`` for a multi-copy label. It is the
  key of the ``jobset.job_of_label`` side table, so it stays per-copy.

The distance / time sections are per-copy because they measure the emitted
files, and a copy that was not packed has no travel to attribute. Each of those
rows also carries its ``spec_id``, so per-design accounting is a join away. A
plate edit (adding a copy, resizing the sheet) re-keys only the placement rows
it moves; the spec key of every label already accounted for is unchanged.

Layout fingerprint
------------------

A stable key says nothing about the GEOMETRY a per-label row was attributed
through, so ``usage.layout`` also carries a fingerprint of the slot layout:
:func:`layout_fingerprint` digests every plate number with every placement's slot
(label id, spec id, device-unit ink rectangle, orientation) in packing order, and
:func:`plate_fingerprint` digests one plate's slots without its number. Each
``layout.by_plate`` row carries the plate's fingerprint; ``layout.total`` carries
the fingerprint of the ATTRIBUTION pool - the slots the strokes were resolved
against, which for a jobset member is the batch's pool, not the member's own
renumbered plates.

The contract is a gate, not a metric: two runs whose ``layout.total.fingerprint``
agree read the same slots, so their ``distance.by_label`` / ``time.by_label`` /
``by_plate`` rows are comparable run over run. A fingerprint that differs says the
layout moved (plate size, ``label_spacing``, ``allow_rotation``, a label that
changed size, a copy added) - and a per-label diff between the two runs is then a
LAYOUT change, not a consumption change. A plate's own size and material are
deliberately NOT digested: neither moves a slot, so digesting them would flag
joins that are valid. See the shop-facing statement in
``docs/skills/engraving-jobs/running-and-troubleshooting/references/semantics.md``.

Travel that survives a re-layout
--------------------------------

``distance.by_label[].rapid`` is a TOUR number -- the air travel the plate's route
spent reaching that copy -- so moving the copy moves the number (three copies of
one design measured 0.32 / 3.88 / 4.29 in on one plate and 1.85 / 1.92 / 4.71 in
on a sheet 2 inches wider, same art, same ids). :func:`measure_label_travel`
therefore splits every row's travel into the parts of :data:`NORM_FIELDS`:
``own_cutting`` (the row's own art, with the sheet's furniture billed to
:data:`PLATE_FRAME_LABEL`), ``rapid_intra`` (pen-up hops that lifted from and
landed inside the row's footprint -- the gaps the art itself owes, charged at
ARRIVAL so a merged chain that spans labels splits by segment), and
``tour_share`` (the plate's remaining rapid, apportioned across its rows in
proportion to their own cutting). ``travel_normalized_in`` is their sum, and
``distance.by_design_travel`` reports it per DESIGN -- summed over copies and over
plates, deliberately with no plate and no material key, because a design that
moves sheets is the same design and a repack renumbers its copies.

The split re-projects measured travel; it never models it. ``rapid_intra`` +
``tour_share`` + ``unattributed.rapid`` is the job's ``rapid``, and every counter
still reconciles with ``distance.total``. What it makes layout-proof is
ATTRIBUTION -- which segments and which hops are billed to which row. It cannot
make the ART layout-proof, because the core optimizer's sweep and merge passes
join and de-duplicate strokes that lie close together, and "close together" is a
fact about where the packer put the copies: measured on
``tests_deps/expr_twin_decimal_spec.yaml`` (three copies of one design on one
12x12 plate, copies touching), a 14x10 plate moves the design's ``own_cutting``
51.3462 -> 47.8547 in, and the PLT really does contain that much less cutting, so
a row that follows the number down is accounting correctly. On a job whose copies
never touch (the 23-design production job) the same edits move every design row by
exactly 0.0 while the raw ``rapid`` of the same rows moves 2.3-4.3 in. Pinned by
``tests/test_usage_relayout.py``, recorded in
``tests_deps/usage_relayout_baseline.json``, and re-measurable on any job with
``python -m scripts.usage_relayout_harness --spec <job.yaml>``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from plt_optimizer.core.models import (
    ArcSegment,
    PLTDocument,
    Segment,
    StrokePath,
)
from plt_optimizer.core.parser import PLTParser
from plt_optimizer.core.units import inches_to_units, units_to_inches
from plt_optimizer.generate.markup import TOOLPATH_MARKER
from plt_optimizer.generate.resolution import ResolvedLabel, hole_engraved_radius
from plt_optimizer.generate.tool_options import (
    CUTTER_CLASSES,
    ToolOptionBlock,
    ToolOptionKey,
    resolve_tool_option_values,
    tool_options_key,
)
from plt_optimizer.generate.vectorize import (
    LAYER_BOUNDARY,
    LAYER_HOLES,
    _class_tool_block,
    _cutter_token_to_inches,
    _format_material_tag,
    _parse_plt_stem,
    extract_pens_from_plt_text,
)

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Public constants (part of the report's contract)
# --------------------------------------------------------------------------

#: Number of decimals every float in the ``usage`` block is rounded to. Keeps
#: two identical runs byte-comparable (mirrors the report's ``FLOAT_DECIMALS``).
USAGE_FLOAT_DECIMALS: int = 6

#: Square inches per square foot.
SQ_IN_PER_SQ_FT: float = 144.0

#: Ounces per pound (the weight block reports both units).
OZ_PER_LB: float = 16.0

#: Inches per foot (distances are reported in inches with a foot conversion).
IN_PER_FT: float = 12.0

#: Stroke classes. Text-layer strokes of a relief label are
#: :data:`RELIEF_CLASS` because the relief passes share the text cutter's pen
#: layer with plain text layers -- the owner label is what tells them apart.
TEXT_CLASS: str = "text"
RELIEF_CLASS: str = "relief"
BORDER_CLASS: str = "borders"
HOLE_CLASS: str = "holes"
UNATTRIBUTED_CLASS: str = "unattributed"

#: ``usage.by_job`` row key for a file no jobset member owns. A jobset names
#: every file's owner, so this only appears when ownership is incomplete - and
#: it keeps ``sum(by_job) == distance.total`` an identity instead of a leak.
UNATTRIBUTED_JOB: str = "unattributed"

#: Attribution id of the toolpath that engraves the **sheet** - a plate border
#: or a registration mark drawn outside every placement slot. Like a real
#: placement it is a key of the ``job_of_label`` side table, whose plate-frame
#: entry names the member that physically produced it (the owner of plate 1).
#: Charging it there instead of to :data:`UNATTRIBUTED_JOB` is what makes a
#: member measured from its own files equal the batch's row for that member:
#: the plate-level travel is present in whichever member's file the emitter
#: wrote it, and the per-job split must not depend on that accident.
PLATE_FRAME_LABEL: str = "__plate_frame__"

#: ``scope`` on a ``usage.distance.by_label`` row of a placed design: the row is
#: one copy on one sheet, and its ``label_id`` is the placement id.
LABEL_SCOPE: str = "label"

#: ``scope`` on a ``usage.distance.by_label`` row whose travel belongs to the
#: design (``plate_frame``) or to a plate (``plate_total``) rather than to one
#: placed copy. Every row carries the key explicitly, so a consumer never has to
#: infer a row's grain from the absence of a field.
PLATE_ART_SCOPE: str = "plate_art"

#: ``scope`` on a per-plate row of ``usage.distance.by_plate``.
PLATE_TOTAL_SCOPE: str = "plate_total"

#: ``scope`` on a row of ``usage.distance.by_design_travel``: one DESIGN, summed
#: over its copies and its plates. A ``by_label`` row is one placed copy and
#: carries the ``plate`` it sits on, so joining a history on it breaks the moment
#: the job re-packs; this row carries no plate and no stock by construction, and
#: its travel is the part whose ATTRIBUTION a re-layout cannot move (the emitted
#: art is the art -- see the module docstring's caveat).
DESIGN_SCOPE: str = "design"

#: Human-readable meaning of :data:`PLATE_FRAME_LABEL`, emitted on the row so a
#: report reads without a lookup: the plate's own border and registration marks.
PLATE_FURNITURE_TEXT: str = "plate border and registration marks"

#: Padding of a plate-frame contour's box, in inches. The attribution point is
#: the cutting segment's midpoint, which lies on the contour; the padding only
#: has to absorb the cutter radius and the plate's own inset.
PLATE_FURNITURE_BAND_IN: float = 0.25

#: Every stroke class, in report order. ``by_class`` always carries all of
#: them: a legitimate zero is information, a missing bucket is a bug.
DISTANCE_CLASSES: Tuple[str, ...] = (
    TEXT_CLASS,
    RELIEF_CLASS,
    BORDER_CLASS,
    HOLE_CLASS,
    UNATTRIBUTED_CLASS,
)

PLATE_FRAME_PAD_IN: float = 0.05

#: Per-cutter file layer kinds (the ``_<kind>_`` token of the file name).
KIND_TEXT: str = "txt"
KIND_STRUCTURAL: str = "bh"
KIND_BORDERS: str = "b"
KIND_HOLES: str = "h"

#: The structural kinds: the combined borders-and-holes file and the two files
#: a label's ``borders_holes_output`` mode splits it into. All three engrave
#: with the boundary/hole tool, so every structural measurement (border-vs-hole
#: stroke classes, plate-frame furniture, feed rate) treats them alike.
STRUCTURAL_KINDS: frozenset[str] = frozenset({KIND_STRUCTURAL, KIND_BORDERS, KIND_HOLES})

#: Label placement slot padding, in inches. Relief islands, descender relief,
#: and the cutter radius can push a stroke a hair outside the nominal
#: ``width x height`` box; the padding absorbs that without ever reaching a
#: neighbouring slot (the packer keeps a larger gap than this).
SLOT_TOL_IN: float = 0.02

#: How far a segment's measured **point** may sit outside every slot and still
#: be attributed to the nearest one, in inches. A stroke can legitimately
#: overhang (a relief pass covering the whole island, a descender relief, a
#: cutter-radius bleed). Anything further out - a full-plate border, a drill
#: guide, geometry the packer never placed - is charged to
#: :data:`UNATTRIBUTED_CLASS` instead of being silently dumped on the closest
#: label.
SLOT_CENTRE_TOL_IN: float = 0.25

#: Scheme tag mixed into every layout fingerprint. Bumping it re-keys every
#: fingerprint at once, exactly as
#: :data:`plt_optimizer.generate.resolution.LABEL_ID_SCHEME` does for label ids:
#: a report whose fingerprint predates the current scheme is a report of a layout
#: digested under the old one, so a cross-run join must not be attempted.
LAYOUT_FINGERPRINT_SCHEME: str = "plt-usage-layout/1"

#: Prefix of a fingerprint value, so the token in a report is self-describing
#: beside a label id (``label_...``) and cannot be pasted into the wrong join.
LAYOUT_FINGERPRINT_PREFIX: str = "lay_"

#: Hex characters kept from the digest - the same width as a label id. Collision
#: space is not the goal here; a short, stable token to diff two reports on is.
LAYOUT_FINGERPRINT_DIGEST_CHARS: int = 8

#: Decimals kept of a slot's DEVICE-UNIT coordinates before digesting. One plotter
#: unit is 0.025 mm, so this rounds at a thousandth of a plotter step: orders of
#: magnitude below any packing jitter, and enough to absorb float noise in
#: :func:`~plt_optimizer.core.units.inches_to_units` without ever merging two
#: slots an operator could distinguish.
LAYOUT_FINGERPRINT_DECIMALS: int = 3

#: Placeholder for "no cutter size recorded" in the cutter buckets (a stem the
#: file-name cap truncated, or a file that does not follow the naming scheme).
UNKNOWN_CUTTER: str = "unknown"

#: Bucket key of a per-cutter file whose plate could not be resolved.
UNRESOLVED_PLATE: int = -1

#: Maximum number of per-label distance rows listed in ``summary.txt``
#: before the list is truncated with a pointer to ``report.json`` (mirrors
#: ``generation_report.SUMMARY_FINDING_LIMIT``).
SUMMARY_USAGE_LABEL_LIMIT: int = 50

#: Rendered for a metric that is legitimately absent (``None`` in JSON).
MISSING_TEXT: str = "n/a"

#: The five operation types the run-time estimate is decomposed into. Every
#: ``time`` bucket row carries one entry per name, in this order.
TIME_OPERATIONS: Tuple[str, ...] = ("cutting", "rapid", "plunge", "z_up", "dwell")

#: Registry key of the per-layer XY cutting feed (``VS``), in inches/sec. The
#: time model needs the same names the shop's ``tool_options`` registry uses
#: (see docs/TODO.md), so they are constants: a shop that renamed a key edits
#: them here and the estimate degrades to "not estimable" with a log line.
CUTTING_VELOCITY_KEY: str = "cutting_velocity"
PLUNGE_VELOCITY_KEY: str = "plunge_velocity"
Z_CLEARANCE_KEY: str = "z_clearance"
Z_UP_VELOCITY_KEY: str = "z_up_velocity"
DWELL_TIME_KEY: str = "dwell_time"

#: ``tool_options`` layer of a per-cutter file, keyed by the file name's
#: ``kind`` token - identical to the ``plt_type`` the export passes to
#: :func:`~plt_optimizer.generate.tool_options.generate_tool_option_headers`
#: (``_txt_`` files are text, ``_bh_``/``_b_``/``_h_`` files are borders/holes), so
#: the estimate reads the same dual defaults the file was emitted with.
PLT_TYPE_BY_KIND: Dict[str, str] = {
    KIND_TEXT: "text",
    KIND_STRUCTURAL: "borders_holes",
    KIND_BORDERS: "borders_holes",
    KIND_HOLES: "borders_holes",
}

#: Milliseconds per second, for the ``ms``-unit options (``ZO105``/``ZO124``).
MS_PER_SECOND: float = 1000.0


# --------------------------------------------------------------------------
# Geometry helpers (device plotter units)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Rect:
    """An axis-aligned rectangle in device plotter units.

    Attributes:
        x_min: Left edge.
        y_min: Bottom edge (the PLT Y axis runs up).
        x_max: Right edge.
        y_max: Top edge.
    """

    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @property
    def area(self) -> float:
        """Return the rectangle's area in square plotter units."""
        return max(0.0, self.x_max - self.x_min) * max(0.0, self.y_max - self.y_min)

    @property
    def center(self) -> Tuple[float, float]:
        """Return the rectangle's centre point."""
        return ((self.x_min + self.x_max) / 2.0, (self.y_min + self.y_max) / 2.0)

    def padded(self, amount: float) -> _Rect:
        """Return the rectangle grown by ``amount`` on every edge.

        Args:
            amount: Padding in plotter units.

        Returns:
            The grown rectangle.
        """
        return _Rect(
            x_min=self.x_min - amount,
            y_min=self.y_min - amount,
            x_max=self.x_max + amount,
            y_max=self.y_max + amount,
        )

    def covers(self, other: _Rect) -> bool:
        """Return whether this rectangle fully contains ``other``.

        Args:
            other: The rectangle to test.

        Returns:
            True when ``other`` lies entirely inside this rectangle.
        """
        return (
            self.x_min <= other.x_min
            and self.x_max >= other.x_max
            and self.y_min <= other.y_min
            and self.y_max >= other.y_max
        )

    def pieces_excluding(self, holes: Sequence[_Rect]) -> List[_Rect]:
        """Return this rectangle minus ``holes`` (see :func:`_exclude`)."""
        return _exclude(self, holes)


@dataclass(frozen=True)
class _Slot:
    """One label placement together with its device-unit slot rectangle.

    Attributes:
        label_id: Placement id (what the packer records -- the spec id for a
            single-copy label, the instance id for a multi-up label).
        spec_id: The resolved label's spec id.
        rect: The slot rectangle in device plotter units.
        is_relief: Whether the placed label is relief-engraved.
    """

    label_id: str
    spec_id: str
    rect: _Rect
    is_relief: bool


@dataclass
class _PlateFrame:
    """The attribution index for one plate.

    Attributes:
        plate_number: The 1-based plate number.
        material: The plate's stock material name (``None`` = the plate
            carries no material).
        slots: The placement slots, in packing order.
        stroke_class: Stroke signature to :data:`BORDER_CLASS` /
            :data:`HOLE_CLASS`, used to split a ``bh`` file's travel (the
            per-cutter files carry no ``SP`` pen selects).
        plate_frame: The sheet's furniture band - the padded bounding box of
            every structural contour, with the padded placement slots cut out
            of it. What is left is the strip the plate's own border and
            registration marks are drawn in, outside every label. Travel on it
            is plate-level: it is charged to :data:`PLATE_FRAME_LABEL`, which
            keeps it out of the per-label attribution without leaving the
            totals. It is one band (not one box per contour) because a mark is
            not always inside the contour it touches: the sheet's border is
            engraved 0.01in in from the stock edge while a registration mark's
            tail runs to the edge itself, so a per-contour box would put part
            of the same mark inside the sheet and part of it outside - and a
            point test that answers "is this stroke the sheet's furniture?"
            must not depend on which point of the stroke is asked about.
    """

    plate_number: int
    material: Optional[str] = None
    slots: List[_Slot] = field(default_factory=list)
    stroke_class: Dict[Tuple[Any, ...], str] = field(default_factory=dict)
    plate_frame: List[_Rect] = field(default_factory=list)


def _path_signature(path: StrokePath) -> Tuple[Any, ...]:
    """Return a hashable geometry signature of a stroke path.

    Two paths that draw the same contour carry the same signature, which is how
    a stroke read back from a written per-cutter file is matched to the layer it
    came from in the plate's combined content. The values are produced by the
    same parser on both sides, so they compare exactly.

    Args:
        path: The parsed stroke path.

    Returns:
        The path's geometry signature.
    """
    parts: List[Any] = []
    if path.pen_up_position is not None:
        parts.append(("PU", path.pen_up_position.x, path.pen_up_position.y))
    for seg in path.segments:
        if isinstance(seg, ArcSegment):
            parts.append(
                (
                    "AA",
                    seg.start.x,
                    seg.start.y,
                    seg.center.x,
                    seg.center.y,
                    seg.end.x,
                    seg.end.y,
                    seg.sweep_angle,
                    seg.is_cutting,
                )
            )
        else:
            parts.append(
                (
                    "PD",
                    seg.start.x,
                    seg.start.y,
                    seg.end.x,
                    seg.end.y,
                    seg.is_cutting,
                )
            )
    return tuple(parts)


def _structural_classes(combined: str) -> Dict[Tuple[Any, ...], str]:
    """Split a plate's combined content into border and hole stroke classes.

    Args:
        combined: The plate's combined (all pens) PLT content.

    Returns:
        A mapping of stroke signature to :data:`BORDER_CLASS` /
        :data:`HOLE_CLASS`. The border layer is read last, so a contour drawn in
        both layers keeps its border class (borders are engraved before the
        punches, and a pen-2 rectangle is never a drill hole).
    """
    parser = PLTParser()
    classes: Dict[Tuple[Any, ...], str] = {}
    for path in parser.parse_string(
        extract_pens_from_plt_text(combined, [LAYER_HOLES])
    ).stroke_paths:
        classes[_path_signature(path)] = HOLE_CLASS
    for path in parser.parse_string(
        extract_pens_from_plt_text(combined, [LAYER_BOUNDARY])
    ).stroke_paths:
        classes[_path_signature(path)] = BORDER_CLASS
    return classes


def _exclude(box: _Rect, holes: Sequence[_Rect]) -> List[_Rect]:
    """Split ``box`` into the rectangles that no entry of ``holes`` covers.

    A partition by the holes' edge coordinates: every cell of the grid is
    either fully inside one hole (dropped) or fully outside all of them
    (kept), so the union of the result is exactly ``box`` minus the holes and
    no cell straddles a hole boundary.

    Args:
        box: The rectangle to cut.
        holes: The rectangles to remove from it.

    Returns:
        The axis-aligned pieces of ``box`` that no hole covers.
    """
    xs = {box.x_min, box.x_max}
    ys = {box.y_min, box.y_max}
    for hole in holes:
        for value in (hole.x_min, hole.x_max):
            if box.x_min < value < box.x_max:
                xs.add(value)
        for value in (hole.y_min, hole.y_max):
            if box.y_min < value < box.y_max:
                ys.add(value)
    xs_sorted = sorted(xs)
    ys_sorted = sorted(ys)
    pieces: List[_Rect] = []
    for x_index in range(len(xs_sorted) - 1):
        for y_index in range(len(ys_sorted) - 1):
            cell = _Rect(
                xs_sorted[x_index],
                ys_sorted[y_index],
                xs_sorted[x_index + 1],
                ys_sorted[y_index + 1],
            )
            if cell.area <= 0.0:
                continue
            if any(hole.covers(cell) for hole in holes):
                continue
            pieces.append(cell)
    return pieces


def _plate_frame_rects(
    combined: str,
    stroke_class: Mapping[Tuple[Any, ...], str],
    slots: Sequence[_Slot],
    plate_size: Optional[Tuple[float, float]] = None,
) -> List[_Rect]:
    """Box the structural contours that belong to the sheet, not to a label.

    A plate can carry its own border and registration marks: contours drawn in
    the boundary/hole layers outside every placement slot. They are the plate's
    furniture, so the travel that engraves them belongs to no label - and, in a
    jobset, to no member. Identifying them keeps a member measured from its own
    files on the same footing as the batch's per-member rows.

    The band's outer box is the SHEET, never the content that is being measured
    through it. A jobset member is measured from a slice of the sheet's
    structural content, so a box fitted to that slice stops at the slice: a
    registration mark in a corner no member's slice covers would be furniture
    for the batch view and a mystery stroke for the member, and the member
    reports would stop adding up to the batch (see
    :func:`plt_optimizer.generate.jobset_report.build_job_usage`, which hands
    every member the batch's plate objects for exactly this reason).

    Args:
        combined: The plate's combined (all pens) PLT content.
        stroke_class: The plate's structural signature map (see
            :func:`_structural_classes`).
        slots: The plate's placement slots.
        plate_size: The plate's size in PLOTTER UNITS (see
            :func:`_plate_size_inches`), when the plate object can say. ``None``
            falls back to boxing the content, which is the sheet for a
            full-sheet run and the measured slice for a member slice.

    Returns:
        The pieces of the padded sheet box that no padded slot covers - the
        sheet's furniture band.
    """
    if not stroke_class:
        return []
    parser = PLTParser()
    xs: List[float] = []
    ys: List[float] = []
    for path in parser.parse_string(combined).stroke_paths:
        if _path_signature(path) not in stroke_class:
            continue
        for seg in path.segments:
            if not seg.is_cutting:
                continue
            xs.extend((seg.start.x, seg.end.x))
            ys.extend((seg.start.y, seg.end.y))
    if not xs:
        return []
    pad = inches_to_units(SLOT_TOL_IN)
    slot_boxes = [slot.rect.padded(pad) for slot in slots]
    # The band spans the whole sheet (every structural contour touches it), so
    # a mark that runs from the stock edge into the border it is tied to is
    # furniture in its entirety - see :attr:`_PlateFrame.plate_frame`.
    content = _Rect(min(xs), min(ys), max(xs), max(ys))
    # The plate's own box, origin at (0, 0) like the content's. A plate that
    # cannot say its size contributes nothing, leaving the content box.
    box = content if plate_size is None else _union(content, _Rect(0.0, 0.0, *plate_size))
    # The frame is the furniture strip, never a label's interior: a plate
    # border is one contour whose box spans the whole sheet, so boxing it
    # raw would swallow every text stroke on the plate. Cut the padded
    # slots out of it - only travel outside the placements counts as
    # plate-level.
    return box.padded(inches_to_units(PLATE_FRAME_PAD_IN)).pieces_excluding(slot_boxes)


def _union(left: _Rect, right: _Rect) -> _Rect:
    """Return the smallest axis-aligned box holding both rectangles.

    Args:
        left: First rectangle.
        right: Second rectangle.

    Returns:
        Their union as one box.
    """
    return _Rect(
        min(left.x_min, right.x_min),
        min(left.y_min, right.y_min),
        max(left.x_max, right.x_max),
        max(left.y_max, right.y_max),
    )


def _plate_size_inches(plate: Any) -> Optional[Tuple[float, float]]:
    """Return a packed plate's size in plotter units, or ``None``.

    Args:
        plate: The packed plate (duck-typed: a plate that cannot say its size
            is measured through a content-fitted band).

    Returns:
        ``(width, height)`` in plotter units, or ``None`` when the plate
        carries no usable size.
    """
    width = getattr(plate, "width", None)
    height = getattr(plate, "height", None)
    if not isinstance(width, (int, float)) or not isinstance(height, (int, float)):
        return None
    if width <= 0 or height <= 0:
        return None
    return (inches_to_units(float(width)), inches_to_units(float(height)))


def _slot_rect(
    x: float,
    y: float,
    width: float,
    height: float,
    rotated: bool,
) -> _Rect:
    """Return a placement slot as a device-unit rectangle.

    The plate frame is fixed by the assembly, not probed: the renderer draws a
    label into its local ``[0, width] x [0, height]`` box (Y up, origin at the
    slot's lower-left) and
    :func:`~plt_optimizer.generate.vectorize.assemble_plt_from_rendered_labels`
    lands it with a plain additive
    :func:`~plt_optimizer.generate.vectorize.translate_plt_coordinates` of
    ``(placement.x, placement.y)`` -- no mirroring and no Y flip. So the slot of
    a placement is exactly ``[x, x + width] x [y, y + height]`` in the emitted
    content's frame, in inches.

    ``width`` / ``height`` are PLACED inches, i.e. already turned into the
    orientation the label is engraved in, so the geometry swaps nothing.
    :func:`_slots_for` passes the ink rect from :func:`placement_ink_rect`
    (the label's nominal size, swapped and centred when the placement is
    sideways). Handing this helper ``PackedLabel.width`` / ``.height`` directly
    is the slot, ``clearance / 2`` wider than the ink on every side; swapping
    those post-rotation fields on ``rotated`` -- the shape this helper had
    before -- turns the rect 90 degrees away from the ink, which mis-bills
    every stroke near a sideways label.

    Args:
        x: Slot origin X in inches (from the plate frame's origin).
        y: Slot origin Y in inches (from the plate frame's origin).
        width: The rect's width in inches, as placed (post-rotation).
        height: The rect's height in inches, as placed (post-rotation).
        rotated: Whether the packer placed the label sideways. Carried for the
            slot's identity (a sideways slot is a distinct slot) and for the
            relief-orientation rule in :func:`_slots_for`; the geometry needs it
            by no means, the size is already turned.

    Returns:
        The slot rectangle in device plotter units.
    """
    return _Rect(
        inches_to_units(x),
        inches_to_units(y),
        inches_to_units(x) + inches_to_units(width),
        inches_to_units(y) + inches_to_units(height),
    )


def placement_ink_rect(placement: Any) -> Tuple[float, float, float, float]:
    """Return the rectangle a placement's engraved content covers, in inches.

    Three frames are in play and only the middle one is the ink:

    * the label's **nominal** ``width`` / ``height`` (its own spec box);
    * the **slot** the packer reserves, ``nominal + clearance`` on each axis,
      which is what ``PackedLabel.width`` / ``.height`` carry (post-rotation);
    * the **ink** the label engraves, which is the nominal size, turned 90
      degrees when the placement is sideways and kept CENTRED in its slot.

    The last two facts come from
    :func:`~plt_optimizer.generate.vectorize.assemble_plt_from_rendered_labels`:
    a rotated content block is rewritten by
    :func:`~plt_optimizer.generate.vectorize.rotate_plt_content_90cw` to span
    ``[0, height] x [0, width]`` about the label's own centre, then translated
    by ``(placement.x, placement.y)``. Verified against engraved ink: this rect
    coincides with a rotated label's border stroke to < 0.001in, where the slot
    rect is wide by the clearance and the slot rect swapped is wide by the
    label's whole short axis.

    Use this wherever geometry is attributed to, or drawn over, a label: the
    plate proof's per-label job key (:func:`~plt_optimizer.generate.jobset.job_overlay_boxes`)
    and the usage report's slot attribution. Swapping ``PackedLabel``'s
    post-rotation size is the classic error -- it turns the box 90 degrees away
    from the ink it is meant to mark.

    Args:
        placement: A ``PackedLabel`` (duck-typed). A placement whose source
            label carries no usable size falls back to its slot, the best
            available estimate.

    Returns:
        ``(x, y, width, height)`` in inches, in the plate frame -- the same
        space the packer places labels in.
    """
    source = getattr(placement, "source_label", None)
    nominal_w = getattr(source, "width", None)
    nominal_h = getattr(source, "height", None)
    if not isinstance(nominal_w, (int, float)) or not isinstance(nominal_h, (int, float)):
        return (
            float(placement.x),
            float(placement.y),
            float(placement.width),
            float(placement.height),
        )
    span_w, span_h = (nominal_h, nominal_w) if placement.rotated else (nominal_w, nominal_h)
    if span_w <= 0.0 or span_h <= 0.0:
        return (
            float(placement.x),
            float(placement.y),
            float(placement.width),
            float(placement.height),
        )
    # Centred in the slot: the label's own box is centred inside the footprint
    # the renderer measured (that is how the content is laid out), and the
    # assembly lands that footprint on the slot origin, so any clearance the
    # packer added splits evenly. With no clearance the ink is flush with the
    # slot's origin -- which is exactly where the plotter engraves it.
    x = float(placement.x) + max(float(placement.width) - span_w, 0.0) / 2.0
    y = float(placement.y) + max(float(placement.height) - span_h, 0.0) / 2.0
    return (x, y, float(span_w), float(span_h))


def _slots_for(placements: Sequence[Any], relief_ids: FrozenSet[str] = frozenset()) -> List[_Slot]:
    """Build the slot list of one plate's placements.

    Args:
        placements: The plate's ``PackedLabel`` placements, in packing order.
        relief_ids: The spec ids the label pool marks as relief runs. A slot is
            a relief slot when its own source label says so or the pool does -
            the pool is the attribution view, which is authoritative when a
            member report resolves strokes in the batch's label set.

    Returns:
        One slot per placement, in packing order.
    """
    slots: List[_Slot] = []
    for placement in placements:
        source = getattr(placement, "source_label", None)
        ink_x, ink_y, ink_w, ink_h = placement_ink_rect(placement)
        slots.append(
            _Slot(
                label_id=str(getattr(placement, "label_id", "") or ""),
                spec_id=str(getattr(source, "id", "") or ""),
                rect=_slot_rect(
                    ink_x,
                    ink_y,
                    ink_w,
                    ink_h,
                    bool(placement.rotated),
                ),
                is_relief=bool(getattr(source, "relief_engraving", False))
                or str(getattr(source, "id", "") or "") in relief_ids,
            )
        )
    return slots


def _fingerprint_row(placement: Any) -> List[Any]:
    """Render one placement as the fingerprint digest's atomic row.

    The row is the slot the ATTRIBUTION reads, by construction: the rectangle
    comes from :func:`placement_ink_rect` and the unit conversion from
    :func:`~plt_optimizer.core.units.inches_to_units`, the same two calls
    :func:`_slots_for` / :func:`_slot_rect` use to build the slot a stroke is
    resolved against. A fingerprint that described geometry other than the
    attribution's own would gate joins on the wrong fact.

    ``is_relief`` is deliberately not part of the row: relief is a property of
    the label's content, so a label that starts engraving as relief already has a
    new spec id (and its rows are new keys, not moved ones).

    Args:
        placement: The ``PackedLabel`` to render (duck-typed, as everywhere in
            this module - a placement that cannot say its ids contributes empty
            strings, which is a fingerprint of what is knowable).

    Returns:
        ``[label_id, spec_id, x_min, y_min, x_max, y_max, rotated]`` in device
        plotter units.
    """
    source = getattr(placement, "source_label", None)
    ink_x, ink_y, ink_w, ink_h = placement_ink_rect(placement)
    x_min = inches_to_units(ink_x)
    y_min = inches_to_units(ink_y)
    return [
        str(getattr(placement, "label_id", "") or ""),
        str(getattr(source, "id", "") or ""),
        round(x_min, LAYOUT_FINGERPRINT_DECIMALS),
        round(y_min, LAYOUT_FINGERPRINT_DECIMALS),
        round(x_min + inches_to_units(ink_w), LAYOUT_FINGERPRINT_DECIMALS),
        round(y_min + inches_to_units(ink_h), LAYOUT_FINGERPRINT_DECIMALS),
        bool(getattr(placement, "rotated", False)),
    ]


def _fingerprint_of(payload: Dict[str, Any]) -> str:
    """Digest a fingerprint payload as canonical JSON.

    ``sort_keys`` orders the JSON KEYS (so dict insertion order can never move a
    fingerprint); the slot LISTS keep packing order, because a re-packing that
    places the same slots in a different order is a different layout - it emits a
    different travel order.

    Args:
        payload: The fingerprint input, scheme tag included.

    Returns:
        :data:`LAYOUT_FINGERPRINT_PREFIX` plus the leading
        :data:`LAYOUT_FINGERPRINT_DIGEST_CHARS` hex of the SHA-256. Builtin
        ``hash`` is salted per process and is never used for an identity.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return LAYOUT_FINGERPRINT_PREFIX + digest[:LAYOUT_FINGERPRINT_DIGEST_CHARS]


def plate_fingerprint(plate: Any) -> str:
    """Return the fingerprint of one plate's placement slots.

    The plate's NUMBER, size and material are not digested: the row that carries
    this value already says which plate it is, and none of those facts moves a
    slot. Digesting them would flag as non-comparable a join that is valid -
    renumbering the plates of a jobset member, or re-sheeting a job the packer
    placed identically.

    Args:
        plate: The packed plate (duck-typed - ``labels`` of ``PackedLabel``).

    Returns:
        The plate's fingerprint. A plate with no placements has a stable value of
        its own, so an empty plate is comparable too.
    """
    return _fingerprint_of(
        {
            "scheme": LAYOUT_FINGERPRINT_SCHEME,
            "slots": [_fingerprint_row(item) for item in list(getattr(plate, "labels", ()) or ())],
        }
    )


def layout_fingerprint(plates: Sequence[Any]) -> str:
    """Return the fingerprint of a run's whole layout.

    Covers every plate's slots AND which plate each slot is on: a label that
    migrates between plates moves the job fingerprint even when its own slot is
    byte-identical, which is exactly what makes the ``by_plate`` rows
    non-comparable.

    Args:
        plates: The packed plates, in packing order (plate numbers are assigned
            by position, the same numbering the report's rows use).

    Returns:
        The layout fingerprint - the gate on joining two runs' per-label /
        per-plate rows (see the module docstring's *Layout fingerprint*).
    """
    return _fingerprint_of(
        {
            "scheme": LAYOUT_FINGERPRINT_SCHEME,
            "plates": [
                {
                    "plate": number,
                    "slots": [
                        _fingerprint_row(item) for item in list(getattr(plate, "labels", ()) or ())
                    ],
                }
                for number, plate in enumerate(plates, start=1)
            ],
        }
    )


def _point_owner(
    frame: Optional[_PlateFrame],
    x: float,
    y: float,
) -> Optional[_Slot]:
    """Return the slot that owns a point of toolpath geometry.

    Args:
        frame: The owning plate's frame, or ``None`` when unresolved.
        x: Device-unit X of the point to attribute.
        y: Device-unit Y of the point to attribute.

    Returns:
        The slot containing the point (padded by :data:`SLOT_TOL_IN`, nearest
        centre winning when overlapping slots both contain it); the nearest slot
        when the point only overhangs, i.e. it stays within
        :data:`SLOT_CENTRE_TOL_IN` of a slot; ``None`` when the plate carries no
        placements or the point belongs to no label (charged to
        :data:`UNATTRIBUTED_CLASS`).
    """
    if frame is None or not frame.slots:
        return None
    point = _Rect(x, y, x, y)

    def distance(slot: _Slot) -> Tuple[float, str]:
        cx, cy = slot.rect.center
        return ((cx - x) ** 2 + (cy - y) ** 2, slot.label_id)

    inside = [
        slot for slot in frame.slots if slot.rect.padded(inches_to_units(SLOT_TOL_IN)).covers(point)
    ]
    if inside:
        return min(inside, key=distance)
    # The point sits outside every slot (a relief pass covering the whole
    # island, a descender relief, cutter-radius bleed, a label that overruns
    # its reserved box): attribute on proximity, but only while the point is
    # still close to a slot.
    nearest = min(frame.slots, key=distance)
    if nearest.rect.padded(inches_to_units(SLOT_CENTRE_TOL_IN)).covers(point):
        return nearest
    return None


# --------------------------------------------------------------------------
# JSON shaping helpers
# --------------------------------------------------------------------------


def _round(value: Optional[float]) -> Optional[float]:
    """Round a float for the report.

    Args:
        value: The value, or ``None``.

    Returns:
        The value rounded to :data:`USAGE_FLOAT_DECIMALS`, or ``None``.
    """
    if value is None:
        return None
    return round(float(value), USAGE_FLOAT_DECIMALS)


def _band(value: float) -> float:
    """Round a bucket key for comparison.

    Args:
        value: The key value.

    Returns:
        The value rounded to :data:`USAGE_FLOAT_DECIMALS`.
    """
    return round(float(value), USAGE_FLOAT_DECIMALS)


def _sort_token(key: Any) -> Tuple[int, float, str]:
    """Return a total order key for a heterogeneous bucket key.

    ``None`` sorts first, then numbers, then strings, so bucket ordering is
    stable over mixed keys (a material name and a cutter diameter never compare
    directly, and Python 3 refuses to order them).

    Args:
        key: The bucket key.

    Returns:
        A comparable tuple.
    """
    if key is None:
        return (0, 0.0, "")
    if isinstance(key, bool):
        return (1, float(key), "")
    if isinstance(key, (int, float)):
        return (1, float(key), "")
    if isinstance(key, tuple):
        # Composite keys (a size bucket) order by their rounded width.
        return (1, float(key[0]), "|".join(str(part) for part in key[1:]))
    return (2, 0.0, str(key))


def _bucket_rows(
    counts: Mapping[Any, int],
    fields_for: Callable[[Any], Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Render a bucket counter as report rows, biggest first.

    Args:
        counts: Bucket key to count total.
        fields_for: Callable turning a bucket key into the row's fields.

    Returns:
        One row per bucket, ordered by count descending then key ascending.
    """
    return [
        dict(fields_for(key), count=count)
        for key, count in sorted(counts.items(), key=lambda item: (-item[1], _sort_token(item[0])))
    ]


def _material_label(material: Optional[str]) -> str:
    """Return the display tag for a material name.

    Args:
        material: The stock material name, or ``None``.

    Returns:
        The name, or ``"(unset)"`` for the material-agnostic plate case.
    """
    return material if material else "(unset)"


def _zero_classes() -> Dict[str, float]:
    """Return a fresh all-zero stroke-class accumulator.

    Returns:
        Every :data:`DISTANCE_CLASSES` entry mapped to ``0.0``.
    """
    return dict.fromkeys(DISTANCE_CLASSES, 0.0)


# --------------------------------------------------------------------------
# Section builders: labels / characters / holes / material
# --------------------------------------------------------------------------


def _label_cutters(label: ResolvedLabel) -> List[float]:
    """Return the distinct cutter diameters a label engraves with.

    Args:
        label: The resolved label.

    Returns:
        Sorted distinct effective diameters (text lines, relief ladder, and the
        boundary/hole tool).
    """
    cutters: List[float] = []
    for line in label.content:
        if line.effective_cutter_diameter is not None:
            cutters.append(_band(line.effective_cutter_diameter))
    for extra in (label.effective_hole_cutter_diameter, label.hole_cutter_diameter):
        if extra is not None:
            cutters.append(_band(extra))
    for extra in getattr(label, "relief_engraving_cutters", None) or ():
        cutters.append(_band(extra))
    return sorted(set(cutters))


def _labels_usage(resolved_labels: Sequence[ResolvedLabel]) -> Dict[str, Any]:
    """Aggregate the label inventory of the job.

    Counts are physical labels (a multi-up label contributes ``count``), so the
    ``instances`` total matches the number of placements on the plates.

    Args:
        resolved_labels: The job's resolved labels, in content order.

    Returns:
        The ``usage.labels`` block.
    """
    instances = sum(int(label.count) for label in resolved_labels)
    by_shape: Counter[Any] = Counter()
    by_relief: Counter[Any] = Counter()
    by_material: Counter[Any] = Counter()
    by_size: Counter[Any] = Counter()
    by_cutter: Counter[Any] = Counter()
    for label in resolved_labels:
        count = int(label.count)
        shape = str(getattr(label, "shape_type", "rect") or "rect")
        material = label.material
        by_shape[shape] += count
        by_relief["relief" if label.relief_engraving else "plain"] += count
        by_material[material] += count
        by_size[(_band(label.width), _band(label.height), shape, material)] += count
        # One label can engrave with several cutters (per-line overrides, the
        # bold partner, the boundary/hole tool): count it once per diameter.
        for diameter in _label_cutters(label):
            by_cutter[diameter] += count

    return {
        "instances": instances,
        "specs": len(resolved_labels),
        "by_shape": _bucket_rows(by_shape, lambda key: {"shape": key}),
        "by_relief": _bucket_rows(by_relief, lambda key: {"engraving": key}),
        "by_material": _bucket_rows(
            by_material,
            lambda key: {"material": key, "material_label": _material_label(key)},
        ),
        "by_size": _bucket_rows(
            by_size,
            lambda key: {
                "width": key[0],
                "height": key[1],
                "shape": key[2],
                "material": key[3],
            },
        ),
        "by_cutter": _bucket_rows(by_cutter, lambda key: {"cutter_diameter": key}),
    }


def _countable_indices(line: Any) -> List[int]:
    """Return the ``plain_text`` indices of the characters a line engraves.

    Two kinds of character engrave no glyph and must not be counted: spaces
    (nothing there) and an inline ``<toolpath>`` slot, which engraves IMPORTED
    ART - counting it would bill the shop one glyph per slot and file it under
    the line's text height.

    Args:
        line: The resolved text line.

    Returns:
        Index positions in ``plain_text`` (spaces and slot markers excluded).
    """
    text = str(getattr(line, "plain_text", "") or "")
    return [
        index for index, char in enumerate(text) if not char.isspace() and char != TOOLPATH_MARKER
    ]


def _countable_text(line: Any) -> str:
    """Return the characters a text line engraves, spaces and slots excluded.

    Args:
        line: The resolved text line.

    Returns:
        ``plain_text`` with every whitespace character and every slot marker
        removed.
    """
    text = str(getattr(line, "plain_text", "") or "")
    return "".join(text[index] for index in _countable_indices(line))


def _countable_markers(line: Any) -> str:
    """Return the glyphs a line's list marker engraves, spaces excluded.

    Args:
        line: The resolved text line.

    Returns:
        ``marker_text`` with every whitespace character removed.
    """
    text = str(getattr(line, "marker_text", "") or "")
    return "".join(char for char in text if not char.isspace() and char != TOOLPATH_MARKER)


def _line_char_bands(line: Any) -> List[Tuple[Tuple[float, float], int]]:
    """Return a line's character counts per engraved text height.

    Each band is a ``(nominal, engraved)`` pair because the shop orders by the
    nominal height while the machine cuts the toolpath height: compression, the
    cutter-diameter downsize and a bold partner all move the engraved value off
    the nominal one, and the pair is what makes ``0.25 (0.205)`` readable.

    ``<scale:N>`` / ``<sup>`` / ``<sub>`` / ``<sc>`` markup scales part of a
    line, so a character's band is its *engraved* height: the line's toolpath
    height times the per-character scale factor
    (:attr:`ResolvedTextLine.scale_values`, empty when the line carries no scale
    markup), with the nominal scaled by the same factor. A bold line reports its
    bold partner's height, which is the width the machine cuts with.

    Args:
        line: The resolved text line.

    Returns:
        ``((nominal_height, engraved_height), character_count)`` pairs, sorted,
        whitespace excluded.
    """
    indices = _countable_indices(line)
    text = "".join(str(getattr(line, "plain_text", "") or "")[index] for index in indices)
    if not text:
        return []
    all_scales: Sequence[float] = list(getattr(line, "scale_values", ()) or ())
    # The per-character scale factors are aligned with plain_text, so the band
    # of a counted character is the factor AT ITS OWN POSITION (a dropped space
    # or slot must not shift every later character's band).
    scales: Sequence[float] = [
        float(all_scales[index]) for index in indices if index < len(all_scales)
    ]
    # The nominal side of every band: the ordered font height. There is no
    # separate bold nominal - bold_toolpath_text_height IS
    # ``nominal_text_height - the bold cutter's compensation``.
    nominal_base = float(line.nominal_text_height)
    bold_base = getattr(line, "bold_toolpath_text_height", None)
    if bold_base is not None:
        base = float(bold_base)
    else:
        # A toolpath height of 0 means the line was never laid out (a spec
        # built outside the cascade); the nominal height is the band the shop
        # orders cutters by.
        base = float(line.toolpath_text_height) or nominal_base
    nominal_base = _band(nominal_base)
    if len(scales) != len(text):
        # No (or desynchronized) per-character factors: the line engraves at its
        # own height.
        return [((nominal_base, _band(base)), len(text))]
    bands: Counter[Any] = Counter()
    for index in range(len(text)):
        scale = float(scales[index])
        bands[(_band(nominal_base * scale), _band(base * scale))] += 1
    return [(band, int(count)) for band, count in sorted(bands.items())]


def _characters_usage(resolved_labels: Sequence[ResolvedLabel]) -> Dict[str, Any]:
    """Aggregate the engraved character counts of the job.

    Spaces are excluded everywhere (they engrave nothing) and the count is
    reported per **text height band**, keyed by the ``(nominal, engraved)`` pair
    so the ordered size and the size the machine cuts are both visible (a
    0.250 in name compressed to 0.205 in is one band, ``0.25 (0.205)``). List
    markers are counted separately from the text so the two never double up.

    Args:
        resolved_labels: The job's resolved labels.

    Returns:
        The ``usage.characters`` block.
    """
    total = 0
    markers = 0
    spaces = 0
    by_height: Counter[Any] = Counter()
    by_label: Counter[Any] = Counter()
    for label in resolved_labels:
        count = int(label.count)
        for line in label.content:
            text = _countable_text(line)
            raw = str(getattr(line, "plain_text", "") or "")
            total += len(text) * count
            markers += len(_countable_markers(line)) * count
            # raw - text drops both spaces and slot markers; a slot is neither a
            # glyph nor a space, so it is subtracted back out of the space tally.
            spaces += len(raw) - len(text) - raw.count(TOOLPATH_MARKER)
            by_label[label.id] += len(text) * count
            for band, chars in _line_char_bands(line):
                by_height[band] += chars * count

    return {
        "total": total,
        "markers": markers,
        "spaces_excluded": spaces,
        "by_text_height": _bucket_rows(
            by_height,
            lambda key: {"nominal_text_height": key[0], "text_height": key[1]},
        ),
        "by_label": _bucket_rows(by_label, lambda key: {"label_id": key}),
    }


def _holes_usage(resolved_labels: Sequence[ResolvedLabel]) -> Dict[str, Any]:
    """Aggregate the drill-hole counts of the job.

    Holes are bucketed by the diameter the spec asks for, together with the
    diameter the machine emits (the cutter-compensated circle a routed hole
    becomes when ``hole_adjust_for_cutter`` is on).

    Args:
        resolved_labels: The job's resolved labels.

    Returns:
        The ``usage.holes`` block.
    """
    total = 0
    by_diameter: Counter[Any] = Counter()
    by_label: Counter[Any] = Counter()
    engraved_by_diameter: Dict[float, float] = {}
    for label in resolved_labels:
        count = int(label.count)
        for hole in label.holes:
            specified = _band(hole.diameter)
            engraved_by_diameter[specified] = _band(
                2.0
                * hole_engraved_radius(
                    hole.diameter,
                    label.effective_hole_cutter_diameter,
                    label.hole_adjust_for_cutter,
                )
            )
            total += count
            by_diameter[specified] += count
            by_label[label.id] += count

    return {
        "total": total,
        "by_diameter": _bucket_rows(
            by_diameter,
            lambda key: {"diameter": key, "engraved_diameter": engraved_by_diameter.get(key)},
        ),
        "by_label": _bucket_rows(by_label, lambda key: {"label_id": key}),
    }


# --------------------------------------------------------------------------
# Sheet geometry - ONE definition of "the sheet the shop buys"
# --------------------------------------------------------------------------


def _plate_sheet_size(plate: Any) -> Tuple[float, float, float, float]:
    """Return one packed plate's sheet span and usable box, in inches.

    The **sheet** is the material the shop cuts and pays for: the usable plate
    plus its left/top clearance strips,
    ``(left_clearance + width) x (top_clearance + height)``. The **usable box**
    is ``width x height``, the area the packer may place labels on -
    ``right_clearance`` / ``bottom_clearance`` are already part of it (see
    :class:`plt_optimizer.generate.packing.layout.PackedPlate`).
    :func:`_material_usage`, :func:`_layout_usage` and
    ``scripts/packing_benchmark.measure_plate`` all charge this one span, so the
    report, the layout block and the harness can never disagree about what a
    sheet is.

    Args:
        plate: The packed plate.

    Returns:
        ``(span_w, span_h, usable_w, usable_h)`` in inches.
    """
    usable_w = float(plate.width)
    usable_h = float(plate.height)
    return (
        float(plate.left_clearance) + usable_w,
        float(plate.top_clearance) + usable_h,
        usable_w,
        usable_h,
    )


def _sheet_terms(
    plates: int,
    sizes: Sequence[Tuple[float, float]],
    sheet_sq_in: float,
    usable_sq_in: float,
    clearance_sq_in: float,
    label_bbox_sq_in: float,
) -> Dict[str, Any]:
    """Decompose a sheet-area total into the terms a shop can read safely.

    Every sheet figure in the report is a SUM OVER PLATES, which is exactly the
    grain that gets misread as "one sheet" (a 4-plate job's 4 x 182.79 in2 read
    as a single 12 x 12 sheet makes "waste" negative and "utilization" 300 %).
    These terms are the additive decomposition of ``sq_in``, sitting next to the
    ``plates`` count they belong to:

    ``sheet_sq_in`` / ``sheet_dims``
        One sheet's area and its dimensions ``"<plates>x <w>x<h> in"``, reported
        only when every plate in the bucket is cut from one size (else ``null``:
        a mixed job has no single sheet to name).
    ``usable_sq_in`` / ``clearance_sq_in`` / ``clearance_pct``
        The engraveable box and the clearance strips the sheet is bought with.
    ``coverage_pct``
        Engraved box area over the sheet, the same ratio (and the same 100 %
        cap) as ``usage.layout``'s, so the shop sees ONE coverage number.
    ``usable_coverage_pct``
        The same ink over the usable box - the packing efficiency the packer
        works against. ``null`` when the bucket has no usable area at all
        (a zero-size plate), never a division by zero.

    Args:
        plates: How many plates this bucket covers (names the sheet count in
            :data:`sizes`).
        sizes: The distinct ``(span_w, span_h)`` sheet sizes in the bucket.
        sheet_sq_in: Summed sheet area of the bucket's plates.
        usable_sq_in: Summed usable area of the bucket's plates.
        clearance_sq_in: Summed clearance-strip area (sheet minus usable).
        label_bbox_sq_in: Summed box area the packer reserved for labels.

    Returns:
        The sheet-decomposition keys (floats rounded for the report).
    """
    single = sizes[0] if len(sizes) == 1 else None
    sheet_coverage = (
        min(100.0, label_bbox_sq_in / sheet_sq_in * 100.0) if sheet_sq_in > 0.0 else 0.0
    )
    return {
        "sheet_sq_in": None if single is None else _round(single[0] * single[1]),
        "sheet_dims": None if single is None else f"{plates}x {single[0]:g}x{single[1]:g} in",
        "usable_sq_in": _round(usable_sq_in),
        "clearance_sq_in": _round(clearance_sq_in),
        "clearance_pct": (
            _round(clearance_sq_in / sheet_sq_in * 100.0) if sheet_sq_in > 0.0 else 0.0
        ),
        "coverage_pct": _round(sheet_coverage),
        "usable_coverage_pct": (
            _round(label_bbox_sq_in / usable_sq_in * 100.0) if usable_sq_in > 0.0 else None
        ),
    }


def _material_usage(
    packed_plates: Sequence[Any],
    material_by_plate: Mapping[int, Optional[str]],
    resolved_labels: Sequence[ResolvedLabel],
) -> Dict[str, Any]:
    """Aggregate the material the job consumes.

    Every area here - ``total.sq_in`` included - is summed OVER PLATES: a job
    that cuts four sheets reports four sheets' area. That grain is the one the
    shop must not lose, so ``total`` and each ``by_material`` row carry the
    :func:`_sheet_terms` decomposition (single-sheet area and dimensions, usable
    box, clearance strips, and the sheet / usable coverages) beside its ``plates``
    count - see the plan ``docs/plans/usage-material-multiplate.md`` for the
    misreading this closes out.

    Args:
        packed_plates: The packed plates, in packing order.
        material_by_plate: Stock material name per 1-based plate number.
        resolved_labels: The job's resolved labels (for the nominal area).

    Returns:
        The ``usage.material`` block: ``total`` (plate count and the sheet,
        usable, clearance and coverage terms), one row per stock material
        (same terms plus the label counts and box areas), the labels' nominal
        area, and the boxes the packer reserved.
    """
    plates_by_material: Counter[Any] = Counter()
    labels_by_material: Counter[Any] = Counter()
    area_by_material: Dict[Any, float] = {}
    usable_by_material: Dict[Any, float] = {}
    clearance_by_material: Dict[Any, float] = {}
    bbox_by_material: Dict[Any, float] = {}
    sizes_by_material: Dict[Any, List[Tuple[float, float]]] = {}
    all_sizes: List[Tuple[float, float]] = []
    total_area = 0.0
    total_usable = 0.0
    total_clearance = 0.0
    total_bbox = 0.0
    for number, plate in enumerate(packed_plates, start=1):
        material = material_by_plate.get(number, getattr(plate, "material", None))
        span_x, span_y, usable_w, usable_h = _plate_sheet_size(plate)
        area = span_x * span_y
        usable = usable_w * usable_h
        # The corner strip (left x top) belongs to the clearance, so the three
        # terms add back up to the sheet exactly.
        clearance = area - usable
        # The boxes the packer reserved, summed: wider than the nominal
        # label area (clearances + rotation) and narrower than the plate
        # when a sheet is only partly filled.
        bbox = sum(float(item.width) * float(item.height) for item in plate.labels)
        size = (round(span_x, 9), round(span_y, 9))
        if size not in all_sizes:
            all_sizes.append(size)
        sizes = sizes_by_material.setdefault(material, [])
        if size not in sizes:
            sizes.append(size)
        total_area += area
        total_usable += usable
        total_clearance += clearance
        total_bbox += bbox
        plates_by_material[material] += 1
        area_by_material[material] = area_by_material.get(material, 0.0) + area
        usable_by_material[material] = usable_by_material.get(material, 0.0) + usable
        clearance_by_material[material] = clearance_by_material.get(material, 0.0) + clearance
        bbox_by_material[material] = bbox_by_material.get(material, 0.0) + bbox
        labels_by_material[material] += sum(
            int(placement.source_label.count) for placement in plate.labels
        )

    nominal = sum(
        float(label.width) * float(label.height) * int(label.count) for label in resolved_labels
    )
    materials = sorted(plates_by_material, key=_sort_token)

    return {
        "total": {
            "plates": len(packed_plates),
            "sq_in": _round(total_area),
            "sq_ft": _round(total_area / SQ_IN_PER_SQ_FT),
            **_sheet_terms(
                len(packed_plates),
                all_sizes,
                total_area,
                total_usable,
                total_clearance,
                total_bbox,
            ),
        },
        "by_material": [
            {
                "material": key,
                "material_label": _material_label(key),
                "plates": int(plates_by_material[key]),
                "sq_in": _round(float(area_by_material[key])),
                "sq_ft": _round(float(area_by_material[key]) / SQ_IN_PER_SQ_FT),
                **_sheet_terms(
                    int(plates_by_material[key]),
                    sizes_by_material[key],
                    float(area_by_material[key]),
                    float(usable_by_material[key]),
                    float(clearance_by_material[key]),
                    float(bbox_by_material[key]),
                ),
                "label_instances": int(labels_by_material[key]),
                "label_bbox_sq_in": _round(float(bbox_by_material[key])),
                "label_bbox_sq_ft": _round(float(bbox_by_material[key]) / SQ_IN_PER_SQ_FT),
            }
            for key in materials
        ],
        "label_nominal_area": {
            "sq_in": _round(nominal),
            "sq_ft": _round(nominal / SQ_IN_PER_SQ_FT),
        },
        "label_bbox_area": {
            "sq_in": _round(total_bbox),
            "sq_ft": _round(total_bbox / SQ_IN_PER_SQ_FT),
        },
    }


def _layout_usage(
    packed_plates: Sequence[Any],
    material_by_plate: Mapping[int, Optional[str]],
    *,
    attribution_fingerprint: Optional[str] = None,
    declared_plate_ids: Sequence[str] = (),
) -> Dict[str, Any]:
    """Aggregate how much of each plate the layout actually uses.

    The plate's sheet is the material the shop buys, so its span is the usable
    area plus the left/top clearance strips (the same span
    :func:`_material_usage` charges for). The envelope is the bounding box of
    the placements the packer put on the plate, so ``empty_sq_in`` is the sheet
    outside that envelope: the material a plate carries and nothing is engraved
    on. ``coverage_pct`` is the engraved area over the sheet, the same ratio the
    packing benchmark reports, so the report and the harness agree.

    Every row labels its own sheet so a multi-plate job cannot be misread
    (``docs/plans/usage-material-multiplate.md``): ``sheet_span`` (what is cut,
    clearance included) sits next to ``sheet_usable`` (what may be engraved),
    ``clearance_in`` names the strips, and ``sheet_source`` says whether the
    plate was declared in the job spec or allocated by the packer. A plate whose
    labels exceed its sheet is reported faithfully and loudly: ``coverage_pct``
    caps at 100 (a share of a sheet cannot exceed the sheet),
    ``overflow_sq_in`` carries the excess, and one ``logging.warning`` names the
    plate - a silent 2.2x "coverage" in a shop report is a misread waiting to
    happen, and an over-full plate is a real defect.

    Each plate row also carries its slot **fingerprint** and the job ``total``
    carries the fingerprint of the whole layout, so a shop joining two runs' per
    -label rows can tell whether the two runs laid the plates out identically.
    See the module docstring's *Layout fingerprint* for the exact contract, and
    :func:`layout_fingerprint` / :func:`plate_fingerprint` for the digest inputs.

    Args:
        packed_plates: The packed plates, in packing order.
        material_by_plate: Stock material name per 1-based plate number.
        attribution_fingerprint: Fingerprint of the slots the distance
            attribution resolved strokes against - the slots in the pool passed
            to :func:`build_usage_stats`. That pool is what a per-label row was
            attributed through, so it (not ``packed_plates``, which the jobset
            caller does not pass) is what a cross-run join must compare. Defaults
            to ``packed_plates`` for direct callers, which pass the same plates
            to both.
        declared_plate_ids: ``id`` of every plate declared in the job spec, when
            the caller knows them. A packed plate carrying one of them declared
            its own size; one that does not was allocated by the packer from the
            job's default sheet, which the plate's geometry alone cannot tell
            apart. Callers that pass nothing report ``sheet_source: null`` -
            never a guess from ``plate_id`` strings.

    Returns:
        The ``usage.layout`` block: one ``by_plate`` row per plate plus the job
        ``total`` (plate count, rotated placements, empty material, fingerprints).
    """
    declared = set(declared_plate_ids)
    by_plate: List[Dict[str, Any]] = []
    total_empty = 0.0
    total_rotated = 0
    for number, plate in enumerate(packed_plates, start=1):
        placements = list(plate.labels)
        sheet_w, sheet_h, usable_w, usable_h = _plate_sheet_size(plate)
        sheet = sheet_w * sheet_h
        usable = usable_w * usable_h
        used = sum(float(item.width) * float(item.height) for item in placements)
        if placements:
            bbox_w = max(float(item.x) + float(item.width) for item in placements) - min(
                float(item.x) for item in placements
            )
            bbox_h = max(float(item.y) + float(item.height) for item in placements) - min(
                float(item.y) for item in placements
            )
            envelope = bbox_w * bbox_h
        else:
            envelope = 0.0
        # A plate can never be more than full: rounding at packing precision
        # leaves a hair over 100 % coverage / a hair under 0 empty on plates
        # the packer tiled exactly, which reads as a bug in the report.
        coverage = min(100.0, used / sheet * 100.0) if sheet > 0.0 else 0.0
        empty = max(0.0, sheet - envelope)
        # Ink past the sheet is a defect, not a percentage: report the excess
        # and say so once per plate (never per label - AGENTS.md §4).
        overflow = max(0.0, used - sheet)
        rotated = sum(1 for item in placements if bool(getattr(item, "rotated", False)))
        total_empty += empty
        total_rotated += rotated
        plate_id = str(getattr(plate, "plate_id", ""))
        if not declared_plate_ids:
            sheet_source: Optional[str] = None
        elif plate_id in declared:
            sheet_source = f"declared:{plate_id}"
        else:
            sheet_source = "job_default_plate"
        if overflow > 1e-9:
            logger.warning(
                "plate %s is over-full: labels cover %.2f sq in on a %.2f sq in sheet "
                "(+%.2f sq in over) - coverage clamped to 100%%",
                plate_id or number,
                used,
                sheet,
                overflow,
            )
        by_plate.append(
            {
                "plate": number,
                "material": material_by_plate.get(number, getattr(plate, "material", None)),
                "label_instances": sum(
                    int(placement.source_label.count) for placement in placements
                ),
                # Self-labelling sheet: the span the shop cuts, the box the
                # packer may engrave, and the clearance that separates them.
                "sheet_span": f"{sheet_w:g}x{sheet_h:g} in",
                "sheet_usable": f"{usable_w:g}x{usable_h:g} in",
                "clearance_in": [_round(plate.left_clearance), _round(plate.top_clearance)],
                "sheet_source": sheet_source,
                "sheet_sq_in": _round(sheet),
                "usable_sq_in": _round(usable),
                "clearance_sq_in": _round(max(0.0, sheet - usable)),
                "used_sq_in": _round(used),
                "envelope_sq_in": _round(envelope),
                "coverage_pct": _round(coverage),
                "empty_sq_in": _round(empty),
                "overflow_sq_in": _round(overflow),
                "rotated_labels": rotated,
                # The slots THIS plate presented to the attribution - the gate on
                # comparing this row across two runs (see ``layout.fingerprint``).
                "fingerprint": plate_fingerprint(plate),
            }
        )
    sheets = sum(float(row["sheet_sq_in"] or 0.0) for row in by_plate)
    used_total = sum(float(row["used_sq_in"] or 0.0) for row in by_plate)
    return {
        "total": {
            "plates": len(packed_plates),
            "rotated_labels": total_rotated,
            "empty_sq_in": _round(total_empty),
            "coverage_pct": _round(
                min(100.0, used_total / sheets * 100.0) if sheets > 0.0 else 0.0
            ),
            # Fingerprint of the ATTRIBUTION pool, i.e. the slots every per-label
            # row in this report was resolved against. Equal across two runs =>
            # their distance.by_label / time.by_label / by_plate rows are
            # comparable; different => the layout moved and the diff is a layout
            # change, not a consumption change.
            "fingerprint": (
                attribution_fingerprint
                if attribution_fingerprint is not None
                else layout_fingerprint(packed_plates)
            ),
        },
        "by_plate": by_plate,
    }


@dataclass
class _WeightBucket:
    """One weight-report bucket: a plate, material, or (spec, plate) pair.

    Attributes:
        material: Stock material name of the bucket (``None`` = unset).
        density: The plate's lb/in2 density, or ``None`` when the bucket's
            plates carry no configured density (its weight is then ``None``).
        instances: Label instances counted in the bucket.
        area: Sum of those instances' nominal areas in square inches.
        lb: Sum of those instances' estimated weights in pounds.
    """

    material: Optional[str]
    density: Optional[float]
    instances: int = 0
    area: float = 0.0
    lb: float = 0.0

    def add(self, area: float, lb: float) -> None:
        """Accumulate one label instance into the bucket.

        Args:
            area: The instance's nominal area in square inches.
            lb: Its estimated weight in pounds (``0.0`` when the plate has no
                configured density, which :attr:`weight_lb` reports as ``None``).
        """
        self.instances += 1
        self.area += area
        self.lb += lb

    @property
    def weight_lb(self) -> Optional[float]:
        """The bucket's pounds, or ``None`` when its density is unconfigured."""
        return None if self.density is None else _round(self.lb)

    @property
    def weight_oz(self) -> Optional[float]:
        """The bucket's ounces, or ``None`` when its density is unconfigured."""
        return None if self.density is None else _round(self.lb * OZ_PER_LB)


def _weight_usage(
    packed_plates: Sequence[Any],
    material_by_plate: Mapping[int, Optional[str]],
    job_spec: Any,
) -> Dict[str, Any]:
    """Estimate the weight of the labels the job engraved.

    Every placement (one per physical label instance - packing unrolls
    ``count``) contributes its spec's nominal ``width x height`` area times the
    ``material_weight_per_square_inch`` (lb/in\u00b2) density of the plate it sits on,
    resolved by :meth:`~plt_optimizer.generate.schema.JobSpec.material_weight_for_plate`
    (a plate that declares a density wins; any other plate - including an
    auto-allocated one whose id is generated, not declared - uses the job-level
    density; ``None`` when neither is configured).

    The sheet is weighed alongside the labels (``sheet_lb`` / ``sheet_oz`` on
    ``total``, ``by_material`` and ``by_plate``, over a ``sheet_sq_in`` of the
    plate's span incl. clearance): a shop buying stock by the plate wants the
    stock's pounds, not only the engraving's, and a sheet figure without its
    plate count next to it is the misreading
    ``docs/plans/usage-material-multiplate.md`` closes out. This supersedes the
    "labels, not sheets" decision of ``docs/plans/material-weight.md``; the
    label figures are unchanged, the sheet figures are additive.

    The density is opt-in. When no plate carrying labels has one, the block
    reports ``available: false`` with ``total: null`` (the ``usage.time``
    convention) - an unconfigured density must never read as a 0 lb job, and
    every label then lands in ``unconfigured``.
    Partially configured (a plate without a density among plates that have
    one) reports ``available: true``, keeps those plates' rows at ``null``
    weights, counts their instances in ``unconfigured``, and says so in
    ``note``: the totals then cover the configured plates only.

    A jobset member's report resolves densities from the member's own spec,
    whose ``plates`` do not carry the batch's plate ids (a merged sheet is
    numbered from the batch), so a member's rows fall back to its job-level
    density.

    Caller contract: a shop default set in ``job-config.json`` weighs the whole
    job, because ``JobDefaults.apply`` injects the job-level density onto every
    plate before layout - so a spec built through the config layers already
    carries it, and this resolver deliberately does not re-apply the config
    layer to an arbitrary spec (the plate cascade has already run; re-applying
    it after the fact could not reach per-plate values). The consequence: a
    caller that wants a job weighed must pass the SAME ``job_spec`` /
    ``job_config`` pair it laid the job out with. A bare spec with no config
    means nothing is configured, and the block reports "not estimated" - 0 lb
    would claim the labels are weightless.

    Args:
        packed_plates: The packed plates, in packing order.
        material_by_plate: Stock material name per 1-based plate number (the
            counting pool's material names, for the row labels).
        job_spec: The resolved job spec, used to resolve each plate's density.
            ``None`` (a spec-less API call) disables the estimate. Must be the
            spec the job was actually laid out with (config layers applied) for
            a configured job to read as weighed.

    Returns:
        The ``usage.weight`` block, in pounds (with ``oz`` alongside every
        pound figure), weighing both the labels and the sheets they were cut
        from. ``material_weight_per_square_inch`` is echoed per row verbatim -
        it is a configured number, not a measurement, so it is the one float in
        this module that is not rounded.
    """
    weight_of: Any = getattr(job_spec, "material_weight_for_plate", None)
    densities: Dict[int, Optional[float]] = {}
    for number, plate in enumerate(packed_plates, start=1):
        plate_id = getattr(plate, "plate_id", None)
        value: Any = (
            weight_of(str(plate_id))
            if callable(weight_of) and plate_id is not None
            else getattr(job_spec, "material_weight_per_square_inch", None)
        )
        densities[number] = None if value is None else float(value)

    plate_rows: List[Dict[str, Any]] = []
    label_acc: Dict[Tuple[str, int], _WeightBucket] = {}
    material_acc: Dict[Optional[str], _WeightBucket] = {}
    # Sheet weights run beside the label weights, per plate span (clearance
    # included) and per material bucket; a plate with no density contributes
    # area but no pounds, exactly like its labels.
    sheet_lb_by_material: Dict[Optional[str], float] = {}
    sheet_sq_in_by_material: Dict[Optional[str], float] = {}
    total_sheet_area = 0.0
    total_sheet_lb = 0.0
    total_instances = 0
    total_area = 0.0
    total_lb = 0.0
    unconfigured_instances = 0
    unconfigured_area = 0.0

    for number, plate in enumerate(packed_plates, start=1):
        density = densities[number]
        material = material_by_plate.get(number, getattr(plate, "material", None))
        span_w, span_h, _, _ = _plate_sheet_size(plate)
        sheet_area = span_w * span_h
        total_sheet_area += sheet_area
        sheet_sq_in_by_material[material] = sheet_sq_in_by_material.get(material, 0.0) + sheet_area
        if density is not None:
            total_sheet_lb += sheet_area * density
            sheet_lb_by_material[material] = sheet_lb_by_material.get(material, 0.0) + (
                sheet_area * density
            )
        plate_instances = 0
        plate_area = 0.0
        plate_lb = 0.0
        for placement in plate.labels:
            spec = placement.source_label
            spec_id = str(spec.id)
            area = float(spec.width) * float(spec.height)
            lb = area * density if density is not None else 0.0
            plate_instances += 1
            plate_area += area
            plate_lb += lb
            total_instances += 1
            total_area += area
            if density is None:
                unconfigured_instances += 1
                unconfigured_area += area
            label = label_acc.setdefault((spec_id, number), _WeightBucket(material, density))
            label.add(area, lb)
            material_acc.setdefault(material, _WeightBucket(material, density)).add(area, lb)
        if density is not None:
            total_lb += plate_lb
        plate_rows.append(
            {
                "plate": number,
                "plate_id": str(getattr(plate, "plate_id", number)),
                "material": material,
                "material_label": _material_label(material),
                "material_weight_per_square_inch": density,
                "label_instances": plate_instances,
                "label_sq_in": _round(plate_area),
                "lb": _round(plate_lb) if density is not None else None,
                "oz": _round(plate_lb * OZ_PER_LB) if density is not None else None,
                "sheet_sq_in": _round(sheet_area),
                "sheet_lb": _round(sheet_area * density) if density is not None else None,
                "sheet_oz": (
                    _round(sheet_area * density * OZ_PER_LB) if density is not None else None
                ),
            }
        )

    available = any(density is not None for density in densities.values())
    if not available:
        return {
            "available": False,
            "note": (
                "No material_weight_per_square_inch is configured (job-config.json "
                "defaults, the job, or a plate), so label weight is not estimated."
            ),
            "units": "lb",
            "density_units": "lb/in2",
            "basis": "label nominal area (spec width x height, per instance)",
            "sheet_basis": "plate sheet span (width + left/top clearance) x plate count",
            "total": None,
            "by_material": [],
            "by_plate": [],
            "by_label": [],
            # Every instance is unweighed in this case, which is what the block
            # is saying: the bucket stays a dict so consumers never branch on
            # ``available`` to read it. The sheet area is known even without a
            # density, so it is reported (pounds are not - that is the note).
            "unconfigured": {
                "label_instances": total_instances,
                "label_sq_in": _round(total_area),
                "sheet_sq_in": _round(total_sheet_area),
                "sheet_lb": None,
            },
        }

    notes: List[str] = []
    if unconfigured_instances:
        notes.append(
            f"{unconfigured_instances} label instance(s) sit on plates with no configured "
            "density and are excluded from the weights (listed under 'unconfigured')."
        )
    return {
        "available": True,
        "note": "  ".join(notes),
        "units": "lb",
        "density_units": "lb/in2",
        "basis": "label nominal area (spec width x height, per instance)",
        "sheet_basis": "plate sheet span (width + left/top clearance) x plate count",
        "total": {
            "label_instances": total_instances,
            "label_sq_in": _round(total_area),
            "lb": _round(total_lb),
            "oz": _round(total_lb * OZ_PER_LB),
            "sheet_sq_in": _round(total_sheet_area),
            "sheet_lb": _round(total_sheet_lb),
            "sheet_oz": _round(total_sheet_lb * OZ_PER_LB),
        },
        "by_material": [
            {
                "material": key,
                "material_label": _material_label(key),
                "label_instances": material_acc[key].instances,
                "label_sq_in": _round(material_acc[key].area),
                "lb": material_acc[key].weight_lb,
                "oz": material_acc[key].weight_oz,
                "sheet_sq_in": _round(sheet_sq_in_by_material.get(key, 0.0)),
                "sheet_lb": (
                    _round(sheet_lb_by_material[key]) if key in sheet_lb_by_material else None
                ),
                "sheet_oz": (
                    _round(sheet_lb_by_material[key] * OZ_PER_LB)
                    if key in sheet_lb_by_material
                    else None
                ),
            }
            for key in sorted(
                material_acc,
                key=lambda key: (-material_acc[key].lb, _sort_token(key)),
            )
        ],
        "by_plate": plate_rows,
        "by_label": [
            {
                "spec_id": spec_id,
                "plate": number,
                "material": label_acc[(spec_id, number)].material,
                "material_label": _material_label(label_acc[(spec_id, number)].material),
                "material_weight_per_square_inch": label_acc[(spec_id, number)].density,
                "instances": label_acc[(spec_id, number)].instances,
                "label_sq_in": _round(label_acc[(spec_id, number)].area),
                "lb": label_acc[(spec_id, number)].weight_lb,
                "oz": label_acc[(spec_id, number)].weight_oz,
            }
            for (spec_id, number) in sorted(
                label_acc,
                key=lambda key: (-label_acc[key].lb, key[0], key[1]),
            )
        ],
        "unconfigured": {
            "label_instances": unconfigured_instances,
            "label_sq_in": _round(unconfigured_area),
        },
    }


# --------------------------------------------------------------------------
# Run-time model (tool_options driven)
# --------------------------------------------------------------------------


def _positive(value: Any) -> Optional[float]:
    """Return ``value`` as a float when it is a usable rate, else ``None``.

    Args:
        value: A resolved tool-option value (any declared type), or ``None``.

    Returns:
        The value as a float when it is a real number above zero.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number > 0.0 else None


@dataclass(frozen=True)
class _LayerRates:
    """Run-time rates of one ``tool_options`` layer.

    Distances are divided into seconds and strokes are multiplied into the
    per-stroke Z terms, so every rate here is a cost, never a speed.

    Attributes:
        cutting: Seconds per inch of pen-down travel (1 / cutting_velocity).
        rapid: Seconds per inch of pen-up travel (1 / rapid_velocity, which
            falls back to the layer's cutting_velocity when unconfigured).
        plunge: Seconds per stroke (z_clearance / plunge_velocity).
        z_up: Seconds per stroke (z_up_velocity, declared in ms).
        dwell: Seconds per stroke (dwell_time, declared in ms).
        params: The resolved parameter values that produced these rates,
            reported verbatim in ``usage.time.model`` so the operator can see
            what the estimate assumed.
    """

    cutting: float
    rapid: float
    plunge: float
    z_up: float
    dwell: float
    params: Dict[str, Any] = field(default_factory=dict)

    @property
    def per_stroke(self) -> float:
        """Seconds of one stroke's full Z cycle (plunge + z-up + dwell)."""
        return self.plunge + self.z_up + self.dwell


def _build_layer_rates(
    job_spec: Any,
    job_config: Any,
    plt_type: str,
    overrides: Optional[Mapping[str, Any]] = None,
    source: Optional[str] = None,
) -> Optional[_LayerRates]:
    """Resolve the run-time rates of one layer from the tool options.

    Values come from :func:`~plt_optimizer.generate.tool_options.resolve_tool_option_values`,
    i.e. a plate's declared block -> the job-spec override -> the config's dual
    default for ``plt_type`` -> unset, with the configured ``min``/``max``
    clamps - exactly what the export wrote into that layer's PLT headers. The
    rapid velocity is the one term the registry cannot supply (it has no HPGL
    command of its own), so it comes from the ``rapid_velocity`` job-config
    field and falls back to the layer's cutting velocity.

    Args:
        job_spec: The resolved job spec (its ``tool_options`` are the override
            tier), or ``None``.
        job_config: The loaded job config, or ``None``.
        plt_type: ``"text"`` or ``"borders_holes"``.
        overrides: The plate's declared block, layered above the job spec - the
            same ``overrides`` tier the export emits its headers with - or ``None``.
        source: Provenance reported as ``tool_options_source``, for a tier the
            two-word ``"job"``/``"plate"`` vocabulary cannot name - a file's own
            block is reported as ``"file"``. Defaults to ``"plate"`` when
            ``overrides`` is given and ``"job"`` otherwise.

    Returns:
        The layer's rates, or ``None`` when no cutting velocity is configured
        (the whole time block is then omitted - a report must never imply a
        run time the machine parameters cannot support).
    """
    if job_spec is None or job_config is None:
        return None
    values = resolve_tool_option_values(job_spec, job_config, plt_type, overrides=overrides)
    cutting_velocity = _positive(values.get(CUTTING_VELOCITY_KEY))
    if cutting_velocity is None:
        logger.debug(
            "usage: no %s resolved for the %r layer, run time is not estimable",
            CUTTING_VELOCITY_KEY,
            plt_type,
        )
        return None
    rapid_velocity = _positive(getattr(job_config.defaults, "rapid_velocity", None))
    rapid_source = "rapid_velocity" if rapid_velocity is not None else CUTTING_VELOCITY_KEY
    if rapid_velocity is None:
        rapid_velocity = cutting_velocity
    plunge_velocity = _positive(values.get(PLUNGE_VELOCITY_KEY))
    z_clearance = _positive(values.get(Z_CLEARANCE_KEY))
    plunge = (
        z_clearance / plunge_velocity
        if plunge_velocity is not None and z_clearance is not None
        else 0.0
    )
    z_up_ms = _positive(values.get(Z_UP_VELOCITY_KEY))
    dwell_ms = _positive(values.get(DWELL_TIME_KEY))
    return _LayerRates(
        cutting=1.0 / cutting_velocity,
        rapid=1.0 / rapid_velocity,
        plunge=plunge,
        z_up=(z_up_ms or 0.0) / MS_PER_SECOND,
        dwell=(dwell_ms or 0.0) / MS_PER_SECOND,
        params={
            CUTTING_VELOCITY_KEY: cutting_velocity,
            "rapid_velocity": rapid_velocity,
            "rapid_velocity_source": rapid_source,
            "tool_options_source": (
                source if source is not None else ("plate" if overrides else "job")
            ),
            PLUNGE_VELOCITY_KEY: plunge_velocity,
            Z_CLEARANCE_KEY: z_clearance,
            Z_UP_VELOCITY_KEY: z_up_ms,
            DWELL_TIME_KEY: dwell_ms,
            "stroke_z_cycle_seconds": _round(
                plunge + (z_up_ms or 0.0) / MS_PER_SECOND + (dwell_ms or 0.0) / MS_PER_SECOND
            ),
        },
    )


def _resolve_file_rates(
    path_key: str,
    layer: Optional[str],
    plate_number: Optional[int],
    rates_by_layer: Optional[Mapping[str, _LayerRates]],
    rates_by_plate: Optional[Mapping[Tuple[int, str], _LayerRates]],
    rates_by_signature: Optional[Mapping[Tuple[ToolOptionKey, str], _LayerRates]] = None,
    signature_of_file: Optional[Mapping[Tuple[str, str], ToolOptionKey]] = None,
) -> Optional[_LayerRates]:
    """The rates one written file is billed at.

    A file that declares its own block wins over its plate, which wins over the
    job: a content line with its own speed engraves in a file of its own, so the
    plate's rate is the wrong speed for it.

    Args:
        path_key: ``str(path)`` of the written file, the key of
            :attr:`signature_of_file`.
        layer: The file's cutter layer, or ``None`` for a stem that names none.
        plate_number: The file's 1-based plate number, if it resolved to one.
        rates_by_layer: The job-level rates, per layer.
        rates_by_plate: The rates of the plates that declare their own block.
        rates_by_signature: The rates of the blocks that files declare.
        signature_of_file: ``(str(path), layer)`` to block signature.

    Returns:
        The file's rates, or ``None`` when the layer names no class or nothing is
        configured for it (the file's distance is still measured, untimed).
    """
    if not layer:
        return None
    signature = (signature_of_file or {}).get((path_key, layer))
    if signature is not None and rates_by_signature is not None:
        rates = rates_by_signature.get((signature, layer))
        if rates is not None:
            return rates
    if rates_by_plate is not None and plate_number is not None:
        plate_rates = rates_by_plate.get((plate_number, layer))
        if plate_rates is not None:
            return plate_rates
    return (rates_by_layer or {}).get(layer)


def _rates_match(left: _LayerRates, right: _LayerRates) -> bool:
    """True when two rate models bill identically.

    The tier label (``tool_options_source``: job, plate, file) is NOT a rate: a
    file block that restates the plate's speed, or names only options that cost
    no time, resolves to the plate's numbers, and printing it would add a model
    that changes no second of the estimate.

    Args:
        left: The plate/job model of the file's layer.
        right: The model the file is actually billed at.

    Returns:
        Whether every billed parameter (velocity, Z cycle, operation costs) is equal.
    """
    drop = "tool_options_source"
    return {key: value for key, value in left.params.items() if key != drop} == {
        key: value for key, value in right.params.items() if key != drop
    }


def _build_file_layer_rates(
    file_tool_options: Mapping[Path, ToolOptionBlock],
    job_spec: Any,
    job_config: Any,
) -> Tuple[Dict[Tuple[ToolOptionKey, str], _LayerRates], Dict[Tuple[str, str], ToolOptionKey]]:
    """Resolve the run-time rates of files that declare their own block.

    A content line (or a label) that declares its own ``tool_options`` engraves
    in a file of its own, so the plate's rate is the WRONG speed for it. The
    export records the block each written file was headed with
    (:attr:`~plt_optimizer.generate.vectorize.PerCutterExport.file_tool_options`);
    resolving rates from THAT block is what makes a split file's minutes its own.

    Rates are keyed by the block's signature, not by path, so files declaring one
    block share one entry (and one ``params`` dict). Each class is resolved
    through the exporter's own slice (:func:`_class_tool_block`), so class
    targeting is preserved: a ``{borders_holes: ...}`` block changes the
    borders/holes file's rate and leaves the text file on the text default, since
    a block's numbers target a cutter CLASS, not "the file's values".

    Args:
        file_tool_options: Each written file to the normalized block its PLT
            header was written with.
        job_spec: The resolved job spec (its ``tool_options`` are the override
            tier under the file's block), or ``None``.
        job_config: The loaded job config, or ``None``.

    Returns:
        ``(rates_by_signature, signature_of_file)``: rates keyed by
        ``(block signature, plt_type)``, and each declaring file's signature
        keyed by ``(str(path), plt_type)``. A block that declares nothing for a
        class, or resolves no ``cutting_velocity`` for it, contributes no entry -
        that file keeps the plate/job rates instead of losing the time block.
    """
    rates_by_signature: Dict[Tuple[ToolOptionKey, str], _LayerRates] = {}
    signature_of_file: Dict[Tuple[str, str], ToolOptionKey] = {}
    for path, block in file_tool_options.items():
        for plt_type in CUTTER_CLASSES:
            class_block = _class_tool_block(block, plt_type)
            if not class_block:
                continue
            rates = _build_layer_rates(
                job_spec,
                job_config,
                plt_type,
                overrides=class_block,
                source="file",
            )
            if rates is None:
                continue
            signature = tool_options_key(class_block)
            rates_by_signature.setdefault((signature, plt_type), rates)
            signature_of_file[(str(path), plt_type)] = signature
    return rates_by_signature, signature_of_file


def _zero_ops() -> List[float]:
    """Return a fresh zeroed per-operation seconds accumulator.

    Returns:
        ``[cutting, rapid, plunge, z_up, dwell]`` in seconds.
    """
    return [0.0] * len(TIME_OPERATIONS)


def _ops_dict(values: Sequence[float]) -> Dict[str, Optional[float]]:
    """Render one operation accumulator as a JSON mapping.

    Args:
        values: The ``[cutting, rapid, plunge, z_up, dwell]`` seconds.

    Returns:
        The named operation totals, rounded.
    """
    return {name: _round(values[index]) for index, name in enumerate(TIME_OPERATIONS)}


# --------------------------------------------------------------------------
# Distance measurement
# --------------------------------------------------------------------------


@dataclass
class _DistanceTotals:
    """Accumulator for measured toolpath distances (inches) and run time.

    The time accumulators are fed by the same pass as the distances (see
    :meth:`add_cutting`, :meth:`add_rapid` and :meth:`add_stroke_cycle`) and
    are only non-zero when :attr:`rates` was set for the measured file, so the
    two blocks can never disagree about which geometry was counted.

    Attributes:
        cutting: Total pen-down distance.
        rapid: Total pen-up (air travel) distance, inter-path gaps included.
        by_class: Cutting distance per stroke class.
        by_cutter: ``[cutting, rapid, files]`` per (cutter diameter, layer kind).
        by_material: ``[cutting, rapid]`` per stock material.
        by_job: ``[cutting, rapid]`` per jobset member (``usage.by_job``) -
            empty for a single-job run.
        by_plate: ``[cutting, rapid]`` per plate id.
        by_label: ``[cutting, rapid]`` per label placement id.
        strokes_by_key: ``(plate, label)`` key -> flat ``(x0, y0, x1, y1)``
            endpoints (DEVICE plotter units) of the key's own pen-down runs, the
            input of the tour model :func:`own_art_tour_in`.
        class_by_label: Stroke-class cutting distance per placement id.
        files: One report row per measured file.
        unattributed_strokes: Strokes no slot could explain.
        unattributed_cutting: Cutting distance of those strokes.
        unattributed_rapid: Rapid distance of those strokes.
        rates: The measured file's run-time rates, set before measuring; the
            time methods add nothing while it is ``None``.
        strokes: Strokes measured with rates active (each carries one Z cycle).
        time_by_op: Seconds per operation for the whole job.
        by_label_time: Operation seconds per label placement id.
        by_class_time: Operation seconds per stroke class.
        unattributed_time: Operation seconds of the strokes no slot explained.
        by_cutter_time: Operation seconds per (cutter diameter, layer kind).
        by_material_time: Operation seconds per stock material.
        by_job_time: Operation seconds per jobset member.
        by_plate_time: Operation seconds per plate id.
        files_with_rates: Files measured with rates active - time is only
            reportable when this equals the number of measured files.
    """

    cutting: float = 0.0
    rapid: float = 0.0
    # ``(plate, label)`` key -> rapid travel whose departure AND arrival both
    # resolve to that key: the travel a label spends on itself, whose attribution
    # a re-layout cannot move. The key is a tuple, not a bare label id, because a
    # sheet's furniture (``PLATE_FRAME_LABEL``) is one label id spread over
    # every plate and its travel pool is per plate.
    rapid_intra: Dict[Tuple[int, str], float] = field(default_factory=dict)
    # ``(plate, label)`` key -> the plate number, kept for the pool arithmetic
    # (a key's plate is the first element; this exists so the rows can be built
    # from the accumulator alone).
    intra_keys: List[Tuple[int, str]] = field(default_factory=list)
    # ``(plate, label)`` key -> the label's own cutting distance, the weight of
    # the layout-normalised travel share (a label with twice the art takes twice
    # the tour). Unattributed cutting has no key and is excluded.
    cutting_by_key: Dict[Tuple[int, str], float] = field(default_factory=dict)
    # ``(plate, label)`` key -> the label's own drill-hole contours, counted on
    # the structural layer (a per-path count, not the per-segment `stroke_count`).
    hole_paths: Dict[Tuple[int, str], int] = field(default_factory=dict)
    # ``(plate, label)`` key -> the key's OWN strokes as flat (x0, y0, x1, y1)
    # endpoints in device plotter units (see :meth:`add_stroke_span`). Device
    # units, not inches: this is the geometry as written, and the model converts
    # once, at the end, so the tour of a design is a function of its art alone.
    strokes_by_key: Dict[Tuple[int, str], List[float]] = field(default_factory=dict)
    by_class: Dict[str, float] = field(default_factory=_zero_classes)
    by_cutter: Dict[Tuple[Any, Any], List[float]] = field(default_factory=dict)
    by_material: Dict[Any, List[float]] = field(default_factory=dict)
    by_job: Dict[str, List[float]] = field(default_factory=dict)
    by_plate: Dict[int, List[float]] = field(default_factory=dict)
    by_label: Dict[str, List[float]] = field(default_factory=dict)
    class_by_label: Dict[str, Dict[str, float]] = field(default_factory=dict)
    files: List[Dict[str, Any]] = field(default_factory=list)
    unattributed_strokes: int = 0
    unattributed_cutting: float = 0.0
    unattributed_rapid: float = 0.0
    rates: Optional[_LayerRates] = None
    strokes: int = 0
    # Placement id -> owning jobset member, set once by the measurement pass.
    # Empty for a single-job run, which keeps ``by_job`` out of the report.
    job_of_label: Mapping[str, str] = field(default_factory=dict)
    # Plate number -> the first member whose labels are on that sheet. A sheet's
    # own furniture (border, registration marks) belongs to no label, so it is
    # charged through this map - the same rule in the batch view and in every
    # member view, which is what makes the members add up to the batch.
    plate_owner_of: Mapping[int, str] = field(default_factory=dict)
    # The sheet the file being measured sits on, set per file alongside
    # :attr:`job_of_label`; :meth:`_add_job` resolves sheet furniture through it.
    plate_number: Optional[int] = None
    # The one member a file was written for, set per file. A file with a single
    # contributing member IS that member's engraving, so a stroke the slot
    # geometry cannot place (a glyph widened by compression, a kern overhang)
    # is charged to it - the same claim :func:`stroke_job`'s gate makes, which
    # is what keeps a member's own file from being billed to nobody.
    file_owner: Optional[str] = None
    time_by_op: List[float] = field(default_factory=_zero_ops)
    by_label_time: Dict[str, List[float]] = field(default_factory=dict)
    by_class_time: Dict[str, List[float]] = field(default_factory=dict)
    by_cutter_time: Dict[Tuple[Any, Any], List[float]] = field(default_factory=dict)
    by_material_time: Dict[Any, List[float]] = field(default_factory=dict)
    by_job_time: Dict[str, List[float]] = field(default_factory=dict)
    by_plate_time: Dict[int, List[float]] = field(default_factory=dict)
    unattributed_time: List[float] = field(default_factory=_zero_ops)
    files_with_rates: int = 0

    def add_cutting(
        self,
        value: float,
        stroke_class: str,
        label_id: Optional[str],
        job_owner: Optional[str] = None,
        *,
        plate: Optional[int] = None,
        hole_path: bool = False,
    ) -> None:
        """Record a cutting distance.

        Args:
            value: Distance in inches.
            stroke_class: One of :data:`DISTANCE_CLASSES`.
            label_id: The owning placement id, or ``None`` when unattributed.
            job_owner: The member the STROKE belongs to, from the ownership
                gate, used for :attr:`by_job` only when ``label_id`` names no
                placement. ``None`` resolves the member from ``label_id`` (the
                unchanged behaviour). Per-label, per-class and
                :attr:`unattributed_cutting` never see it - the stroke's owner
                makes a job account complete, it does not move geometry into a
                slot it is not in.
            plate: Plate number for :attr:`rapid_intra` and :attr:`hole_paths`
                keying. ``None`` (the usual call) falls back to
                :attr:`plate_number`, the plate of the file being measured; a
                file whose plate attribution failed keys the row under
                :data:`UNRESOLVED_PLATE`.
            hole_path: This cutting belongs to a drill-hole contour, counted
                once per path into :attr:`hole_paths`.
        """
        self.cutting += value
        self.by_class[stroke_class] = self.by_class.get(stroke_class, 0.0) + value
        if self.rates is not None:
            self._add_time(0, value * self.rates.cutting, stroke_class, label_id, job_owner)
        if label_id is None:
            self.unattributed_cutting += value
            self._add_job(None, cutting=value, job_owner=job_owner)
            return
        self.by_label.setdefault(label_id, [0.0, 0.0])[0] += value
        self._add_job(label_id, cutting=value, job_owner=job_owner)
        row = self.class_by_label.setdefault(label_id, _zero_classes())
        row[stroke_class] = row.get(stroke_class, 0.0) + value
        key = self.key_for(label_id)
        self._touch_key(key)
        self.cutting_by_key[key] = self.cutting_by_key.get(key, 0.0) + value
        if hole_path:
            self.hole_paths[key] = self.hole_paths.get(key, 0) + 1

    def key_for(self, label_id: str) -> Tuple[int, str]:
        """Return the ``(plate, label)`` key of a placement on this file's plate.

        Args:
            label_id: The placement id (or :data:`PLATE_FRAME_LABEL`).

        Returns:
            The accumulator key; the plate is :attr:`plate_number`, or
            :data:`UNRESOLVED_PLATE` when the file's plate is unknown.
        """
        return (self.plate_number if self.plate_number is not None else UNRESOLVED_PLATE, label_id)

    def _touch_key(self, key: Tuple[int, str]) -> None:
        """Register one ``(plate, label)`` key as measured (pool bookkeeping).

        Args:
            key: The key to register, in first-seen order.
        """
        if key not in self.intra_keys:
            self.intra_keys.append(key)

    def add_rapid(
        self,
        value: float,
        label_id: Optional[str],
        job_owner: Optional[str] = None,
        *,
        plate: Optional[int] = None,
        departure_id: Optional[str] = None,
    ) -> None:
        """Record a rapid (pen-up) distance, charged to its destination label.

        Args:
            value: Distance in inches.
            label_id: The owning placement id, or ``None`` when unattributed.
            job_owner: The member the stroke of this travel belongs to; see
                :meth:`add_cutting`.
            plate: Plate number for :attr:`rapid_intra` keying; ``None`` falls
                back to :attr:`plate_number` (see :meth:`add_cutting`).
            departure_id: The placement the tool lifted from, when attribution
                resolves it. A hop that starts and ends in the same
                ``(plate, label)`` key is charged to :attr:`rapid_intra` - the
                travel whose attribution a re-layout cannot move, because it never
                leaves the label's own footprint.
        """
        self.rapid += value
        if self.rates is not None:
            self._add_time(1, value * self.rates.rapid, UNATTRIBUTED_CLASS, label_id, job_owner)
        if label_id is None:
            self.unattributed_rapid += value
            self._add_job(None, rapid=value, job_owner=job_owner)
            return
        self.by_label.setdefault(label_id, [0.0, 0.0])[1] += value
        self._add_job(label_id, rapid=value, job_owner=job_owner)
        key = self.key_for(label_id)
        self._touch_key(key)
        if departure_id is not None and departure_id == label_id:
            self.rapid_intra[key] = self.rapid_intra.get(key, 0.0) + value

    def add_stroke_span(
        self,
        label_id: str,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        plate: Optional[int] = None,
    ) -> None:
        """Record one pen-down run of a label's OWN art for the tour model.

        Called once per contiguous cutting run of one owner (see
        :func:`own_art_tour_in`): a run is the unit the tool visits, so its
        entrance and exit are the two points a tour flies between.

        Args:
            label_id: The owning placement id. Never ``None`` - unattributed art
                belongs to no design, so there is no design to model.
            x0: Entrance X in device plotter units.
            y0: Entrance Y in device plotter units.
            x1: Exit X in device plotter units.
            y1: Exit Y in device plotter units.
            plate: Plate number for :attr:`strokes_by_key` keying; ``None`` falls
                back to :attr:`plate_number` (see :meth:`add_cutting`).
        """
        key = self.key_for(label_id) if plate is None else (plate, label_id)
        self._touch_key(key)
        self.strokes_by_key.setdefault(key, []).extend((x0, y0, x1, y1))

    def add_stroke_cycle(
        self, stroke_class: str, label_id: Optional[str], job_owner: Optional[str] = None
    ) -> None:
        """Record one stroke's pen-down -> pen-up Z cycle (plunge, z-up, dwell).

        Called once per stroke, at the stroke's first cutting segment, so the
        cycle follows the same attribution as the cutting distance (a
        multi-subpath path plunges once and is charged once).

        Args:
            stroke_class: The class of that first cutting segment.
            label_id: The owning placement id, or ``None`` when unattributed.
            job_owner: The member the stroke belongs to; see
                :meth:`add_cutting`.
        """
        if self.rates is None:
            return
        rates = self.rates
        self.strokes += 1
        # ``_add_time`` owns the operation accumulator - adding the terms here
        # as well would charge every stroke's Z cycle twice.
        for index, value in ((2, rates.plunge), (3, rates.z_up), (4, rates.dwell)):
            self._add_time(index, value, stroke_class, label_id, job_owner)

    def sheet_owner(self) -> Optional[str]:
        """Return the member charged with the current sheet's furniture.

        The sheet's border and registration marks belong to no label, so they are
        charged to the first member whose labels are on the sheet being measured
        (:attr:`plate_owner_of`) - one rule shared by the batch view and every
        member view, which is what makes the members add up to the batch. The
        plate-frame entry of :attr:`job_of_label` is the single-sheet fallback.

        Returns:
            The member key, or ``None`` when neither map resolves.
        """
        owner = self.plate_owner_of.get(self.plate_number or 0)
        if owner is not None:
            return owner
        return self.job_of_label.get(PLATE_FRAME_LABEL)

    def resolve(self, label_id: Optional[str]) -> str:
        """Return the member one placement id belongs to.

        THE attribution rule, shared by every charge (distance, time, and the
        per-stroke gate in :func:`_measure_document`) so the three can never
        disagree about who owns a stroke:

        - a placement id in :attr:`job_of_label` belongs to that member;
        - :data:`PLATE_FRAME_LABEL` (a sheet's border / registration marks)
          belongs to the sheet's first member - see :meth:`sheet_owner`; a
          global frame entry is only the fallback, which is what keeps a sheet
          neighbour's furniture out of this member's account;
        - a stroke that resolves to no placement at all belongs to
          :attr:`file_owner` when the file was written for one member;
        - anything else, and a single-job run, is :data:`UNATTRIBUTED_JOB`.

        Args:
            label_id: The placement id a stroke resolved to, or ``None``.

        Returns:
            The member key.
        """
        if label_id is None:
            return self.file_owner or UNATTRIBUTED_JOB
        if label_id == PLATE_FRAME_LABEL:
            return self.sheet_owner() or UNATTRIBUTED_JOB
        return self.job_of_label.get(label_id, UNATTRIBUTED_JOB)

    def _add_job(
        self,
        label_id: Optional[str],
        *,
        cutting: float = 0.0,
        rapid: float = 0.0,
        job_owner: Optional[str] = None,
    ) -> None:
        """Charge a distance to the jobset member that owns the placement.

        A single-job run (empty :attr:`job_of_label`) keeps the map empty, so
        the report's ``by_job`` block stays absent exactly as before.

        Args:
            label_id: The owning placement id, or ``None`` when unattributed.
            cutting: Pen-down inches to add.
            rapid: Pen-up inches to add.
            job_owner: The member the stroke belongs to, which wins over the
                placement id's owner. See :meth:`add_cutting`.
        """
        if not self.job_of_label:
            return
        # THE single rule, :meth:`resolve` - the same function the per-stroke
        # ownership gate in :func:`_measure_document` asks. Every earlier
        # incident of a member's ``by_job`` row not matching its own per-file
        # row came from this line having its own copy of the lookup: a charge
        # made with no placement id (the gate's "this file has one owner" claim)
        # landed on ``unattributed`` here even though the gate had named the
        # member, so the file measured the stroke and the job account did not.
        owner = job_owner if job_owner is not None else self.resolve(label_id)
        bucket = self.by_job.setdefault(owner, [0.0, 0.0])
        bucket[0] += cutting
        bucket[1] += rapid

    def _add_time(
        self,
        index: int,
        value: float,
        stroke_class: str,
        label_id: Optional[str],
        job_owner: Optional[str] = None,
    ) -> None:
        """Add seconds to the operation, per-label and per-class accumulators.

        Args:
            index: The :data:`TIME_OPERATIONS` index of the operation.
            value: Seconds.
            stroke_class: The stroke class charged.
            label_id: The owning placement id, or ``None`` when unattributed.
            job_owner: The member the stroke belongs to; see
                :meth:`add_cutting`.
        """
        self.time_by_op[index] += value
        class_row = self.by_class_time.setdefault(stroke_class, _zero_ops())
        class_row[index] += value
        if self.job_of_label:
            owner = job_owner if job_owner is not None else self.resolve(label_id)
            self.by_job_time.setdefault(owner, _zero_ops())[index] += value
        if label_id is None:
            self.unattributed_time[index] += value
            return
        self.by_label_time.setdefault(label_id, _zero_ops())[index] += value

    def time_total(self, values: Optional[Sequence[float]] = None) -> float:
        """Sum an operation accumulator.

        Args:
            values: The seconds to sum; defaults to the job totals.

        Returns:
            The total seconds.
        """
        return sum(self.time_by_op if values is None else values)

    def merge(self, other: _DistanceTotals) -> None:
        """Fold another accumulator (one file's measurements) into this one.

        Args:
            other: The measurements to add.
        """
        self.cutting += other.cutting
        self.rapid += other.rapid
        for class_name, value in other.by_class.items():
            self.by_class[class_name] = self.by_class.get(class_name, 0.0) + value
        self.unattributed_strokes += other.unattributed_strokes
        self.unattributed_cutting += other.unattributed_cutting
        self.unattributed_rapid += other.unattributed_rapid
        self.strokes += other.strokes
        self.files_with_rates += other.files_with_rates
        for index, value in enumerate(other.time_by_op):
            self.time_by_op[index] += value
        for index, value in enumerate(other.unattributed_time):
            self.unattributed_time[index] += value
        for label_id, seconds in other.by_label_time.items():
            bucket = self.by_label_time.setdefault(label_id, _zero_ops())
            for index, value in enumerate(seconds):
                bucket[index] += value
        for class_name, seconds in other.by_class_time.items():
            bucket = self.by_class_time.setdefault(class_name, _zero_ops())
            for index, value in enumerate(seconds):
                bucket[index] += value
        for label_id, (cut, rapid) in other.by_label.items():
            bucket = self.by_label.setdefault(label_id, [0.0, 0.0])
            bucket[0] += cut
            bucket[1] += rapid
        for owner, (cut, rapid) in other.by_job.items():
            bucket = self.by_job.setdefault(owner, [0.0, 0.0])
            bucket[0] += cut
            bucket[1] += rapid
        for owner, seconds in other.by_job_time.items():
            bucket = self.by_job_time.setdefault(owner, _zero_ops())
            for op_index, value in enumerate(seconds):
                bucket[op_index] += value
        for label_id, classes in other.class_by_label.items():
            class_bucket = self.class_by_label.setdefault(label_id, _zero_classes())
            for class_name, value in classes.items():
                class_bucket[class_name] = class_bucket.get(class_name, 0.0) + value
        # The layout-normalised travel accumulators key on (plate, label), so a
        # fold is a plain sum: the same label on the same plate measured in two
        # files (its text file and its border file) is one row.
        for key, value in other.rapid_intra.items():
            self.rapid_intra[key] = self.rapid_intra.get(key, 0.0) + value
        for key, value in other.cutting_by_key.items():
            self.cutting_by_key[key] = self.cutting_by_key.get(key, 0.0) + value
        for key, count in other.hole_paths.items():
            self.hole_paths[key] = self.hole_paths.get(key, 0) + count
        # A design's strokes are spread over the per-cutter files that engrave it
        # (its text layer, its relief fill, its punches), so the fold is a
        # concatenation, not a sum: the tour model runs over the UNION of a row's
        # strokes, which is the art the row actually puts on the sheet.
        for key, spans in other.strokes_by_key.items():
            self.strokes_by_key.setdefault(key, []).extend(spans)
        for key in other.intra_keys:
            self._touch_key(key)


def _path_slot_owner(
    frame: Optional[_PlateFrame],
    path: StrokePath,
) -> Optional[_Slot]:
    """Return the one placement slot a whole contour fits inside.

    A structural contour is attributed as one unit (see the module docstring):
    the sheet's border is a single path whose segments run past every slot on
    the plate, so the question "whose art is this contour?" must be answered by
    the contour, not segment by segment. The answer is the slot that contains
    the contour's bounding box (padded by :data:`SLOT_TOL_IN`, the same pad the
    point test uses); a contour no single slot contains is the sheet's own.

    Args:
        frame: The owning plate's frame, or ``None`` when unresolved.
        path: The structural path being attributed.

    Returns:
        The containing slot, or ``None`` when the contour spans the sheet (or
        sits outside every slot).
    """
    if frame is None:
        return None
    xs: List[float] = []
    ys: List[float] = []
    for segment in path.segments:
        xs.append(segment.start.x)
        xs.append(segment.end.x)
        ys.append(segment.start.y)
        ys.append(segment.end.y)
    if path.pen_up_position is not None:
        xs.append(path.pen_up_position.x)
        ys.append(path.pen_up_position.y)
    if not xs:
        return None
    box = _Rect(min(xs), min(ys), max(xs), max(ys))
    pad = inches_to_units(SLOT_TOL_IN)
    hits = [slot for slot in frame.slots if slot.rect.padded(pad).covers(box)]
    return hits[0] if len(hits) == 1 else None


def _in_plate_frame(frame: Optional[_PlateFrame], x: float, y: float) -> bool:
    """Test a point against the plate's own (label-free) structural contours.

    Args:
        frame: The owning plate's frame, or ``None`` when unresolved.
        x: Device-unit X of the point.
        y: Device-unit Y of the point.

    Returns:
        ``True`` when the point lies on the sheet's border / registration
        geometry, i.e. inside one of the frame's plate-level boxes.
    """
    if frame is None or not frame.plate_frame:
        return False
    point = _Rect(x, y, x, y)
    return any(box.covers(point) for box in frame.plate_frame)


def _measure_document(
    document: PLTDocument,
    frame: Optional[_PlateFrame],
    kind: Optional[str],
    totals: _DistanceTotals,
    only_job: Optional[str] = None,
    file_owners: Sequence[str] = (),
) -> int:
    """Measure one parsed per-cutter file into the accumulators.

    Attribution walks the path's segments (see the module docstring): the
    per-segment lengths sum to the path's own ``cutting_distance`` /
    ``rapid_distance``, so the per-file, per-cutter and per-plate rows stay
    exact while a path that spans labels is split across them.

    A jobset export merges every job engraving with a tool into ONE file per
    (cutter, color, header block), so a shared sheet's file carries several
    members' strokes. ``only_job`` measures a single one of those members: a
    stroke whose owning member differs adds nothing anywhere (no distance, no
    stroke count, no class / cutter / material / plate / label bucket, no time,
    and nothing in :data:`UNATTRIBUTED_CLASS`), while the tool position keeps
    walking it so every inter-path gap stays charged exactly once - a gap is
    charged at the arrival of the path it flies to, so the member owning that
    path pays it, and the members sum to the batch view by construction.

    Args:
        document: The parsed file.
        frame: The owning plate's frame, or ``None`` when unresolved.
        kind: The file's layer kind (see :data:`STRUCTURAL_KINDS` and
            :data:`KIND_TEXT`).
        totals: The accumulator to add into.
        only_job: Jobset member to restrict the measurement to, or ``None`` to
            measure every stroke (a single-job run and a jobset's batch view).
        file_owners: Every member with strokes in THIS file, from
            :attr:`~plt_optimizer.generate.vectorize.PerCutterExport.file_jobs`.
            Used by :func:`stroke_job`'s last fallback; empty for a single-job
            run and for a file shared by several members.

    Returns:
        The number of strokes (paths) that carry cutting geometry.
    """
    strokes = 0
    position: Optional[Tuple[float, float]] = None

    def advance(last_path: StrokePath) -> Tuple[float, float]:
        """Return where the tool stops after ``last_path``.

        Args:
            last_path: The path just walked.

        Returns:
            Its last segment's end, else its pen-up destination, else a
            coordinate the caller recognises as "the tool did not move" (a path
            with no coordinates at all).
        """
        if last_path.segments:
            end = last_path.segments[-1].end
            return (end.x, end.y)
        if last_path.pen_up_position is not None:
            return (last_path.pen_up_position.x, last_path.pen_up_position.y)
        return (float("nan"), float("nan"))

    def owner_job(label_id: Optional[str]) -> Optional[str]:
        """Return the jobset member that owns one plate-frame label id.

        Args:
            label_id: The placement id a stroke resolved to, ``None`` when it
                resolved to no slot, :data:`PLATE_FRAME_LABEL` for plate-level
                furniture, or - for a single-job run, whose owner map is empty -
                the placement id itself, which is its own member.

        Returns:
            The member key, or ``None`` when nothing resolves.
        """
        if label_id is None:
            return None
        job = totals.job_of_label.get(label_id)
        return job if job is not None else label_id

    def slot_job(slot: Optional[_Slot]) -> Optional[str]:
        """Return the jobset member that owns a slot.

        Args:
            slot: The slot found by :func:`_point_owner`, or ``None``.

        Returns:
            The member key, or ``None`` for an unowned slot.
        """
        return owner_job(slot.label_id if slot is not None else None)

    def point_label(x: float, y: float, structural: bool) -> Optional[str]:
        """Resolve one point to the placement (or the sheet) that owns it.

        Args:
            x: X in device plotter units.
            y: Y in device plotter units.
            structural: Whether the measured file is a structural (border /
                hole) file, where a point in the furniture band names the sheet.

        Returns:
            The placement id, :data:`PLATE_FRAME_LABEL`, or ``None``.
        """
        slot = _point_owner(frame, x, y)
        if slot is not None:
            return slot.label_id
        if structural and _in_plate_frame(frame, x, y):
            return PLATE_FRAME_LABEL
        return None

    def stroke_job(
        cutting_segments: Sequence[Segment],
        last_path: StrokePath,
    ) -> Optional[str]:
        """Return the jobset member a whole stroke belongs to.

        THE ONE OWNERSHIP CHAIN, shared by the ``only_job`` gate and every
        per-segment charge so the two can never disagree about who owns a stroke
        (a stroke the gate claims and the charge bills to ``unattributed`` breaks
        the partition the reports are built on). On the stroke as one unit: a
        file written for exactly one member is that member's engraving by
        construction, so it wins the whole file; then the first cutting
        segment's slot (a relief pass is one contour covering every island on
        the plate, so a later segment's owner would be arbitrary); then the
        sheet's own furniture; then where the tool landed. The file rule comes
        FIRST because a member's slice of a shared sheet is measured against the
        shared slot geometry: a relief pass from Alpha's own text file sweeps
        over Beta's slot, and a slot rule would hand a stroke that Alpha wrote -
        and Alpha pays to engrave - to Beta, which measures no file it did not
        write and therefore never books it. The slot rule answers for a file
        several members share, where a slot hit really is the stroke's owner.

        Args:
            cutting_segments: The path's cutting segments.
            last_path: The path being walked.

        Returns:
            The owning member key, or ``None`` when the stroke resolves to
            neither a slot, the sheet, a landing point, nor a lone file owner.
        """
        if len(file_owners) == 1:
            # A file written for exactly one member IS that member's engraving:
            # claimed before the slot geometry, which is the shared sheet's and
            # can put one of this member's contours inside a neighbour's slot.
            return file_owners[0]
        for segment in cutting_segments:
            slot = _point_owner(
                frame,
                (segment.start.x + segment.end.x) / 2.0,
                (segment.start.y + segment.end.y) / 2.0,
            )
            if slot is not None:
                return totals.resolve(slot.label_id)
        if cutting_segments and frame is not None and kind in STRUCTURAL_KINDS:
            # The sheet's own border / registration marks, answered the same way
            # the charge answers it (see ``structural_owner`` below): a structural
            # contour that no single placement slot contains is the sheet's.
            # Testing the contour, not one of its points, is what keeps the two
            # in agreement - a sheet border is one path whose segments run past
            # every slot, so a point rule makes the owner of the same stroke
            # depend on which point is asked about, and the members stop adding
            # up to the batch. Text files are excluded because a text stroke
            # outside every slot belongs to the file's owner, not to the sheet.
            if _path_slot_owner(frame, last_path) is None:
                return totals.sheet_owner()
        if last_path.pen_up_position is not None:
            slot = _point_owner(frame, last_path.pen_up_position.x, last_path.pen_up_position.y)
            if slot is not None:
                return totals.resolve(slot.label_id)
        return None

    def contour_owners(
        path: StrokePath, cutting: Sequence[Segment]
    ) -> Optional[List[Optional[str]]]:
        """Attribute a structural contour that no single slot contains.

        A contour is attributed as ONE unit when one slot contains it (its own
        art) and as the sheet's furniture when it spans the sheet. A third case
        exists and is common: the writer merges several labels' contours, and a
        label's contours with the plate border, into ONE path, so the merged
        bounding box covers two slots and neither rule describes it. Charging
        that unit to :data:`PLATE_FRAME_LABEL` moves a label's border distance
        into the sheet row depending on how the tour merged paths - 3 copies of
        one design measured 10.50 / 7.00 / 8.75, and a plate resize permuted
        those three numbers with no change to the art. Split segment by segment,
        each part of the merge goes where its own geometry is: a segment inside
        a slot is that label's art, a segment in the sheet's furniture band is
        the plate's own. A contour wholly inside one slot takes the unit rule and
        gets the identical answer for less work.

        Args:
            path: The structural path being attributed.
            cutting: Its cutting segments.

        Returns:
            One owner per cutting segment, or ``None`` when the contour is
            contained in one slot (the caller uses :data:`structural_owner`).
        """
        if not cutting:
            return None

        def on_furniture(x: float, y: float) -> bool:
            """Whether a point lies on the sheet's own furniture.

            Args:
                x: X in device plotter units.
                y: Y in device plotter units.

            Returns:
                ``True`` when the point is inside a plate-level contour's box.
            """
            return _in_plate_frame(frame, x, y)

        owners: List[Optional[str]] = []
        for segment in cutting:
            mid_x = (segment.start.x + segment.end.x) / 2.0
            mid_y = (segment.start.y + segment.end.y) / 2.0
            # Furniture first, slot second - the opposite order from
            # ``point_label``. A sheet border runs along the plate's edge, close
            # enough to a nearby slot for the nearest-slot fallback to reach it,
            # and charging that border to whichever label sits nearest is the
            # very layout-sensitivity this split removes. A contour inside the
            # furniture band is the sheet's, whoever happens to sit near it.
            if on_furniture(mid_x, mid_y):
                owners.append(PLATE_FRAME_LABEL)
            else:
                owners.append(point_label(mid_x, mid_y, True))
        return owners

    # The art as the tour model needs it: one (entrance, exit) span per pen-down
    # run of one owner. A path can engrave several labels (the writer merges
    # contours, and a merged contour is split segment by segment - see
    # ``contour_owners``), so a run breaks at every owner change and at every
    # pen-up move. Coordinates stay in DEVICE plotter units: the model converts
    # once, so a design's tour is a function of its art alone.
    run_owner: Optional[str] = None
    run_x0 = run_y0 = run_x1 = run_y1 = 0.0

    def end_run() -> None:
        """Charge the pen-down run built so far to its owner (no-op when none)."""
        nonlocal run_owner
        if run_owner is not None:
            totals.add_stroke_span(run_owner, run_x0, run_y0, run_x1, run_y1)
        run_owner = None

    def take_run(owner: Optional[str], x0: float, y0: float, x1: float, y1: float) -> None:
        """Extend the pen-down run with one cutting segment, or start a new one.

        A run continues only when the segment is the OWNER's art AND starts
        exactly where the run stopped: a parser path can carry several pen-down
        runs of one owner with a pen-up move between them (the writer's merged
        files do, and so does every `PU..;PD..;PU..;PD..;` section a test writes),
        and the air between them is exactly what the tour model prices. Endpoint
        equality is exact device-unit equality, the same rule
        :func:`_chain_spans` chains on.

        Args:
            owner: The placement this segment's art belongs to, or ``None`` when
                no slot explains it (unattributed art is no design's tour).
            x0: Segment start X in device plotter units.
            y0: Segment start Y in device plotter units.
            x1: Segment end X in device plotter units.
            y1: Segment end Y in device plotter units.
        """
        nonlocal run_owner, run_x0, run_y0, run_x1, run_y1
        if run_owner is not None and owner == run_owner and (x0, y0) == (run_x1, run_y1):
            run_x1, run_y1 = x1, y1
            return
        end_run()
        run_owner = owner
        run_x0, run_y0, run_x1, run_y1 = x0, y0, x1, y1

    for path in document.stroke_paths:
        layer_class = (
            frame.stroke_class.get(_path_signature(path), BORDER_CLASS)
            if kind in STRUCTURAL_KINDS and frame is not None
            else None
        )
        cutting = [seg for seg in path.segments if seg.is_cutting]
        # A structural contour is attributed as ONE unit. The sheet's border is a
        # single path whose segments run past every slot on the plate, so the
        # per-segment midpoint rule that is right for a text file - where one
        # merged path really does engrave several labels - charges the same sheet
        # contour to whichever labels happen to sit under it: a per-label border
        # number a re-layout moves without the art changing (3 copies of one
        # design on one plate measured 10.50 / 7.00 / 8.75 in, and a plate resize
        # permuted those three numbers with no change to the art). A contour that
        # fits inside one slot is that label's own art (a relief label's island
        # frame is a border-class contour inside its own slot); a contour no
        # single slot contains is the sheet's furniture.
        structural_owner: Optional[str] = None
        segment_owners: Optional[List[Optional[str]]] = None
        if layer_class is not None:
            contained = _path_slot_owner(frame, path)
            structural_owner = contained.label_id if contained is not None else PLATE_FRAME_LABEL
            if contained is None:
                segment_owners = contour_owners(path, cutting)
        structural = layer_class is not None
        # One ownership answer per stroke, from the gate - and carried into
        # every charge the stroke produces (``job_owner``). A contour is the
        # unit the gate decides on because a contour is the unit the plotter
        # engraves: a sheet border is one path whose segments run past every
        # slot on the plate, so a per-segment job lookup would bill the same
        # stroke to the sheet, to a neighbour, and to nobody, in the same file.
        job_owner = stroke_job(cutting, path)
        if only_job is not None and job_owner != only_job:
            # Another member's stroke in a merged file: it contributes to
            # nothing at all - counted here, it would double the shared file's
            # toolpath across the member reports; counted unattributed, the
            # members would no longer add up to the batch view. The tool still
            # travelled it, so the position bookkeeping keeps walking.
            if path.segments or path.pen_up_position is not None:
                moved = advance(path)
                if not math.isnan(moved[0]):
                    position = moved
            continue
        if cutting:
            strokes += 1
        # A stroke (path) is unattributed when no cutting segment of it found an
        # owner - the unit that matches the per-file "strokes" count.
        owned_cutting = 0
        # One Z cycle (plunge / z-up / dwell) per stroke, charged at the first
        # cutting segment so it follows the same attribution as that stroke's
        # cutting distance - a path that spans labels plunges once.
        cycle_charged = False
        # Index of the cutting segment being charged, to pair a merged contour
        # with its per-segment owners (see ``contour_owners``).
        charged_cutting = 0
        # A drill-hole contour is ONE hole: counted on its first cutting segment,
        # because the writer draws a hole as many short arcs and a per-segment
        # count would report 24 holes for one 1/16 in punch.
        hole_path = layer_class == HOLE_CLASS
        # The gap the tool flew between the previous path's end and this path's
        # pen-up destination lands on the label it arrived at; the label it
        # lifted from is what makes the hop intra-label travel.
        if position is not None and path.pen_up_position is not None:
            gap = (
                (path.pen_up_position.x - position[0]) ** 2
                + (path.pen_up_position.y - position[1]) ** 2
            ) ** 0.5
            totals.add_rapid(
                units_to_inches(gap),
                point_label(path.pen_up_position.x, path.pen_up_position.y, structural),
                job_owner,
                departure_id=point_label(position[0], position[1], structural),
            )
        # One pen-down run at a time; the run bookkeeping is per path (see
        # ``take_run``).
        run_owner = None
        for seg in path.segments:
            # Cutting travel follows the segment's midpoint; a rapid lead
            # follows its destination, which is where the next cut starts.
            if seg.is_cutting:
                mid_x = (seg.start.x + seg.end.x) / 2.0
                mid_y = (seg.start.y + seg.end.y) / 2.0
                owner = _point_owner(frame, mid_x, mid_y)
            else:
                owner = _point_owner(frame, seg.end.x, seg.end.y)
            label_id = owner.label_id if owner is not None else None
            length = units_to_inches(seg.length)
            if structural:
                # The contour's unit owner decided above, with the segment's
                # midpoint only deciding the stroke CLASS (a merged bh file
                # carries borders and punches in one path) - except for a merged
                # contour of label art, which is split segment by segment (see
                # ``contour_owners``).
                if seg.is_cutting:
                    owner_id = (
                        segment_owners[charged_cutting]
                        if segment_owners is not None
                        else structural_owner
                    )
                    charged_cutting += 1
                    take_run(owner_id, seg.start.x, seg.start.y, seg.end.x, seg.end.y)
                    totals.add_cutting(
                        length,
                        _segment_class(kind, layer_class, owner),
                        owner_id,
                        job_owner,
                        hole_path=hole_path and not cycle_charged,
                    )
                    if not cycle_charged:
                        totals.add_stroke_cycle(
                            _segment_class(kind, layer_class, owner), owner_id, job_owner
                        )
                        cycle_charged = True
                    if owner_id is not None:
                        owned_cutting += 1
                else:
                    # A pen-up move inside one contour never leaves its owner's
                    # footprint, so both ends are the unit owner.
                    end_run()
                    totals.add_rapid(
                        length, structural_owner, job_owner, departure_id=structural_owner
                    )
                continue
            if seg.is_cutting:
                take_run(label_id, seg.start.x, seg.start.y, seg.end.x, seg.end.y)
                if not cycle_charged:
                    totals.add_stroke_cycle(
                        _segment_class(kind, layer_class, owner), label_id, job_owner
                    )
                    cycle_charged = True
                totals.add_cutting(
                    length, _segment_class(kind, layer_class, owner), label_id, job_owner
                )
                if label_id is not None:
                    owned_cutting += 1
            else:
                end_run()
                totals.add_rapid(
                    length,
                    label_id,
                    job_owner,
                    departure_id=point_label(seg.start.x, seg.start.y, structural),
                )
        end_run()
        if cutting and owned_cutting == 0:
            totals.unattributed_strokes += 1
        # Where the tool stops is where the next path starts from.
        if path.segments or path.pen_up_position is not None:
            moved = advance(path)
            if not math.isnan(moved[0]):
                position = moved
    return strokes


def _segment_class(
    kind: Optional[str],
    layer_class: Optional[str],
    owner: Optional[_Slot],
) -> str:
    """Return the stroke class of one segment.

    Args:
        kind: The file's layer kind.
        layer_class: The path's class from the plate's pen layers, or ``None``
            for a text file.
        owner: The owning placement slot, or ``None`` when unattributed.

    Returns:
        One of :data:`DISTANCE_CLASSES`.
    """
    if owner is None:
        return UNATTRIBUTED_CLASS
    if kind in STRUCTURAL_KINDS:
        return layer_class if layer_class is not None else UNATTRIBUTED_CLASS
    return RELIEF_CLASS if owner.is_relief else TEXT_CLASS


def _file_plate_number(
    stem: Any,
    plate_numbers: Sequence[int],
    frames: Mapping[int, _PlateFrame],
) -> Optional[int]:
    """Resolve which plate a per-cutter file belongs to.

    The file-name plate token is authoritative when present; a single-plate job
    (and a material that spans exactly one plate) has no token, because
    :func:`~plt_optimizer.generate.vectorize.export_per_cutter_plts` appends it
    only when a material needs disambiguating (it sits between the leading
    material tag and the cutter).

    Args:
        stem: The parsed file-name stem.
        plate_numbers: The plate numbers in report order.
        frames: The per-plate attribution frames.

    Returns:
        The 1-based plate number, or ``None`` when the file cannot be placed.
    """
    if stem.plate is not None:
        # The stem parser only records the p-marked token there, and hands back
        # its digits, so this is always a plate number (there is no unparsable
        # form to guard).
        return int(stem.plate)
    if len(plate_numbers) == 1:
        return plate_numbers[0]
    if stem.material:
        matches = [
            number
            for number in plate_numbers
            if number in frames and _format_material_tag(frames[number].material) == stem.material
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _label_meta(
    packed_plates: Sequence[Any],
    material_by_plate: Mapping[int, Optional[str]],
) -> Dict[str, Tuple[str, int, Optional[str]]]:
    """Index every placement by its spec id, plate, and material.

    Args:
        packed_plates: The packed plates, in packing order.
        material_by_plate: Stock material name per 1-based plate number.

    Returns:
        Placement id to ``(spec id, plate number, material)``.
    """
    meta: Dict[str, Tuple[str, int, Optional[str]]] = {}
    for number, plate in enumerate(packed_plates, start=1):
        material = material_by_plate.get(number, getattr(plate, "material", None))
        for placement in plate.labels:
            meta[str(placement.label_id)] = (str(placement.source_label.id), number, material)
    return meta


#: The layout-normalised travel keys every ``by_label`` and ``by_plate`` row
#: carries, in report order (see :func:`_normalized_travel`).
NORM_FIELDS: Tuple[str, ...] = (
    "own_cutting",
    "rapid_intra",
    "tour_share",
    "travel_normalized_in",
)

#: The design-row key carrying :func:`own_art_tour_in`. Deliberately NOT in
#: :data:`NORM_FIELDS`: it is a second, independent travel MODEL over a design's
#: own strokes, and adding it to the normalized sum would double-count every hop
#: the report already measures (it includes what ``rapid_intra`` measures) and
#: would break the reconciliation with ``distance.total``.
TOUR_MODEL_FIELD = "tour_model_in"

#: Design-row flag naming the one case ``tour_model_in`` reports ``None``: the
#: design's art exceeds :data:`TOUR_MODEL_MAX_STROKES`.
TOUR_MODEL_CAPPED_FIELD = "tour_model_capped"

#: Maximum chained strokes :func:`own_art_tour_in` will model. The tour is a
#: greedy nearest-neighbour, so its cost is quadratic in the chain count, and the
#: report is built in the same process as the job on the plotter PC. Chaining
#: (see :func:`_chain_spans`) collapses a whole pen-down run into ONE node, so a
#: relief fill's tens of thousands of arcs are a single node and the cap is out of
#: reach of real art. A design that does exceed it reports ``tour_model_in: null``
#: with :data:`TOUR_MODEL_CAPPED_FIELD` true - never a value computed over an
#: arbitrary subset of its art, which would move when the layout moves.
TOUR_MODEL_MAX_STROKES: int = 4000

#: Chain count up to which :func:`own_art_tour_in` refines its greedy route with
#: 2-opt and segment moves. Greedy nearest-neighbour is a poor tour on dispersed
#: art - measured on 40 random artworks of 5-8 strokes it ran up to 1.67x the
#: optimal route - and a number that is 60% padding is not a cost signal, so small
#: art (every real glyph, panel and mark, and the whole sheet furniture) gets the
#: local search that closes that gap. Local search is O(n^2) per sweep, and the
#: report is built in the job process, so art above this count keeps the greedy
#: route alone: a monotone, deterministic UPPER bound on a good tour, which is the
#: same convention the plotter's own fast tour mode documents (2-opt on top of
#: nearest-neighbour, :mod:`plt_optimizer.generate.vectorize`).
TOUR_MODEL_REFINE_MAX_CHAINS: int = 256


def _chain_spans(spans: Sequence[float]) -> List[Tuple[float, float, float, float]]:
    """Join strokes that share an exact endpoint into pen-down chains.

    The plotter engraves a stroke pen-down from its entrance to its exit; when one
    stroke's exit is exactly the next stroke's entrance the tool never lifts, so
    the pair is ONE visit as far as air travel is concerned. Chaining is a property
    of the ART, not of the layout - and it is what keeps the tour model of a relief
    fill (tens of thousands of arcs, one serpentine run) at a single node instead
    of tens of thousands of nearest-neighbour candidates.

    Args:
        spans: Flat ``(x0, y0, x1, y1)`` per stroke - entrance then exit - in
            device plotter units, in measurement order.

    Returns:
        One ``(x0, y0, x1, y1)`` per maximal pen-down chain, in the order each
        chain's first stroke was measured. A vertex shared by more than two strokes
        (contours meeting at one point) is resolved greedily in measurement order;
        how such a junction is paired changes no distance, only which pair of ends
        the chain reports.
    """
    count = len(spans) // 4
    if count == 0:
        return []
    adj: Dict[Tuple[float, float], List[int]] = {}
    for index in range(count):
        base = index * 4
        adj.setdefault((spans[base], spans[base + 1]), []).append(index)
        adj.setdefault((spans[base + 2], spans[base + 3]), []).append(index)
    used = [False] * count

    def take(point: Tuple[float, float]) -> int:
        """Return the index of one unused stroke touching ``point``, or -1.

        Args:
            point: The endpoint to extend from.

        Returns:
            The stroke index, or -1 when every stroke at that point is used.
        """
        bucket = adj.get(point)
        if bucket is None:
            return -1
        while bucket:
            index = bucket.pop()
            if not used[index]:
                return index
        return -1

    chains: List[Tuple[float, float, float, float]] = []
    for index in range(count):
        if used[index]:
            continue
        used[index] = True
        base = index * 4
        start = (spans[base], spans[base + 1])
        end = (spans[base + 2], spans[base + 3])
        for extending_start in (True, False):
            while True:
                point = start if extending_start else end
                nxt = take(point)
                if nxt < 0:
                    break
                used[nxt] = True
                base = nxt * 4
                head = (spans[base], spans[base + 1])
                tail = (spans[base + 2], spans[base + 3])
                other = tail if head == point else head
                if extending_start:
                    start = other
                else:
                    end = other
        chains.append((start[0], start[1], end[0], end[1]))
    return chains


def own_art_tour_in(
    spans: Sequence[float],
    max_strokes: Optional[int] = None,
) -> Optional[float]:
    """MODEL the air travel a tour needs to engrave one design's OWN strokes.

    A MODEL, not a measurement. ``distance.by_label[].rapid`` and
    ``distance.total.rapid`` are what the machine flew; this function answers a
    different question - what would a tour spend if it visited nothing but these
    strokes? Because the answer depends on no plate, no neighbour and no packing,
    it is the same number in every layout of the same art, which is what the
    apportioned ``tour_share`` cannot be (see :func:`_normalized_travel`).

    The model: chain the strokes into pen-down runs (:func:`_chain_spans`) - a
    stroke whose exit is exactly the next stroke's entrance is engraved without a
    pen-up, so the run is ONE visit; start at the endpoint nearest the lower-left
    corner of the art's own bounding box, a fact about the art and not about the
    sheet; fly the greedy nearest-neighbour route, entering each chain at its
    nearer end and leaving by its far end; then shorten that route with 2-opt
    reversals (:func:`_two_opt_route`) while the chain count is at or below
    :data:`TOUR_MODEL_REFINE_MAX_CHAINS`. The path is open - no return to the
    start, no hop from the plotter origin: where the machine parks is plate
    context.

    Why the refinement: greedy nearest-neighbour alone is a poor tour on dispersed
    art - measured against an exact Held-Karp optimum on 60 random artworks of
    5-9 chains, greedy ran 1.080x the optimum on average and 1.666x at worst,
    while greedy + 2-opt ran 1.042x on average and 1.356x at worst (18 of 60
    exactly optimal), and never worse than greedy on any of them. A number that is
    60% padding is not a cost signal. Real art is small compared with the refine
    cap: the twin fixture's busiest design is 28 chains; the whole 14x14 sheet
    furniture is 497 (above the cap, priced by the greedy route alone - a
    deterministic upper bound on a good tour, the same convention the plotter's own
    fast tour mode documents: 2-opt on top of nearest-neighbour, see
    :mod:`plt_optimizer.generate.vectorize`).

    Determinism: ties break on the candidates' own coordinates, never on
    measurement order, and a 2-opt sweep takes the first strict improvement in
    index order, so the value is stable across files, processes and the packer's
    90-degree rotations (a rotation is an isometry - every distance this model
    reads is preserved, so every accepted move is the same move). Translation
    invariance is the same fact.

    What it is NOT: an additive term. Its sum over a job's designs is NOT
    ``distance.total.rapid_tour`` - a real tour shares hops between designs, and a
    per-design tour counts a hop into and out of every design separately. That is
    why the field lives beside ``tour_share`` and reconciles with nothing.

    Args:
        spans: Flat ``(x0, y0, x1, y1)`` per stroke, device plotter units, in
            measurement order.
        max_strokes: Refuse above this chain count. Defaults to
            :data:`TOUR_MODEL_MAX_STROKES`, read at call time.

    Returns:
        The modelled tour in inches; ``0.0`` for an art with no stroke or one
        stroke (a single visit flies no hop); ``None`` when the chain count
        exceeds ``max_strokes``.
    """
    limit = TOUR_MODEL_MAX_STROKES if max_strokes is None else max_strokes
    chains = _chain_spans(spans)
    count = len(chains)
    if count <= 1:
        return 0.0
    if count > limit:
        return None

    # Canonical start: the chain endpoint nearest the lower-left corner of the
    # art's OWN bounding box - a fact about the art, not about the sheet.
    min_x = min(min(chain[0], chain[2]) for chain in chains)
    min_y = min(min(chain[1], chain[3]) for chain in chains)
    best_corner: Optional[Tuple[float, float, float, float, float, float, float]] = None
    start_chain = 0
    start_end = 0
    for chain_index, (x0, y0, x1, y1) in enumerate(chains):
        for end in (0, 2):
            px = x0 if end == 0 else x1
            py = y0 if end == 0 else y1
            token = ((px - min_x) ** 2 + (py - min_y) ** 2, px, py, x0, y0, x1, y1)
            if best_corner is None or token < best_corner:
                best_corner = token
                start_chain = chain_index
                start_end = end
    start = chains[start_chain]
    # The tool engraves the start chain first, so it is standing at that chain's
    # FAR end when the first hop begins - the canonical end it entered by is
    # behind it. Charging the hop from the entry point would price a flight the
    # machine already made pen-down.
    exit_end = 2 - start_end
    x, y = start[exit_end], start[exit_end + 1]

    hypot = math.hypot
    unvisited = set(range(count))
    unvisited.discard(start_chain)
    # The route as a list of (chain index, entry end): entry end 0 means the tool
    # flies to (x0, y0) and leaves by (x1, y1), entry end 2 the other way round.
    route: List[Tuple[int, int]] = [(start_chain, start_end)]
    x, y = start[exit_end], start[exit_end + 1]
    while unvisited:
        best_distance = math.inf
        best_index = -1
        best_entry = 0
        best_token: Tuple[float, float, float, float, float, float] = (math.inf,) * 6
        for chain_index in unvisited:
            x0, y0, x1, y1 = chains[chain_index]
            d0 = hypot(x0 - x, y0 - y)
            d1 = hypot(x1 - x, y1 - y)
            if d0 <= d1:
                # Enter at the near end, leave by the far end.
                distance, entry, entry_end = d0, (x0, y0), 0
            else:
                distance, entry, entry_end = d1, (x1, y1), 2
            if distance < best_distance:
                take_candidate = True
            elif distance == best_distance:
                # Deterministic tie-break on the art's own coordinates, so the
                # route - and the printed number - never depends on file order.
                take_candidate = (entry[0], entry[1], x0, y0, x1, y1) < best_token
            else:
                take_candidate = False
            if take_candidate:
                best_distance = distance
                best_index = chain_index
                best_entry = entry_end
                best_token = (entry[0], entry[1], x0, y0, x1, y1)
        if best_index < 0:
            break
        unvisited.discard(best_index)
        route.append((best_index, best_entry))
        chain = chains[best_index]
        x, y = chain[2 - best_entry], chain[3 - best_entry]

    if count <= TOUR_MODEL_REFINE_MAX_CHAINS:
        route = _two_opt_route(chains, route)
    return _route_hops_in(chains, route)


def _chain_exit(chain: Tuple[float, float, float, float], entry_end: int) -> Tuple[float, float]:
    """The point the tool is standing at after engraving a chain pen-down.

    Args:
        chain: The ``(x0, y0, x1, y1)`` chain.
        entry_end: 0 when the tool entered at ``(x0, y0)``, 2 when it entered at
            ``(x1, y1)``.

    Returns:
        The far endpoint - the exit the next hop starts from.
    """
    return (chain[2 - entry_end], chain[3 - entry_end])


def _route_hops_in(
    chains: Sequence[Tuple[float, float, float, float]],
    route: Sequence[Tuple[int, int]],
) -> float:
    """Total hop distance of a route, in inches.

    Args:
        chains: The art's chains.
        route: The visit order as ``(chain index, entry end)`` pairs.

    Returns:
        The sum of the hops between consecutive visits, in inches. No entry hop
        and no return hop: the same open-path convention as
        :func:`own_art_tour_in`.
    """
    hypot = math.hypot
    total = 0.0
    for index in range(1, len(route)):
        previous = chains[route[index - 1][0]]
        x, y = _chain_exit(previous, route[index - 1][1])
        chain = chains[route[index][0]]
        entry = route[index][1]
        total += hypot(chain[entry] - x, chain[entry + 1] - y)
    return units_to_inches(total)


def _two_opt_route(
    chains: Sequence[Tuple[float, float, float, float]],
    route: List[Tuple[int, int]],
) -> List[Tuple[int, int]]:
    """Shorten a route by 2-opt reversals, deterministically.

    A 2-opt move reverses a contiguous slice of the visit order and enters every
    reversed chain at its OTHER end (the chain is engraved pen-down, so reversing
    the visit means reversing the cut direction). Reversing a slice leaves every
    hop INSIDE it the same length - each internal hop is between the same pair of
    chain ends - so only the two hops at the slice's borders change, and the move
    is scored from those two alone.

    Determinism: the first strict improvement in index order is applied and the
    sweep restarts, so the result depends on the geometry alone, never on dict
    order, file order or a random seed. Under a translation or rotation every
    distance is preserved, so the accepted moves - and the final length - are the
    same, which is what keeps the model invariant (see :func:`own_art_tour_in`).

    Args:
        chains: The art's chains.
        route: The greedy route to improve, as ``(chain index, entry end)`` pairs.

    Returns:
        The improved route. Its first visit is untouched: the canonical start is
        the model's convention, not a variable.
    """
    count = len(route)
    if count < 3:
        return route
    hypot = math.hypot

    def hop(left: Tuple[int, int], right: Tuple[int, int]) -> float:
        """Device-unit hop from one visit's exit to the next visit's entrance.

        Args:
            left: The visit the tool is leaving.
            right: The visit it is flying to.

        Returns:
            The hop length in device plotter units.
        """
        x, y = _chain_exit(chains[left[0]], left[1])
        chain = chains[right[0]]
        return hypot(chain[right[1]] - x, chain[right[1] + 1] - y)

    def flip(visit: Tuple[int, int]) -> Tuple[int, int]:
        """The same visit with the chain engraved the other way round.

        Args:
            visit: The ``(chain index, entry end)`` pair.

        Returns:
            The pair entering at the opposite end.
        """
        return (visit[0], 2 - visit[1])

    # One pass is O(n^2) and each accepted move strictly shortens the route, so
    # the loop terminates; the sweep cap is a guard for pathological art, not a
    # normal exit (a 256-chain design converges in a handful of sweeps).
    for _sweep in range(4 * count):
        improved = False
        for i in range(1, count - 1):
            left = route[i - 1]
            for j in range(i + 1, count):
                removed = hop(left, route[i])
                added = hop(left, flip(route[j]))
                if j + 1 < count:
                    removed += hop(route[j], route[j + 1])
                    added += hop(flip(route[i]), route[j + 1])
                # Relative improvement, so the acceptance test does not depend on
                # the absolute scale of the art (a 0.1 in label and a 60 in sheet
                # are both judged on their own distances).
                if added < removed * (1.0 - 1e-12):
                    block = [flip(visit) for visit in reversed(route[i : j + 1])]
                    route = route[:i] + block + route[j + 1 :]
                    improved = True
                    break
            if improved:
                break
        if not improved:
            break
    return route


def _tour_model_value(model: Optional[float]) -> Optional[float]:
    """Round a modelled tour for a report row, keeping the refusal to model.

    Args:
        model: Inches from :func:`own_art_tour_in`, or ``None`` when the design's
            art exceeds :data:`TOUR_MODEL_MAX_STROKES`.

    Returns:
        The rounded inches, or ``None``.
    """
    return None if model is None else _round(model)


def _tour_models(totals: _DistanceTotals) -> Dict[Tuple[int, str], Optional[float]]:
    """Model the own-art tour of every measured ``(plate, label)`` row.

    Args:
        totals: The accumulators filled by the measurement pass.

    Returns:
        ``(plate, label)`` key to :func:`own_art_tour_in` of that row's own
        strokes, inches (``None`` when the row's art exceeds the cap).
    """
    return {key: own_art_tour_in(spans) for key, spans in totals.strokes_by_key.items()}


def _allocate_shares(total: float, weights: Sequence[float]) -> List[float]:
    """Split ``total`` across ``weights`` so the rounded parts add up exactly.

    Rounding each share on its own leaks a few ten-millionths of an inch per row,
    and a job's rows are compared by summation (``sum(by_label) ==
    distance.total``), so the split is done in units of
    :data:`USAGE_FLOAT_DECIMALS` and the leftover units go to the largest
    fractions (largest-remainder), which keeps the printed rows additive.

    Args:
        total: The distance to split, in inches.
        weights: Per-row weights; all zero (or empty) spreads the total evenly.

    Returns:
        One share per weight, in inches, summing to ``total`` rounded to
        :data:`USAGE_FLOAT_DECIMALS`.
    """
    scale = 10**USAGE_FLOAT_DECIMALS
    target = int(round(total * scale))
    if target <= 0 or not weights:
        return [0.0] * len(weights)
    weight_sum = sum(weights)
    if weight_sum <= 0:
        base = [target // len(weights)] * len(weights)
        for index in range(target - sum(base)):
            base[index] += 1
        return [units / scale for units in base]
    raw = [target * weight / weight_sum for weight in weights]
    base = [int(math.floor(value)) for value in raw]
    leftover = target - sum(base)
    order = sorted(range(len(weights)), key=lambda index: (-(raw[index] - base[index]), index))
    for index in order[:leftover]:
        base[index] += 1
    return [units / scale for units in base]


def _normalized_travel(totals: _DistanceTotals) -> Dict[Tuple[int, str], Dict[str, Any]]:
    """Split each plate's tour travel onto rows so its attribution survives a re-layout.

    A per-label ``rapid`` number is a tour number: it is the air travel the
    optimizer spent getting to that copy, and moving the copy moves the number
    (3 copies of one design measured 0.32 / 3.88 / 4.29 in on one plate and
    1.85 / 1.92 / 4.71 in on a 14 x 10 in plate - the art never changed).
    Layout-invariant travel is separated from layout-relative travel:

    * ``rapid_intra`` - the hops that lifted from and landed on the same row, so
      they never left its footprint (measured: 100% of a text layer's rapid, and
      of a relief layer's).
    * ``tour_share`` - the plate's remaining rapid (the pool: plate rapid minus
      every row's intra) split across the plate's rows in proportion to their
      own cutting distance, i.e. the art each row contributed to the tour.

    The split is a deliberate apportionment, not a measurement, and it is exact:
    the shares add to the pool and every plate's pool plus the unattributed rapid
    is the job's rapid.

    Args:
        totals: The accumulators filled by the measurement pass.

    Returns:
        ``(plate, label)`` key to ``own_cutting`` / ``rapid_intra`` /
        ``tour_share`` / ``travel_normalized_in``, inches rounded to
        :data:`USAGE_FLOAT_DECIMALS`.
    """
    keys = sorted(set(totals.intra_keys) | set(totals.cutting_by_key) | set(totals.rapid_intra))
    intra_by_key = {key: totals.rapid_intra.get(key, 0.0) for key in keys}
    own_by_key = {key: totals.cutting_by_key.get(key, 0.0) for key in keys}

    # The pool is per plate: the plate's rapid, minus the travel its rows already
    # own. A plate whose rows' intra exceeds its rapid (it cannot, in a
    # consistent measurement: intra travel is charged to the plate too) clamps to
    # zero rather than handing the rows negative tour travel.
    plates: Dict[int, List[Tuple[int, str]]] = {}
    for key in keys:
        plates.setdefault(key[0], []).append(key)
    shares: Dict[Tuple[int, str], float] = {}
    for plate, plate_keys in plates.items():
        pool = totals.by_plate.get(plate, [0.0, 0.0])[1] - sum(
            intra_by_key[key] for key in plate_keys
        )
        for key, share in zip(
            plate_keys, _allocate_shares(max(0.0, pool), [own_by_key[key] for key in plate_keys])
        ):
            shares[key] = share
    return {
        key: {
            "scope": LABEL_SCOPE if key[1] != PLATE_FRAME_LABEL else PLATE_ART_SCOPE,
            "own_cutting": _round(own_by_key[key]),
            "rapid_intra": _round(intra_by_key[key]),
            "tour_share": _round(shares.get(key, 0.0)),
            "travel_normalized_in": _round(
                own_by_key[key] + intra_by_key[key] + shares.get(key, 0.0)
            ),
        }
        for key in keys
    }


def _design_holes(resolved_labels: Sequence[ResolvedLabel]) -> Dict[str, Tuple[int, int]]:
    """Count the drill holes a DESIGN carries, by design identity.

    ``usage.holes`` counts the holes of every copy (``len(label.holes) * count``),
    which is what punch consumption wants. A per-COPY accounting row needs the
    design's own count: a row that grew when `count` grew would read as a design
    change, and the job-level number is already in ``usage.holes.by_label``.

    Args:
        resolved_labels: The job's resolved labels.

    Returns:
        Spec id to ``(holes per copy, holes for the job)``.
    """
    holes: Dict[str, Tuple[int, int]] = {}
    for label in resolved_labels:
        per_copy = len(label.holes)
        holes[str(label.id)] = (per_copy, per_copy * max(1, int(label.count)))
    return holes


def _normalized_plate_totals(
    norm: Mapping[Tuple[int, str], Mapping[str, Any]],
) -> Dict[int, Dict[str, float]]:
    """Sum the layout-normalised travel of a plate's rows, per plate.

    Args:
        norm: The per-row numbers from :func:`_normalized_travel`.

    Returns:
        Plate number to the plate's ``own_cutting`` / ``rapid_intra`` /
        ``tour_share`` / ``travel_normalized_in``, inches (unrounded - the
        renderer rounds).
    """
    fields = ("own_cutting", "rapid_intra", "tour_share", "travel_normalized_in")
    plate_totals: Dict[int, Dict[str, float]] = {}
    for (plate, _label), row in norm.items():
        bucket = plate_totals.setdefault(plate, dict.fromkeys(fields, 0.0))
        for field_name in fields:
            bucket[field_name] += float(row[field_name])
    return plate_totals


def _distance_rows(
    totals: _DistanceTotals,
    frames: Mapping[int, _PlateFrame],
    label_meta: Mapping[str, Tuple[str, int, Optional[str]]],
    holes_by_spec: Mapping[str, Tuple[int, int]],
) -> Dict[str, Any]:
    """Render the measured distances as the report's ``usage.distance`` block.

    Args:
        totals: The accumulators filled by the measurement pass.
        frames: The per-plate attribution frames (for plate materials).
        label_meta: Placement id to ``(spec id, plate number, material)``.
        holes_by_spec: Spec id to the design's drill-hole count, per copy and
            for the job (see :func:`_design_holes`). Counted from the DESIGN, so
            a row does not move when a plate's slots move.

    Returns:
        The distance block, in inches, with a foot conversion on the totals.
    """
    cutting = totals.cutting
    rapid = totals.rapid
    available = bool(totals.files)

    def plate_material(key: int) -> Optional[str]:
        frame = frames.get(key)
        return frame.material if frame is not None else None

    by_cutter_keys = sorted(
        totals.by_cutter,
        key=lambda key: (-totals.by_cutter[key][0], _sort_token(key[0]), str(key[1])),
    )
    by_material_keys = sorted(
        totals.by_material,
        key=lambda key: (-totals.by_material[key][0], _sort_token(key)),
    )
    by_job_keys = sorted(
        totals.by_job,
        key=lambda key: (-totals.by_job[key][0], _sort_token(key)),
    )
    by_plate_keys = sorted(totals.by_plate, key=lambda key: (-totals.by_plate[key][0], key))
    by_label_keys = sorted(
        totals.by_label,
        key=lambda key: (-totals.by_label[key][0], key),
    )
    # The layout-normalised split of every ``(plate, label)`` row, plus its
    # per-plate sum: a row's ``rapid`` is a tour number a re-layout moves, so the
    # block also carries the invariant parts of it explicitly (see
    # :func:`_normalized_travel`).
    norm = _normalized_travel(totals)
    plate_norm = _normalized_plate_totals(norm)
    norm_fields = NORM_FIELDS
    # The second travel model, measured over each row's OWN strokes: layout-
    # invariant by construction, and deliberately outside the reconciliation (see
    # :func:`own_art_tour_in`).
    tour_models = _tour_models(totals)

    def tour_model_fields(plate: int, label_id: str) -> Dict[str, Any]:
        """The own-art tour model of one ``(plate, label)`` row, as report fields.

        Args:
            plate: The 1-based plate number (or :data:`UNRESOLVED_PLATE`).
            label_id: The placement id (or :data:`PLATE_FRAME_LABEL`).

        Returns:
            :data:`TOUR_MODEL_FIELD` / :data:`TOUR_MODEL_CAPPED_FIELD`. A row the
            measurement pass recorded no strokes for - sheet furniture drawn on a
            plate that has none - reports ``0.0``: there is no art to tour.
        """
        if (plate, label_id) not in tour_models:
            return {TOUR_MODEL_FIELD: 0.0, TOUR_MODEL_CAPPED_FIELD: False}
        model = tour_models[(plate, label_id)]
        return {TOUR_MODEL_FIELD: _tour_model_value(model), TOUR_MODEL_CAPPED_FIELD: model is None}

    def plate_tour_model_fields(plate: int) -> Dict[str, Any]:
        """The own-art tour model summed over every row of one plate.

        The plate row's other travel fields are plate sums, so this is too. A plate
        with one over-cap design reports ``null`` with the cap flag set - never a
        partial sum of the rows that were modelled.

        Args:
            plate: The 1-based plate number (or :data:`UNRESOLVED_PLATE`).

        Returns:
            :data:`TOUR_MODEL_FIELD` / :data:`TOUR_MODEL_CAPPED_FIELD`.
        """
        models = [value for (row_plate, _label), value in tour_models.items() if row_plate == plate]
        if not models:
            return {TOUR_MODEL_FIELD: 0.0, TOUR_MODEL_CAPPED_FIELD: False}
        total = 0.0
        for value in models:
            if value is None:
                return {TOUR_MODEL_FIELD: None, TOUR_MODEL_CAPPED_FIELD: True}
            total += value
        return {TOUR_MODEL_FIELD: _round(total), TOUR_MODEL_CAPPED_FIELD: False}

    # Job roll-up of the normalized split, over EVERY row (designs and the
    # plate-frame furniture). The tour is what is left of the plate's rapid once
    # every row's intra-label hops and the unattributed rapid are taken out, so
    # the three numbers close against ``rapid`` by construction.
    intra_total = sum(float(row["rapid_intra"]) for row in norm.values())
    tour_total = rapid - intra_total - totals.unattributed_rapid

    # The same roll-up one level up: per DESIGN, not per placed copy. A design's
    # copies are numbered by placement, so a repack renumbers them; the design key
    # is content-addressed and survives, which is why the fleet history joins
    # here. No plate, no stock: a design that moves sheets is the same design.
    design_norm: Dict[str, Dict[str, float]] = {}
    design_placements: Dict[str, List[str]] = {}
    # Spec id -> the modelled tour summed over its copies; ``None`` once any copy
    # was too large to model (never a partial sum of the copies that were).
    design_tour: Dict[str, Optional[float]] = {}
    for _plate, label_id in sorted(norm):
        if label_id == PLATE_FRAME_LABEL:
            continue
        spec_id = label_meta.get(label_id, (label_id, UNRESOLVED_PLATE, None))[0]
        bucket = design_norm.setdefault(spec_id, dict.fromkeys(norm_fields, 0.0))
        for field_name in norm_fields:
            bucket[field_name] += float(norm[(_plate, label_id)][field_name])
        model = tour_models.get((_plate, label_id))
        running = design_tour.setdefault(spec_id, 0.0)
        if model is None:
            design_tour[spec_id] = None
        elif running is not None:
            design_tour[spec_id] = running + model
        design_placements.setdefault(spec_id, []).append(label_id)
    by_design_keys = sorted(
        design_norm,
        key=lambda key: (-design_norm[key]["travel_normalized_in"], _sort_token(key)),
    )

    def normalized_fields(plate: int, label_id: str) -> Dict[str, Any]:
        """The normalized-travel keys of one row, summed over its plates.

        Args:
            plate: The row's plate number, or :data:`UNRESOLVED_PLATE` to sum
                the label's rows across every plate - a placed design lives on
                one plate, so the sum is that row, while the plate-frame id is
                spread over all of them.
            label_id: The row's placement id (or :data:`PLATE_FRAME_LABEL`).

        Returns:
            ``own_cutting`` / ``rapid_intra`` / ``tour_share`` /
            ``travel_normalized_in``, inches rounded.
        """
        keys = [
            key
            for key in norm
            if key[1] == label_id and (plate == UNRESOLVED_PLATE or key[0] == plate)
        ]
        return {
            field_name: _round(sum(float(norm[key][field_name]) for key in keys))
            for field_name in norm_fields
        }

    return {
        "available": available,
        "note": (
            ""
            if available
            else "No PLT files were found next to the report, so the tool "
            "travel of this job could not be measured."
        ),
        "units": "inches",
        "total": {
            "cutting": _round(cutting),
            "rapid": _round(rapid),
            "total": _round(cutting + rapid),
            "cutting_ft": _round(cutting / IN_PER_FT),
            "rapid_ft": _round(rapid / IN_PER_FT),
            "total_ft": _round((cutting + rapid) / IN_PER_FT),
            # The split of ``rapid`` whose attribution a re-layout cannot move (see
            # :func:`_normalized_travel`): hops inside a row's own footprint, plus
            # the tour travel apportioned onto rows. ``travel_normalized_in``
            # leaves the unattributed rapid OUT - it belongs to no row, so no row
            # may claim it - and is the number a consumption history compares.
            "rapid_intra": _round(intra_total),
            "rapid_tour": _round(tour_total),
            "travel_normalized_in": _round(cutting + intra_total + tour_total),
        },
        "by_movement": {"cutting": _round(cutting), "rapid": _round(rapid)},
        "by_class": {
            class_name: _round(totals.by_class.get(class_name, 0.0))
            for class_name in DISTANCE_CLASSES
        },
        "by_cutter": [
            {
                "cutter": cutter,
                "kind": kind,
                "files": int(totals.by_cutter[key][2]),
                "cutting": _round(totals.by_cutter[key][0]),
                "rapid": _round(totals.by_cutter[key][1]),
            }
            for key in by_cutter_keys
            for cutter, kind in (key,)
        ],
        "by_material": [
            {
                "material": key,
                "material_label": _material_label(key),
                "cutting": _round(totals.by_material[key][0]),
                "rapid": _round(totals.by_material[key][1]),
            }
            for key in by_material_keys
        ],
        # Jobset runs only (absent for a single job): the same toolpath, summed
        # per member. Every stroke has exactly one owner, so this list adds up
        # to ``total`` - the per-job numbers reconcile with the batch total.
        **(
            {
                "by_job": [
                    {
                        "job": key,
                        "cutting": _round(totals.by_job[key][0]),
                        "rapid": _round(totals.by_job[key][1]),
                        "total": _round(sum(totals.by_job[key])),
                    }
                    for key in by_job_keys
                ]
            }
            if by_job_keys
            else {}
        ),
        "by_plate": [
            {
                "plate": None if key == UNRESOLVED_PLATE else key,
                "scope": PLATE_TOTAL_SCOPE,
                "material": plate_material(key),
                "cutting": _round(totals.by_plate[key][0]),
                "rapid": _round(totals.by_plate[key][1]),
                "holes": sum(
                    count for (plate, _label), count in totals.hole_paths.items() if plate == key
                ),
                **{
                    field_name: _round(plate_norm.get(key, {}).get(field_name, 0.0))
                    for field_name in NORM_FIELDS
                },
                **plate_tour_model_fields(key),
            }
            for key in by_plate_keys
        ],
        "by_label": [
            {
                "label_id": key,
                "spec_id": label_meta.get(key, (key, UNRESOLVED_PLATE, None))[0],
                "plate": plate_or_none(label_meta.get(key, (key, UNRESOLVED_PLATE, None))[1]),
                "material": label_meta.get(key, (key, UNRESOLVED_PLATE, None))[2],
                "cutting": _round(totals.by_label[key][0]),
                "rapid": _round(totals.by_label[key][1]),
                # The row's grain, always explicit: one placed copy, or the
                # sheet's own furniture (whose `label_id` is the plate-frame id).
                "scope": LABEL_SCOPE if key != PLATE_FRAME_LABEL else PLATE_ART_SCOPE,
                **(
                    {
                        "plate_frame": True,
                        "plate_description": PLATE_FURNITURE_TEXT,
                        # Counted from the MEASURED geometry: a sheet's furniture
                        # has no design to count holes from, and the plate-frame
                        # id is spread over every plate's furniture.
                        "holes": sum(totals.hole_paths.values()),
                    }
                    if key == PLATE_FRAME_LABEL
                    else {
                        "holes": holes_by_spec.get(
                            label_meta.get(key, (key, UNRESOLVED_PLATE, None))[0], (0, 0)
                        )[0],
                        "per_copy_count": 1,
                    }
                ),
                **normalized_fields(label_meta.get(key, (key, UNRESOLVED_PLATE, None))[1], key),
                **tour_model_fields(label_meta.get(key, (key, UNRESOLVED_PLATE, None))[1], key),
                "by_class": {
                    class_name: _round(totals.class_by_label.get(key, _zero_classes())[class_name])
                    for class_name in DISTANCE_CLASSES
                },
            }
            for key in by_label_keys
        ],
        # DESIGN SCOPE - the row a consumption history joins on. ``by_label`` is
        # one placed copy and carries the plate it sits on, so a re-layout moves
        # its ``rapid`` and its ``plate``; this array has neither key, and its
        # travel is the split whose attribution a re-layout cannot move. Mirrors
        # ``time.by_spec`` in inches.
        "by_design_travel": [
            {
                "spec_id": key,
                "scope": DESIGN_SCOPE,
                "copies": len(design_placements[key]),
                "placements": sorted(design_placements[key]),
                # Counted from the DESIGN (per copy x the copies laid), so a row
                # moves when the art changes, never when its slots move.
                "holes": holes_by_spec.get(key, (0, 0))[1],
                **{field_name: _round(design_norm[key][field_name]) for field_name in norm_fields},
                # A SECOND travel model, not a share of the measured pool: the air
                # travel a tour would spend visiting this design's own strokes,
                # summed over its copies (divide by ``copies`` for the per-copy
                # model). It moves when the ART moves and never when a neighbour,
                # a sheet size or a spacing moves - which is exactly what
                # ``tour_share`` cannot promise. It is not in
                # ``travel_normalized_in`` and reconciles with nothing: a real
                # tour shares its hops between designs, so the sum of per-design
                # tours is NOT ``total.rapid_tour`` (see :func:`own_art_tour_in`).
                # ``null`` pairs with ``tour_model_capped`` - the art is too large
                # to model, and no subset of it is reported as if it were the whole.
                TOUR_MODEL_FIELD: _tour_model_value(design_tour.get(key)),
                TOUR_MODEL_CAPPED_FIELD: design_tour.get(key) is None,
            }
            for key in by_design_keys
        ],
        "files": totals.files,
        "unattributed": {
            "strokes": totals.unattributed_strokes,
            "cutting": _round(totals.unattributed_cutting),
            "rapid": _round(totals.unattributed_rapid),
        },
    }


def plate_or_none(number: int) -> Optional[int]:
    """Return a plate number, or ``None`` for the unresolved sentinel.

    Args:
        number: The 1-based plate number, or :data:`UNRESOLVED_PLATE`.

    Returns:
        The plate number, or ``None``.
    """
    return None if number == UNRESOLVED_PLATE else number


def _merge_ops(
    bucket: Dict[Any, List[float]],
    key: Any,
    values: Sequence[float],
) -> None:
    """Fold one file's operation seconds into a keyed bucket.

    The per-file values are folded **unrounded** so every time bucket sums
    back to the job total exactly (the same invariant the distance buckets
    keep); only the rendered rows are rounded.

    Args:
        bucket: The accumulator map (cutter / material / plate keyed).
        key: The bucket row's key.
        values: The file's ``[cutting, rapid, plunge, z_up, dwell]`` seconds.
    """
    row = bucket.setdefault(key, _zero_ops())
    for index, value in enumerate(values):
        row[index] += value


def _distance_usage(
    plt_files: Sequence[Path],
    frames: Mapping[int, _PlateFrame],
    material_by_plate: Mapping[int, Optional[str]],
    label_meta: Mapping[str, Tuple[str, int, Optional[str]]],
    rates_by_layer: Optional[Mapping[str, _LayerRates]],
    rates_by_plate: Optional[Mapping[Tuple[int, str], _LayerRates]] = None,
    rates_by_signature: Optional[Mapping[Tuple[ToolOptionKey, str], _LayerRates]] = None,
    signature_of_file: Optional[Mapping[Tuple[str, str], ToolOptionKey]] = None,
    job_of_label: Optional[Mapping[str, str]] = None,
    plate_owner_of: Optional[Mapping[int, str]] = None,
    file_jobs: Optional[Mapping[Path, Sequence[str]]] = None,
    only_job: Optional[str] = None,
) -> Tuple[_DistanceTotals, Dict[str, int]]:
    """Measure the tool travel (and run time) of the emitted per-cutter PLT files.

    Args:
        plt_files: The written per-cutter PLT paths, in write order. These are
            what the travel is measured from.
        frames: The per-plate attribution frames.
        material_by_plate: Stock material name per 1-based plate number.
        label_meta: Placement id to ``(spec id, plate number, material)``.
        rates_by_layer: Run-time rates per ``tool_options`` layer, or ``None``
            when no cutting velocity is configured (time is then not measured).
        rates_by_plate: Run-time rates of a plate that declares its own
            ``tool_options`` block, keyed by ``(1-based plate number, layer)``.
            A file whose plate is listed here is measured at that plate's rates
            (the block its own headers were written with); every other file
            falls back to :attr:`rates_by_layer`.
        rates_by_signature: Run-time rates of a file that declares its own
            ``tool_options`` block, keyed by ``(block signature, layer)`` (see
            :func:`_build_file_layer_rates`). A content line (or label) with its
            own speed engraves in a file of its own, so the plate's rate is the
            WRONG speed for it: such a file is measured at its own rates, taking
            precedence over :attr:`rates_by_plate`.
        signature_of_file: ``(str(path), layer)`` to the signature of the block
            that file's headers were written with, the lookup key for
            :attr:`rates_by_signature`. Files absent here use the plate/job rates.
        job_of_label: Placement id to owning jobset member. Set only by a
            jobset run, which is what adds ``by_job`` to the report; a
            placement missing here is charged to :data:`UNATTRIBUTED_JOB`.
        plate_owner_of: 1-based plate number to the member charged with that
            sheet's own furniture (its border / registration marks), the
            per-plate form of the rule :meth:`_DistanceTotals.sheet_owner`
            applies. Set by a jobset run alongside :attr:`job_of_label`.
        file_jobs: PLT path to every member with strokes in that file, from
            :attr:`~plt_optimizer.generate.vectorize.PerCutterExport.file_jobs`.
            A file written for exactly ONE member attributes its
            unresolvable strokes to that member (see :func:`stroke_job`); a
            merged file's unresolvable strokes stay unattributed, since naming
            one contributor would be arbitrary. Set by a jobset run.
        only_job: Jobset member to measure - the strokes of every other member
            sharing a merged file are skipped entirely (see
            :func:`_measure_document`). ``None`` measures the whole file set,
            which is the single-job run and the batch view.

    Returns:
        ``(totals, file_count)``: the measurement accumulators, and how many
        files were measured vs written (``{"measured": n, "written": m, "failed": k}``).
    """
    totals = _DistanceTotals()
    totals.job_of_label = dict(job_of_label or {})
    totals.plate_owner_of = dict(plate_owner_of or {})
    owners_by_path = {Path(key): tuple(value) for key, value in (file_jobs or {}).items()}
    plate_numbers = sorted(frames)
    parser = PLTParser()
    measured = 0
    for plt_path in plt_files:
        path = Path(plt_path)
        stem = _parse_plt_stem(path.stem)
        plate_number = _file_plate_number(stem, plate_numbers, frames)
        frame = frames.get(plate_number) if plate_number is not None else None
        material = frame.material if frame is not None else stem.material
        cutter: Any = (
            _round(_cutter_token_to_inches(stem.cutter))
            if stem.cutter is not None
            else UNKNOWN_CUTTER
        )
        row: Dict[str, Any] = {
            "path": str(path),
            "plate": plate_number,
            "material": material,
            "cutter": cutter,
            "kind": stem.kind,
            "strokes": 0,
            "cutting": 0.0,
            "rapid": 0.0,
        }
        totals.files.append(row)
        try:
            document = parser.parse_file(path)
        except Exception as exc:  # noqa: BLE001 - metrics must never fail a job
            # A file the parser rejects is reported, not swallowed: the
            # operator sees the row with its ``error`` and an empty distance.
            row["error"] = f"{type(exc).__name__}: {exc}"
            continue
        measured += 1
        file_totals = _DistanceTotals()
        layer = PLT_TYPE_BY_KIND.get(stem.kind or "")
        rates = _resolve_file_rates(
            str(path),
            layer,
            plate_number,
            rates_by_layer,
            rates_by_plate,
            rates_by_signature,
            signature_of_file,
        )
        file_totals.rates = rates
        # The per-file pass is where placements get charged, so the jobset's
        # owner map has to be visible there too - `merge` then folds the
        # per-member buckets into the job totals.
        file_totals.job_of_label = totals.job_of_label
        file_totals.plate_owner_of = totals.plate_owner_of
        file_totals.plate_number = plate_number
        owners = owners_by_path.get(path, ())
        file_totals.file_owner = owners[0] if len(owners) == 1 else None
        row["strokes"] = _measure_document(
            document,
            frame,
            stem.kind,
            file_totals,
            only_job,
            owners,
        )
        row["cutting"] = _round(file_totals.cutting)
        row["rapid"] = _round(file_totals.rapid)
        if rates is not None:
            row["z_strokes"] = file_totals.strokes
            row["by_operation"] = _ops_dict(file_totals.time_by_op)
            row["seconds"] = _round(file_totals.time_total())
            _merge_ops(totals.by_cutter_time, (cutter, stem.kind), file_totals.time_by_op)
            _merge_ops(totals.by_material_time, material, file_totals.time_by_op)
            _merge_ops(
                totals.by_plate_time,
                plate_number if plate_number is not None else UNRESOLVED_PLATE,
                file_totals.time_by_op,
            )
            totals.files_with_rates += 1
        totals.merge(file_totals)
        cutter_bucket = totals.by_cutter.setdefault((cutter, stem.kind), [0.0, 0.0, 0.0])
        cutter_bucket[0] += file_totals.cutting
        cutter_bucket[1] += file_totals.rapid
        cutter_bucket[2] += 1
        plate_bucket = totals.by_plate.setdefault(
            plate_number if plate_number is not None else UNRESOLVED_PLATE, [0.0, 0.0]
        )
        plate_bucket[0] += file_totals.cutting
        plate_bucket[1] += file_totals.rapid
        material_bucket = totals.by_material.setdefault(material, [0.0, 0.0])
        material_bucket[0] += file_totals.cutting
        material_bucket[1] += file_totals.rapid
    return totals, {"measured": measured, "written": len(plt_files)}


def _time_rows(
    totals: _DistanceTotals,
    frames: Mapping[int, _PlateFrame],
    label_meta: Mapping[str, Tuple[str, int, Optional[str]]],
    rates_by_layer: Optional[Mapping[str, _LayerRates]],
    file_count: Mapping[str, int],
    rates_by_plate: Optional[Mapping[Tuple[int, str], _LayerRates]] = None,
    rates_by_signature: Optional[Mapping[Tuple[ToolOptionKey, str], _LayerRates]] = None,
    signature_of_file: Optional[Mapping[Tuple[str, str], ToolOptionKey]] = None,
) -> Dict[str, Any]:
    """Render the run-time estimate as the report's ``usage.time`` block.

    Args:
        totals: The accumulators filled by the measurement pass.
        frames: The per-plate attribution frames (for plate materials).
        label_meta: Placement id to ``(spec id, plate number, material)``.
        rates_by_layer: The rates the measurement used, per layer, reported
            verbatim in ``model`` so the estimate is auditable.
        file_count: ``{"measured": n, "written": m}`` from the measurement pass.
        rates_by_plate: The rates used for the plates that declare their own
            ``tool_options`` block, keyed by ``(1-based plate number, layer)``.
            Reported in ``model_by_plate`` beside the job-level ``model``.
        rates_by_signature: The rates used for the files that declare their own
            block, keyed by ``(block signature, layer)``, with
            :attr:`signature_of_file` as the ``(str(path), layer)`` lookup.
            Reported in ``model_by_file`` for every file timed at a rate that
            appears in neither ``model`` nor ``model_by_plate`` - a file billed
            at a rate no printed model describes is unauditable.
        signature_of_file: ``(str(path), layer)`` to block signature, mirroring
            the measurement pass.

    Returns:
        The time block in seconds. ``available`` is false - with an explanatory
        ``note`` and no numbers - when the machine parameters could not be
        resolved, because a run time the config cannot support must never be
        reported as a zero.
    """
    measured = int(file_count.get("measured", 0))
    available = bool(rates_by_layer) and totals.files_with_rates == measured and measured > 0
    if not rates_by_layer or not available:
        note = (
            "No PLT files were measured, so the run time could not be estimated."
            if measured == 0
            else f"No {CUTTING_VELOCITY_KEY} is configured in the job-config "
            "tool_options registry, so the run time of this job cannot be estimated."
        )
        return {
            "available": False,
            "note": note,
            "units": "seconds",
            "model": {},
            "total": None,
            "by_operation": None,
            "by_cutter": [],
            "by_material": [],
            **({"by_job": []} if totals.job_of_label else {}),
            "by_plate": [],
            "by_class": {},
            "by_label": [],
            "by_spec": [],
            "unattributed": None,
        }

    ops = totals.time_by_op
    total_s = sum(ops)

    def share(seconds: float) -> float:
        """Percentage of the job total, 0.0 when there is no total."""
        return round(100.0 * seconds / total_s, 1) if total_s > 0.0 else 0.0

    def row_ops(values: Sequence[float]) -> Dict[str, Any]:
        """One bucket row: the operation split, the total and the share."""
        return {
            "by_operation": _ops_dict(values),
            "total": _round(sum(values)),
            "share": share(sum(values)),
        }

    def plate_material(key: int) -> Optional[str]:
        frame = frames.get(key)
        return frame.material if frame is not None else None

    by_cutter_keys = sorted(
        totals.by_cutter_time,
        key=lambda key: (-sum(totals.by_cutter_time[key]), _sort_token(key[0]), str(key[1])),
    )
    by_material_keys = sorted(
        totals.by_material_time,
        key=lambda key: (-sum(totals.by_material_time[key]), _sort_token(key)),
    )
    by_job_keys = sorted(
        totals.by_job_time,
        key=lambda key: (-sum(totals.by_job_time[key]), _sort_token(key)),
    )
    by_plate_keys = sorted(
        totals.by_plate_time,
        key=lambda key: (-sum(totals.by_plate_time[key]), key),
    )
    by_label_keys = sorted(
        totals.by_label_time,
        key=lambda key: (-sum(totals.by_label_time[key]), key),
    )

    # Job roll-up: the placements of one label spec (its copies, its plates and
    # every cutter that cut it) summed into a single number, which is what a
    # shop schedules against. The per-placement rows above stay, because they
    # are what ties a number back to one slot on one sheet.
    spec_ops: Dict[str, List[float]] = {}
    spec_placements: Dict[str, List[str]] = {}
    spec_plates: Dict[str, List[Any]] = {}
    spec_materials: Dict[str, List[Optional[str]]] = {}
    for key, seconds in totals.by_label_time.items():
        spec_id, plate, material = label_meta.get(key, (key, UNRESOLVED_PLATE, None))
        bucket = spec_ops.setdefault(spec_id, _zero_ops())
        for index, value in enumerate(seconds):
            bucket[index] += value
        spec_placements.setdefault(spec_id, []).append(key)
        plates = spec_plates.setdefault(spec_id, [])
        if plate not in plates:
            plates.append(plate)
        materials = spec_materials.setdefault(spec_id, [])
        if material not in materials:
            materials.append(material)
    by_spec_keys = sorted(
        spec_ops,
        key=lambda key: (-sum(spec_ops[key]), _sort_token(key)),
    )

    # The parameters of a plate that declared its own block, per plate, so a
    # plate billed at a declared override can be read back from the report.
    model_by_plate: Dict[str, Dict[str, Any]] = {}
    for (plate_number, layer), rates in sorted((rates_by_plate or {}).items()):
        model_by_plate.setdefault(str(plate_number), {})[layer] = rates.params

    # A file that declares its own block (the split of a plate's text into two
    # speeds) is billed at that block's rates, so its minutes are reproducible
    # only if the model is printed too. List every such file whose resolved
    # RATES differ from the plate/job model of its layer; a file whose block
    # restates them (or names no rate at all) adds no information and stays out -
    # which is why the comparison ignores the tier label, not the numbers.
    model_by_file: Dict[str, Dict[str, Any]] = {}
    for file_row in totals.files:
        file_layer = PLT_TYPE_BY_KIND.get(str(file_row.get("kind") or ""))
        path_key = str(file_row.get("path", ""))
        if not file_layer:
            continue
        row_plate = file_row.get("plate")
        file_rates = _resolve_file_rates(
            path_key,
            file_layer,
            row_plate if isinstance(row_plate, int) else None,
            rates_by_layer,
            rates_by_plate,
            rates_by_signature,
            signature_of_file,
        )
        if file_rates is None:
            continue
        baseline = (
            (rates_by_plate or {}).get((row_plate, file_layer))
            if isinstance(row_plate, int)
            else None
        ) or (rates_by_layer or {}).get(file_layer)
        if baseline is not None and _rates_match(baseline, file_rates):
            continue
        model_by_file[path_key] = {file_layer: file_rates.params}

    return {
        "available": True,
        "note": "",
        "units": "seconds",
        "model": {layer: rates.params for layer, rates in sorted(rates_by_layer.items())},
        **({"model_by_plate": model_by_plate} if model_by_plate else {}),
        **({"model_by_file": model_by_file} if model_by_file else {}),
        "total": {
            **_ops_dict(ops),
            "total": _round(total_s),
            "total_hms": _hms(total_s),
            "strokes": totals.strokes,
            "files": totals.files_with_rates,
        },
        "by_operation": _ops_dict(ops),
        "by_cutter": [
            {
                "cutter": cutter,
                "kind": kind,
                "files": int(totals.by_cutter.get(key, [0.0, 0.0, 0.0])[2]),
                **row_ops(totals.by_cutter_time[key]),
            }
            for key in by_cutter_keys
            for cutter, kind in (key,)
        ],
        "by_material": [
            {
                "material": key,
                "material_label": _material_label(key),
                **row_ops(totals.by_material_time[key]),
            }
            for key in by_material_keys
        ],
        **(
            {"by_job": [{"job": key, **row_ops(totals.by_job_time[key])} for key in by_job_keys]}
            if by_job_keys
            else {}
        ),
        "by_plate": [
            {
                "plate": None if key == UNRESOLVED_PLATE else key,
                "material": plate_material(key),
                **row_ops(totals.by_plate_time[key]),
            }
            for key in by_plate_keys
        ],
        "by_class": {
            # Unlike ``distance.by_class`` (cutting only - rapid travel has no
            # stroke class), this bucket covers EVERY operation, so pen-up
            # travel shows up under the ``unattributed`` class. Its sum is the
            # full ``time.total.total``.
            class_name: _round(sum(totals.by_class_time.get(class_name, [])))
            for class_name in DISTANCE_CLASSES
        },
        "by_label": [
            {
                "label_id": key,
                "spec_id": label_meta.get(key, (key, UNRESOLVED_PLATE, None))[0],
                "plate": plate_or_none(label_meta.get(key, (key, UNRESOLVED_PLATE, None))[1]),
                "material": label_meta.get(key, (key, UNRESOLVED_PLATE, None))[2],
                **row_ops(totals.by_label_time[key]),
            }
            for key in by_label_keys
        ],
        "by_spec": [
            {
                "label_id": key,
                "plates": sorted(
                    (plate for plate in spec_plates[key]),
                    key=lambda plate: (plate is None, plate),
                ),
                "materials": sorted(m for m in spec_materials[key] if m is not None) or [None],
                "placements": sorted(spec_placements[key]),
                "copies": len(spec_placements[key]),
                **row_ops(spec_ops[key]),
            }
            for key in by_spec_keys
        ],
        "unattributed": {
            "strokes": totals.unattributed_strokes,
            **row_ops(totals.unattributed_time),
        },
    }


def _hms(seconds: Optional[float]) -> Optional[str]:
    """Render seconds as ``h:mm:ss`` for long jobs.

    Args:
        seconds: The measured seconds, or ``None``.

    Returns:
        ``"1:02:03"``, or ``None`` when ``seconds`` is ``None``.
    """
    if seconds is None:
        return None
    whole = int(round(float(seconds)))
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def _build_frames(
    attr_plates: Sequence[Any],
    relief_ids: FrozenSet[str],
    combined_by_plate: Mapping[int, str],
    material_by_plate: Mapping[int, Optional[str]],
) -> Dict[int, _PlateFrame]:
    """Build the stroke-attribution frame of every plate in the attribution pool.

    Args:
        attr_plates: The packed plates whose slots every measured stroke resolves
            against, in plate order.
        relief_ids: The spec ids the pool runs as relief-engraved.
        combined_by_plate: 1-based plate number to the assembled plate content
            (the source of the structural stroke classes and the sheet's
            furniture band).
        material_by_plate: Stock material name per 1-based plate number.

    Returns:
        1-based plate number to its attribution frame.
    """
    frames: Dict[int, _PlateFrame] = {}
    for number, plate in enumerate(attr_plates, start=1):
        combined = combined_by_plate.get(number)
        frame = _PlateFrame(
            plate_number=number,
            material=material_by_plate.get(number, getattr(plate, "material", None)),
            slots=_slots_for(list(getattr(plate, "labels", ()) or ()), relief_ids),
        )
        if combined:
            frame.stroke_class = _structural_classes(combined)
            frame.plate_frame = _plate_frame_rects(
                combined,
                frame.stroke_class,
                frame.slots,
                _plate_size_inches(plate),
            )
        frames[number] = frame
    return frames


def measure_label_travel(
    plt_files: Sequence[Path],
    packed_plates: Sequence[Any],
    combined_by_plate: Mapping[int, str],
    material_by_plate: Mapping[int, Optional[str]],
    resolved_labels: Sequence[ResolvedLabel],
) -> Dict[str, Any]:
    """Measure the per-COPY travel rows that ``usage.distance`` is folded from.

    The report block is per design and per plate; this is the ground truth it
    projects, one row per ``(plate, placement)`` with the label's own cutting,
    its intra-label rapid, its share of the plate's tour travel and the sum of
    the three. It exists for the re-layout regression harness
    (``scripts/usage_relayout_harness.py``), which has to compare numbers a
    per-design report cannot express (three copies of one design, three
    different tour numbers). The report itself is built by
    :func:`build_usage_stats`, which uses the same frames, the same attribution
    and the same normalization - so the rows and the block cannot disagree.

    Two grains are returned, and they are not interchangeable. ``per_copy`` is
    one placed copy, so its ``rapid`` and its ``plate`` are placement facts. The
    ``per_design`` rows are those copies summed by ``spec_id`` with no plate and
    no stock key (see :func:`_design_rows`) - keying copies by a shared spec id
    and keeping one of them would report one arbitrary copy's art as the
    design's, and a repack renumbers placements, so the row a consumer compares
    across re-layouts has to be the sum.

    Args:
        plt_files: The written per-cutter PLT paths.
        packed_plates: The packed plates whose slots strokes resolve against.
        combined_by_plate: 1-based plate number to the assembled document.
        material_by_plate: Stock material name per 1-based plate number.
        resolved_labels: The job's resolved labels (for the design hole counts).

    Returns:
        ``per_copy`` rows (sorted by plate then placement, one row per placed
        copy), the ``per_design`` rows (the same rows rolled up to design scope,
        with one sheet-furniture row at plate-art scope last), the plate-frame
        (sheet furniture) rows, and the ``totals`` the rows must reconcile
        against.
    """
    relief_ids = frozenset(str(label.id) for label in resolved_labels if label.relief_engraving)
    frames = _build_frames(packed_plates, relief_ids, combined_by_plate, material_by_plate)
    label_meta = _label_meta(list(packed_plates), material_by_plate)
    totals, _file_count = _distance_usage(
        plt_files=plt_files,
        frames=frames,
        material_by_plate=material_by_plate,
        label_meta=label_meta,
        rates_by_layer=None,
    )
    norm = _normalized_travel(totals)
    tour_models = _tour_models(totals)
    holes = _design_holes(resolved_labels)

    def row_of(plate: int, label_id: str) -> Dict[str, Any]:
        """One ``(plate, placement)`` row of the ground-truth measurement.

        Args:
            plate: The 1-based plate number (or :data:`UNRESOLVED_PLATE`).
            label_id: The placement id (or :data:`PLATE_FRAME_LABEL`).

        Returns:
            The row: placement identity, measured cutting / rapid, the design's
            hole count, the normalized-travel split, and the own-art tour model.
        """
        spec_id = label_meta.get(label_id, (label_id, UNRESOLVED_PLATE, None))[0]
        pair = totals.by_label.get(label_id, [0.0, 0.0])
        model = tour_models.get((plate, label_id))
        return {
            "plate": None if plate == UNRESOLVED_PLATE else plate,
            "label_id": label_id,
            "spec_id": spec_id,
            "relief": _slot_is_relief(frames, plate, label_id),
            "per_copy_count": 1,
            "cutting": _round(pair[0]),
            "rapid": _round(pair[1]),
            "holes": holes.get(spec_id, (0, 0))[0],
            **{field: norm[(plate, label_id)][field] for field in NORM_FIELDS},
            TOUR_MODEL_FIELD: model,
            TOUR_MODEL_CAPPED_FIELD: model is None,
        }

    copy_rows = [
        row_of(plate, label_id)
        for (plate, label_id) in sorted(norm)
        if label_id != PLATE_FRAME_LABEL
    ]
    frame_rows = {
        str(plate): row_of(plate, label_id)
        for (plate, label_id) in sorted(norm)
        if label_id == PLATE_FRAME_LABEL
    }
    return {
        "per_copy": copy_rows,
        "per_design": _design_rows(
            copy_rows,
            frame_rows,
            holes_by_spec=holes,
            frame_holes=sum(totals.hole_paths.values()),
        ),
        "plate_frame": frame_rows,
        "totals": {
            "cutting": totals.cutting,
            "rapid": totals.rapid,
            "unattributed_cutting": totals.unattributed_cutting,
            "unattributed_rapid": totals.unattributed_rapid,
        },
    }


#: The distance fields a design row sums over its copies.
_SUMMED_ROW_FIELDS: Tuple[str, ...] = ("cutting", "rapid", *NORM_FIELDS)
# The own-art tour model is summed by hand in :func:`_design_rows`, not here:
# a copy row can report ``None`` (art too large to model), and ``None`` must
# poison the design row rather than sum as a number - see
# :data:`TOUR_MODEL_CAPPED_FIELD`.


def _design_rows(
    copy_rows: Sequence[Mapping[str, Any]],
    frame_rows: Mapping[str, Mapping[str, Any]],
    holes_by_spec: Mapping[str, Tuple[int, int]],
    frame_holes: int,
) -> List[Dict[str, Any]]:
    """Roll per-copy measurement rows up to DESIGN scope.

    A copy row answers "what did this placed copy cost"; a consumer comparing a
    job against its own re-layout (or a jobset member against its batch) needs
    the row a placement cannot move - every copy of a design, on every plate, in
    one number, with no ``plate`` and no ``material`` key to differ on. This is
    the same roll-up ``usage.distance.by_design_travel`` performs over the same
    rows, so the two cannot disagree, and it additionally carries the measured
    ``cutting`` / ``rapid`` so a caller can check a design row against the sum of
    its copies.

    The sheet's furniture is not a copy of a design, so it is never spread over
    the copies it was routed between: it gets exactly one row keyed by
    :data:`PLATE_FRAME_LABEL` at :data:`PLATE_ART_SCOPE`, which is how a consumer
    tells "the sheet's border moved" apart from "a design's art moved".

    Args:
        copy_rows: The per-``(plate, placement)`` rows, in any order.
        frame_rows: The plate-frame (sheet furniture) rows, keyed by plate number.
        holes_by_spec: Design hole counts from :func:`_design_holes`.
        frame_holes: Measured drill contours of the sheet's furniture.

    Returns:
        Design rows ordered by descending ``travel_normalized_in`` then
        :func:`_sort_token` (the order of ``by_design_travel``), with the
        sheet-furniture row last.
    """
    summed: Dict[str, Dict[str, Any]] = {}
    for row in copy_rows:
        spec_id = str(row["spec_id"])
        bucket = summed.get(spec_id)
        if bucket is None:
            bucket = summed[spec_id] = {
                "spec_id": spec_id,
                # Design scope: the row's label is its design, exactly as
                # by_design_travel keys it, so one key works on every row.
                "label_id": spec_id,
                "scope": DESIGN_SCOPE,
                "copies": 0,
                "placements": [],
                "relief": False,
                # Counted from the DESIGN for the whole job (per copy x copies),
                # so the row moves when the art changes, never when slots move.
                "holes": holes_by_spec.get(spec_id, (0, 0))[1],
                **dict.fromkeys(_SUMMED_ROW_FIELDS, 0.0),
                TOUR_MODEL_FIELD: 0.0,
                TOUR_MODEL_CAPPED_FIELD: False,
            }
        bucket["copies"] += 1
        bucket["placements"].append(str(row["label_id"]))
        bucket["relief"] = bool(bucket["relief"]) or bool(row["relief"])
        for name in _SUMMED_ROW_FIELDS:
            bucket[name] = float(bucket[name]) + float(row[name])
        model = row.get(TOUR_MODEL_FIELD)
        if model is None:
            bucket[TOUR_MODEL_CAPPED_FIELD] = True
        elif not bucket[TOUR_MODEL_CAPPED_FIELD]:
            bucket[TOUR_MODEL_FIELD] = float(bucket[TOUR_MODEL_FIELD]) + float(model)

    rows: List[Dict[str, Any]] = []
    ordered = sorted(
        summed,
        key=lambda key: (-float(summed[key]["travel_normalized_in"]), _sort_token(key)),
    )
    for key in ordered:
        bucket = summed[key]
        bucket["placements"] = sorted(bucket["placements"])
        for name in _SUMMED_ROW_FIELDS:
            bucket[name] = _round(float(bucket[name]))
        bucket[TOUR_MODEL_FIELD] = (
            None if bucket[TOUR_MODEL_CAPPED_FIELD] else _round(float(bucket[TOUR_MODEL_FIELD]))
        )
        rows.append(bucket)
    if frame_rows:
        rows.append(
            {
                "spec_id": PLATE_FRAME_LABEL,
                "label_id": PLATE_FRAME_LABEL,
                "scope": PLATE_ART_SCOPE,
                "plate_frame": True,
                "plate_description": PLATE_FURNITURE_TEXT,
                # One row per sheet that carries furniture, summed: a jobset's
                # furniture has no design to count holes from.
                "copies": len(frame_rows),
                "placements": [],
                "relief": False,
                "holes": frame_holes,
                **{
                    name: _round(sum(float(row[name]) for row in frame_rows.values()))
                    for name in _SUMMED_ROW_FIELDS
                },
                # The model poisons the sum: one sheet too large to model leaves
                # the furniture row without a model, never a partial one.
                TOUR_MODEL_FIELD: (
                    None
                    if any(row.get(TOUR_MODEL_FIELD) is None for row in frame_rows.values())
                    else _round(sum(float(row[TOUR_MODEL_FIELD]) for row in frame_rows.values()))
                ),
                TOUR_MODEL_CAPPED_FIELD: any(
                    bool(row.get(TOUR_MODEL_CAPPED_FIELD)) for row in frame_rows.values()
                ),
            }
        )
    return rows


def _slot_is_relief(frames: Mapping[int, _PlateFrame], plate: int, label_id: str) -> bool:
    """Report whether a placement is a relief-engraved slot.

    Args:
        frames: The attribution frames.
        plate: The 1-based plate number (or :data:`UNRESOLVED_PLATE`).
        label_id: The placement id.

    Returns:
        ``True`` when the slot is relief-engraved.
    """
    frame = frames.get(plate)
    if frame is None:
        return False
    return any(slot.label_id == label_id and slot.is_relief for slot in frame.slots)


def build_usage_stats(
    *,
    resolved_labels: Sequence[ResolvedLabel],
    packed_plates: Sequence[Any],
    combined_by_plate: Mapping[int, str],
    plt_files: Sequence[Path],
    material_by_plate: Mapping[int, Optional[str]],
    job_spec: Any = None,
    job_config: Any = None,
    plate_tool_options: Optional[Mapping[int, Optional[Mapping[str, Any]]]] = None,
    file_tool_options: Optional[Mapping[Path, ToolOptionBlock]] = None,
    job_of_label: Optional[Mapping[str, str]] = None,
    plate_owner_of: Optional[Mapping[int, str]] = None,
    file_jobs: Optional[Mapping[Path, Sequence[str]]] = None,
    attribution_labels: Optional[Sequence[ResolvedLabel]] = None,
    attribution_plates: Optional[Sequence[Any]] = None,
    only_job: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate the job's production metrics into the report's ``usage`` block.

    Counts and measurement are two separate views of the run: the COUNTS side
    (labels / characters / holes / material) is always ``resolved_labels`` and
    ``packed_plates``, while the ATTRIBUTION side (the per-plate slot frames every
    measured stroke is resolved against, and the label id -> plate map) is built
    from the ``attribution_labels`` / ``attribution_plates`` pool.
    A single job, and a jobset's batch view, need both pools to be the same set,
    so they pass nothing; a jobset MEMBER report passes the batch's pool,
    because the export merged every job engraving with a tool into one shared
    file whose strokes belong to several jobs (see ``only_job``).

    Args:
        resolved_labels: The job's resolved labels, in content order - the
            counting pool.
        packed_plates: The packed plates from the layout stage, in packing
            order (the same objects the export reports) - the counting pool.
        combined_by_plate: The export's in-memory combined per-plate content,
            keyed by 1-based plate number. The per-label section split and the
            border/hole split are read from it.
        plt_files: The written per-cutter PLT paths, in write order. The tool
            travel is measured from these files.
        material_by_plate: Stock material name per 1-based plate number. The
            plate numbers are the ATTRIBUTION pool's (a merged file's name
            carries the batch's plate number), and a plate missing from it
            falls back to the plate object's own material.
        job_spec: The resolved job spec, used with ``job_config`` to resolve
            the ``tool_options`` rates of the run-time estimate. ``None`` (or
            ``job_config=None``) omits the ``time`` numbers entirely. It also
            resolves the per-plate ``material_weight_per_square_inch`` density
            of the weight estimate; ``None`` there omits the ``weight`` numbers.
        job_config: The loaded job config (the ``tool_options`` registry plus
            the ``rapid_velocity`` estimate field).
        plate_tool_options: The declared ``tool_options`` block per 1-based plate
            number, from :attr:`~plt_optimizer.generate.vectorize.PerCutterExport.tool_options_by_plate`.
            A plate carrying a block is measured with the rates that block resolves
            to - the same ``overrides`` tier the export wrote into its headers - so
            a plate engraved slower is billed slower. ``None`` (or a plate missing
            from it) uses the job-level block, as before.
        file_tool_options: The declared ``tool_options`` block per WRITTEN FILE,
            from :attr:`~plt_optimizer.generate.vectorize.PerCutterExport.file_tool_options`.
            A content line (or label) that declares its own speed engraves in a
            file of its own, so billing every text file of a plate at the plate's
            rate times the split file at the wrong speed: a file listed here is
            measured at the rates its own headers were written with, above
            ``plate_tool_options``. Its model is reported in ``time.model_by_file``
            whenever it differs from the plate/job model. ``None`` bills every
            file at its plate/job rates, as before.
        job_of_label: Placement id to owning jobset member (the composite-id
            side table of :func:`plt_optimizer.generate.jobset.build_jobset_plan`
            applied to the packing). Set by a jobset run only: it adds the
            ``by_job`` breakdown to both the ``distance`` and ``time`` blocks.
        attribution_labels: The stroke-attribution pool of resolved labels - the
            label set the measured strokes are classified in (a relief slot is
            one the pool runs as relief). ``None`` uses ``resolved_labels``.
        attribution_plates: The stroke-attribution pool of packed plates, whose
            slots every measured stroke must resolve against. ``None`` uses
            ``packed_plates``.
        only_job: Jobset member to measure strokes for: a stroke owned by any
            other member is skipped entirely (no distance, stroke, class,
            cutter, material, plate, label, time, and nothing counted as
            unattributed). The counts above stay the member's own, so summing
            the members reproduces the batch view exactly. ``None`` measures
            every stroke.

    Returns:
        The ``usage`` mapping: ``labels``, ``characters``, ``holes``,
        ``material``, ``weight``, ``distance`` and ``time`` blocks, JSON-ready.
    """
    attr_labels = list(resolved_labels if attribution_labels is None else attribution_labels)
    attr_plates = list(packed_plates if attribution_plates is None else attribution_plates)
    relief_ids = frozenset(str(label.id) for label in attr_labels if label.relief_engraving)
    # The counts side enumerates the counting pool, whose positions are NOT the
    # attribution pool's plate numbers when the pools differ (a member's plates
    # are a renumbered subset of the batch's). A map keyed by the batch's
    # numbering must never be read by position, so a split run takes each
    # counting plate's material from the plate object - the same value the
    # export stamped it with.
    counts_materials: Dict[int, Optional[str]] = (
        {
            number: getattr(plate, "material", None)
            for number, plate in enumerate(packed_plates, start=1)
        }
        if attribution_plates is not None
        else dict(material_by_plate)
    )
    frames: Dict[int, _PlateFrame] = _build_frames(
        attr_plates, relief_ids, combined_by_plate, material_by_plate
    )
    rates_by_layer: Dict[str, _LayerRates] = {}
    for plt_type in ("text", "borders_holes"):
        rates = _build_layer_rates(job_spec, job_config, plt_type)
        if rates is not None:
            rates_by_layer[plt_type] = rates
    # A plate that declares `tool_options` engraves (and is therefore billed) at
    # its own block, so a split plate's estimate comes from the same rates its
    # own headers were written with - never from the job default.
    rates_by_plate_layer: Dict[Tuple[int, str], _LayerRates] = {}
    for plate_number, plate_block in sorted((plate_tool_options or {}).items()):
        if not plate_block:
            continue
        for plt_type in ("text", "borders_holes"):
            rates = _build_layer_rates(job_spec, job_config, plt_type, overrides=plate_block)
            if rates is not None:
                rates_by_plate_layer[(int(plate_number), plt_type)] = rates
    # A file that declares its own block (a line engraved at its own speed is
    # written to a file of its own) is billed at the rates its own headers were
    # written with. Keyed by block signature, so files sharing a block share one
    # entry and one printed model.
    rates_by_signature, signature_of_file = _build_file_layer_rates(
        file_tool_options or {}, job_spec, job_config
    )
    label_meta = _label_meta(attr_plates, material_by_plate)
    totals, file_count = _distance_usage(
        plt_files=plt_files,
        frames=frames,
        material_by_plate=material_by_plate,
        label_meta=label_meta,
        rates_by_layer=rates_by_layer or None,
        rates_by_plate=rates_by_plate_layer or None,
        rates_by_signature=rates_by_signature or None,
        signature_of_file=signature_of_file or None,
        job_of_label=job_of_label,
        plate_owner_of=plate_owner_of,
        file_jobs=file_jobs,
        only_job=only_job,
    )
    return {
        "labels": _labels_usage(resolved_labels),
        "characters": _characters_usage(resolved_labels),
        "holes": _holes_usage(resolved_labels),
        "material": _material_usage(packed_plates, counts_materials, resolved_labels),
        "layout": _layout_usage(
            packed_plates,
            counts_materials,
            # The rows a shop joins across runs (distance.by_label / by_plate) were
            # attributed through the ATTRIBUTION pool's slots, so that pool - not
            # the counting pool - is what the join gate must describe. A jobset
            # member's report passes the batch's pool; for a plain job the two
            # are the same object.
            attribution_fingerprint=layout_fingerprint(attr_plates),
            # The spec's own plate ids: a packed plate carrying one declared its
            # size, one that does not was allocated from the job's default sheet.
            # A spec-less call declares nothing, so the rows report no source
            # rather than guessing from plate-id strings.
            declared_plate_ids=[str(plate.id) for plate in getattr(job_spec, "plates", ()) or ()],
        ),
        "weight": _weight_usage(packed_plates, counts_materials, job_spec),
        "distance": _distance_rows(
            totals, frames, label_meta, holes_by_spec=_design_holes(resolved_labels)
        ),
        "time": _time_rows(
            totals,
            frames,
            label_meta,
            rates_by_layer or None,
            file_count,
            rates_by_plate=rates_by_plate_layer or None,
            rates_by_signature=rates_by_signature or None,
            signature_of_file=signature_of_file or None,
        ),
    }


# ==============================================================================
# summary.txt rendering
# ==============================================================================


def _fmt3(value: Any) -> str:
    """Render a measurement with three decimals.

    Args:
        value: The number, or ``None``.

    Returns:
        The value as ``0.000``, or :data:`MISSING_TEXT` when absent.
    """
    if value is None:
        return MISSING_TEXT
    return f"{float(value):.3f}"


def _fmt_cutter(value: Any) -> str:
    """Render a cutter bucket key for ``summary.txt``.

    Args:
        value: The cutter diameter, ``None`` (no cutter configured), or
            :data:`UNKNOWN_CUTTER` for a file whose cutter is not in the job.

    Returns:
        The display tag.
    """
    if value is None:
        return "none"
    if isinstance(value, str):
        return value
    return _fmt3(value)


def _rows(usage: Mapping[str, Any], section: str, key: str) -> List[Dict[str, Any]]:
    """Return one bucket list of a usage section.

    Args:
        usage: The ``usage`` block.
        section: The section name (``labels``, ``characters``, ...).
        key: The bucket list's key (``by_material``, ``by_class``, ...).

    Returns:
        The rows, empty when the section is absent.
    """
    rows: List[Dict[str, Any]] = list(usage.get(section, {}).get(key, ()) or ())
    return rows


def _join(parts: Sequence[str]) -> str:
    """Join rendered bucket entries for one line.

    Args:
        parts: The rendered entries.

    Returns:
        The parts joined by two spaces, or :data:`MISSING_TEXT` when empty.
    """
    return "  ".join(parts) if parts else MISSING_TEXT


def _plural(count: int, singular: str, plural: Optional[str] = None) -> str:
    """Render a count's noun with English pluralisation.

    Args:
        count: The number of things.
        singular: The singular noun.
        plural: The irregular plural, when the noun is not ``noun + "s"``.

    Returns:
        The noun in the number matching ``count``.
    """
    if count == 1:
        return singular
    return plural if plural is not None else f"{singular}s"


def format_usage_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage`` block as ``summary.txt`` lines.

    Every line is indented a multiple of two spaces so the section stays
    valid inside the ``=`` fenced blocks :func:`
    ~plt_optimizer.generate.generation_report.format_summary` emits. The
    per-label distance rows are capped at
    :data:`SUMMARY_USAGE_LABEL_LIMIT` with a pointer to ``report.json``,
    which carries the complete record.

    Args:
        usage: The ``usage`` block of a generation report (the JSON-shaped
            mapping built by :func:`build_usage_stats`).

    Returns:
        The lines of the "Job usage:" section, in report order.
    """
    lines: List[str] = ["Job usage:"]
    lines.extend(_labels_lines(usage))
    lines.extend(_characters_lines(usage))
    lines.extend(_holes_lines(usage))
    lines.extend(_material_lines(usage))
    lines.extend(_layout_lines(usage))
    lines.extend(_weight_lines(usage))
    lines.extend(_distance_lines(usage))
    lines.extend(_time_lines(usage))
    return lines


def _layout_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.layout`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines (absent when the run recorded no layout).
    """
    layout = usage.get("layout")
    if not layout:
        return []
    total = layout.get("total", {})
    lines = [
        f"  layout: {total.get('plates', 0)} {_plural(int(total.get('plates', 0)), 'plate')}  "
        f"coverage {_fmt3(total.get('coverage_pct'))}%  "
        f"rotated {total.get('rotated_labels', 0)}  "
        f"empty {_fmt3(total.get('empty_sq_in'))} in2"
    ]
    # The join gate goes on the same line the operator reads the layout from: a
    # fingerprint nobody sees cannot stop a bad diff, and the per-plate values are
    # in report.json for the audit that follows.
    if total.get("fingerprint"):
        lines[0] += f"  [{total.get('fingerprint')}]"
    lines.extend(
        f"    plate {row.get('plate')}: {row.get('label_instances', 0)} labels  "
        f"coverage {_fmt3(row.get('coverage_pct'))}%  "
        f"empty {_fmt3(row.get('empty_sq_in'))} in2  "
        f"rotated {row.get('rotated_labels', 0)}  "
        f"[{row.get('material_label') or _material_label(row.get('material'))}]"
        for row in _rows(usage, "layout", "by_plate")
    )
    return lines


def _counts(rows: Sequence[Dict[str, Any]], key: str) -> str:
    """Render ``name=count`` pairs from a breakdown list.

    Args:
        rows: The bucket rows.
        key: The row's bucket-name field.

    Returns:
        The pairs joined by two spaces, or :data:`MISSING_TEXT` when empty.
    """
    return _join([f"{row.get(key)}={row.get('count')}" for row in rows])


def _labels_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.labels`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    labels = usage.get("labels", {})
    lines = [
        f"  labels: {labels.get('instances', 0)} "
        f"{_plural(int(labels.get('instances', 0)), 'label')} "
        f"({labels.get('specs', 0)} {_plural(int(labels.get('specs', 0)), 'spec')})  "
        + _counts(_rows(usage, "labels", "by_shape"), "shape")
        + "  "
        + _counts(_rows(usage, "labels", "by_relief"), "engraving")
    ]
    lines.append(
        "    by material: " + _counts(_rows(usage, "labels", "by_material"), "material_label")
    )
    lines.append(
        "    by cutter: "
        + _join(
            [
                f"{_fmt_cutter(row.get('cutter_diameter'))} x{row.get('count')}"
                for row in _rows(usage, "labels", "by_cutter")
            ]
        )
    )
    lines.append(
        "    by size: "
        + _join(
            [
                f"{_fmt3(row.get('width'))}x{_fmt3(row.get('height'))} {row.get('shape')} "
                f"{_material_label(row.get('material'))} x{row.get('count')}"
                for row in _rows(usage, "labels", "by_size")
            ]
        )
    )
    return lines


def _height_band_label(row: Mapping[str, Any]) -> str:
    """Render a text-height band as ``nominal (engraved)``.

    The parenthetical is the cutter-diameter-adjusted (compressed/downsized)
    height the machine actually cuts, and it is dropped when it matches the
    nominal size - an unadjusted line reads ``0.25``, an adjusted one
    ``0.25 (0.205)``.

    Args:
        row: A ``by_text_height`` row.

    Returns:
        The display text (without the count).
    """
    engraved = _fmt3(row.get("text_height"))
    nominal = row.get("nominal_text_height")
    if nominal is None:
        return engraved
    nominal_text = _fmt3(nominal)
    if nominal_text == engraved:
        return nominal_text
    return f"{nominal_text} ({engraved})"


def _characters_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.characters`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    characters = usage.get("characters", {})
    lines = [
        f"  characters: {characters.get('total', 0)} engraved "
        f"{_plural(int(characters.get('total', 0)), 'glyph', 'glyphs')} "
        f"({characters.get('spaces_excluded', 0)} space(s) excluded; "
        f"{characters.get('markers', 0)} list-marker "
        f"{_plural(int(characters.get('markers', 0)), 'glyph', 'glyphs')} counted separately)"
    ]
    lines.append(
        "    by text height: "
        + _join(
            [
                f"{_height_band_label(row)} x{row.get('count')}"
                for row in _rows(usage, "characters", "by_text_height")
            ]
        )
    )
    return lines


def _holes_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.holes`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    holes = usage.get("holes", {})
    lines = [f"  drill holes: {holes.get('total', 0)}"]
    lines.append(
        "    by diameter: "
        + _join(
            [
                f"{_fmt3(row.get('diameter'))} (engraved {_fmt3(row.get('engraved_diameter'))}) "
                f"x{row.get('count')}"
                for row in _rows(usage, "holes", "by_diameter")
            ]
        )
    )
    return lines


def _material_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.material`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    material = usage.get("material", {})
    total = material.get("total", {})
    plates = int(total.get("plates", 0))
    lines = [
        f"  material: {plates} {_plural(plates, 'plate')}  "
        f"{_fmt3(total.get('sq_in'))} sq in ({_fmt3(total.get('sq_ft'))} sq ft)"
    ]
    # The sheet the plates are cut from, named next to the plate count, so a
    # multi-plate total is never read as one sheet (the misreading
    # docs/plans/usage-material-multiplate.md closes out).
    per_plate = plates if plates > 0 else 1
    sheet_dims = total.get("sheet_dims")
    if sheet_dims is None:
        lines.append("    sheet: mixed sizes (see usage.layout.by_plate)")
    else:
        lines.append(
            f"    sheet: {sheet_dims} = {_fmt3(total.get('sheet_sq_in'))} sq in each  "
            f"({_fmt3(float(total.get('usable_sq_in') or 0.0) / per_plate)} sq in usable + "
            f"{_fmt3(float(total.get('clearance_sq_in') or 0.0) / per_plate)} sq in clearance "
            "per plate)"
        )
    lines.append(
        f"    coverage {_fmt3(total.get('coverage_pct'))}% of sheet  |  "
        f"{_fmt3(total.get('usable_coverage_pct'))}% of usable  |  "
        f"{_fmt3(total.get('clearance_pct'))}% of every sheet is clearance"
    )
    for row in _rows(usage, "material", "by_material"):
        row_plates = int(row.get("plates", 0))
        lines.append(
            f"    {row.get('material_label')}: {row_plates} {_plural(row_plates, 'plate')}  "
            f"{_fmt3(row.get('sq_in'))} sq in ({_fmt3(row.get('sq_ft'))} sq ft)  "
            f"{row.get('label_instances')} label(s)  "
            f"boxes {_fmt3(row.get('label_bbox_sq_in'))} sq in"
        )
    nominal = material.get("label_nominal_area", {})
    bbox = material.get("label_bbox_area", {})
    lines.append(
        f"    label nominal area: {_fmt3(nominal.get('sq_in'))} sq in "
        f"({_fmt3(nominal.get('sq_ft'))} sq ft)"
    )
    lines.append(
        f"    label bounding-box area: {_fmt3(bbox.get('sq_in'))} sq in "
        f"({_fmt3(bbox.get('sq_ft'))} sq ft)"
    )
    return lines


def _trim(value: float, decimals: int) -> str:
    """Format a fixed-decimal number with trailing zeros stripped.

    Args:
        value: The number.
        decimals: The maximum number of decimals to show.

    Returns:
        ``1.5`` for ``(1.500, 3)``, ``2`` for ``(2.0, 2)``, ``0.00260417`` for
        a value needing every digit.
    """
    text = f"{value:.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _fmt_lb(value: Any) -> str:
    """Render a weight in pounds with an ounce part for readability.

    A shop weighing labels thinks in pounds and ounces, so a value of 1.25 lb
    reads ``1 lb 4 oz (1.250 lb)``: the compound form first, the exact decimal
    in parentheses. A sub-pound weight drops the (always zero) pound part
    (``0.67 oz (0.042 lb)``).

    Args:
        value: The pounds, or ``None`` (weight not estimated).

    Returns:
        The rendered weight, or :data:`MISSING_TEXT` when absent.
    """
    if value is None:
        return MISSING_TEXT
    pounds = float(value)
    if pounds <= 0.0:
        return "0.000 lb"
    if pounds < 1.0:
        return f"{_trim(pounds * OZ_PER_LB, 2)} oz ({pounds:.3f} lb)"
    whole = int(pounds)
    ounces = (pounds - whole) * OZ_PER_LB
    if ounces <= 0.0:
        return f"{whole} lb 0 oz ({pounds:.3f} lb)"
    return f"{whole} lb {_trim(ounces, 2)} oz ({pounds:.3f} lb)"


def _fmt_density(value: Any) -> str:
    """Render a lb/in2 density exactly as configured.

    Args:
        value: The density, or ``None`` (unconfigured plate).

    Returns:
        The shortest representation that round-trips (never the 3-decimal
        rounding :func:`_fmt3` applies to measurements, which would print the
        shop's ``0.00260417`` as ``0.003``), or :data:`MISSING_TEXT`.
    """
    if value is None:
        return MISSING_TEXT
    return str(float(value))


def _weight_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.weight`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    block = usage.get("weight", {})
    lines = ["  weight (estimated, from the labels' nominal area x the plate density):"]
    if not block.get("available"):
        note = block.get("note")
        lines.append(f"    Not estimated: {note}" if note else "    Not estimated.")
        return lines
    total = block.get("total") or {}
    lines.append(
        f"    total: {_fmt_lb(total.get('lb'))}  {total.get('label_instances', 0)} label(s)  "
        f"{_fmt3(total.get('label_sq_in'))} sq in of material"
    )
    if total.get("sheet_lb") is not None:
        lines.append(
            f"    sheets: {_fmt_lb(total.get('sheet_lb'))}  "
            f"{_fmt3(total.get('sheet_sq_in'))} sq in cut (clearance included)"
        )
    lines.append(
        "    by material: "
        + _join(
            [
                f"{row.get('material_label')} {_fmt_lb(row.get('lb'))}"
                for row in _rows(usage, "weight", "by_material")
            ]
        )
    )
    lines.append(
        "    by plate: "
        + _join(
            [
                f"{row.get('plate')} ({row.get('material_label')}, "
                f"{_fmt_density(row.get('material_weight_per_square_inch'))} lb/in2) "
                f"{_fmt_lb(row.get('lb'))} x{row.get('label_instances')}"
                for row in _rows(usage, "weight", "by_plate")
            ]
        )
    )
    per_label = _rows(usage, "weight", "by_label")
    lines.append("    per label (per spec on one plate):")
    for row in per_label[:SUMMARY_USAGE_LABEL_LIMIT]:
        lines.append(
            f"      {row.get('spec_id')}  plate {row.get('plate')}  "
            f"{_material_label(row.get('material'))}  x{row.get('instances')}  "
            f"{_fmt_lb(row.get('lb'))}"
        )
    remaining = len(per_label) - SUMMARY_USAGE_LABEL_LIMIT
    if remaining > 0:
        lines.append(f"      ... and {remaining} more (see report.json)")
    unconfigured = block.get("unconfigured") or {}
    if int(unconfigured.get("label_instances", 0)) > 0:
        lines.append(
            f"    unconfigured: {unconfigured.get('label_instances')} label(s)  "
            f"{_fmt3(unconfigured.get('label_sq_in'))} sq in on plates with no density "
            f"(excluded from the weights above)"
        )
    lines.append(
        "    Estimated from material_weight_per_square_inch; not a measured weight.\n"
        "      Labels weigh their nominal area; sheets weigh the whole plate span\n"
        "      incl. clearance (usage.material: sheet_sq_in x the same density)."
    )
    return lines


def _distance_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.distance`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    distance = usage.get("distance", {})
    lines = ["  tool distance (inches, measured from the emitted PLT files):"]
    files = _rows(usage, "distance", "files")
    if not files:
        lines.append("    Not measured: the job produced no PLT files to read back.")
        return lines
    total = distance.get("total", {})
    lines.append(
        f"    total: cutting {_fmt3(total.get('cutting'))} + rapid "
        f"{_fmt3(total.get('rapid'))} = {_fmt3(total.get('total'))} "
        f"({_fmt3(total.get('total_ft'))} ft)"
    )
    if total.get("travel_normalized_in") is not None:
        # The consumption number: what the job's art costs, with the tour travel
        # apportioned instead of charged to whichever slot the layout happened to
        # pick. Degrades by omission on a block that carries no split.
        lines.append(
            f"    travel re-attributed independently of the layout: art + intra-label rapid + "
            f"apportioned tour = "
            f"{_fmt3(total.get('travel_normalized_in'))} "
            f"(intra {_fmt3(total.get('rapid_intra'))} + tour {_fmt3(total.get('rapid_tour'))})"
        )
    by_class = distance.get("by_class", {})
    lines.append(
        "    by class: "
        + _join([f"{name} {_fmt3(by_class.get(name))}" for name in DISTANCE_CLASSES])
    )
    lines.append(
        "    by cutter: "
        + _join(
            [
                f"{_fmt_cutter(row.get('cutter'))} {row.get('kind')} "
                f"[{row.get('files')} file(s)] cut {_fmt3(row.get('cutting'))} "
                f"rapid {_fmt3(row.get('rapid'))}"
                for row in _rows(usage, "distance", "by_cutter")
            ]
        )
    )
    lines.append(
        "    by material: "
        + _join(
            [
                f"{row.get('material_label')} cut {_fmt3(row.get('cutting'))} "
                f"rapid {_fmt3(row.get('rapid'))}"
                for row in _rows(usage, "distance", "by_material")
            ]
        )
    )
    lines.append(
        "    by plate: "
        + _join(
            [
                f"{row.get('plate')} cut {_fmt3(row.get('cutting'))} "
                f"rapid {_fmt3(row.get('rapid'))}"
                for row in _rows(usage, "distance", "by_plate")
            ]
        )
    )
    per_label = _rows(usage, "distance", "by_label")
    lines.append("    per label:")
    for row in per_label[:SUMMARY_USAGE_LABEL_LIMIT]:
        row_classes = row.get("by_class", {})
        parts = [
            f"      {row.get('label_id')}"
            + ("" if row.get("spec_id") == row.get("label_id") else f" ({row.get('spec_id')})")
            + f"  plate {row.get('plate')}  {_material_label(row.get('material'))}"
            + f"  cut {_fmt3(row.get('cutting'))}  rapid {_fmt3(row.get('rapid'))}"
        ]
        parts.extend(
            f"  {name} {_fmt3(row_classes.get(name))}"
            for name in DISTANCE_CLASSES
            if float(row_classes.get(name, 0.0) or 0.0) > 0.0
        )
        lines.append("".join(parts))
    remaining = len(per_label) - SUMMARY_USAGE_LABEL_LIMIT
    if remaining > 0:
        lines.append(f"      ... and {remaining} more (see report.json)")
    unattributed = distance.get("unattributed", {})
    if int(unattributed.get("strokes", 0)) > 0:
        lines.append(
            f"    unattributed: {unattributed.get('strokes')} stroke(s)  "
            f"cut {_fmt3(unattributed.get('cutting'))}  rapid {_fmt3(unattributed.get('rapid'))}"
        )
    return lines


def _fmt_time(value: Any) -> str:
    """Render a time with three decimals and the unit.

    Args:
        value: The seconds, or ``None``.

    Returns:
        The value as ``0.000 s``, or :data:`MISSING_TEXT` when absent.
    """
    return MISSING_TEXT if value is None else f"{_fmt3(value)} s"


def _fmt_hms(value: Any) -> str:
    """Render seconds as a compact, human-readable duration.

    Leading zero units are dropped so a shop can read the number at a glance
    (3857.321 -> ``1h4m17s``, 1347.340 -> ``22m27s``, 45.2 -> ``45s``); an
    interior zero stays (3600 -> ``1h0m0s``) and the seconds field is always
    present. Whole seconds are rounded, like :func:`_hms`.

    Args:
        value: The seconds, or ``None``.

    Returns:
        The duration as ``XXhYYmZZs`` with the zero units omitted, or
        :data:`MISSING_TEXT` when absent.
    """
    if value is None:
        return MISSING_TEXT
    hours, rest = divmod(int(round(float(value))), 3600)
    minutes, seconds = divmod(rest, 60)
    text = f"{hours}h" if hours else ""
    if minutes or hours:
        text += f"{minutes}m"
    return f"{text}{seconds}s"


def _time_lines(usage: Mapping[str, Any]) -> List[str]:
    """Render the ``usage.time`` block.

    Args:
        usage: The ``usage`` block.

    Returns:
        The section's lines.
    """
    time_block = usage.get("time", {})
    lines = ["  run time (seconds, estimated from the emitted tool_options):"]
    if not time_block.get("available"):
        note = time_block.get("note")
        lines.append(f"    Not estimated: {note}" if note else "    Not estimated.")
        return lines
    total = time_block.get("total", {})
    operations = time_block.get("by_operation", {})
    lines.append(
        "    total: "
        + " + ".join(f"{name} {_fmt3(operations.get(name))}" for name in TIME_OPERATIONS)
        + f" = {_fmt_time(total.get('total'))} ({total.get('total_hms')})"
    )
    lines.append(f"    strokes: {total.get('strokes')} (one Z cycle each)")
    by_class = time_block.get("by_class", {})
    lines.append(
        "    by class: "
        + _join([f"{name} {_fmt3(by_class.get(name))}" for name in DISTANCE_CLASSES])
    )
    lines.append(
        "    by cutter: "
        + _join(
            [
                f"{_fmt_cutter(row.get('cutter'))} {row.get('kind')} "
                f"[{row.get('files')} file(s)] {_fmt_time(row.get('total'))}"
                f" ({row.get('share')}%)"
                for row in _rows(usage, "time", "by_cutter")
            ]
        )
    )
    lines.append(
        "    by material: "
        + _join(
            [
                f"{row.get('material_label')} {_fmt_time(row.get('total'))} ({row.get('share')}%)"
                for row in _rows(usage, "time", "by_material")
            ]
        )
    )
    lines.append(
        "    by plate: "
        + _join(
            [
                f"{row.get('plate')} {_fmt_time(row.get('total'))} "
                f"({_fmt_hms(row.get('total'))}; {row.get('share')}%)"
                for row in _rows(usage, "time", "by_plate")
            ]
        )
    )
    per_label = _rows(usage, "time", "by_label")
    lines.append("    per label (per placement on one plate):")
    for row in per_label[:SUMMARY_USAGE_LABEL_LIMIT]:
        row_ops = row.get("by_operation", {})
        parts = [
            f"      {row.get('label_id')}"
            + ("" if row.get("spec_id") == row.get("label_id") else f" ({row.get('spec_id')})")
            + f"  plate {row.get('plate')}  {_material_label(row.get('material'))}"
            + f"  {_fmt_time(row.get('total'))}  ({row.get('share')}%)"
        ]
        parts.extend(
            f"  {name} {_fmt3(row_ops.get(name))}"
            for name in TIME_OPERATIONS
            if float(row_ops.get(name, 0.0) or 0.0) > 0.0
        )
        lines.append("".join(parts))
    remaining = len(per_label) - SUMMARY_USAGE_LABEL_LIMIT
    if remaining > 0:
        lines.append(f"      ... and {remaining} more (see report.json)")
    per_spec = _rows(usage, "time", "by_spec")
    if per_spec:
        lines.append("    per job (one label summed over its plates, copies and cutters):")
        for row in per_spec[:SUMMARY_USAGE_LABEL_LIMIT]:
            plates = ", ".join(str(plate) for plate in row.get("plates", []))
            materials = ", ".join(
                _material_label(material) for material in row.get("materials", [])
            )
            lines.append(
                f"      {row.get('label_id')}  plate(s) {plates}  {materials}  "
                f"{row.get('copies')} placement(s)  {_fmt_time(row.get('total'))}"
                f"  ({row.get('share')}%)"
            )
        spec_remaining = len(per_spec) - SUMMARY_USAGE_LABEL_LIMIT
        if spec_remaining > 0:
            lines.append(f"      ... and {spec_remaining} more (see report.json)")
    unattributed = time_block.get("unattributed") or {}
    if int(unattributed.get("strokes", 0)) > 0:
        lines.append(
            f"    unattributed: {unattributed.get('strokes')} stroke(s)  "
            f"{_fmt_time(unattributed.get('total'))}"
        )
    lines.append(
        "    Estimated from tool_options (cutting/rapid velocity, plunge, z-up, "
        "dwell);\n      excludes tool changes, setup, and loading."
    )
    return lines
