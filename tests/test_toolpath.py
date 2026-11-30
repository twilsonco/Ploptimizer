"""Contract tests for the imported ``toolpath`` content item.

Covers :mod:`plt_optimizer.generate.toolpath` -- the read/parse/transform half
of a ``- toolpath:`` entry -- on the axes that carry production meaning:

* **Size** -- a PLT is read at its *device* scale (1016 plotter units per
  inch), so a 3048-unit-wide rectangle is 3.0 inches, not 3.048.
* **Frame** -- an engraved file is authored ``+y`` down (the device frame), so
  the import mirrors it upright: the fixture's top-edge mark lands 1.6 inches
  above the item's bottom edge (its baseline), not 0.4.
* **Transform** -- ``scale`` multiplies the natural size and ``rotation`` turns
  the scaled geometry about its bounding-box center, so the ROTATED box is what
  stacks on the line (a 3.0 x 2.0 item at 90 degrees is 2.0 x 3.0), with
  clockwise positive as viewed.
* **Failure shapes** -- a missing, unparseable, empty, or degenerate file names
  the label, the content index, and the path.
* **Determinism** -- the parse is cached on (path, scale, rotation): one run
  reads a file once, and :func:`clear_toolpath_cache` is the explicit reset.

Run: pytest tests/test_toolpath.py -v
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Iterator, Optional, Tuple

import pytest

from plt_optimizer.core.units import HPGL_UNITS_PER_INCH
from plt_optimizer.generate.text_geometry import ArcSeg, LineSeg
from plt_optimizer.generate.toolpath import (
    FIT_TOLERANCE_INCHES,
    ToolpathError,
    ToolpathFitError,
    ToolpathGeometry,
    assert_fits,
    clear_toolpath_cache,
    load_toolpath_geometry,
    resolve_toolpath_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests_deps" / "toolpath_logo.plt"

#: The fixture's natural size: 3048 x 2032 device units at 1016 units/inch.
NATURAL_SIZE: Tuple[float, float] = (3.0, 2.0)

#: The fixture's mark sits 406 device units (0.4 in) below the file's top edge.
MARK_DEPTH_FROM_TOP_INCHES: float = 406.0 / HPGL_UNITS_PER_INCH

#: The fixture's arc radius, device units -> inches.
ARC_RADIUS_INCHES: float = 508.0 / HPGL_UNITS_PER_INCH

SIZE_TOL_INCHES: float = 1e-6


@pytest.fixture(autouse=True)
def _clear_toolpath_cache() -> Iterator[None]:
    """Isolate the parse cache per test (it is keyed on absolute paths)."""
    clear_toolpath_cache()
    yield
    clear_toolpath_cache()


def load(
    path: Path,
    *,
    scale: float = 1.0,
    rotation: float = 0.0,
    label_id: str = "L1",
    index: int = 1,
) -> ToolpathGeometry:
    """Load geometry with the item context the error messages are pinned on.

    Args:
        path: The PLT to read.
        scale: Uniform size multiplier.
        rotation: Clockwise rotation in degrees.
        label_id: Item context for the error message.
        index: Item context for the error message.

    Returns:
        The loaded geometry.
    """
    return load_toolpath_geometry(
        str(path), scale=scale, rotation_degrees=rotation, label_id=label_id, index=index
    )


def bounds_of(geometry: ToolpathGeometry) -> Tuple[float, float, float, float]:
    """Return a loaded item's block bounds, asserting it has geometry.

    Args:
        geometry: The loaded item.

    Returns:
        The ``(x_min, y_min, x_max, y_max)`` box, inches.
    """
    bounds: Optional[Tuple[float, float, float, float]] = geometry.as_block().bounds()
    assert bounds is not None
    return bounds


def write_plt(path: Path, body: str) -> Path:
    """Write a minimal PLT in the device frame and return it.

    Args:
        path: Where to write.
        body: The pen command body (the ``IN;SP1;`` header and the
            ``PU;SP0;IN;`` trailer are added).

    Returns:
        ``path``.
    """
    path.write_text(f"IN;SP1;{body}PU;SP0;IN;\n", encoding="ascii")
    return path


def square_plt(path: Path, width_inches: float, height_inches: float) -> Path:
    """Write a rectangle PLT of the given inch size (device frame).

    Args:
        path: Where to write.
        width_inches: Rectangle width in inches.
        height_inches: Rectangle height in inches.

    Returns:
        ``path``.
    """
    width = int(round(width_inches * HPGL_UNITS_PER_INCH))
    height = int(round(height_inches * HPGL_UNITS_PER_INCH))
    return write_plt(path, f"PU0,0;PD{width},0;PD{width},{height};PD0,{height};PD0,0;")


class TestLoaderContract:
    """Size, frame, geometry shape and reporting of a loaded item."""

    def test_loads_the_fixture_at_the_device_scale(self) -> None:
        """A 3048 x 2032 unit file is 3.0 x 2.0 inches (1016 units/inch)."""
        geometry = load(FIXTURE)
        assert geometry.width_inches == pytest.approx(NATURAL_SIZE[0], abs=SIZE_TOL_INCHES)
        assert geometry.height_inches == pytest.approx(NATURAL_SIZE[1], abs=SIZE_TOL_INCHES)
        # A 1000-unit/inch (font design frame) read would measure 3.048 x 2.032.
        assert abs(geometry.width_inches - 3.048) > 1e-3

    def test_reports_source_strokes_and_path(self) -> None:
        """The record carries the authored path and the stroke census."""
        geometry = load(FIXTURE)
        assert geometry.source == str(FIXTURE)
        assert geometry.resolved_path == str(FIXTURE)
        # Rectangle, mark, arc.
        assert geometry.stroke_count == 3
        assert len(geometry.as_block().strokes) == 3

    def test_bbox_minimum_is_translated_to_the_origin(self) -> None:
        """The item's bottom-left corner becomes ``(0, 0)`` (baseline anchor)."""
        x_min, y_min, x_max, y_max = bounds_of(load(FIXTURE))
        assert x_min == pytest.approx(0.0, abs=SIZE_TOL_INCHES)
        assert y_min == pytest.approx(0.0, abs=SIZE_TOL_INCHES)
        assert x_max == pytest.approx(NATURAL_SIZE[0], abs=SIZE_TOL_INCHES)
        assert y_max == pytest.approx(NATURAL_SIZE[1], abs=SIZE_TOL_INCHES)

    def test_source_file_offset_is_normalized_away(self, tmp_path: Path) -> None:
        """A file drawn far from the origin imports at the same size/anchor."""
        offset = write_plt(
            tmp_path / "offset.plt",
            "PU20320,20320;PD23368,20320;PD23368,22352;PD20320,22352;PD20320,20320;",
        )
        geometry = load(offset)
        assert geometry.width_inches == pytest.approx(NATURAL_SIZE[0], abs=SIZE_TOL_INCHES)
        assert geometry.height_inches == pytest.approx(NATURAL_SIZE[1], abs=SIZE_TOL_INCHES)
        assert bounds_of(geometry)[:2] == pytest.approx((0.0, 0.0), abs=SIZE_TOL_INCHES)

    def test_import_mirrors_the_device_frame_upright(self) -> None:
        """The fixture's top-edge mark ends up near the item's TOP edge."""
        geometry = load(FIXTURE)
        mark_ys = [
            point.imag
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            for point in (segment.start, segment.end)
            if abs(segment.start.imag - segment.end.imag) < SIZE_TOL_INCHES
            # Direction-agnostic on purpose: the stroke-level pre-pass may cut
            # this stroke either way, and a horizontal segment has both of its
            # endpoints at the same y, so the mark is identified by the x of
            # EITHER end. The assertion below measures the mark's height.
            and min(abs(p.real - 0.6) for p in (segment.start, segment.end)) < SIZE_TOL_INCHES
        ]
        assert mark_ys, "the fixture's horizontal mark is missing"
        expected = NATURAL_SIZE[1] - MARK_DEPTH_FROM_TOP_INCHES
        assert max(mark_ys) == pytest.approx(expected, abs=SIZE_TOL_INCHES)
        # Un-mirrored, the same mark would sit 0.4 in above the baseline.
        assert min(mark_ys) > 1.0

    def test_preserves_native_arcs(self) -> None:
        """The import is arc-preserving: the AA arc stays an arc, not a chord."""
        geometry = load(FIXTURE)
        arcs = [
            segment
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            if isinstance(segment, ArcSeg)
        ]
        assert len(arcs) == 1
        arc = arcs[0]
        assert arc.radius == pytest.approx(ARC_RADIUS_INCHES, abs=SIZE_TOL_INCHES)
        assert abs(arc.sweep_deg) == pytest.approx(180.0, abs=1e-6)
        # Device centre (1524, 1016) / start (1016, 1016) -> inches, mirrored.
        assert arc.start == pytest.approx(complex(1.0, 1.0), abs=SIZE_TOL_INCHES)
        assert arc.center == pytest.approx(complex(1.5, 1.0), abs=SIZE_TOL_INCHES)
        # The mirror negates the sweep (device +y down -> render +y up).
        assert arc.sweep_deg < 0.0

    def test_arc_bulges_upright_with_the_geometry(self) -> None:
        """The fixture's arc bulges toward the file's top edge, so it must end
        above its centre in the render frame -- the frame proof for arcs."""
        geometry = load(FIXTURE)
        arc = next(
            segment
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            if isinstance(segment, ArcSeg)
        )
        flattened = arc.flattened()
        midpoint = flattened[len(flattened) // 2]
        assert midpoint.imag > arc.center.imag  # bulges up, not down
        assert midpoint.imag == pytest.approx(1.5, abs=SIZE_TOL_INCHES)

    def test_line_segments_survive_as_lines(self) -> None:
        """Straight pen-down moves stay straight (5 lines + 1 arc)."""
        geometry = load(FIXTURE)
        lines = [
            segment
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            if isinstance(segment, LineSeg)
        ]
        assert len(lines) == 5  # 4 rectangle sides + the mark

    def test_point_cloud_is_rejected_as_not_engraveable(self, tmp_path: Path) -> None:
        """A file whose geometry is one dot has no size to place on a line."""
        dot = write_plt(tmp_path / "dot.plt", "PU1016,1016;PD1016,1016;")
        with pytest.raises(ToolpathError, match="no engraveable geometry"):
            load(dot)

    def test_zero_width_item_is_engraveable(self, tmp_path: Path) -> None:
        """A straight vertical line has zero width and is still a real item."""
        line = write_plt(tmp_path / "line.plt", "PU1016,0;PD1016,2032;")
        geometry = load(line)
        assert geometry.width_inches == pytest.approx(0.0, abs=SIZE_TOL_INCHES)
        assert geometry.height_inches == pytest.approx(2.0, abs=SIZE_TOL_INCHES)


class TestFailureShapes:
    """Every load failure names the label, the content index and the path."""

    def test_missing_file_names_the_item(self, tmp_path: Path) -> None:
        """A path that does not exist is a hard, located error."""
        with pytest.raises(ToolpathError, match=r"Label L1: content item 1: toolpath .*no such"):
            load(tmp_path / "ghost.plt")

    def test_missing_file_without_label_context_names_the_path(self, tmp_path: Path) -> None:
        """The bare loader (no label/index) still names the path."""
        with pytest.raises(ToolpathError, match=r"toolpath .*ghost\.plt.* no such file"):
            load_toolpath_geometry(str(tmp_path / "ghost.plt"))

    def test_unparseable_file_names_the_item(self, tmp_path: Path) -> None:
        """Binary garbage is reported as a parse failure, not a crash."""
        garbage = tmp_path / "garbage.plt"
        garbage.write_bytes(bytes(range(256)) * 4)
        with pytest.raises(ToolpathError, match=r"Label L1: content item 1: toolpath .*parsed"):
            load(garbage)

    def test_file_without_pen_down_geometry(self, tmp_path: Path) -> None:
        """A file with only pen-up travels engraves nothing -> hard error."""
        travels = write_plt(tmp_path / "travels.plt", "PU0,0;PU1016,1016;")
        with pytest.raises(ToolpathError, match="no pen-down geometry"):
            load(travels)

    def test_blank_file_fails_with_the_item_context(self, tmp_path: Path) -> None:
        """An empty file carries no geometry."""
        empty = tmp_path / "empty.plt"
        empty.write_text("", encoding="ascii")
        with pytest.raises(ToolpathError, match=r"Label L1: content item 1: toolpath"):
            load(empty)


class TestTransforms:
    """``scale`` then ``rotation``; the rotated box is what stacks."""

    def test_scale_multiplies_the_natural_size(self) -> None:
        """``scale: 0.5`` halves, ``scale: 2.0`` doubles, in both axes."""
        for scale in (0.5, 1.0, 2.0):
            geometry = load(FIXTURE, scale=scale)
            assert geometry.width_inches == pytest.approx(
                NATURAL_SIZE[0] * scale, abs=SIZE_TOL_INCHES
            )
            assert geometry.height_inches == pytest.approx(
                NATURAL_SIZE[1] * scale, abs=SIZE_TOL_INCHES
            )

    @pytest.mark.parametrize(
        ("rotation", "expected"),
        [
            (0.0, NATURAL_SIZE),
            (90.0, (NATURAL_SIZE[1], NATURAL_SIZE[0])),
            (-90.0, (NATURAL_SIZE[1], NATURAL_SIZE[0])),
            (180.0, NATURAL_SIZE),
            (-180.0, NATURAL_SIZE),
        ],
    )
    def test_axis_aligned_rotation_swaps_the_box(
        self, rotation: float, expected: Tuple[float, float]
    ) -> None:
        """A quarter turn makes a wide item tall (the rotated box stacks)."""
        geometry = load(FIXTURE, rotation=rotation)
        assert geometry.width_inches == pytest.approx(expected[0], abs=1e-9)
        assert geometry.height_inches == pytest.approx(expected[1], abs=1e-9)

    def test_oblique_rotation_grows_the_box(self) -> None:
        """A 45-degree turn is measured by its axis-aligned bounding box."""
        geometry = load(FIXTURE, rotation=45.0)
        assert geometry.width_inches > NATURAL_SIZE[0]
        assert geometry.height_inches > NATURAL_SIZE[1]
        # The 45-degree box of a w x h rect is (w + h) / sqrt(2) per axis.
        expected = sum(NATURAL_SIZE) / math.sqrt(2.0)
        assert geometry.width_inches == pytest.approx(expected, abs=1e-6)
        assert geometry.height_inches == pytest.approx(expected, abs=1e-6)

    def test_rotation_is_about_the_center_so_the_ops_commute(self) -> None:
        """Uniform scale and a center rotation give the same box either order."""
        scaled_then_rotated = load(FIXTURE, scale=0.5, rotation=90.0)
        natural_rotated = load(FIXTURE, rotation=90.0)
        assert scaled_then_rotated.width_inches == pytest.approx(
            natural_rotated.width_inches * 0.5, abs=1e-9
        )
        assert scaled_then_rotated.height_inches == pytest.approx(
            natural_rotated.height_inches * 0.5, abs=1e-9
        )

    def _corner_plt(self, tmp_path: Path) -> Path:
        """Write a right angle: a long bottom edge and a short left edge.

        The device-frame file is 2.0 x 1.0 inches; in the render frame the
        corner sits at ``(0, 0)`` with the 2.0 in edge running right along the
        baseline and the 1.0 in edge running up the left side.

        Args:
            tmp_path: Directory for the file.

        Returns:
            The written file.
        """
        return write_plt(tmp_path / "corner.plt", "PU0,1016;PD2032,1016;PU0,1016;PD0,0;")

    def test_positive_rotation_is_clockwise_as_viewed(self, tmp_path: Path) -> None:
        """``rotation: 90`` moves the long edge to the LEFT (clockwise)."""
        geometry = load(self._corner_plt(tmp_path), rotation=90.0)
        assert geometry.width_inches == pytest.approx(1.0, abs=1e-9)
        assert geometry.height_inches == pytest.approx(2.0, abs=1e-9)
        long_x = [
            segment.start.real
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            if abs(segment.start.real - segment.end.real) < SIZE_TOL_INCHES
            and abs(segment.start.imag - segment.end.imag) > 1.0
        ]
        assert long_x, "the rotated corner lost its long edge"
        assert max(long_x) == pytest.approx(0.0, abs=1e-9)

    def test_negative_rotation_is_counterclockwise_as_viewed(self, tmp_path: Path) -> None:
        """``rotation: -90`` moves the long edge to the RIGHT (counter-clockwise)."""
        geometry = load(self._corner_plt(tmp_path), rotation=-90.0)
        assert geometry.width_inches == pytest.approx(1.0, abs=1e-9)
        assert geometry.height_inches == pytest.approx(2.0, abs=1e-9)
        long_x = [
            segment.start.real
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            if abs(segment.start.real - segment.end.real) < SIZE_TOL_INCHES
            and abs(segment.start.imag - segment.end.imag) > 1.0
        ]
        assert long_x, "the rotated corner lost its long edge"
        assert min(long_x) == pytest.approx(1.0, abs=1e-9)

    def test_unrotated_corner_sits_on_the_baseline(self, tmp_path: Path) -> None:
        """The corner's bottom edge is the item's baseline (y = 0)."""
        geometry = load(self._corner_plt(tmp_path))
        assert geometry.width_inches == pytest.approx(2.0, abs=1e-9)
        assert geometry.height_inches == pytest.approx(1.0, abs=1e-9)
        bottom_edge_ys = [
            segment.start.imag
            for stroke in geometry.as_block().strokes
            for segment in stroke.segments
            if abs(segment.start.imag - segment.end.imag) < SIZE_TOL_INCHES
        ]
        assert min(bottom_edge_ys) == pytest.approx(0.0, abs=1e-9)

    def test_transformed_geometry_is_hashable(self) -> None:
        """A resolved line carrying the geometry stays a render-cache key."""
        assert hash(load(FIXTURE, scale=0.5, rotation=33.0)) == hash(
            load(FIXTURE, scale=0.5, rotation=33.0)
        )


class TestCache:
    """One read per (file, transform) per run, and an explicit reset."""

    def test_repeated_loads_share_one_parse(self, tmp_path: Path) -> None:
        """A rewrite is invisible until the cache is cleared (by design)."""
        path = square_plt(tmp_path / "cached.plt", 1.0, 1.0)
        assert load(path).width_inches == pytest.approx(1.0, abs=SIZE_TOL_INCHES)
        square_plt(path, 5.0, 1.0)
        assert load(path).width_inches == pytest.approx(1.0, abs=SIZE_TOL_INCHES)
        clear_toolpath_cache()
        assert load(path).width_inches == pytest.approx(5.0, abs=SIZE_TOL_INCHES)

    def test_transforms_are_separate_cache_entries(self) -> None:
        """The key includes scale and rotation, so they cannot cross-talk."""
        from plt_optimizer.generate import toolpath as toolpath_module

        load(FIXTURE)
        load(FIXTURE)
        load(FIXTURE, scale=0.5)
        load(FIXTURE, rotation=90.0)
        info = toolpath_module._load_transformed.cache_info()
        assert info.misses == 3  # three distinct (path, scale, rotation) keys
        assert info.hits == 1  # the repeated identical load was served

    def test_a_missing_file_is_not_cached(self, tmp_path: Path) -> None:
        """A failure is not memoized: creating the file makes it load."""
        path = tmp_path / "late.plt"
        with pytest.raises(ToolpathError, match="no such file"):
            load(path)
        square_plt(path, 1.0, 1.0)
        assert load(path).width_inches == pytest.approx(1.0, abs=SIZE_TOL_INCHES)


class TestPathResolution:
    """Relative paths resolve against the spec directory, then the cwd."""

    def test_absolute_path_is_used_as_is(self, tmp_path: Path) -> None:
        """An absolute path ignores the spec directory."""
        path = square_plt(tmp_path / "abs.plt", 1.0, 1.0)
        assert resolve_toolpath_path(str(path), Path("/nonexistent")) == path
        assert load(path, label_id="L1", index=0).width_inches == pytest.approx(
            1.0, abs=SIZE_TOL_INCHES
        )

    def test_spec_directory_wins_over_the_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative path resolves against the job spec's directory."""
        spec_dir = tmp_path / "spec"
        art = spec_dir / "art"
        art.mkdir(parents=True)
        square_plt(art / "logo.plt", 1.0, 1.0)
        square_plt(tmp_path / "logo.plt", 9.0, 1.0)  # a decoy in the cwd
        monkeypatch.chdir(tmp_path)
        geometry = load_toolpath_geometry("art/logo.plt", base_dir=spec_dir)
        assert geometry.width_inches == pytest.approx(1.0, abs=SIZE_TOL_INCHES)
        assert geometry.resolved_path == str(art / "logo.plt")

    def test_cwd_is_the_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no spec directory (an in-memory spec), the cwd is the base."""
        square_plt(tmp_path / "cwd.plt", 2.0, 1.0)
        monkeypatch.chdir(tmp_path)
        geometry = load_toolpath_geometry("cwd.plt")
        assert geometry.width_inches == pytest.approx(2.0, abs=SIZE_TOL_INCHES)

    def test_missing_relative_path_reports_what_was_tried(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The message names the path that was looked for."""
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ToolpathError, match=r"looked for .*missing\.plt"):
            load_toolpath_geometry("missing.plt", base_dir=tmp_path / "spec")

    @pytest.mark.parametrize(
        ("authored", "expected"),
        [
            pytest.param("art/logo.plt", "spec/art/logo.plt", id="posix-separator"),
            pytest.param("art\\logo.plt", "spec/art/logo.plt", id="windows-separator"),
            pytest.param("./art/logo.plt", "spec/art/logo.plt", id="explicit-dot"),
            pytest.param(".\\art\\logo.plt", "spec/art/logo.plt", id="explicit-dot-windows"),
            pytest.param("logo.plt", "spec/logo.plt", id="bare-name_spec-dir"),
        ],
    )
    def test_authoring_separators_all_resolve_from_the_spec_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        authored: str,
        expected: str,
    ) -> None:
        """A spec-relative path is found whichever separator authored it.

        A spec written (or edited) on Windows can carry backslash separators;
        the loader tries the authored form first (POSIX-safe) and then the
        normalized form, so an `art\\logo.plt` reference next to the spec still
        loads. The trailing name is identical in both frames, so the item's
        size identifies the file that was read.
        """
        spec_dir = tmp_path / "spec"
        (spec_dir / "art").mkdir(parents=True)
        square_plt(tmp_path / "logo.plt", 9.0, 1.0)  # a decoy in the cwd
        square_plt(spec_dir / "logo.plt", 1.0, 1.0)
        square_plt(spec_dir / "art" / "logo.plt", 2.0, 1.0)
        monkeypatch.chdir(tmp_path)
        expected_size = 2.0 if expected.endswith("art/logo.plt") else 1.0
        geometry = load_toolpath_geometry(authored, base_dir=spec_dir)
        assert geometry.width_inches == pytest.approx(expected_size, abs=SIZE_TOL_INCHES)
        assert geometry.resolved_path == str(tmp_path / expected)

    def test_a_bare_name_falls_back_to_the_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exact-spec-directory miss is a relative miss, not the fallback."""
        spec_dir = tmp_path / "spec"
        spec_dir.mkdir()
        target = tmp_path / "logo.plt"
        square_plt(target, 3.0, 1.0)
        monkeypatch.chdir(tmp_path)
        geometry = load_toolpath_geometry("logo.plt", base_dir=spec_dir)
        assert geometry.width_inches == pytest.approx(3.0, abs=SIZE_TOL_INCHES)
        # The cwd fallback reports the path as authored (relative to the cwd).
        assert Path(geometry.resolved_path).resolve() == target.resolve()


class TestFitGate:
    """An imported item never overflows the label; it is never shrunk."""

    def test_item_inside_the_content_area_passes(self) -> None:
        """Exact fit, and fit with room, are both accepted."""
        geometry = load(FIXTURE, scale=0.5)
        assert_fits(geometry, content_width=1.5, content_height=1.0, label_id="L1", index=0)
        assert_fits(geometry, content_width=9.0, content_height=9.0, label_id="L1", index=0)

    def test_fit_boundary_tolerance_is_pinned(self) -> None:
        """A file authored to the inner box lands on the boundary, and passes."""
        geometry = load(FIXTURE)
        assert_fits(
            geometry,
            content_width=NATURAL_SIZE[0] + FIT_TOLERANCE_INCHES,
            content_height=NATURAL_SIZE[1] + FIT_TOLERANCE_INCHES,
        )
        with pytest.raises(ToolpathFitError, match="does not fit"):
            assert_fits(
                geometry,
                content_width=NATURAL_SIZE[0] - 1e-3,
                content_height=NATURAL_SIZE[1],
            )

    def test_oversize_reports_both_overages_and_remedies(self) -> None:
        """The message names the sizes, the overflow, and how to fix it."""
        geometry = load(FIXTURE, rotation=90.0)  # 2.0 wide x 3.0 tall
        with pytest.raises(ToolpathFitError) as excinfo:
            assert_fits(geometry, content_width=1.5, content_height=2.0, label_id="L1", index=2)
        message = str(excinfo.value)
        assert "Label L1" in message
        assert "content item 2" in message
        assert "toolpath" in message
        assert "2.000 x 3.000" in message  # the rotated size
        assert "1.500 x 2.000" in message  # the content area
        assert "0.500" in message and "1.000" in message  # the two overages
        assert "scale" in message and "rotate" in message  # the remedies
