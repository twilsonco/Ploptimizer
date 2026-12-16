"""
Unit tests for the composite proof sheet (``proof_composite``).

The proof sheet tiles the pipeline's whole-sheet plate proofs into one JPEG
(``<job_id>_proof.jpeg``) through the vendored PyPhotoCollage engine, driven by
a shop-tunable string of that tool's own command-line arguments. These tests
cover the adapter's contract end to end (panels are real matplotlib figures
rasterized offscreen, so the assertions inspect actual decoded pixels):

* argument handling - shop defaults, per-flag overrides, invalid strings;
* caption text - plate number, material size, material name;
* composition - decodable JPEG, panel content present, size caps, gutter,
  background, truncation, every collage type the tool offers;
* resolution - the DPI the panels are rasterized at (the sheet's real quality
  knob), the `-i` cap that must not shrink it, and the 4:4:4 JPEG encode;
* determinism - the same job twice yields byte-identical sheets, including the
  seeded ``nested`` type and the seeded ``random`` order;
* panel geometry - the crop carries the plate's aspect, so the collage lays out
  plate shapes rather than figure margins;
* robustness - a panel that cannot be rasterized is skipped, and a job is never
  failed by the proof sheet.

This file is self-contained: the repo root is prepended to ``sys.path`` so it
also runs as a plain script (``.venv/bin/python tests/test_proof_composite.py``)
without installing the package.
"""

from __future__ import annotations

import sys
import zlib
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plt_optimizer.generate import proof_composite  # noqa: E402
from plt_optimizer.generate.proof_composite import (  # noqa: E402
    PROOF_COLLAGE_DEFAULT_ARGS,
    PROOF_JPEG_QUALITY,
    PROOF_PANEL_DPI,
    PROOF_SHEET_MAX_SIZE_PX,
    PROOF_SHEET_MIN_SIZE_PX,
    aspect_provided,
    collage_layout,
    compose_proof_sheet,
    max_size_provided,
    panel_caption,
    parse_collage_args,
    plate_size_in,
    proof_image_name,
    row_forcing_aspect,
)

pytest.importorskip("matplotlib")

from matplotlib.figure import Figure  # noqa: E402

# Distinct, saturated colors: the assertions read them back out of the sheet.
RED = "#c1121f"
GREEN = "#2a9d8f"
BLUE = "#1d3557"


def make_panel(
    color: str = RED,
    width_in: float = 2.0,
    height_in: float = 1.5,
) -> Figure:
    """A minimal plate-proof stand-in: a figure with known data limits + ink.

    Args:
        color: Stroke color drawn across the axes.
        width_in: Figure width in inches.
        height_in: Figure height in inches.

    Returns:
        A figure whose data box has a 2:1 aspect regardless of the figure size,
        exercising the panel crop.
    """
    fig = Figure(figsize=(width_in, height_in))
    ax = fig.add_subplot(111)
    ax.plot([0, 20], [0, 10], color=color, lw=3)
    ax.set_xlim(-1, 21)
    ax.set_ylim(-1, 11)
    fig.tight_layout()
    return fig


def panels(n: int = 3) -> list[tuple[str, Figure]]:
    """Captioned panels in plate order, one per color in :data:`_COLORS`."""
    colors = (RED, GREEN, BLUE)
    sizes = ((2.0, 1.5), (1.5, 2.0), (1.8, 1.8))
    return [
        (
            panel_caption(i + 1, sizes[i % len(sizes)], "ACM"),
            make_panel(colors[i % 3], *sizes[i % len(sizes)]),
        )
        for i in range(n)
    ]


def open_sheet(path: Path) -> Image.Image:
    """Decode the written sheet (fails the test when the JPEG is unreadable)."""
    assert path.exists(), f"proof sheet was not written: {path}"
    assert path.stat().st_size > 0, f"proof sheet is empty: {path}"
    with Image.open(path) as image:
        image.load()
        assert image.format == "JPEG", f"sheet is not JPEG: {image.format}"
        assert image.mode == "RGB", f"JPEG sheet must be RGB, got {image.mode}"
        return cast(Image.Image, image.convert("RGB"))


def dominant_colors(image: Image.Image) -> set[tuple[int, int, int]]:
    """Saturated colors present in the sheet (whites/greys ignored)."""
    found: set[tuple[int, int, int]] = set()
    colors: Any = image.getcolors(maxcolors=1_000_000) or []
    for _count, rgb in colors:
        r, g, b = rgb
        if max(r, g, b) - min(r, g, b) > 40 and max(r, g, b) < 250:
            found.add((r, g, b))
    return found


#: Start-of-frame markers: the segment that carries the component sampling.
_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


def jpeg_sampling_factors(path: Path) -> list[tuple[int, int]]:
    """Read each JPEG component's (horizontal, vertical) sampling factor.

    ``(1, 1)`` on every component is 4:4:4, i.e. no chroma subsampling; ``(2, 1)``
    is 4:2:2 and ``(2, 2)`` is 4:2:0 - the 2x2 chroma averaging that turns a thin
    coloured stroke into a smear, which is what the proof sheet is read for.
    Pillow decodes this internally and never reports it, so the start-of-frame
    segment is parsed out of the file.

    Args:
        path: The JPEG file to inspect.

    Returns:
        One ``(h, v)`` pair per component, in component order.

    Raises:
        AssertionError: If the file is not a JPEG or carries no start-of-frame.
    """
    data = path.read_bytes()
    assert data[:2] == b"\xff\xd8", f"{path.name} is not a JPEG (no SOI marker)"
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in _SOF_MARKERS:
            components = data[index + 9]
            # Each component is 3 bytes: id, sampling factors, quant table.
            return [
                (data[index + 11 + 3 * c] >> 4, data[index + 11 + 3 * c] & 0x0F)
                for c in range(components)
            ]
        if marker == 0x01 or 0xD0 <= marker <= 0xD9:
            index += 2  # standalone markers: no length field follows
            continue
        index += 2 + int.from_bytes(data[index + 2 : index + 4], "big")
    raise AssertionError(f"no start-of-frame segment in {path}")


def close_panel(fig: Any) -> None:
    """Release a panel figure; pyplot's state machine keeps every figure alive.

    Imported lazily so a test's ``finally`` cannot mask the real failure under
    test (an ``ImportError`` for the API a red test is pinning).
    """
    import matplotlib.pyplot as plt

    plt.close(fig)


def stub_figure() -> Figure:
    """A panel figure that cannot be rasterized (the plotting-stub case)."""
    return cast(Figure, object())


class TestArgumentHandling:
    """The shop's argument string drives the sheet; the adapter owns defaults."""

    def test_defaults_are_the_sheet_recipe(self) -> None:
        opts = parse_collage_args("")
        assert opts.collage_type == "rows"
        assert int(opts.max_size) == 5000
        # Upstream's `-i 1000` default caps the whole sheet near 1000 px, which
        # renders a 24 in plate's glyph strokes unreadable. It must also stay
        # clear of the panel PROOF_PANEL_DPI produces, or the input resize
        # resamples the DPI away (24 in * 300 dpi = 7200 px; pinned in
        # TestPanelResolution against the constant, not this literal).
        assert int(opts.init_size) == 8000
        assert int(opts.imagegap) == 12
        assert tuple(opts.background) == (255, 255, 255)
        assert opts.order == "input_order"
        # `-r` is deliberately NOT part of the defaults: it is computed from the
        # panels' own aspects (see effective_collage_aspect).
        assert not aspect_provided(PROOF_COLLAGE_DEFAULT_ARGS)

    def test_order_alias_the_help_text_advertises_is_normalized(self) -> None:
        # Upstream's `--order` help text advertises `input`; its validator only
        # accepts `input_order`, so the documented spelling would crash the run.
        assert parse_collage_args("-O input").order == "input_order"
        assert parse_collage_args("--order input").order == "input_order"
        assert parse_collage_args("-O filename").order == "filename"

    def test_user_args_override_named_flags_only(self) -> None:
        opts = parse_collage_args("-t columns -g 24")
        assert opts.collage_type == "columns"
        assert int(opts.imagegap) == 24
        # Unnamed flags keep the sheet's defaults.
        assert int(opts.max_size) == 5000

    def test_aspect_ratio_provided_detection(self) -> None:
        assert aspect_provided("-r 2.4")
        assert aspect_provided("-r2.4")
        assert aspect_provided("--target-aspect-ratio=2.4")
        assert not aspect_provided("-t nested -g 24")

    def test_quoted_background_value_parses(self) -> None:
        # Upstream's own rgb() parser takes bare "255,255,255"; parentheses are
        # rejected, so the defaults must not use them.
        opts = parse_collage_args("-b 10,20,30")
        assert tuple(opts.background) == (10, 20, 30)

    def test_defaults_string_itself_parses(self) -> None:
        assert PROOF_COLLAGE_DEFAULT_ARGS
        opts = parse_collage_args(PROOF_COLLAGE_DEFAULT_ARGS)
        assert opts.collage_type == "rows"

    def test_invalid_args_raise_systemexit(self) -> None:
        with pytest.raises(SystemExit):
            parse_collage_args("--not-a-flag")

    def test_invalid_args_raise_through_the_config_validator(self) -> None:
        from plt_optimizer.generate.job_config import JobDefaults

        # An unknown flag is what the parser rejects; note `-t` is NOT
        # choice-constrained upstream (a typo'd collage type silently means
        # `rows`), so that is not a usable negative case.
        with pytest.raises(Exception, match="proof-sheet collage argument string"):
            JobDefaults(proof_collage_args="--not-a-flag")
        assert JobDefaults(proof_collage_args="  -t columns  ").proof_collage_args == "-t columns"
        assert JobDefaults(proof_collage_args="   ").proof_collage_args is None


class TestCollageLayout:
    """`-r` forces one row, `-S` is sized to the layout, `-g` survives the squeeze.

    Upstream picks its row count from a target row width of `(avg_h + avg_w) /
    2 * sqrt(n * -r)`, resizes the panels to a common height bounded by `-S`,
    resamples every row to the width of the narrowest one and finally resizes
    the sheet to `-S` - three chances to shrink a panel and its gutter. The
    computed `-r` is the value that lands the partition on one row and the
    computed `-S` is sized to the sheet that layout produces, so the panels reach
    the sheet at scale 1.0; a shop-pinned value is priced for its squeeze instead.
    """

    @staticmethod
    def _opts(collage_type: str = "rows", args: str = "") -> Any:
        return parse_collage_args(f"-t {collage_type} {args}".strip())

    def test_rows_are_forced_to_one_row_of_panels(self) -> None:
        """`-r` = (2*ar/(ar+1))**2 * n**2 puts every panel in one row."""
        layout = collage_layout(self._opts("rows"), [1.5, 1.5, 1.5], mean_height_px=1000)
        assert layout.aspect == pytest.approx(row_forcing_aspect(1.5, 3))
        assert layout.aspect == pytest.approx(1.2 * 1.2 * 9)  # (2*1.5/2.5)**2 * 3**2
        assert layout.row_scale == pytest.approx(1.0, abs=0.01)
        assert layout.gap_px == 12

    def test_sheet_size_is_the_layout_it_produces(self) -> None:
        """`-S` is sized to the sheet, so upstream's final resize is a no-op."""
        layout = collage_layout(self._opts("rows"), [1.5, 1.5, 1.5], mean_height_px=1000)
        assert layout.max_size_px == PROOF_SHEET_MIN_SIZE_PX
        assert layout.row_scale == pytest.approx(1.0, abs=0.01)
        # A bigger panel set (a 12-plate job) is priced the same way and still
        # lands at full panel size: the layout, not -S, sets the sheet.
        big = collage_layout(self._opts("rows"), [1.5] * 12, mean_height_px=1000)
        assert big.max_size_px <= PROOF_SHEET_MAX_SIZE_PX
        assert big.row_scale == pytest.approx(1.0, abs=0.02)

    def test_sheet_size_stays_inside_its_bounds(self) -> None:
        """Upstream's floor is the minimum; the memory ceiling the maximum."""
        assert collage_layout(self._opts("rows"), [1.5], mean_height_px=100).max_size_px == (
            PROOF_SHEET_MIN_SIZE_PX
        )
        huge = collage_layout(self._opts("rows"), [1.5] * 60, mean_height_px=2400)
        assert huge.max_size_px == PROOF_SHEET_MAX_SIZE_PX
        # Squeezed past the ceiling, the gutter is asked for larger to land 12 px.
        assert huge.row_scale < 1.0
        assert huge.gap_px > 12

    def test_every_layout_type_forces_one_row(self) -> None:
        """`columns` is partitioned by the same math, so its -r is not inverted."""
        layout = collage_layout(self._opts("columns"), [1.5, 1.5], mean_height_px=1000)
        assert layout.aspect == pytest.approx(row_forcing_aspect(1.5, 2))
        assert layout.row_scale == pytest.approx(1.0, abs=0.01)

    def test_nested_packs_by_area_and_pays_for_its_batches(self) -> None:
        """A `nested` job that recurses composites 3-panel batches at half scale."""
        opts = self._opts("nested", "-S 2000")
        layout = collage_layout(
            opts, [1.5] * 12, mean_height_px=1000, pinned_max_size=True, pinned_aspect=1.0
        )
        assert layout.row_scale == pytest.approx(0.43, abs=0.02)  # 0.87 sheet x 0.5 batch
        # 12 px lands ~12 px after the sheet squeeze and the batch's half scale.
        assert layout.gap_px == 28
        # A shop-pinned -r wins over the computed one there too.
        pinned = collage_layout(opts, [1.5] * 12, mean_height_px=1000, pinned_aspect=2.0)
        assert pinned.aspect == pytest.approx(2.0)

    def test_a_pinned_ratio_wins_over_the_row_forcing_value(self) -> None:
        """A shop `-r` is handed to the engine untouched, squeeze priced or not."""
        pinned = collage_layout(
            self._opts("rows", "-S 2000"),
            [2.0, 2.0, 2.0],
            mean_height_px=1000,
            pinned_aspect=1.375,
            pinned_max_size=True,
        )
        assert pinned.aspect == pytest.approx(1.375)
        # Upstream sizes the panels from `-S` for a 2-row layout (common height
        # `-S / rows`), which lands the sheet on its height: gutters ~12 px.
        assert pinned.row_scale == pytest.approx(0.99, abs=0.02)
        assert pinned.gap_px == 12

    def test_a_pinned_sheet_size_wins(self) -> None:
        """`-S` from the shop is honoured exactly, floor included."""
        opts = self._opts("rows", "-S 2000")
        pinned = collage_layout(opts, [1.5, 1.5, 1.5], mean_height_px=1000, pinned_max_size=True)
        assert pinned.max_size_px == 2000
        assert pinned.row_scale == pytest.approx(0.99, abs=0.02)
        # Below upstream's own default it is still the shop's number, not 5000.
        small = collage_layout(
            self._opts("rows", "-S 300"), [1.5] * 3, mean_height_px=100, pinned_max_size=True
        )
        assert small.max_size_px == 300
        assert small.row_scale < 1.0
        assert small.gap_px > 12
        # Without the pin, the sheet is sized to its own layout (no squeeze).
        auto = collage_layout(self._opts("rows"), [1.5, 1.5, 1.5], mean_height_px=1000)
        assert auto.max_size_px > 3000
        assert auto.row_scale == pytest.approx(1.0, abs=0.01)
        assert max_size_provided("-t rows -S 6000") is True
        assert max_size_provided("-t rows -S6000") is True
        assert max_size_provided("-t rows --max-collage-size 6000") is True
        assert max_size_provided("-t rows -i 2400") is False

    def test_gap_compensation_is_capped(self) -> None:
        # A far-off -r must not ask for a gutter bigger than the sheet.
        assert collage_layout(self._opts("rows"), [4.0] * 4, pinned_aspect=0.01).gap_px <= 160

    def test_no_panels_is_square_not_zero(self) -> None:
        assert collage_layout(self._opts("rows"), []).aspect == 1.0
        # A shop-pinned -r is not needed to get a sane sheet from no panels.
        assert collage_layout(self._opts("rows"), [], pinned_aspect=2.0).aspect == 1.0


class TestPanelLabels:
    def test_label_lists_plate_size_material(self) -> None:
        assert panel_caption(1, (23.0, 16.0), "ACM") == "Plate 1 \u2014 23.0 x 16.0 in \u2014 ACM"

    def test_caption_drops_unknown_parts(self) -> None:
        assert panel_caption(2) == "Plate 2"
        assert panel_caption(2, None, "ACM") == "Plate 2 \u2014 ACM"
        assert panel_caption(2, (9.0, 16.0)) == "Plate 2 \u2014 9.0 x 16.0 in"

    def test_plate_size_in_reads_packed_plates(self) -> None:
        class _Plate:
            def __init__(self, w: float, h: float) -> None:
                self.width = w
                self.height = h

        plates = [_Plate(23.0, 16.0), _Plate(9.0, 16.0)]
        assert plate_size_in(plates, 1) == (23.0, 16.0)
        assert plate_size_in(plates, 2) == (9.0, 16.0)
        assert plate_size_in(plates, 3) is None  # stubbed layout in tests
        assert plate_size_in([], 1) is None

    def test_proof_image_name(self) -> None:
        assert proof_image_name("2026-11-23 CES") == "2026-11-23 CES_proof.jpeg"


class TestComposition:
    """The composed sheet, inspected as decoded pixels."""

    def test_rows_sheet_is_a_decodable_jpeg(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        written = compose_proof_sheet(panels(3), out)
        assert written == out
        image = open_sheet(out)
        assert image.width > 100 and image.height > 100

    def test_a_single_panel_sheet_is_just_that_panel(self, tmp_path: Path) -> None:
        """One panel composes to a sheet of that panel alone (no padding panels).

        A jobset member occupying one plate gets a 1-panel standalone sheet,
        so the mechanism must handle the degenerate collage.
        """
        out = tmp_path / "proof.jpeg"
        assert compose_proof_sheet(panels(1), out) == out
        image = open_sheet(out)
        assert image.width > 100 and image.height > 100
        target = tuple(int(RED[i : i + 2], 16) for i in (1, 3, 5))
        assert any(
            abs(c[0] - target[0]) < 40 and abs(c[1] - target[1]) < 40 and abs(c[2] - target[2]) < 40
            for c in dominant_colors(image)
        )

    def test_sheet_carries_no_title_band(self, tmp_path: Path) -> None:
        """The sheet is the previews only: no caption strips, no title band."""
        out = tmp_path / "proof.jpeg"
        compose_proof_sheet(panels(3), out)
        image = open_sheet(out).convert("L")
        # The white frame is the first thing on the sheet, so the top row (and
        # the panel interiors' own margins) must be pure paper - a title band or
        # a caption strip would put dark glyph pixels up there.
        assert all(image.getpixel((x, 0)) == 255 for x in range(image.width))
        assert all(image.getpixel((x, 5)) == 255 for x in range(image.width))
        assert all(image.getpixel((0, y)) == 255 for y in range(image.height))

    def test_every_panel_lands_in_the_sheet(self, tmp_path: Path) -> None:
        compose_proof_sheet(panels(3), tmp_path / "proof.jpeg")
        colors = dominant_colors(open_sheet(tmp_path / "proof.jpeg"))
        for hex_color in (RED, GREEN, BLUE):
            target = tuple(int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
            assert any(
                abs(c[0] - target[0]) < 40
                and abs(c[1] - target[1]) < 40
                and abs(c[2] - target[2]) < 40
                for c in colors
            ), f"{hex_color} missing from sheet"

    @pytest.mark.parametrize("collage_type", ["rows", "columns", "nested"])
    def test_every_collage_type_composes(self, tmp_path: Path, collage_type: str) -> None:
        out = tmp_path / f"{collage_type}.jpeg"
        assert compose_proof_sheet(panels(3), out, args=f"-t {collage_type}") == out
        open_sheet(out)

    def test_gutter_changes_the_sheet_size(self, tmp_path: Path) -> None:
        tight = tmp_path / "tight.jpeg"
        wide = tmp_path / "wide.jpeg"
        compose_proof_sheet(panels(3), tight, args="-g 0")
        compose_proof_sheet(panels(3), wide, args="-g 60")
        # The panels are composited in one row, so the gutters are horizontal:
        # a wider gutter widens the sheet, and its scale stays 1.0.
        assert open_sheet(wide).width > open_sheet(tight).width
        assert open_sheet(wide).height == pytest.approx(open_sheet(tight).height, abs=2)

    def test_background_color_is_used(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        compose_proof_sheet(panels(2), out, args="-t columns -g 40 -b 255,0,0")
        colors = dominant_colors(open_sheet(out))
        assert any(c[0] > 200 and c[1] < 60 and c[2] < 60 for c in colors)

    def test_count_truncates_the_panel_list(self, tmp_path: Path) -> None:
        four = tmp_path / "four.jpeg"
        three = tmp_path / "three.jpeg"
        compose_proof_sheet(panels(4), four, args="-t columns")
        compose_proof_sheet(panels(4), three, args="-t columns -c 3")
        # One row of panels: dropping a panel shortens the sheet. (`-c`
        # truncates only above 2 - upstream's own rule, kept verbatim.)
        assert open_sheet(three).width < open_sheet(four).width

    def test_max_size_caps_the_long_side(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        # -S only caps, it never upscales, so the panels have to be bigger than
        # the cap for it to bite: one row of three 200 px panels is ~624 px.
        compose_proof_sheet(panels(3), out, args="-S 300")
        image = open_sheet(out)
        # `-S` caps the sheet's longest edge (upstream's own CLI closes with
        # `resize_img_to_max_size`, which the library call does not, so the
        # adapter applies it) - our white frame is inside the cap, not added to
        # it, and the sheet carries no title band.
        assert max(image.size) <= 300 + 4

    def test_empty_panel_list_writes_nothing(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        assert compose_proof_sheet([], out) is None
        assert not out.exists()

    def test_plotting_unavailable_is_not_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "proof.jpeg"
        monkeypatch.setattr(proof_composite, "PLOTTER_AVAILABLE", False)
        assert compose_proof_sheet(panels(2), out) is None
        assert not out.exists()


class TestPanelGeometry:
    """Panels carry the plate's aspect, which is what makes the collage honest."""

    def test_tight_crop_shapes_the_panel_like_the_drawn_content(self) -> None:
        from plt_optimizer.diagnostics.plotter import figure_to_image, tight_content_box

        fig = make_panel(width_in=6.0, height_in=2.0)  # fat figure, 2:1 data
        box = tight_content_box(fig, 80)
        assert box is not None
        image = figure_to_image(fig, dpi=80, crop_tight=True)
        # Cropped to the content, not resized: it cannot invent pixels.
        assert image.width <= 6 * 80
        assert image.height < 2 * 80
        # The cropped panel's aspect is the content's aspect, i.e. the plate's.
        assert image.width / image.height == pytest.approx(
            proof_composite.panel_aspect_inches(box), rel=0.02
        )

    def test_uncropped_panel_is_the_whole_canvas(self) -> None:
        from plt_optimizer.diagnostics.plotter import figure_to_image

        fig = make_panel(width_in=6.0, height_in=2.0)
        canvas = figure_to_image(fig, dpi=80)
        assert (canvas.width, canvas.height) == (480, 160)
        assert figure_to_image(fig, dpi=80, crop_tight=True).height < canvas.height

    def test_panel_aspect_of_a_degenerate_box_is_none(self) -> None:
        assert proof_composite.panel_aspect_inches(None) is None

    def test_panel_jpegs_are_written_and_cleaned_up(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        scratch = tmp_path / "proof_panels"
        scratch.mkdir()
        (scratch / "stale.jpeg").write_bytes(b"stale")
        written: list[Path] = []
        write_panel = proof_composite._write_panel_jpeg

        def _write(raster: Image.Image, path: Path) -> None:
            """Write the panel, then snapshot what the scratch dir holds."""
            write_panel(raster, path)
            written.clear()
            written.extend(sorted(path.parent.glob("plate*.jpeg")))

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(proof_composite, "_write_panel_jpeg", _write)
        try:
            compose_proof_sheet(panels(3), out, panel_jpeg_dir=scratch)
        finally:
            monkeypatch.undo()
        open_sheet(out)
        # One JPEG per plate reached the engine, and none of them survive the
        # call: the panel JPEGs are scratch. The directory the caller supplied is
        # left alone (with the file that was already in it).
        assert [p.name for p in written] == ["plate01.jpeg", "plate02.jpeg", "plate03.jpeg"]
        assert scratch.exists()
        assert [p.name for p in sorted(scratch.iterdir())] == ["stale.jpeg"]

    def test_panel_jpeg_directory_is_created(self, tmp_path: Path) -> None:
        """A scratch directory this call created is removed on the way out."""
        out = tmp_path / "proof.jpeg"
        scratch = tmp_path / "nested" / "proof_panels"
        compose_proof_sheet(panels(2), out, panel_jpeg_dir=scratch)
        open_sheet(out)
        assert not scratch.exists()

    def test_panel_jpegs_carry_the_plate_aspect(self, tmp_path: Path) -> None:
        from plt_optimizer.diagnostics.plotter import figure_to_image

        raster = figure_to_image(make_panel(width_in=6.0, height_in=2.0), dpi=100, crop_tight=True)
        out = tmp_path / "panel.jpeg"
        proof_composite._write_panel_jpeg(raster, out)
        with Image.open(out) as written:
            assert written.format == "JPEG"
            assert written.width / written.height == pytest.approx(
                raster.width / raster.height, 0.01
            )

    def test_no_panel_jpegs_without_the_argument(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        compose_proof_sheet(panels(2), out)
        assert open_sheet(out) is not None
        assert not list(tmp_path.glob("proof_panels*"))


class TestPanelResolutionSpace:
    """The panel raster and its tight crop must live in one resolution space.

    :func:`~plt_optimizer.diagnostics.plotter.figure_to_image` reads
    matplotlib's Agg buffer at the size the canvas *reports*. On a High-DPI
    (Retina) canvas matplotlib rasterises at ``dpi * device_pixel_ratio``
    physical pixels - ``_set_device_pixel_ratio`` rewrites ``figure.dpi`` and
    ``get_width_height()`` keeps reporting *logical* pixels - so a logical-size
    read silently truncates the buffer (``Image.frombytes`` ignores trailing
    bytes). The panel then shows a ``device_pixel_ratio``x zoom of the content's
    top-left corner, hard-clipped at the right/bottom edges, and the collage's
    panels look over-zoomed with their labels squashed vertically. Headless and
    Windows canvases report ratio 1 (logical == physical), which is why the
    plotter PC never showed it.
    """

    @staticmethod
    def ink_bbox(image: Image.Image) -> tuple[int, int, int, int]:
        """Bounding box of the dark (ink) pixels, as ``(x0, y0, x1, y1)``."""
        mask = image.convert("L").point(lambda value: 255 if value < 128 else 0)
        box = mask.getbbox()
        assert box is not None, "panel raster contains no ink at all"
        return box

    @staticmethod
    def _agg_panel(width_in: float, height_in: float) -> Figure:
        """A proof figure on a **real Agg canvas** (the production raster path).

        ``make_panel`` builds a bare ``Figure``, whose canvas has no pixel buffer,
        so it exercises the PNG fallback. The proof pipeline draws on pyplot
        canvases, which is where the High-DPI buffer is read.

        Args:
            width_in: Figure width in inches.
            height_in: Figure height in inches.

        Returns:
            A figure on a canvas carrying the Agg raster API.
        """
        import matplotlib.pyplot as plt

        fig, ax = plt.subplots(figsize=(width_in, height_in))
        ax.plot([0, 20], [0, 10], color=RED, lw=3)
        ax.set_xlim(-1, 21)
        ax.set_ylim(-1, 11)
        ax.set_title("plate 01")
        ax.set_xlabel("Width (inches)")
        ax.set_ylabel("Height (inches)")
        fig.tight_layout()
        return fig

    def test_agg_canvas_raster_is_not_truncated_by_the_device_pixel_ratio(self) -> None:
        """A ratio-2 Agg canvas must yield the ratio-1 raster, not a zoom of it.

        The shipped artifact, in one assertion pair. Matplotlib rasterises a
        High-DPI canvas at ``dpi * ratio`` **physical** pixels while
        ``get_width_height()`` keeps reporting **logical** ones, and
        ``Image.frombytes`` accepts a buffer that is longer than the size it is
        given - so a logical-size read silently returns the leading
        ``1 / ratio**2`` of the raster: the content's top-left corner at ``ratio``x
        zoom, hard-cut at the right and bottom edges. Headless and Windows
        canvases report ratio 1, which is why the plotter PC never showed it.
        """
        import matplotlib.pyplot as plt

        from plt_optimizer.diagnostics.plotter import figure_to_image

        dpi = 200
        fig = self._agg_panel(6.0, 2.0)
        canvas: Any = fig.canvas
        try:
            assert hasattr(canvas, "buffer_rgba"), "fixture must exercise the Agg buffer path"
            baseline = figure_to_image(fig, dpi=dpi, crop_tight=False)
            panel = figure_to_image(fig, dpi=dpi, crop_tight=True)
            assert baseline.size == (1200, 400)
            canvas._set_device_pixel_ratio(2.0)
            hidpi_full = figure_to_image(fig, dpi=dpi, crop_tight=False)
            hidpi_panel = figure_to_image(fig, dpi=dpi, crop_tight=True)
            assert hidpi_full.size == baseline.size, f"HiDPI raster {hidpi_full.size}"
            assert (
                abs(hidpi_panel.width - panel.width) <= 2
                and abs(hidpi_panel.height - panel.height) <= 2
            ), f"HiDPI panel {hidpi_panel.size} != {panel.size}"
            box, base_box = self.ink_bbox(hidpi_panel), self.ink_bbox(panel)
            assert box[2] < hidpi_panel.width, "ink clipped at the right edge"
            assert box[3] < hidpi_panel.height, "ink clipped at the bottom edge"
            for name, got, want in zip(("x0", "y0", "x1", "y1"), box, base_box):
                assert abs(got - want) <= 3, f"ink {name}={got}, expected {want}"
        finally:
            canvas._set_device_pixel_ratio(1.0)
            plt.close(fig)

    @pytest.mark.parametrize(
        "size,dpi",
        [
            ((12.8467, 8.9367), 100),
            ((12.8467, 8.9367), 150),
            ((4.67, 8.9367), 100),
            ((6.0, 2.0), 200),
        ],
    )
    def test_ratio_one_raster_keeps_the_canvas_size(
        self, size: tuple[float, float], dpi: int
    ) -> None:
        """A ratio-1 panel is the canvas's own raster, never a resampled one.

        The resolution normalisation in
        :func:`~plt_optimizer.diagnostics.plotter.figure_to_image` exists to
        fold a HiDPI canvas's ``ratio`` x pixels back to the promised size. A
        canvas truncates ``size_inches * dpi`` to a whole pixel, so on a
        fractional plate (a 12.8467in plate at 100 dpi is 1284 px, not 1285)
        resampling the sub-pixel remainder would blur the artwork and break
        byte-identity with the ratio-1 output the Windows build has always
        produced. The battery in the plan's verification compares this against
        the pre-fix tree panel for panel.
        """
        fig = make_panel(width_in=size[0], height_in=size[1])
        from plt_optimizer.diagnostics.plotter import close_figure, figure_to_image

        try:
            raster = figure_to_image(fig, dpi=dpi, crop_tight=False)
        finally:
            close_figure(fig)
        assert raster.size == (int(size[0] * dpi), int(size[1] * dpi))

    def test_panel_geometry_is_independent_of_the_device_pixel_ratio(self) -> None:
        """The same figure at canvas ratio 1, 2, 3 must give the same panel."""
        from plt_optimizer.diagnostics.plotter import figure_to_image

        dpi = 100
        fig = make_panel(width_in=6.0, height_in=2.0)
        canvas = fig.canvas
        assert canvas is not None
        baseline = figure_to_image(fig, dpi=dpi, crop_tight=True)
        base_box = self.ink_bbox(baseline)
        for ratio in (1.0, 2.0, 3.0):
            canvas._set_device_pixel_ratio(ratio)
            try:
                panel = figure_to_image(fig, dpi=dpi, crop_tight=True)
            finally:
                canvas._set_device_pixel_ratio(1.0)
            box = self.ink_bbox(panel)
            # The crop bounds are the tight box floored/ceiled, and the box is
            # measured with a renderer at the export dpi, whose text metrics
            # differ in the last pixel from a canvas rasterised at ratio 2/3 -
            # so the panel may land 1 px wider/narrower. The geometry (ink box,
            # no clipping) is pinned exactly below.
            assert (
                abs(panel.width - baseline.width) <= 2 and abs(panel.height - baseline.height) <= 2
            ), f"ratio {ratio}: {panel.size} != {baseline.size}"
            # A clipped crop glues the ink to the panel's right/bottom edge.
            assert box[2] < panel.width, f"ratio {ratio}: ink clipped at the right edge"
            assert box[3] < panel.height, f"ratio {ratio}: ink clipped at the bottom edge"
            for name, got, want in zip(("x0", "y0", "x1", "y1"), box, base_box):
                assert abs(got - want) <= 2, f"ratio {ratio}: ink {name}={got}, expected {want}"

    def test_panel_raster_scales_exactly_with_dpi(self) -> None:
        """Doubling the panel dpi doubles the panel; nothing is resampled.

        The violation this pins: ink laid out at one resolution inside a box
        sized at another, which shows up as a panel whose ink pitch (and
        therefore every label's apparent size) no longer matches its pixel size.
        """
        from plt_optimizer.diagnostics.plotter import figure_to_image

        fig = make_panel(width_in=6.0, height_in=2.0)
        lo = figure_to_image(fig, dpi=100, crop_tight=True)
        hi = figure_to_image(fig, dpi=200, crop_tight=True)
        assert hi.width / lo.width == pytest.approx(2.0, rel=0.05)
        assert hi.height / lo.height == pytest.approx(2.0, rel=0.05)
        # The tight box adds a fixed `pad_px` margin on every side, which is a
        # larger fraction of a 100 dpi raster than of a 200 dpi one, so the
        # panel aspect drifts a few percent with dpi by design. The ink - which
        # has no padding - is pinned exactly below.
        assert hi.width / hi.height == pytest.approx(lo.width / lo.height, rel=0.05)
        lo_box, hi_box = self.ink_bbox(lo), self.ink_bbox(hi)
        assert (hi_box[2] - hi_box[0]) == pytest.approx(2 * (lo_box[2] - lo_box[0]), abs=3)
        assert (hi_box[3] - hi_box[1]) == pytest.approx(2 * (lo_box[3] - lo_box[1]), abs=3)

    def test_crop_that_disagrees_with_its_box_is_reported(self) -> None:
        """A panel whose pixels contradict its tight box is named, not tiled.

        The proof sheet is a diagnostic, so the pipeline must never raise over
        it - it has to say which plate is wrong and keep going.
        """
        from plt_optimizer.diagnostics.plotter import figure_to_image, tight_content_box

        fig = make_panel(width_in=6.0, height_in=2.0)
        dpi = 100
        raster = figure_to_image(fig, dpi=dpi, crop_tight=True)
        box = tight_content_box(fig, dpi)
        assert proof_composite.check_panel_geometry("plate 01", raster, box, dpi) == []

        # Ink at the raster's resolution inside a box sized for twice it: the
        # HiDPI signature (panel 1998x1340 holding 300 dpi ink on this job).
        desynced = raster.crop((0, 0, raster.width // 2, raster.height // 2))
        problems = proof_composite.check_panel_geometry("plate 01", desynced, box, dpi)
        assert problems, "a clipped, resolution-desynced panel must be reported"
        assert any("plate 01" in problem for problem in problems)


class _DpiStampingCanvas:
    """Mixin: a canvas that re-applies a High-DPI ratio inside :meth:`draw`.

    This is the canvas behaviour measured on the user's Mac. Matplotlib's
    ``_set_device_pixel_ratio`` sets ``figure.dpi = ratio * _original_dpi``, and
    the macOS canvas re-applies the OS ratio during its own ``resize`` - i.e.
    *inside* the draw, after any caller-scoped pin. A panel raster derived
    through ``figure.dpi`` moves with it; a panel raster derived from the
    requested export box cannot.
    """

    def draw(self) -> None:  # pragma: no cover - overridden below
        raise NotImplementedError


class TestPanelExportPath:
    """A proof panel must be produced by matplotlib's own export path.

    :func:`~plt_optimizer.diagnostics.plotter.figure_to_image` reads the live
    canvas's pixel buffer, so its result depends on the canvas that happens to
    own the figure: its device pixel ratio, and the ``figure.dpi`` that ratio
    rewrites. Matplotlib's export path does not have that dependency -
    :meth:`~matplotlib.backend_bases.FigureBase.print_figure` pins the ratio to
    1 and renders into a fresh ``RendererAgg`` sized by ``bbox_inches`` - and it
    is the same machinery that already produces the pipeline's correct plate
    PDFs, which is why the proof sheet is now built the same way.

    The traps below are measured, not theorised; each pins one.
    """

    @staticmethod
    def _content_panel(width_in: float = 6.0, height_in: float = 2.0) -> Figure:
        """A plate-shaped panel: ink, a title, and axis labels."""
        fig = Figure(figsize=(width_in, height_in))
        ax = fig.add_subplot(111)
        ax.plot([0, 20], [0, 10], color=RED, lw=3)
        ax.set_xlim(-1, 21)
        ax.set_ylim(-1, 11)
        ax.set_title("plate 01 - 26.0 x 18.0 in ACM")
        ax.set_xlabel("Width (inches)")
        ax.set_ylabel("Height (inches)")
        fig.tight_layout()
        return fig

    @staticmethod
    def _stamping_figure(width_in: float = 6.0, height_in: float = 2.0) -> Figure:
        """A figure whose canvas stamps ``figure.dpi`` from inside ``draw()``.

        Returns:
            A figure on an Agg canvas wrapped so every ``draw()`` applies
            ``_set_device_pixel_ratio(2.0)`` first, exactly as a Retina canvas
            does, and restores it afterwards.
        """
        from matplotlib.backends.backend_agg import FigureCanvasAgg

        class StampingCanvas(FigureCanvasAgg):
            def draw(self) -> None:
                self._set_device_pixel_ratio(2.0)
                try:
                    super().draw()
                finally:
                    self._set_device_pixel_ratio(1.0)

        fig = Figure(figsize=(width_in, height_in))
        ax = fig.add_subplot(111)
        ax.plot([0, 20], [0, 10], color=RED, lw=3)
        ax.set_xlim(-1, 21)
        ax.set_ylim(-1, 11)
        ax.set_title("plate 01")
        fig.tight_layout()
        StampingCanvas(fig)
        return fig

    @staticmethod
    def ink_bbox(image: Image.Image) -> tuple[int, int, int, int]:
        """Bounding box of the dark (ink) pixels, as ``(x0, y0, x1, y1)``."""
        mask = image.convert("L").point(lambda value: 255 if value < 128 else 0)
        box = mask.getbbox()
        assert box is not None, "panel raster contains no ink at all"
        return box

    def test_tight_box_is_in_inches_and_never_reads_figure_dpi(self) -> None:
        """The export box is inches; scaling it by dpi gives the raster size.

        ``tight_content_box`` returns pixels and rescales by
        ``dpi / figure.dpi``, so a canvas that rewrites ``figure.dpi`` during a
        draw shrinks it. The inches-space box must not move, and it must agree
        with the pixel view when ``figure.dpi`` already equals the export dpi.
        """
        from matplotlib.figure import Figure as _Fig

        from plt_optimizer.diagnostics.plotter import (
            tight_content_box,
            tight_figure_box,
        )

        dpi = 150
        fig = self._content_panel()
        assert isinstance(fig, _Fig)
        try:
            box = tight_figure_box(fig, dpi)
            assert 0.0 < box.x0 < box.x1 < 6.0 + 1.0, (
                f"box not in inches: {box} (a pixel-space box at 150 dpi is ~900 wide)"
            )
            px = tight_content_box(fig, dpi)
            # The two views of one measurement, modulo the pixel floor/ceil.
            assert box.x0 * dpi == pytest.approx(px.x0, abs=2.0)
            assert box.y0 * dpi == pytest.approx(px.y0, abs=2.0)
            assert box.width * dpi == pytest.approx(px.width, abs=3.0)
            assert box.height * dpi == pytest.approx(px.height, abs=3.0)

            # A canvas rewriting figure.dpi must not move the inches box.
            fig.set_dpi(300)
            moved = tight_figure_box(fig, dpi)
            assert moved.x0 == pytest.approx(box.x0, abs=1e-6)
            assert moved.width == pytest.approx(box.width, abs=1e-6)
            assert moved.height == pytest.approx(box.height, abs=1e-6)
        finally:
            close_panel(fig)

    def test_panel_size_comes_from_the_requested_box(self) -> None:
        """The raster is ``int(box * dpi)``, matching matplotlib's own floor.

        ``FigureCanvasAgg.print_figure`` sizes the output with ``int(bbox.width *
        dpi)`` - it floors, it does not round - so a raster derived any other way
        is a pixel off from the export the PDFs use.
        """
        from plt_optimizer.diagnostics.plotter import (
            figure_to_image_tight,
            tight_figure_box,
        )

        dpi = 150
        fig = self._content_panel()
        try:
            box = tight_figure_box(fig, dpi)
            raster = figure_to_image_tight(fig, dpi=dpi)
            assert raster.size == (int(box.width * dpi), int(box.height * dpi)), (
                f"raster {raster.size} != requested box "
                f"{(int(box.width * dpi), int(box.height * dpi))}"
            )
        finally:
            close_panel(fig)

    def test_landscape_figure_decodes_wider_than_tall(self) -> None:
        """Orientation regression: a buffer's byte count cannot tell the two.

        ``Image.frombytes("RGBA", (w, h))`` accepts a ``w*h*4`` buffer for any
        ``w``/``h`` pair, so a swapped (height, width) decode of a square byte
        count is silent. The size must come from the box, not from the buffer.
        """
        from plt_optimizer.diagnostics.plotter import (
            figure_to_image_tight,
        )

        fig = self._content_panel(width_in=8.0, height_in=2.0)
        try:
            raster = figure_to_image_tight(fig, dpi=150)
            assert raster.width > raster.height, f"landscape panel decoded as {raster.size}"
        finally:
            close_panel(fig)

    @pytest.mark.parametrize("ratio", [1.0, 2.0, 3.0])
    def test_panel_is_independent_of_the_device_pixel_ratio(self, ratio: float) -> None:
        """Ratio 1/2/3 canvases must produce the same panel, not a zoom of it."""
        from plt_optimizer.diagnostics.plotter import (
            figure_to_image_tight,
        )

        dpi = 100
        fig = self._content_panel()
        canvas = fig.canvas
        assert canvas is not None
        try:
            baseline = figure_to_image_tight(fig, dpi=dpi)
            base_box = self.ink_bbox(baseline)
            canvas._set_device_pixel_ratio(ratio)
            try:
                panel = figure_to_image_tight(fig, dpi=dpi)
            finally:
                canvas._set_device_pixel_ratio(1.0)
            box = self.ink_bbox(panel)
            assert panel.size == baseline.size, f"ratio {ratio}: {panel.size} != {baseline.size}"
            for name, got, want in zip(("x0", "y0", "x1", "y1"), box, base_box):
                assert abs(got - want) <= 2, f"ratio {ratio}: ink {name}={got}, want {want}"
            assert box[2] < panel.width, f"ratio {ratio}: ink clipped at the right edge"
            assert box[3] < panel.height, f"ratio {ratio}: ink clipped at the bottom edge"
        finally:
            close_panel(fig)

    def test_panel_survives_a_canvas_that_stamps_figure_dpi(self) -> None:
        """Trap A: ``draw()`` rewriting ``figure.dpi`` must not move the panel.

        Measured: a box derived through ``figure.dpi`` shrank the whole CES
        proof sheet by 1.464x (6415x2648 -> 4378x1809) once the canvas stamped
        ``figure.dpi = 2 * dpi`` inside ``draw()``. The export path is immune
        because the box is in inches and ``print_figure`` renders at the
        requested dpi.
        """
        from plt_optimizer.diagnostics.plotter import (
            close_figure,
            figure_to_image_tight,
        )

        dpi = 100
        clean = self._content_panel()
        hostile = self._stamping_figure()
        try:
            reference = figure_to_image_tight(clean, dpi=dpi)
            panel = figure_to_image_tight(hostile, dpi=dpi)
            assert panel.size == reference.size, (
                f"a canvas that stamps figure.dpi moved the panel: {panel.size} != {reference.size}"
            )
            base_box = self.ink_bbox(reference)
            box = self.ink_bbox(panel)
            assert box[2] < panel.width, "ink clipped at the right edge"
            assert box[3] < panel.height, "ink clipped at the bottom edge"
            for name, got, want in zip(("x0", "y0", "x1", "y1"), box, base_box):
                assert abs(got - want) <= 2, f"ink {name}={got}, want {want}"
        finally:
            close_figure(clean)
            close_figure(hostile)

    def test_panel_survives_a_canvas_that_leaves_figure_dpi_stamped(self) -> None:
        """The stamp must OUTLIVE the draw, as a real Retina canvas's does.

        ``_set_device_pixel_ratio`` sets ``figure.dpi = ratio * _original_dpi``
        and nothing restores it, so ``figure.dpi`` stays doubled after the
        draw. Measured on the raw export before it was pinned to a private
        canvas: a box wanting 3775x2624 px came back as 2517x1749
        (3775 * 200/300) - the export honoured the STAMPED dpi, which shrank a
        whole CES proof sheet by 1.49x. Passing ``backend="agg"`` makes
        matplotlib build and draw on its own ratio-1 ``FigureCanvasAgg``, so a
        display canvas cannot lean on the export through the figure.
        """
        from matplotlib.backends.backend_agg import FigureCanvasAgg

        from plt_optimizer.diagnostics.plotter import (
            close_figure,
            figure_to_image_tight,
        )

        class LeakingCanvas(FigureCanvasAgg):
            """Applies the Retina stamp on every draw and never restores it."""

            def draw(self) -> None:
                self._set_device_pixel_ratio(2.0)
                super().draw()

        dpi = 100
        fig = self._content_panel()
        try:
            reference = figure_to_image_tight(fig, dpi=dpi)
            LeakingCanvas(fig)
            assert fig.get_dpi() == 100  # not stamped until a draw happens
            panel = figure_to_image_tight(fig, dpi=dpi)
            assert fig.get_dpi() == 200, "the stamp did not leak - the test is inert"
            assert panel.size == reference.size, (
                f"a leaked figure.dpi moved the panel: {panel.size} != "
                f"{reference.size} (the export honoured the stamped dpi)"
            )
            base_box = self.ink_bbox(reference)
            box = self.ink_bbox(panel)
            assert box[2] < panel.width, "ink clipped at the right edge"
            assert box[3] < panel.height, "ink clipped at the bottom edge"
            for name, got, want in zip(("x0", "y0", "x1", "y1"), box, base_box):
                assert abs(got - want) <= 2, f"ink {name}={got}, want {want}"
        finally:
            close_figure(fig)

    @pytest.mark.parametrize("dpi", [100, 150, 300, 600])
    def test_panel_geometry_scales_with_dpi(self, dpi: int) -> None:
        """Ink geometry is dpi-invariant; only the *frame* moves by a few px.

        The measured ink aspect of this panel is 3.3214 / 3.3135 / 3.3241 /
        3.3211 at dpi 100/150/300/600 - invariant to 0.3 %. The *raster* aspect
        is not: the tight box is measured with a renderer built at the export
        dpi, text metrics grow slightly with it, and a fixed ``pad_px`` shrinks
        in inch terms, so the frame ranges 3.08 -> 3.25 across that span. The
        plate PDFs share that behaviour, which is why the assertions are on ink.
        """
        from plt_optimizer.diagnostics.plotter import figure_to_image_tight

        fig = self._content_panel()
        try:
            raster = figure_to_image_tight(fig, dpi=dpi)
        finally:
            close_panel(fig)
        box = self.ink_bbox(raster)
        ink_aspect = (box[2] - box[0]) / (box[3] - box[1])
        assert ink_aspect == pytest.approx(3.32, rel=0.02), f"dpi {dpi}: {ink_aspect}"
        assert raster.width / raster.height == pytest.approx(3.15, rel=0.05)
        # Ink inset on every side: a crop that touches an edge is a truncated
        # raster, which is the shape of this whole bug class.
        assert box[0] >= 1 and box[1] >= 1, f"dpi {dpi}: ink on the left/bottom edge {box}"
        assert box[2] < raster.width and box[3] < raster.height, (
            f"dpi {dpi}: ink clipped at the right/bottom edge {box} of {raster.size}"
        )

    @pytest.mark.parametrize(
        "factory",
        ["bare", "empty_axes"],
    )
    def test_degenerate_figures_return_a_raster(self, factory: str) -> None:
        """A panel with no ink must not raise: the proof sheet is best-effort."""
        from plt_optimizer.diagnostics.plotter import (
            figure_to_image_tight,
        )

        fig = Figure(figsize=(2.0, 1.5))
        if factory == "empty_axes":
            fig.add_subplot(111)
        try:
            raster = figure_to_image_tight(fig, dpi=100)
            assert raster.mode == "RGB"
            assert raster.width >= 1 and raster.height >= 1
        finally:
            close_panel(fig)

    def test_payload_mismatch_falls_back_to_the_png_path(self, caplog, monkeypatch) -> None:
        """A short ``raw`` payload is caught, never truncated into a panel.

        ``Image.frombytes`` ignores trailing bytes and raises on missing ones, so
        a silently short payload would produce a zoomed panel exactly like the
        shipped bug. The length check must fire, warn, and fall back to the PNG
        export **of the same box**, so the panel keeps its shape.
        """
        import logging

        from plt_optimizer.diagnostics import plotter

        dpi = 100
        fig = self._content_panel()
        real_savefig = fig.savefig
        box = plotter.tight_figure_box(fig, dpi)
        assert box is not None
        want = (int(box.width * dpi), int(box.height * dpi))

        def short_raw_only(*args, **kwargs):
            # Only the raw export is sabotaged, so the fallback itself is real.
            if kwargs.get("format") == "raw" and args and hasattr(args[0], "write"):
                args[0].write(b"\x00" * 16)  # far short of w*h*4
                return None
            return real_savefig(*args, **kwargs)

        monkeypatch.setattr(fig, "savefig", short_raw_only)
        with caplog.at_level(logging.WARNING, logger="plt_optimizer"):
            try:
                raster = plotter.figure_to_image_tight(fig, dpi=dpi)
            finally:
                close_panel(fig)
        assert raster.mode == "RGB"
        assert raster.size == want, f"fallback changed the panel shape: {raster.size} != {want}"
        assert any("raw export" in rec.getMessage() for rec in caplog.records), (
            f"no fallback warning recorded: {[r.getMessage() for r in caplog.records]}"
        )


class TestLayoutCollapse:
    """The gutter must survive the engine's row resample (the collapse bug).

    Upstream composites the panels at a common height, then resamples the layout
    to `(avg_h + avg_w) / 2 * sqrt(n * -r)`. A pinned `-r` is therefore a
    resample factor for every panel set it was not written for - the 12 px gutter
    collapsed to ~3 px, panels touched, and the resample bled their edges
    together. `proof_composite` computes `-r` from the panels and asks for a
    gutter that lands at the requested width, and a pinned `-r` is compensated
    the same way.
    """

    GAP = 12

    @staticmethod
    def _gutters(sheet: Image.Image) -> list[int]:
        """Interior white bands of the sheet, in both directions.

        A `rows` sheet stacks panels vertically, so its gutters are horizontal
        white bands; the sheet's own frame margin and the caption strip inside a
        panel are not gutters, so the widest bands are the ones to read.
        """
        w, h = sheet.size
        px: Any = sheet.load()
        white = (255, 255, 255)
        bands: list[int] = []
        # Columns of the sheet (x fixed, scanning y) and rows of the sheet (y
        # fixed, scanning x): a `rows` sheet's gutters are the horizontal bands.
        columns = [any(px[x, i] != white for i in range(0, h, 2)) for x in range(w)]
        rows = [any(px[i, y] != white for i in range(0, w, 2)) for y in range(h)]
        for ink in (columns, rows):
            run = 0
            for is_ink in ink:
                if is_ink:
                    if run > 1:
                        bands.append(run)
                    run = 0
                else:
                    run += 1
        return bands

    def _compose(self, tmp_path: Path, name: str, args: str = "") -> Image.Image:
        out = tmp_path / f"{name}.jpeg"
        compose_proof_sheet(panels(3), out, args=args)
        return open_sheet(out)

    def test_auto_aspect_keeps_the_gutter(self, tmp_path: Path) -> None:
        gutters = self._gutters(self._compose(tmp_path, "auto"))
        assert gutters, "the panels touch: the sheet has no gutters"
        assert max(gutters) >= self.GAP, f"gutters collapsed to {gutters}"

    def test_pinned_aspect_is_honoured_and_gutters_survive(self, tmp_path: Path) -> None:
        """A pinned `-r` goes to the engine as written; the gutters stay readable."""
        pinned = collage_layout(
            parse_collage_args("-S 2000"),
            [2.0, 2.0, 2.0],
            mean_height_px=1000,
            pinned_aspect=1.375,
            pinned_max_size=True,
        )
        assert pinned.aspect == pytest.approx(1.375)
        gutters = self._gutters(self._compose(tmp_path, "pinned", args="-r 1.375"))
        assert max(gutters) >= self.GAP - 2, f"gutters collapsed to {gutters}"

    def test_auto_aspect_is_the_measured_panel_aspect(self, tmp_path: Path) -> None:
        # The adapter's formula must match the panels the renderer produced.
        from plt_optimizer.diagnostics.plotter import figure_to_image, tight_content_box

        figs = [fig for _caption, fig in panels(3)]
        aspects = [
            cast("float", proof_composite.panel_aspect_inches(tight_content_box(fig, 100)))
            for fig in figs
        ]
        assert all(a is not None for a in aspects)
        opts = parse_collage_args("")
        mean = sum(aspects) / len(aspects)
        layout = collage_layout(opts, aspects, mean_height_px=1000)
        assert layout.aspect == pytest.approx(row_forcing_aspect(mean, len(aspects)))
        assert layout.row_scale == pytest.approx(1.0, abs=0.01)
        # Sanity: the panels really are cropped to their content (not 16:9).
        for fig in figs:
            image = figure_to_image(fig, dpi=100, crop_tight=True)
            assert image.width / image.height == pytest.approx(
                proof_composite.panel_aspect_inches(tight_content_box(fig, 100)), rel=0.02
            )


class TestDeterminism:
    """Identical input produces byte-identical sheets (AGENTS.md invariant)."""

    @pytest.mark.parametrize(
        "args",
        ["", "-t nested", "-t rows -m 25 -M 10", "-O random -t rows", "-t nested -m 25 -M 10"],
    )
    def test_two_runs_are_byte_identical(self, tmp_path: Path, args: str) -> None:
        a = tmp_path / "a.jpeg"
        b = tmp_path / "b.jpeg"
        compose_proof_sheet(panels(3), a, args=args)
        compose_proof_sheet(panels(3), b, args=args)
        assert a.read_bytes() == b.read_bytes(), f"sheets differ for args={args!r}"

    def test_crc_of_the_jpeg_stream_is_stable(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        compose_proof_sheet(panels(3), out, args="-t nested")
        first = zlib.crc32(out.read_bytes())
        compose_proof_sheet(panels(3), out, args="-t nested")
        assert zlib.crc32(out.read_bytes()) == first


class TestRobustness:
    def test_unrasterizable_panel_is_skipped(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        good_caption, good_figure = panels(1)[0]
        written = compose_proof_sheet(
            [("Plate 9 \u2014 stub", stub_figure()), (good_caption, good_figure)],
            out,
        )
        assert written == out
        open_sheet(out)

    def test_all_panels_failing_writes_nothing(self, tmp_path: Path) -> None:
        out = tmp_path / "proof.jpeg"
        assert compose_proof_sheet([("Plate 1 \u2014 stub", stub_figure())], out) is None
        assert not out.exists()

    def test_unsupported_order_modes_keep_plate_order(self, tmp_path: Path) -> None:
        # File mtimes do not exist for in-memory panels: warn, compose anyway.
        out = tmp_path / "proof.jpeg"
        assert compose_proof_sheet(panels(3), out, args="-O oldest_first") == out
        open_sheet(out)

    def test_filename_order_sorts_by_caption(self) -> None:
        items: list[tuple[str, Image.Image]] = [
            ("Plate 3 \u2014 ACM", Image.new("RGB", (10, 10))),
            ("Plate 1 \u2014 ACM", Image.new("RGB", (10, 10))),
            ("Plate 2 \u2014 ACM", Image.new("RGB", (10, 10))),
        ]
        ordered = proof_composite._order_panels(items, "filename")
        assert [caption for caption, _image in ordered] == [
            "Plate 1 \u2014 ACM",
            "Plate 2 \u2014 ACM",
            "Plate 3 \u2014 ACM",
        ]

    def test_input_order_is_the_default(self) -> None:
        items: list[tuple[str, Image.Image]] = [
            ("Plate 3", Image.new("RGB", (10, 10))),
            ("Plate 1", Image.new("RGB", (10, 10))),
        ]
        assert proof_composite._order_panels(items, "input") == items

    def test_unused_upstream_flags_are_ignored_silently(self, tmp_path: Path) -> None:
        # -s (debug overlay) and -a (no antialias) are accepted; -s is not
        # honoured for in-memory panels (its labels name temp files).
        out = tmp_path / "proof.jpeg"
        assert compose_proof_sheet(panels(2), out, args="-s -a") == out
        open_sheet(out)


class TestPanelResolution:
    """The panel DPI is the proof sheet's real quality knob - and it is bounded.

    Raising the plotter module's ``RASTER_DPI`` / ``save_figure`` PNG DPI changes
    nothing here: the panels come from in-memory figures rasterized with an
    explicit ``dpi``, and ``save_figure`` (the PDF/PNG export path) is never
    called for the sheet. These tests pin what the sheet is rasterized at, the
    ``-i`` cap that may not shrink it, and the encode that keeps it sharp.
    """

    def test_default_input_cap_clears_a_default_dpi_panel(self) -> None:
        """The `-i` (panel input) cap leaves a default-DPI plate's panel alone.

        Measured on a 2-plate job: `-i 3000` clamps a 24in plate's 3853px panel
        to 3000px, resampling away 22% of the width the DPI just bought.
        """
        widest_plate_in = 24.0

        assert parse_collage_args("").init_size >= widest_plate_in * PROOF_PANEL_DPI

    def test_sheet_resolution_follows_the_dpi_argument(self, tmp_path: Path) -> None:
        """`compose_proof_sheet(dpi=N)` rasterizes the panels at N dpi (2x -> 2x).

        `-S` is pinned high so the sheet's own size band (3000..12000 px) is not
        what decides the size - only the panel raster is.
        """
        small, big = tmp_path / "small.jpeg", tmp_path / "big.jpeg"

        assert compose_proof_sheet(panels(3), small, args="-S 20000", dpi=600) == small
        assert compose_proof_sheet(panels(3), big, args="-S 20000", dpi=1200) == big

        small_size, big_size = open_sheet(small).size, open_sheet(big).size
        assert big_size[0] == pytest.approx(2 * small_size[0], rel=0.02)
        assert big_size[1] == pytest.approx(2 * small_size[1], rel=0.02)

    def test_sheet_is_encoded_without_chroma_subsampling(self, tmp_path: Path) -> None:
        """The sheet is 4:4:4: 4:2:0 chroma averaging is what smears thin strokes.

        A 0.03in text line is ~9px wide at the default DPI, so Pillow's default
        2x2 chroma block averages most of the stroke away.
        """
        out = tmp_path / "proof.jpeg"
        assert compose_proof_sheet(panels(3), out, dpi=60) == out

        assert PROOF_JPEG_QUALITY == 95
        assert jpeg_sampling_factors(out) == [(1, 1), (1, 1), (1, 1)]

    def test_panel_jpegs_are_encoded_without_chroma_subsampling(self, tmp_path: Path) -> None:
        """The panels handed to the engine are 4:4:4 too, before its resample."""
        path = tmp_path / "panel.jpeg"

        proof_composite._write_panel_jpeg(Image.new("RGB", (600, 400), "white"), path)

        assert path.exists()
        assert jpeg_sampling_factors(path) == [(1, 1), (1, 1), (1, 1)]


if __name__ == "__main__":  # pragma: no cover - direct-run convenience
    raise SystemExit(pytest.main([__file__, "-q", "--no-cov"]))
