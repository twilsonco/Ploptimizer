"""Tests for the YAML job specification schema module.

This test suite validates:
- Successful parsing of YAML specification files
- HoleLocation enum string validation
- Two-tier mixin inheritance (TextAttributes, LabelAttributes)
- Optional plates field on JobSpec
- Root-level single-label job support
- Mutual exclusion of `labels` and root-level `content`
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, List, cast

import pytest
from pydantic import BaseModel, ValidationError

from plt_optimizer.generate.schema import (
    DEFAULT_HOLE_DIAMETER,
    DEFAULT_LAYOUT_MODE,
    ContentEntry,
    CounterStyle,
    EnumerateBlock,
    HoleLocation,
    HoleSpec,
    ItemizeBlock,
    JobSpec,
    LabelAttributes,
    LabelShape,
    LabelSpec,
    LayoutMode,
    ListAttributes,
    PlateSpec,
    TextAttributes,
    TextColor,
    TextHAlignment,
    TextLine,
    material_key,
    normalize_material,
    parse_yaml,
)


class TestHoleLocationEnum:
    """Tests for the HoleLocation enumeration."""

    def test_valid_locations(self) -> None:
        """All valid location strings should be accepted."""
        valid_locations = [
            "left",
            "right",
            "top",
            "bottom",
            "top-left",
            "top-right",
            "bottom-left",
            "bottom-right",
        ]
        for loc in valid_locations:
            hole = HoleSpec(diameter=0.125, location=loc)
            assert hole.location.value == loc

    def test_invalid_location_rejected(self) -> None:
        """Invalid location strings should raise ValidationError."""
        with pytest.raises(ValidationError):
            HoleSpec(location=cast(HoleLocation, "center"))  # type: ignore

    def test_location_only_hole_uses_default_diameter(self) -> None:
        """A hole specifying only ``location`` gets the default diameter."""
        hole = HoleSpec(location=cast(HoleLocation, "top-left"))
        assert hole.location.value == "top-left"
        assert hole.diameter == DEFAULT_HOLE_DIAMETER == 0.125

    def test_explicit_diameter_overrides_default(self) -> None:
        """An explicit ``diameter`` wins over the default."""
        hole = HoleSpec(location=cast(HoleLocation, "left"), diameter=0.25)
        assert hole.diameter == 0.25

    def test_location_is_required(self) -> None:
        """Omitting ``location`` should raise ValidationError."""
        with pytest.raises(ValidationError):
            HoleSpec(diameter=0.125)  # type: ignore

    def test_non_positive_diameter_rejected(self) -> None:
        """Zero or negative diameters should raise ValidationError."""
        with pytest.raises(ValidationError):
            HoleSpec(location=cast(HoleLocation, "left"), diameter=0.0)
        with pytest.raises(ValidationError):
            HoleSpec(location=cast(HoleLocation, "left"), diameter=-0.125)

    def test_group_locations_accepted(self) -> None:
        """The ``corners`` and ``sides`` group shorthands are valid locations."""
        assert HoleSpec(location=cast(HoleLocation, "corners")).location is HoleLocation.CORNERS
        assert HoleSpec(location=cast(HoleLocation, "sides")).location is HoleLocation.SIDES


class TestHoleLocationGroupExpansion:
    """Tests for ``corners`` / ``sides`` group hole expansion."""

    def test_expand_atomic_returns_self(self) -> None:
        """An atomic location expands to exactly itself."""
        hole = HoleSpec(location=cast(HoleLocation, "top-left"))
        assert hole.expand() == [hole]

    def test_expand_corners_yields_four_atoms_in_order(self) -> None:
        """``corners`` expands to the four atomic corner locations."""
        holes = HoleSpec(location=cast(HoleLocation, "corners")).expand()
        assert [h.location for h in holes] == [
            HoleLocation.TOP_LEFT,
            HoleLocation.TOP_RIGHT,
            HoleLocation.BOTTOM_LEFT,
            HoleLocation.BOTTOM_RIGHT,
        ]
        assert all(h.diameter == DEFAULT_HOLE_DIAMETER for h in holes)

    def test_expand_sides_yields_left_right(self) -> None:
        """``sides`` expands to the left and right edge locations."""
        holes = HoleSpec(location=cast(HoleLocation, "sides")).expand()
        assert [h.location for h in holes] == [HoleLocation.LEFT, HoleLocation.RIGHT]

    def test_expand_propagates_diameter(self) -> None:
        """Every expanded member inherits the group spec's diameter."""
        holes = HoleSpec(location=cast(HoleLocation, "corners"), diameter=0.25).expand()
        assert len(holes) == 4
        assert all(h.diameter == 0.25 for h in holes)

    def test_label_holes_expand_in_place(self) -> None:
        """Group entries are replaced in place, preserving list order."""
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            holes=cast(
                List[Any],
                [
                    HoleSpec(location=cast(HoleLocation, "top")),
                    HoleSpec(location=cast(HoleLocation, "sides")),
                    HoleSpec(location=cast(HoleLocation, "bottom")),
                ],
            ),
        )
        assert label.holes is not None
        assert [h.location for h in label.holes] == [
            HoleLocation.TOP,
            HoleLocation.LEFT,
            HoleLocation.RIGHT,
            HoleLocation.BOTTOM,
        ]

    def test_job_holes_expand_in_place(self) -> None:
        """Job-level group holes expand like label-level ones."""
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            content=[TextLine(text="X")],
            holes=cast(List[Any], [HoleSpec(location=cast(HoleLocation, "corners"))]),
        )
        assert job.holes is not None
        assert [h.location for h in job.holes] == [
            HoleLocation.TOP_LEFT,
            HoleLocation.TOP_RIGHT,
            HoleLocation.BOTTOM_LEFT,
            HoleLocation.BOTTOM_RIGHT,
        ]

    def test_atomic_and_empty_holes_unchanged(self) -> None:
        """Atomic holes and ``holes: []`` suppression pass through untouched."""
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            holes=cast(List[Any], [HoleSpec(location=cast(HoleLocation, "left"))]),
        )
        assert label.holes is not None and len(label.holes) == 1
        empty = LabelSpec(id="lbl2", content=[TextLine(text="X")], holes=cast(List[Any], []))
        assert empty.holes == []

    def test_complex_yaml_group_holes_expand(self) -> None:
        """complex_test_job.yaml group holes expand to atomic members on parse."""
        job = parse_yaml(Path("tests_deps/complex_test_job.yaml"))
        labels = {label.id: label for label in job.labels or []}

        valve = labels["valve_tag"]
        assert valve.holes is not None
        assert [h.location for h in valve.holes] == [HoleLocation.LEFT, HoleLocation.RIGHT]

        group = labels["group_holes"]
        assert group.holes is not None
        assert [h.location for h in group.holes] == [
            HoleLocation.TOP_LEFT,
            HoleLocation.TOP_RIGHT,
            HoleLocation.BOTTOM_LEFT,
            HoleLocation.BOTTOM_RIGHT,
            HoleLocation.LEFT,
            HoleLocation.RIGHT,
        ]
        # The corners group carries an explicit 0.25in override; sides stays default.
        assert all(h.diameter == 0.25 for h in group.holes[:4])
        assert all(h.diameter == DEFAULT_HOLE_DIAMETER for h in group.holes[4:])


class TestTextAttributes:
    """Tests for the TextAttributes mixin and TextLine inheritance."""

    def test_text_line_inherits_text_attributes(self) -> None:
        """TextLine should expose all TextAttributes fields."""
        line = TextLine(text="HELLO", text_height=0.5, character_spacing=0.05, line_spacing=0.1)
        assert line.text == "HELLO"
        assert line.text_height == 0.5
        assert line.character_spacing == 0.05
        assert line.line_spacing == 0.1

    def test_text_line_does_not_have_label_attributes(self) -> None:
        """TextLine must NOT inherit label-container fields."""
        # Class-level access: instance-level .model_fields is deprecated in
        # Pydantic 2.11 (and removed in V3); the field set is a class property.
        assert "width" not in TextLine.model_fields
        assert "height" not in TextLine.model_fields
        assert "margin" not in TextLine.model_fields
        assert "holes" not in TextLine.model_fields


class TestLabelAttributes:
    """Tests for the LabelAttributes mixin and LabelSpec inheritance."""

    def test_label_inherits_text_attributes(self) -> None:
        """LabelSpec should expose TextAttributes fields."""
        label = LabelSpec(
            id="lbl",
            count=1,
            content=[TextLine(text="X")],
            text_height=0.4,
            character_spacing=0.05,
            line_spacing=0.1,
        )
        assert label.text_height == 0.4
        assert label.character_spacing == 0.05
        assert label.line_spacing == 0.1

    def test_label_inherits_label_attributes(self) -> None:
        """LabelSpec should expose LabelAttributes fields."""
        label = LabelSpec(
            id="lbl",
            count=1,
            width=2.0,
            height=1.0,
            margin=0.1,
            holes=cast(List[Any], [HoleSpec(diameter=0.125, location=cast(HoleLocation, "left"))]),
            content=[TextLine(text="X")],
        )
        assert label.width == 2.0
        assert label.height == 1.0
        assert label.margin == 0.1
        assert label.holes is not None and len(label.holes) == 1

    def test_label_count_defaults_to_one(self) -> None:
        """LabelSpec.count should default to 1."""
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
        )
        assert label.count == 1


class TestJobSpec:
    """Tests for JobSpec model."""

    def test_valid_job_with_labels(self) -> None:
        """A complete job specification with labels should parse."""
        job = JobSpec(
            name="Test Job",
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p1",
                        width=24.0,
                        height=12.0,
                        left_clearance=0.25,
                        top_clearance=0.25,
                    ),
                ],
            ),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        count=5,
                        width=2.0,
                        height=1.0,
                        content=cast(List[Any], [TextLine(text="Test")]),
                    ),
                ],
            ),
        )
        assert job.name == "Test Job"
        assert job.plates is not None and len(job.plates) == 1
        assert job.labels is not None and len(job.labels) == 1

    def test_valid_job_with_root_content(self) -> None:
        """A job with root-level content/count should parse without labels."""
        job = JobSpec(
            name="Root Content Job",
            width=3.0,
            height=1.5,
            text_height=0.25,
            count=10,
            content=cast(
                List[Any],
                [
                    TextLine(text="DANGER", text_height=0.5),
                    TextLine(text="HIGH VOLTAGE"),
                ],
            ),
        )
        assert job.name == "Root Content Job"
        assert job.labels is None
        assert job.count == 10
        assert job.content is not None and len(job.content) == 2
        assert job.width == 3.0
        assert job.height == 1.5
        assert job.text_height == 0.25

    def test_job_inherits_label_attributes(self) -> None:
        """JobSpec should expose LabelAttributes fields."""
        job = JobSpec(
            name="Test",
            width=24.0,
            height=12.0,
            margin=0.25,
            holes=cast(List[Any], [HoleSpec(diameter=0.125, location=cast(HoleLocation, "top"))]),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        count=1,
                        content=[TextLine(text="X")],
                    ),
                ],
            ),
        )
        assert job.width == 24.0
        assert job.height == 12.0
        assert job.margin == 0.25
        assert job.holes is not None and len(job.holes) == 1

    def test_plates_optional(self) -> None:
        """Plates list is optional; backend can auto-allocate defaults."""
        job = JobSpec(
            name="No Plates Job",
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        count=1,
                        width=2.0,
                        height=1.0,
                        content=cast(List[Any], [TextLine(text="Test")]),
                    ),
                ],
            ),
        )
        assert job.plates is None
        assert job.labels is not None and len(job.labels) == 1

    def test_neither_labels_nor_content_fails(self) -> None:
        """Job must define labels, root-level content, or a replacement file."""
        with pytest.raises(ValidationError) as exc_info:
            JobSpec(name="Empty Job")
        assert "must define 'labels', root-level 'content', or a" in str(exc_info.value)

    def test_both_labels_and_content_fails(self) -> None:
        """Job cannot define both labels and root-level content."""
        with pytest.raises(ValidationError) as exc_info:
            JobSpec(
                name="Conflict Job",
                labels=cast(
                    List[Any],
                    [
                        LabelSpec(
                            id="l1",
                            count=1,
                            content=[TextLine(text="X")],
                        ),
                    ],
                ),
                content=cast(List[Any], [TextLine(text="Y")]),
            )
        assert "cannot define more than one of" in str(exc_info.value)

    def test_empty_labels_and_content_fails(self) -> None:
        """Empty labels and empty content should fail."""
        with pytest.raises(ValidationError):
            JobSpec(
                name="Empty Job",
                labels=cast(List[Any], []),
                content=cast(List[Any], []),
            )

    def test_multiple_labels(self) -> None:
        """Job can contain multiple label specifications."""
        job = JobSpec(
            name="Multi-Label Job",
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p1",
                        width=24.0,
                        height=12.0,
                        left_clearance=0.25,
                        top_clearance=0.25,
                    ),
                ],
            ),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        count=3,
                        width=2.0,
                        height=1.0,
                        content=cast(List[Any], [TextLine(text="Label 1")]),
                    ),
                    LabelSpec(
                        id="l2",
                        count=7,
                        width=3.0,
                        height=1.5,
                        content=cast(
                            List[Any],
                            [
                                TextLine(text="Label 2 Line 1", text_height=0.6),
                                TextLine(text="Line 2 Here"),
                            ],
                        ),
                    ),
                ],
            ),
        )
        assert job.labels is not None and len(job.labels) == 2


class TestParseYaml:
    """Tests for YAML file parsing."""

    def test_parse_sample_spec_success(self) -> None:
        """The sample specification should parse successfully."""
        spec_path = Path("tests_deps/sample_spec.yaml")
        job = parse_yaml(spec_path)

        assert job.name == "Control Panel Tags - Batch 01"
        assert job.plates is not None and len(job.plates) == 1
        assert job.labels is not None and len(job.labels) == 1

    def test_parse_plate_properties(self) -> None:
        """Plate properties should be correctly parsed."""
        spec_path = Path("tests_deps/sample_spec.yaml")
        job = parse_yaml(spec_path)

        plate = job.plates[0]
        assert plate.id == "plate_1"
        assert plate.width == 24.0
        assert plate.height == 12.0
        assert math.isclose(plate.left_clearance, 0.25)
        assert math.isclose(plate.top_clearance, 0.25)

    def test_parse_label_with_holes(self) -> None:
        """Label with holes should parse correctly."""
        spec_path = Path("tests_deps/sample_spec.yaml")
        job = parse_yaml(spec_path)

        label = job.labels[0]
        assert label.id == "pump_warn_01"
        assert label.count == 5
        assert len(label.content) == 2
        assert label.holes is not None and len(label.holes) == 2
        # sample_spec.yaml uses location-only holes: default diameter applies.
        assert all(h.diameter == DEFAULT_HOLE_DIAMETER for h in label.holes)

    def test_parse_nonexistent_file_raises(self) -> None:
        """Parsing non-existent file should raise FileNotFoundError."""
        with pytest.raises(FileNotFoundError):
            parse_yaml("nonexistent/path/spec.yaml")

    def test_text_height_parsed_from_sample_spec(self) -> None:
        """Text lines in sample spec should expose text_height."""
        spec_path = Path("tests_deps/sample_spec.yaml")
        job = parse_yaml(spec_path)

        label = job.labels[0]
        # First line has explicit text_height, second has no height (no inheritance at schema level)
        assert label.content[0].text_height == 0.5
        assert label.content[1].text_height is None

    def test_empty_yaml_document_raises(self, tmp_path: Path) -> None:
        """A completely empty YAML document must raise ValueError."""
        spec_path = tmp_path / "empty.yaml"
        spec_path.write_text("", encoding="utf-8")

        with pytest.raises(ValueError, match="Empty YAML document"):
            parse_yaml(spec_path)

    def test_comment_only_yaml_document_raises(self, tmp_path: Path) -> None:
        """A comment-only document loads as None and must raise the same error."""
        spec_path = tmp_path / "comments.yaml"
        spec_path.write_text("# just a comment\n", encoding="utf-8")

        with pytest.raises(ValueError, match="Empty YAML document"):
            parse_yaml(spec_path)

    def test_missing_job_root_element_raises(self, tmp_path: Path) -> None:
        """A YAML mapping without a top-level 'job' key must raise ValueError."""
        spec_path = tmp_path / "no_job.yaml"
        spec_path.write_text("not_a_job:\n  name: 'Oops'\n", encoding="utf-8")

        with pytest.raises(ValueError, match="Missing 'job' root element"):
            parse_yaml(spec_path)

    def test_null_job_root_element_raises(self, tmp_path: Path) -> None:
        """An explicit null 'job' value must raise the missing-root error."""
        spec_path = tmp_path / "null_job.yaml"
        spec_path.write_text("job:\n", encoding="utf-8")

        with pytest.raises(ValueError, match="Missing 'job' root element"):
            parse_yaml(spec_path)


class TestAllowRotation:
    """Tests for the job-level allow_rotation packing flag."""

    def test_defaults_to_true(self) -> None:
        """Jobs may rotate labels unless explicitly disabled."""
        job = JobSpec(
            name="Rot",
            width=2.0,
            height=1.0,
            count=1,
            content=[TextLine(text="X")],
        )
        assert job.allow_rotation is True

    def test_parsed_from_yaml(self, tmp_path: Path) -> None:
        """allow_rotation: false must be honored from YAML."""
        spec_path = tmp_path / "no_rot.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'No Rotation'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  allow_rotation: false\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.allow_rotation is False

    def test_explicit_true_parsed(self, tmp_path: Path) -> None:
        """An explicit allow_rotation: true parses like the default."""
        spec_path = tmp_path / "rot.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'Rotation'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  allow_rotation: true\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.allow_rotation is True


class TestTextChunkMode:
    """Tests for the job-level text_chunk_mode optimization flag."""

    def test_defaults_to_line(self) -> None:
        """Chunk mode defaults to 'line' (fewer optimizer nodes)."""
        job = JobSpec(
            name="TCM",
            width=2.0,
            height=1.0,
            count=1,
            content=[TextLine(text="X")],
        )
        assert job.text_chunk_mode == "line"

    def test_parsed_from_yaml(self, tmp_path: Path) -> None:
        """text_chunk_mode: word must be honored from YAML."""
        spec_path = tmp_path / "word.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'Word Mode'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  text_chunk_mode: word\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.text_chunk_mode == "word"

    def test_invalid_mode_rejected(self, tmp_path: Path) -> None:
        """Only 'line' and 'word' are valid chunk modes."""
        spec_path = tmp_path / "bad.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'Bad Mode'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  text_chunk_mode: glyph\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        with pytest.raises((ValidationError, ValueError)):
            parse_yaml(spec_path)


class TestLayoutMode:
    """Tests for the job-level layout fill-order enum."""

    def test_default_is_columns(self) -> None:
        """Fill order defaults to column-major (fill height first)."""
        job = JobSpec(
            name="LM",
            width=2.0,
            height=1.0,
            count=1,
            content=[TextLine(text="X")],
        )
        assert job.layout is LayoutMode.COLUMNS
        assert DEFAULT_LAYOUT_MODE is LayoutMode.COLUMNS

    def test_explicit_rows_parsed(self, tmp_path: Path) -> None:
        """layout: rows must be honored from YAML."""
        spec_path = tmp_path / "rows.yaml"
        spec_path.write_text(
            "job:\n  name: 'Rows'\n  width: 2.0\n  height: 1.0\n  layout: rows\n  count: 1\n  content:\n    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.layout is LayoutMode.ROWS

    def test_explicit_columns_parsed(self, tmp_path: Path) -> None:
        """layout: columns parses like the default."""
        spec_path = tmp_path / "cols.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'Cols'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.layout is LayoutMode.COLUMNS

    def test_invalid_mode_rejected(self, tmp_path: Path) -> None:
        """Only the four LayoutMode values are valid fill orders."""
        spec_path = tmp_path / "bad_layout.yaml"
        spec_path.write_text(
            "job:\n  name: 'Bad'\n  layout: diagonal\n  count: 1\n  content:\n    - text: 'X'\n",
            encoding="utf-8",
        )
        with pytest.raises((ValidationError, ValueError)):
            parse_yaml(spec_path)

    def test_plate_layout_defaults_to_none(self) -> None:
        """A plate without an explicit layout inherits the job value."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0)
        assert plate.layout is None

    def test_plate_layout_override_parsed(self, tmp_path: Path) -> None:
        """A per-plate layout override must be honored from YAML."""
        spec_path = tmp_path / "plate_layout.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'PlateLayout'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      layout: rows\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.layout is LayoutMode.COLUMNS
        assert job.plates is not None
        assert job.plates[0].layout is LayoutMode.ROWS

    def test_simple_modes_parsed(self, tmp_path: Path) -> None:
        """layout: columns-simple / rows-simple parse to the simple modes."""
        for value, mode in (
            ("columns-simple", LayoutMode.COLUMNS_SIMPLE),
            ("rows-simple", LayoutMode.ROWS_SIMPLE),
        ):
            spec_path = tmp_path / f"simple_{mode.name}.yaml"
            spec_path.write_text(
                "job:\n"
                f"  name: 'Simple {value}'\n"
                "  width: 2.0\n"
                "  height: 1.0\n"
                f"  layout: {value}\n"
                "  count: 1\n"
                "  content:\n"
                "    - text: 'X'\n",
                encoding="utf-8",
            )
            job = parse_yaml(spec_path)
            assert job.layout is mode

    def test_plate_simple_layout_override_parsed(self, tmp_path: Path) -> None:
        """A per-plate simple layout override must be honored from YAML."""
        spec_path = tmp_path / "plate_simple.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'PlateSimple'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      layout: rows-simple\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.layout is LayoutMode.COLUMNS
        assert job.plates is not None
        assert job.plates[0].layout is LayoutMode.ROWS_SIMPLE

    def test_simple_layout_rejects_explicit_rotation(self, tmp_path: Path) -> None:
        """A simple layout with an explicit allow_rotation: true is a contradiction."""
        spec_path = tmp_path / "simple_rotate.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'SimpleRotate'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  allow_rotation: true\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        with pytest.raises((ValidationError, ValueError), match="never rotates"):
            parse_yaml(spec_path)

    def test_plate_simple_layout_rejects_explicit_rotation(self, tmp_path: Path) -> None:
        """A plate-level simple override also rejects explicit rotation."""
        spec_path = tmp_path / "plate_simple_rotate.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'PlateSimpleRotate'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  allow_rotation: true\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      layout: rows-simple\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        with pytest.raises((ValidationError, ValueError), match="never rotates"):
            parse_yaml(spec_path)

    def test_simple_layout_allows_omitted_rotation(self, tmp_path: Path) -> None:
        """Omitting allow_rotation is fine: the simple engine forces it off."""
        spec_path = tmp_path / "simple_omit.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'SimpleOmit'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: rows-simple\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.layout is LayoutMode.ROWS_SIMPLE

    def test_simple_layout_allows_explicit_rotation_false(self, tmp_path: Path) -> None:
        """An explicit allow_rotation: false is compatible with simple modes."""
        spec_path = tmp_path / "simple_norotate.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: 'SimpleNoRotate'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  allow_rotation: false\n"
            "  count: 1\n"
            "  content:\n"
            "    - text: 'X'\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.layout is LayoutMode.COLUMNS_SIMPLE
        assert job.allow_rotation is False


def _order_warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    """Return the ``order``-ignored warning texts captured so far.

    Args:
        caplog: The pytest log fixture.

    Returns:
        One string per emitted "Ignoring ... 'order'" warning.
    """
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and "Ignoring" in record.getMessage()
        and "'order'" in record.getMessage()
    ]


class TestLabelOrderIgnoredWithBinPackingLayout:
    """``order`` is a simple-layout-only placement rank, ignored elsewhere.

    The grid-fill engines place labels one at a time, so a rank is honoured
    exactly there; ``rectpack`` ranks layouts by used material and discards a
    declared sequence, so the schema drops the rank (with a warning naming the
    labels) instead of rejecting the job -- a rank parked on a label is valid
    the moment the author switches the layout to a ``*-simple`` mode.
    """

    @staticmethod
    def _write(tmp_path: Path, name: str, body: str) -> Path:
        """Write a spec file and return its path."""
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_order_parses_on_labels(self, tmp_path: Path) -> None:
        """A simple-layout job reads integer ranks off its labels."""
        path = self._write(
            tmp_path,
            "order_parse.yaml",
            "job:\n"
            "  name: 'OrderParse'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: 3\n"
            "      content:\n"
            "        - text: 'A'\n"
            "    - id: b\n"
            "      count: 1\n"
            "      content:\n"
            "        - text: 'B'\n",
        )
        job = parse_yaml(path)
        assert job.labels is not None
        assert job.labels[0].order == 3
        assert job.labels[1].order is None

    def test_negative_rank_parses(self, tmp_path: Path) -> None:
        """``order`` is a signed int, not a positive-only counter."""
        path = self._write(
            tmp_path,
            "order_negative.yaml",
            "job:\n"
            "  name: 'OrderNegative'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: rows-simple\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: -1\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        job = parse_yaml(path)
        assert job.labels is not None
        assert job.labels[0].order == -1

    def test_order_ignored_on_the_default_bin_packing_layout(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unset layout defaults to `columns` (bin packing): `order` is dropped."""
        path = self._write(
            tmp_path,
            "order_default.yaml",
            "job:\n"
            "  name: 'OrderDefault'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: 1\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            job = parse_yaml(path)
        assert job.labels is not None
        assert job.labels[0].order is None
        warnings = _order_warnings(caplog)
        assert len(warnings) == 1
        assert "columns" in warnings[0]
        assert "columns-simple" in warnings[0]

    def test_order_ignored_on_explicit_bin_packing_layout(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`layout: rows` bin packs, so a declared placement sequence is dropped."""
        path = self._write(
            tmp_path,
            "order_rows.yaml",
            "job:\n"
            "  name: 'OrderRows'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: rows\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: 1\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            job = parse_yaml(path)
        assert job.labels is not None
        assert job.labels[0].order is None
        assert "rows" in _order_warnings(caplog)[0]
        assert "discards a declared sequence" in _order_warnings(caplog)[0]

    def test_order_ignored_when_one_plate_bin_packs(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A mixed job ignores the rank: it spans both engines, so it has no meaning."""
        path = self._write(
            tmp_path,
            "order_mixed.yaml",
            "job:\n"
            "  name: 'OrderMixed'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "    - id: p2\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      layout: rows\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: 1\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        # p1 declares no layout, so it inherits the job's simple mode; p2
        # overrides with a bin-packing mode, and that mix drops the rank whole
        # (honouring it on p1 only would rank half the job).
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            job = parse_yaml(path)
        assert job.labels is not None
        assert [label.order for label in job.labels] == [None]
        warnings = _order_warnings(caplog)
        assert len(warnings) == 1
        assert "rows" in warnings[0]
        assert "has no defined meaning" in warnings[0]

    def test_order_accepted_when_every_plate_is_simple(self, tmp_path: Path) -> None:
        """Job and plate layouts all grid-fill: the rank is honoured everywhere."""
        path = self._write(
            tmp_path,
            "order_all_simple.yaml",
            "job:\n"
            "  name: 'OrderAllSimple'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      layout: rows-simple\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: 2\n"
            "      content:\n"
            "        - text: 'A'\n"
            "    - id: b\n"
            "      count: 1\n"
            "      order: 1\n"
            "      content:\n"
            "        - text: 'B'\n",
        )
        job = parse_yaml(path)
        assert job.labels is not None
        assert [label.order for label in job.labels] == [2, 1]

    def test_explicit_null_order_is_allowed_on_a_bin_packed_job(self, tmp_path: Path) -> None:
        """`order: null` declares nothing, so it cannot ask for a discarded order."""
        path = self._write(
            tmp_path,
            "order_null.yaml",
            "job:\n"
            "  name: 'OrderNull'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      order: null\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        job = parse_yaml(path)
        assert job.labels is not None
        assert job.labels[0].order is None

    def test_order_warning_names_the_offending_label(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The warning points at the label to fix, not just the rule."""
        path = self._write(
            tmp_path,
            "order_named.yaml",
            "job:\n"
            "  name: 'OrderNamed'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  labels:\n"
            "    - id: head_tag\n"
            "      count: 1\n"
            "      order: 0\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            job = parse_yaml(path)
        assert job.labels is not None
        assert job.labels[0].order is None
        assert "head_tag" in _order_warnings(caplog)[0]

    def test_order_accepted_when_a_plate_declares_no_layout(self, tmp_path: Path) -> None:
        """A plate with no layout inherits the job's simple mode (and the rank).

        Production shape: the job grid-fills and the plates come from
        `job-config.json` / a plate list that never mentions `layout`, so the
        only effective mode in the job is the simple one.
        """
        path = self._write(
            tmp_path,
            "order_plate_inherits.yaml",
            "job:\n"
            "  name: 'OrderPlateInherits'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  order: 1\n"
            "  content:\n"
            "    - text: 'A'\n"
            "  plates:\n"
            "    - id: s1\n"
            "      width: 24.0\n"
            "      height: 16.0\n",
        )
        job = parse_yaml(path)
        assert job.order == 1
        assert job.plates is not None
        assert job.plates[0].layout is None

    def test_job_level_order_parses_for_a_single_label_job(self, tmp_path: Path) -> None:
        """A root-level (single-label) job may rank itself at the job level."""
        path = self._write(
            tmp_path,
            "order_job.yaml",
            "job:\n"
            "  name: 'OrderJob'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  order: 2\n"
            "  content:\n"
            "    - text: 'A'\n",
        )
        job = parse_yaml(path)
        assert job.order == 2

    def test_job_level_order_is_rejected_with_a_labels_list(self, tmp_path: Path) -> None:
        """With labels declared, a job-wide rank would rank nothing."""
        path = self._write(
            tmp_path,
            "order_job_with_labels.yaml",
            "job:\n"
            "  name: 'OrderJobLabels'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  order: 1\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        with pytest.raises((ValidationError, ValueError), match="ranks individual labels"):
            parse_yaml(path)

    def test_job_level_order_null_is_allowed_with_a_labels_list(self, tmp_path: Path) -> None:
        """`order: null` declares nothing, so labels lists may carry it."""
        path = self._write(
            tmp_path,
            "order_job_null_labels.yaml",
            "job:\n"
            "  name: 'OrderJobNullLabels'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns-simple\n"
            "  order: null\n"
            "  labels:\n"
            "    - id: a\n"
            "      count: 1\n"
            "      content:\n"
            "        - text: 'A'\n",
        )
        job = parse_yaml(path)
        assert job.order is None

    def test_job_level_order_is_ignored_on_a_bin_packing_layout(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The shorthand rank is checked against the layout like a label rank."""
        path = self._write(
            tmp_path,
            "order_job_columns.yaml",
            "job:\n"
            "  name: 'OrderJobColumns'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  layout: columns\n"
            "  order: 1\n"
            "  content:\n"
            "    - text: 'A'\n",
        )
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            job = parse_yaml(path)
        assert job.order is None
        warnings = _order_warnings(caplog)
        assert len(warnings) == 1
        assert "job-level 'order'" in warnings[0]

    def test_job_level_order_warning_points_at_the_shorthand(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The shorthand warning names the job-level field it dropped."""
        path = self._write(
            tmp_path,
            "order_job_named.yaml",
            "job:\n"
            "  name: 'OrderJobNamed'\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  order: 1\n"
            "  content:\n"
            "    - text: 'A'\n",
        )
        with caplog.at_level(logging.WARNING, logger="plt_optimizer.generate.schema"):
            job = parse_yaml(path)
        assert job.order is None
        warnings = _order_warnings(caplog)
        assert len(warnings) == 1
        assert "job-level 'order'" in warnings[0]


class TestLabelSpecValidation:
    """Additional LabelSpec validation edge cases."""

    def test_holes_optional(self) -> None:
        """Holes list is optional and can be omitted."""
        label = LabelSpec(
            id="test_label",
            count=3,
            width=2.0,
            height=1.0,
            content=cast(List[Any], [TextLine(text="Simple")]),
        )
        assert label.holes is None

    def test_empty_content_fails(self) -> None:
        """Empty content list should fail validation."""
        with pytest.raises(ValidationError):
            LabelSpec(
                id="test_label",
                count=1,
                width=2.0,
                height=1.0,
                content=cast(List[Any], []),  # Empty - must have at least one line
            )

    def test_count_must_be_positive(self) -> None:
        """Count must be a positive integer."""
        with pytest.raises(ValidationError):
            LabelSpec(
                id="test_label",
                count=0,  # Must be >= 1
                width=2.0,
                height=1.0,
                content=cast(List[Any], [TextLine(text="Test")]),
            )


class TestPlateSpec:
    """Tests for PlateSpec model."""

    def test_valid_plate(self) -> None:
        """A valid plate specification should parse."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
        )
        assert plate.id == "plate_1"
        assert math.isclose(plate.width, 24.0)

    def test_negative_dimensions_rejected(self) -> None:
        """Negative dimensions should be rejected."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="invalid_plate",
                width=-10.0,
                height=12.0,
                left_clearance=0.25,
                top_clearance=0.25,
            )

    def test_clearances_default_to_zero(self) -> None:
        """left_clearance/top_clearance default to 0.0 (flush packing)."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0)
        assert math.isclose(plate.left_clearance, 0.0)
        assert math.isclose(plate.top_clearance, 0.0)

    def test_clearances_are_independent(self) -> None:
        """The two clearances are set independently of each other."""
        plate = PlateSpec(
            id="p1",
            width=24.0,
            height=16.0,
            left_clearance=0.75,
        )
        assert math.isclose(plate.left_clearance, 0.75)
        assert math.isclose(plate.top_clearance, 0.0)

    def test_negative_clearances_rejected(self) -> None:
        """Both clearance fields enforce ge=0.0."""
        with pytest.raises(ValidationError):
            PlateSpec(id="p1", width=24.0, height=16.0, left_clearance=-0.1)
        with pytest.raises(ValidationError):
            PlateSpec(id="p1", width=24.0, height=16.0, top_clearance=-0.1)

    def test_plate_without_optional_fields_parses(self) -> None:
        """A plate needs nothing beyond id, width and height."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0)
        assert plate.id == "p1"
        assert math.isclose(plate.left_clearance, 0.0)
        assert math.isclose(plate.top_clearance, 0.0)


class TestJobLevelClearances:
    """Job-level left_clearance/top_clearance cascade onto plates."""

    @staticmethod
    def _job(plates: list[PlateSpec], **kwargs: object) -> JobSpec:
        """Build a minimal job with the given plates and job-level overrides."""
        return JobSpec(
            name="Clearance Job",
            width=2.0,
            height=1.0,
            plates=plates,
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        width=2.0,
                        height=1.0,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
            **kwargs,  # type: ignore[arg-type]
        )

    def test_job_fields_default_to_none(self) -> None:
        """Job-level clearances default to None (no job-level default)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.left_clearance is None
        assert job.top_clearance is None

    def test_negative_rejected(self) -> None:
        """Both job-level clearance fields enforce ge=0.0."""
        with pytest.raises(ValidationError):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                left_clearance=-0.1,
            )
        with pytest.raises(ValidationError):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                top_clearance=-0.1,
            )

    def test_job_value_cascades_to_plates_omitting_them(self) -> None:
        """Plates without explicit clearances inherit the job-level pair."""
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0)],
            left_clearance=1.0,
            top_clearance=2.0,
        )
        assert job.plates is not None
        assert math.isclose(job.plates[0].left_clearance, 1.0)
        assert math.isclose(job.plates[0].top_clearance, 2.0)

    def test_explicit_plate_value_wins(self) -> None:
        """An explicit plate clearance always beats the job-level value."""
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0, left_clearance=0.25)],
            left_clearance=1.0,
            top_clearance=2.0,
        )
        assert job.plates is not None
        assert math.isclose(job.plates[0].left_clearance, 0.25)
        assert math.isclose(job.plates[0].top_clearance, 2.0)

    def test_explicit_plate_zero_wins(self) -> None:
        """An explicit plate ``0.0`` is a value, not unset (job 1.0 refused)."""
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0, left_clearance=0.0)],
            left_clearance=1.0,
        )
        assert job.plates is not None
        assert math.isclose(job.plates[0].left_clearance, 0.0)

    def test_plate_null_inherits_job_value(self) -> None:
        """An explicit plate ``null`` clearance is unset semantics: inherit."""
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            left_clearance=1.5,
            plates=cast(
                List[Any], [{"id": "p1", "width": 24.0, "height": 16.0, "left_clearance": None}]
            ),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        width=2.0,
                        height=1.0,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
        )
        assert job.plates is not None
        assert math.isclose(job.plates[0].left_clearance, 1.5)
        assert math.isclose(job.plates[0].top_clearance, 0.0)

    def test_no_job_value_keeps_plate_default(self) -> None:
        """Without a job-level value, plates keep their own 0.0 default."""
        job = self._job([PlateSpec(id="p1", width=24.0, height=16.0)])
        assert job.plates is not None
        assert math.isclose(job.plates[0].left_clearance, 0.0)
        assert math.isclose(job.plates[0].top_clearance, 0.0)

    def test_input_plate_objects_not_mutated(self) -> None:
        """The cascade clones plates instead of mutating the caller's objects."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0)
        self._job([plate], left_clearance=1.0)
        assert math.isclose(plate.left_clearance, 0.0)

    def test_parse_yaml_cascades_job_level_clearance(self, tmp_path: Path) -> None:
        """A YAML job-level clearance reaches clearance-less plates."""
        spec_path = tmp_path / "spec.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: Cascade Job\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  left_clearance: 0.75\n"
            "  top_clearance: 0.5\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "    - id: p2\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      left_clearance: 0.1\n"
            "  labels:\n"
            "    - id: l1\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: Hi\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.plates is not None
        assert math.isclose(job.plates[0].left_clearance, 0.75)
        assert math.isclose(job.plates[0].top_clearance, 0.5)
        # p2 declares its own left clearance; the job value fills only top.
        assert math.isclose(job.plates[1].left_clearance, 0.1)
        assert math.isclose(job.plates[1].top_clearance, 0.5)


class TestMixinHierarchy:
    """Tests verifying the two-tier inheritance hierarchy."""

    def test_text_attributes_is_base(self) -> None:
        """TextAttributes should be a direct BaseModel subclass."""
        assert issubclass(TextAttributes, BaseModel)

    def test_label_attributes_inherits_text_attributes(self) -> None:
        """LabelAttributes should inherit from TextAttributes."""
        assert issubclass(LabelAttributes, TextAttributes)

    def test_text_line_inherits_text_attributes(self) -> None:
        """TextLine should inherit from TextAttributes only."""
        assert issubclass(TextLine, TextAttributes)
        assert not issubclass(TextLine, LabelAttributes)

    def test_label_spec_inherits_label_attributes(self) -> None:
        """LabelSpec should inherit from LabelAttributes."""
        assert issubclass(LabelSpec, LabelAttributes)

    def test_job_spec_inherits_label_attributes(self) -> None:
        """JobSpec should inherit from LabelAttributes."""
        assert issubclass(JobSpec, LabelAttributes)


class TestMaxHCompress:
    """Tests for the max_h_compress horizontal compression field."""

    def test_text_line_accepts_max_h_compress(self) -> None:
        """TextLine should expose max_h_compress via TextAttributes."""
        line = TextLine(text="HELLO", max_h_compress=0.5)
        assert math.isclose(line.max_h_compress, 0.5)

    def test_default_is_none(self) -> None:
        """max_h_compress defaults to None (inherit from parent)."""
        assert TextLine(text="X").max_h_compress is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).max_h_compress is None
        assert (
            JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).max_h_compress
            is None
        )

    def test_explicit_zero_is_accepted(self) -> None:
        """max_h_compress=0.0 (compression disabled) is a valid explicit value."""
        assert math.isclose(TextLine(text="X", max_h_compress=0.0).max_h_compress, 0.0)

    def test_above_one_rejected(self) -> None:
        """Values above 1.0 must be rejected by the le=1.0 constraint."""
        with pytest.raises(ValidationError):
            TextLine(text="X", max_h_compress=1.5)

    def test_negative_rejected(self) -> None:
        """Negative values must be rejected by the ge=0.0 constraint."""
        with pytest.raises(ValidationError):
            TextLine(text="X", max_h_compress=-0.1)

    def test_plate_accepts_max_h_compress(self) -> None:
        """PlateSpec should accept max_h_compress for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            max_h_compress=0.6,
        )
        assert math.isclose(plate.max_h_compress, 0.6)

    def test_plate_rejects_out_of_range(self) -> None:
        """PlateSpec must enforce the [0.0, 1.0] range too."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="plate_1",
                width=24.0,
                height=12.0,
                left_clearance=0.25,
                top_clearance=0.25,
                max_h_compress=1.2,
            )


class TestTextHAlignment:
    """Tests for the text_h_alignment horizontal alignment field."""

    def test_text_line_accepts_all_alignments(self) -> None:
        """TextLine should accept left/center/right via TextAttributes."""
        for value in ("left", "center", "right"):
            line = TextLine(text="HELLO", text_h_alignment=value)
            assert line.text_h_alignment is TextHAlignment(value)

    def test_accepts_enum_member_directly(self) -> None:
        """Enum members are accepted as well as raw strings."""
        line = TextLine(text="HELLO", text_h_alignment=TextHAlignment.RIGHT)
        assert line.text_h_alignment is TextHAlignment.RIGHT

    def test_default_is_none(self) -> None:
        """text_h_alignment defaults to None (inherit from parent)."""
        assert TextLine(text="X").text_h_alignment is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).text_h_alignment is None
        assert (
            JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).text_h_alignment
            is None
        )

    def test_invalid_value_rejected(self) -> None:
        """Values outside the enum must fail validation."""
        with pytest.raises(ValidationError):
            TextLine(text="X", text_h_alignment=cast(TextHAlignment, "justify"))

    def test_inherited_on_all_levels(self) -> None:
        """LabelSpec and JobSpec expose the field via the attribute mixins."""
        label = LabelSpec(
            id="lbl",
            width=2.0,
            height=1.0,
            text_h_alignment=cast(TextHAlignment, "left"),
            content=[TextLine(text="X")],
        )
        assert label.text_h_alignment is TextHAlignment.LEFT
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            text_h_alignment=cast(TextHAlignment, "right"),
            content=[TextLine(text="X")],
        )
        assert job.text_h_alignment is TextHAlignment.RIGHT

    def test_plate_accepts_text_h_alignment(self) -> None:
        """PlateSpec should accept text_h_alignment for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            text_h_alignment=cast(TextHAlignment, "left"),
        )
        assert plate.text_h_alignment is TextHAlignment.LEFT


class TestTextColor:
    """Tests for the text_color stroke-color layer field."""

    def test_text_line_accepts_all_full_names(self) -> None:
        """TextLine accepts every full color name via TextAttributes."""
        expected = {
            "cyan": TextColor.CYAN,
            "magenta": TextColor.MAGENTA,
            "yellow": TextColor.YELLOW,
            "black": TextColor.BLACK,
            "red": TextColor.RED,
            "green": TextColor.GREEN,
            "blue": TextColor.BLUE,
            "violet": TextColor.VIOLET,
            "orange": TextColor.ORANGE,
            "pink": TextColor.PINK,
            "teal": TextColor.TEAL,
        }
        for value, member in expected.items():
            line = TextLine(text="HELLO", text_color=value)
            assert line.text_color is member

    def test_abbreviations_resolve_to_members(self) -> None:
        """Single-letter abbreviations map to their full-name members."""
        expected = {
            "c": TextColor.CYAN,
            "m": TextColor.MAGENTA,
            "y": TextColor.YELLOW,
            "k": TextColor.BLACK,
            "r": TextColor.RED,
            "g": TextColor.GREEN,
            "b": TextColor.BLUE,
            "v": TextColor.VIOLET,
            "o": TextColor.ORANGE,
            "p": TextColor.PINK,
            "t": TextColor.TEAL,
        }
        for value, member in expected.items():
            assert TextLine(text="X", text_color=value).text_color is member

    def test_names_and_abbreviations_case_insensitive(self) -> None:
        """Full names and abbreviations accept any capitalization."""
        assert TextLine(text="X", text_color=cast(TextColor, "Cyan")).text_color is TextColor.CYAN
        assert (
            TextLine(text="X", text_color=cast(TextColor, "MAGENTA")).text_color
            is TextColor.MAGENTA
        )
        assert TextLine(text="X", text_color=cast(TextColor, "M")).text_color is TextColor.MAGENTA
        assert TextLine(text="X", text_color=cast(TextColor, "K")).text_color is TextColor.BLACK

    def test_accepts_enum_member_directly(self) -> None:
        """Enum members are accepted as well as raw strings."""
        line = TextLine(text="HELLO", text_color=TextColor.MAGENTA)
        assert line.text_color is TextColor.MAGENTA

    def test_direct_enum_non_string_rejected(self) -> None:
        """Direct enum construction with a non-string misses every member."""
        with pytest.raises(ValueError):
            TextColor(5)  # type: ignore[call-overload]

    def test_default_is_none(self) -> None:
        """text_color defaults to None (implicit 'none' at resolution)."""
        assert TextLine(text="X").text_color is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).text_color is None

    def test_label_level_accepted(self) -> None:
        """LabelSpec exposes the field via the attribute mixins."""
        label = LabelSpec(id="lbl", text_color=cast(TextColor, "m"), content=[TextLine(text="X")])
        assert label.text_color is TextColor.MAGENTA

    def test_invalid_value_rejected(self) -> None:
        """Values outside the enum must fail validation."""
        with pytest.raises(ValidationError):
            TextLine(text="X", text_color=cast(TextColor, "purple"))
        with pytest.raises(ValidationError):
            TextLine(text="X", text_color=cast(TextColor, "kk"))

    def test_explicit_none_rejected_on_line(self) -> None:
        """An explicit 'none' (or 'n') is rejected on a text line."""
        with pytest.raises(ValidationError):
            TextLine(text="X", text_color=cast(TextColor, "none"))
        with pytest.raises(ValidationError):
            TextLine(text="X", text_color=cast(TextColor, "n"))

    def test_explicit_none_rejected_on_label(self) -> None:
        """An explicit 'none' is rejected at the label level too."""
        with pytest.raises(ValidationError):
            LabelSpec(
                id="lbl",
                text_color=cast(TextColor, "none"),
                content=[TextLine(text="X")],
            )

    def test_job_level_rejected(self) -> None:
        """A job-level text_color is rejected unconditionally."""
        with pytest.raises(ValidationError):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                text_color=cast(TextColor, "red"),
                content=[TextLine(text="X")],
            )
        with pytest.raises(ValidationError):
            JobSpec(
                name="J",
                text_color=cast(TextColor, "k"),
                labels=cast(List[Any], [LabelSpec(id="lbl", content=[TextLine(text="X")])]),
            )

    def test_abbreviation_property(self) -> None:
        """The abbreviation property exposes the file-name tag."""
        assert TextColor.BLACK.abbreviation == "k"
        assert TextColor.MAGENTA.abbreviation == "m"
        assert TextColor.NONE.abbreviation == "n"

    def test_parse_yaml_accepts_color(self, tmp_path: Path) -> None:
        """A YAML spec with a label/line color parses and normalizes."""
        spec_path = tmp_path / "color_job.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: Color Test\n"
            "  labels:\n"
            "    - id: lbl\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      text_color: m\n"
            "      content:\n"
            "        - text: A\n"
            "        - text: B\n"
            "          text_color: K\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.labels is not None
        assert job.labels[0].text_color is TextColor.MAGENTA
        assert job.labels[0].content is not None
        assert job.labels[0].content[0].text_color is None
        assert job.labels[0].content[1].text_color is TextColor.BLACK

    def test_parse_yaml_rejects_explicit_none(self, tmp_path: Path) -> None:
        """A YAML spec explicitly setting 'none' fails validation."""
        spec_path = tmp_path / "bad_color_job.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: Bad Color\n"
            "  labels:\n"
            "    - id: lbl\n"
            "      content:\n"
            "        - text: A\n"
            "          text_color: none\n",
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            parse_yaml(spec_path)


class TestFontField:
    """Tests for the cascading ``font`` field (font_registry-backed)."""

    def test_default_is_none(self) -> None:
        """font defaults to None (the resolution layer applies the default)."""
        assert TextLine(text="X").font is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).font is None
        assert JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).font is None

    def test_plt_font_canonicalized(self) -> None:
        """A PLT-extracted font key canonicalizes case-insensitively."""
        assert TextLine(text="X", font="dino").font == "Dino"
        assert TextLine(text="X", font="DINO").font == "Dino"
        assert TextLine(text="X", font=" Jhanuni ").font == "Jhanuni"

    def test_ttf_basename_canonicalized(self) -> None:
        """A TTF basename (extension stripped) canonicalizes case-insensitively."""
        assert TextLine(text="X", font="reliefsinglelinecad-regular").font == (
            "ReliefSingleLineCAD-Regular"
        )

    def test_label_and_job_levels_accepted(self) -> None:
        """Label- and job-level font values canonicalize like line-level."""
        label = LabelSpec(id="lbl", font="dino", content=[TextLine(text="X")])
        assert label.font == "Dino"
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            font="dino",
            content=[TextLine(text="X")],
        )
        assert job.font == "Dino"

    def test_unknown_font_rejected_with_choices(self) -> None:
        """An unknown font name fails validation listing the valid names."""
        with pytest.raises(ValidationError) as excinfo:
            TextLine(text="X", font="Comic Sans")
        message = str(excinfo.value)
        assert "Unknown font" in message
        # The error lists every valid name so users can pick one.
        for name in ("Dino", "Jhanuni", "ReliefSingleLineCAD-Regular"):
            assert name in message

    def test_empty_font_rejected(self) -> None:
        """An empty/whitespace font name is rejected (never a valid font)."""
        with pytest.raises(ValidationError):
            TextLine(text="X", font="")
        with pytest.raises(ValidationError):
            TextLine(text="X", font="   ")

    def test_plate_parity_field_canonicalized(self) -> None:
        """PlateSpec accepts and canonicalizes font for schema parity."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0, font="dino")
        assert plate.font == "Dino"

    def test_plate_parity_field_rejects_unknown(self) -> None:
        """PlateSpec rejects unknown fonts exactly like the cascading field."""
        with pytest.raises(ValidationError):
            PlateSpec(id="p1", width=24.0, height=16.0, font="nope")

    def test_parse_yaml_accepts_font(self, tmp_path: Path) -> None:
        """A YAML spec with job/label/line fonts parses and canonicalizes."""
        spec_path = tmp_path / "font_job.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: Font Test\n"
            "  font: dino\n"
            "  labels:\n"
            "    - id: lbl\n"
            "      width: 2.0\n"
            "      height: 1.0\n"
            "      content:\n"
            "        - text: A\n"
            "        - text: B\n"
            "          font: JHANUNI\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec_path)
        assert job.font == "Dino"
        assert job.labels is not None
        assert job.labels[0].font is None
        assert job.labels[0].content is not None
        assert job.labels[0].content[0].font is None
        assert job.labels[0].content[1].font == "Jhanuni"

    def test_parse_yaml_rejects_unknown_font(self, tmp_path: Path) -> None:
        """A YAML spec with an unknown font fails validation."""
        spec_path = tmp_path / "bad_font_job.yaml"
        spec_path.write_text(
            "job:\n"
            "  name: Bad Font\n"
            "  labels:\n"
            "    - id: lbl\n"
            "      content:\n"
            "        - text: A\n"
            "          font: NotARealFont\n",
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            parse_yaml(spec_path)


class TestMinHoleMargin:
    """Tests for the min_hole_margin collision-avoidance floor field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose min_hole_margin."""
        assert math.isclose(TextLine(text="X", min_hole_margin=0.05).min_hole_margin, 0.05)
        label = LabelSpec(id="lbl", min_hole_margin=0.1, content=[TextLine(text="X")])
        assert math.isclose(label.min_hole_margin, 0.1)
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            min_hole_margin=0.2,
            content=[TextLine(text="X")],
        )
        assert math.isclose(job.min_hole_margin, 0.2)

    def test_default_is_none(self) -> None:
        """min_hole_margin defaults to None (no floor; inherit from parent)."""
        assert TextLine(text="X").min_hole_margin is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).min_hole_margin is None
        assert (
            JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).min_hole_margin
            is None
        )

    def test_explicit_zero_is_accepted(self) -> None:
        """min_hole_margin=0.0 (shrink to tangent) is a valid explicit value."""
        assert math.isclose(TextLine(text="X", min_hole_margin=0.0).min_hole_margin, 0.0)

    def test_negative_rejected(self) -> None:
        """Negative values must be rejected by the ge=0.0 constraint."""
        with pytest.raises(ValidationError):
            TextLine(text="X", min_hole_margin=-0.1)

    def test_plate_accepts_min_hole_margin(self) -> None:
        """PlateSpec should accept min_hole_margin for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            min_hole_margin=0.05,
        )
        assert math.isclose(plate.min_hole_margin, 0.05)

    def test_plate_rejects_negative(self) -> None:
        """PlateSpec must enforce the >= 0.0 range too."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="plate_1",
                width=24.0,
                height=12.0,
                left_clearance=0.25,
                top_clearance=0.25,
                min_hole_margin=-0.1,
            )


class TestHoleTextCollisionDistance:
    """Tests for the hole_text_collision_distance stroke-clearance field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose the field."""
        line = TextLine(text="X", hole_text_collision_distance=0.2)
        assert math.isclose(line.hole_text_collision_distance, 0.2)
        label = LabelSpec(
            id="lbl",
            hole_text_collision_distance=0.3,
            content=[TextLine(text="X")],
        )
        assert math.isclose(label.hole_text_collision_distance, 0.3)
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            hole_text_collision_distance=0.4,
            content=[TextLine(text="X")],
        )
        assert math.isclose(job.hole_text_collision_distance, 0.4)

    def test_default_is_none(self) -> None:
        """Schema default is None (inherit); resolution applies 0.15."""
        assert TextLine(text="X").hole_text_collision_distance is None
        label = LabelSpec(id="lbl", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert label.hole_text_collision_distance is None
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.hole_text_collision_distance is None

    def test_explicit_zero_is_accepted(self) -> None:
        """hole_text_collision_distance=0.0 (strokes may touch) is valid."""
        assert math.isclose(
            TextLine(text="X", hole_text_collision_distance=0.0).hole_text_collision_distance, 0.0
        )

    def test_negative_rejected(self) -> None:
        """Negative values must be rejected by the ge=0.0 constraint."""
        with pytest.raises(ValidationError):
            TextLine(text="X", hole_text_collision_distance=-0.1)

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            hole_text_collision_distance=0.2,
        )
        assert math.isclose(plate.hole_text_collision_distance, 0.2)

    def test_plate_rejects_negative(self) -> None:
        """PlateSpec must enforce the >= 0.0 range too."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="plate_1",
                width=24.0,
                height=12.0,
                left_clearance=0.25,
                top_clearance=0.25,
                hole_text_collision_distance=-0.1,
            )


class TestCutterSize:
    """Tests for the cutter_size explicit-cutter field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose cutter_size."""
        line = TextLine(text="X", cutter_size=0.03)
        assert math.isclose(line.cutter_size, 0.03)
        label = LabelSpec(id="lbl", cutter_size=0.045, content=[TextLine(text="X")])
        assert math.isclose(label.cutter_size, 0.045)
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            cutter_size=0.06,
            content=[TextLine(text="X")],
        )
        assert math.isclose(job.cutter_size, 0.06)

    def test_default_is_none(self) -> None:
        """cutter_size defaults to None (auto selection from text_height)."""
        assert TextLine(text="X").cutter_size is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).cutter_size is None
        assert (
            JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).cutter_size
            is None
        )

    def test_zero_rejected(self) -> None:
        """cutter_size=0.0 is invalid: a cutter must be strictly positive (gt=0.0)."""
        with pytest.raises(ValidationError):
            TextLine(text="X", cutter_size=0.0)

    def test_negative_rejected(self) -> None:
        """Negative values must be rejected by the gt=0.0 constraint."""
        with pytest.raises(ValidationError):
            TextLine(text="X", cutter_size=-0.1)

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            cutter_size=0.03,
        )
        assert math.isclose(plate.cutter_size, 0.03)

    def test_plate_rejects_non_positive(self) -> None:
        """PlateSpec must enforce the > 0.0 range too."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="plate_1",
                width=24.0,
                height=12.0,
                left_clearance=0.25,
                top_clearance=0.25,
                cutter_size=0.0,
            )


class TestCutterDownsize:
    """Tests for the cutter_downsize compression-reduction permission field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose cutter_downsize."""
        assert TextLine(text="X", cutter_downsize=False).cutter_downsize is False
        label = LabelSpec(id="lbl", cutter_downsize=False, content=[TextLine(text="X")])
        assert label.cutter_downsize is False
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            cutter_downsize=False,
            content=[TextLine(text="X")],
        )
        assert job.cutter_downsize is False
        # The opt-in direction works on every level too.
        assert TextLine(text="X", cutter_downsize=True).cutter_downsize is True

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the True fallback."""
        assert TextLine(text="X").cutter_downsize is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).cutter_downsize is None
        assert (
            JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).cutter_downsize
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            cutter_downsize=False,
        )
        assert plate.cutter_downsize is False


class TestMaxCutterDownsizes:
    """Tests for the max_cutter_downsizes step-budget field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose max_cutter_downsizes."""
        assert TextLine(text="X", max_cutter_downsizes=2).max_cutter_downsizes == 2
        label = LabelSpec(id="lbl", max_cutter_downsizes=2, content=[TextLine(text="X")])
        assert label.max_cutter_downsizes == 2
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            max_cutter_downsizes=3,
            content=[TextLine(text="X")],
        )
        assert job.max_cutter_downsizes == 3

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the 1 fallback."""
        assert TextLine(text="X").max_cutter_downsizes is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).max_cutter_downsizes is None
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).max_cutter_downsizes
            is None
        )

    def test_explicit_zero_is_accepted(self) -> None:
        """max_cutter_downsizes=0 (mechanism disabled) is a valid explicit value."""
        assert TextLine(text="X", max_cutter_downsizes=0).max_cutter_downsizes == 0

    def test_negative_rejected(self) -> None:
        """Negative budgets must be rejected by the ge=0 constraint."""
        with pytest.raises(ValidationError):
            TextLine(text="X", max_cutter_downsizes=-1)

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            max_cutter_downsizes=2,
        )
        assert plate.max_cutter_downsizes == 2

    def test_plate_rejects_negative(self) -> None:
        """PlateSpec must enforce the >= 0 range too."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="plate_1",
                width=24.0,
                height=12.0,
                left_clearance=0.25,
                top_clearance=0.25,
                max_cutter_downsizes=-1,
            )


class TestCutterDownsizeGlobal:
    """Tests for the cutter_downsize_global per-label sharing field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose cutter_downsize_global."""
        assert TextLine(text="X", cutter_downsize_global=False).cutter_downsize_global is False
        label = LabelSpec(id="lbl", cutter_downsize_global=False, content=[TextLine(text="X")])
        assert label.cutter_downsize_global is False
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            cutter_downsize_global=False,
            content=[TextLine(text="X")],
        )
        assert job.cutter_downsize_global is False
        # The opt-in direction works on every level too.
        assert TextLine(text="X", cutter_downsize_global=True).cutter_downsize_global is True

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the True fallback."""
        assert TextLine(text="X").cutter_downsize_global is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).cutter_downsize_global is None
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).cutter_downsize_global
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            cutter_downsize_global=False,
        )
        assert plate.cutter_downsize_global is False


class TestCutterDownsizeGlobalJobWide:
    """Tests for the cutter_downsize_global_job_wide sharing-scope field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose cutter_downsize_global_job_wide."""
        assert (
            TextLine(text="X", cutter_downsize_global_job_wide=True).cutter_downsize_global_job_wide
            is True
        )
        label = LabelSpec(
            id="lbl",
            cutter_downsize_global_job_wide=True,
            content=[TextLine(text="X")],
        )
        assert label.cutter_downsize_global_job_wide is True
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            cutter_downsize_global_job_wide=True,
            content=[TextLine(text="X")],
        )
        assert job.cutter_downsize_global_job_wide is True
        # The opt-out direction works on every level too.
        assert (
            TextLine(
                text="X", cutter_downsize_global_job_wide=False
            ).cutter_downsize_global_job_wide
            is False
        )

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the False fallback."""
        assert TextLine(text="X").cutter_downsize_global_job_wide is None
        assert (
            LabelSpec(id="lbl", content=[TextLine(text="X")]).cutter_downsize_global_job_wide
            is None
        )
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).cutter_downsize_global_job_wide
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            cutter_downsize_global_job_wide=True,
        )
        assert plate.cutter_downsize_global_job_wide is True


class TestHCompressGlobal:
    """Tests for the h_compress_global per-label sharing field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose h_compress_global."""
        assert TextLine(text="X", h_compress_global=True).h_compress_global is True
        label = LabelSpec(id="lbl", h_compress_global=True, content=[TextLine(text="X")])
        assert label.h_compress_global is True
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            h_compress_global=True,
            content=[TextLine(text="X")],
        )
        assert job.h_compress_global is True
        # The opt-out direction works on every level too.
        assert TextLine(text="X", h_compress_global=False).h_compress_global is False

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the False fallback."""
        assert TextLine(text="X").h_compress_global is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).h_compress_global is None
        assert (
            JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")]).h_compress_global
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            h_compress_global=True,
        )
        assert plate.h_compress_global is True


class TestSmallCapsScaleField:
    """Tests for the sc_scale text-tier small-caps field."""

    def test_present_on_every_tier(self) -> None:
        """sc_scale cascades line -> label -> job and has plate parity."""
        assert "sc_scale" in TextAttributes.model_fields
        assert "sc_scale" in TextLine.model_fields
        assert "sc_scale" in LabelAttributes.model_fields
        assert "sc_scale" in LabelSpec.model_fields
        assert "sc_scale" in JobSpec.model_fields
        assert "sc_scale" in PlateSpec.model_fields

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the 0.7 fallback."""
        assert TextLine(text="X").sc_scale is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).sc_scale is None

    def test_bounds_enforced(self) -> None:
        """The scale is bounded to [0.2, 1.0] on every tier."""
        with pytest.raises(ValueError):
            TextLine(text="X", sc_scale=0.19)
        with pytest.raises(ValueError):
            TextLine(text="X", sc_scale=1.01)
        with pytest.raises(ValueError):
            LabelSpec(id="lbl", content=[TextLine(text="X")], sc_scale=0.0)
        with pytest.raises(ValueError):
            PlateSpec(id="p", width=24.0, height=12.0, sc_scale=1.5)

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec accepts the field for schema parity."""
        plate = PlateSpec(id="plate_1", width=24.0, height=12.0, sc_scale=0.5)
        assert plate.sc_scale == 0.5

    def test_font_accepts_small_caps_variant(self) -> None:
        """A ``"<base> SC"`` font name canonicalizes like any other name."""
        line = TextLine(text="X", font="dino sc")
        assert line.font == "Dino SC"


class TestUseBaselineSpacing:
    """Tests for the use_baseline_spacing label-tier stacking field."""

    def test_inherited_on_label_and_job_tiers_only(self) -> None:
        """use_baseline_spacing lives on LabelAttributes, never on TextLine."""
        assert "use_baseline_spacing" in LabelAttributes.model_fields
        assert "use_baseline_spacing" in JobSpec.model_fields
        assert "use_baseline_spacing" in PlateSpec.model_fields
        assert "use_baseline_spacing" not in TextLine.model_fields
        assert "use_baseline_spacing" not in TextAttributes.model_fields

    def test_label_and_job_accept_booleans(self) -> None:
        """Both directions validate on the tiers that carry the field."""
        label = LabelSpec(id="lbl", content=[TextLine(text="X")], use_baseline_spacing=False)
        assert label.use_baseline_spacing is False
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            use_baseline_spacing=False,
            content=[TextLine(text="X")],
        )
        assert job.use_baseline_spacing is False

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the True fallback."""
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).use_baseline_spacing is None
        assert (
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
            ).use_baseline_spacing
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(id="plate_1", width=24.0, height=12.0, use_baseline_spacing=False)
        assert plate.use_baseline_spacing is False


class TestAutoLineSpacingInterlineRatioField:
    """Tests for the auto_line_spacing_interline_to_top_bottom_ratio cascading field."""

    def test_inherited_on_label_and_job_tiers_only(self) -> None:
        """The ratio lives on LabelAttributes, never on TextLine/TextAttributes."""
        field = "auto_line_spacing_interline_to_top_bottom_ratio"
        assert field in LabelAttributes.model_fields
        assert field in LabelSpec.model_fields
        assert field in JobSpec.model_fields
        assert field in PlateSpec.model_fields
        assert field not in TextLine.model_fields
        assert field not in TextAttributes.model_fields

    def test_label_job_and_plate_accept_values(self) -> None:
        """Label, job and plate tiers all accept the ratio (plate = parity)."""
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            auto_line_spacing_interline_to_top_bottom_ratio=0.5,
        )
        assert label.auto_line_spacing_interline_to_top_bottom_ratio == 0.5
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            auto_line_spacing_interline_to_top_bottom_ratio=1.5,
            content=[TextLine(text="X")],
        )
        assert job.auto_line_spacing_interline_to_top_bottom_ratio == 1.5
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            auto_line_spacing_interline_to_top_bottom_ratio=2.0,
        )
        assert plate.auto_line_spacing_interline_to_top_bottom_ratio == 2.0

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the 1.0 fallback."""
        assert (
            LabelSpec(
                id="lbl", content=[TextLine(text="X")]
            ).auto_line_spacing_interline_to_top_bottom_ratio
            is None
        )
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).auto_line_spacing_interline_to_top_bottom_ratio
            is None
        )

    def test_ratio_must_be_positive(self) -> None:
        """A zero or negative ratio is rejected on every tier that carries it."""
        with pytest.raises(ValidationError):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                auto_line_spacing_interline_to_top_bottom_ratio=0.0,
            )
        with pytest.raises(ValidationError):
            PlateSpec(
                id="plate_1",
                width=24.0,
                height=12.0,
                auto_line_spacing_interline_to_top_bottom_ratio=-1.0,
            )

    def test_ratio_accepts_math_expression(self) -> None:
        """The numeric field accepts a math expression like every other number."""
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            auto_line_spacing_interline_to_top_bottom_ratio="3/2",
        )
        assert label.auto_line_spacing_interline_to_top_bottom_ratio == 1.5


class TestHoleAdjustForCutterField:
    """Tests for the hole_adjust_for_cutter label-tier field."""

    def test_inherited_on_label_and_job_tiers_only(self) -> None:
        """hole_adjust_for_cutter lives on LabelAttributes, never on TextLine."""
        assert "hole_adjust_for_cutter" in LabelAttributes.model_fields
        assert "hole_adjust_for_cutter" in JobSpec.model_fields
        assert "hole_adjust_for_cutter" in PlateSpec.model_fields
        assert "hole_adjust_for_cutter" not in TextLine.model_fields
        assert "hole_adjust_for_cutter" not in TextAttributes.model_fields

    def test_label_and_job_accept_booleans(self) -> None:
        """Both directions validate on the tiers that carry the field."""
        label = LabelSpec(id="lbl", content=[TextLine(text="X")], hole_adjust_for_cutter=False)
        assert label.hole_adjust_for_cutter is False
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            hole_adjust_for_cutter=False,
            content=[TextLine(text="X")],
        )
        assert job.hole_adjust_for_cutter is False

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the True fallback."""
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).hole_adjust_for_cutter is None
        assert (
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
            ).hole_adjust_for_cutter
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(id="plate_1", width=24.0, height=12.0, hole_adjust_for_cutter=False)
        assert plate.hole_adjust_for_cutter is False


class TestAlignMarginAdjustGlobalField:
    """Tests for the align_margin_adjust_global label-tier field."""

    def test_inherited_on_label_and_job_tiers_only(self) -> None:
        """align_margin_adjust_global lives on LabelAttributes, never on TextLine."""
        assert "align_margin_adjust_global" in LabelAttributes.model_fields
        assert "align_margin_adjust_global" in JobSpec.model_fields
        assert "align_margin_adjust_global" in PlateSpec.model_fields
        assert "align_margin_adjust_global" not in TextLine.model_fields
        assert "align_margin_adjust_global" not in TextAttributes.model_fields

    def test_label_and_job_accept_booleans(self) -> None:
        """Both directions validate on the tiers that carry the field."""
        label = LabelSpec(id="lbl", content=[TextLine(text="X")], align_margin_adjust_global=True)
        assert label.align_margin_adjust_global is True
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            align_margin_adjust_global=True,
            content=[TextLine(text="X")],
        )
        assert job.align_margin_adjust_global is True

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the False fallback."""
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).align_margin_adjust_global is None
        assert (
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
            ).align_margin_adjust_global
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(id="plate_1", width=24.0, height=12.0, align_margin_adjust_global=True)
        assert plate.align_margin_adjust_global is True


class TestAutoDescendingCharacterAdjustment:
    """Tests for the label-tier descending-character relief fields.

    The relief compares a line's glyphs against the *following* line's, so all
    four fields live on ``LabelAttributes`` (inherited by ``LabelSpec`` /
    ``JobSpec``) and are deliberately absent from ``TextLine`` /
    ``TextAttributes``.
    """

    _FIELDS = (
        "auto_descending_character_adjustment",
        "descending_character_v_scale",
        "descending_character_raise",
        "descending_character_clearance",
        "descending_character_reciprocal_scale",
    )

    @pytest.mark.parametrize("field", _FIELDS)
    def test_inherited_on_label_and_job_tiers_only(self, field: str) -> None:
        """The relief fields live on LabelAttributes, never on TextLine."""
        assert field in LabelAttributes.model_fields
        assert field in JobSpec.model_fields
        assert field in PlateSpec.model_fields
        assert field not in TextLine.model_fields
        assert field not in TextAttributes.model_fields

    @pytest.mark.parametrize("field", _FIELDS)
    def test_default_is_none(self, field: str) -> None:
        """Schema default is None (unset); resolution applies the fallback."""
        assert getattr(LabelSpec(id="lbl", content=[TextLine(text="X")]), field) is None

    def test_label_and_job_accept_the_values(self) -> None:
        """Every field validates on the tiers that carry it."""
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            auto_descending_character_adjustment=False,
            descending_character_v_scale=0.3,
            descending_character_raise=0.0,
            descending_character_clearance=0.05,
            descending_character_reciprocal_scale=0.4,
        )
        assert label.auto_descending_character_adjustment is False
        assert label.descending_character_v_scale == pytest.approx(0.3)
        assert label.descending_character_raise == 0.0
        assert label.descending_character_clearance == pytest.approx(0.05)
        assert label.descending_character_reciprocal_scale == pytest.approx(0.4)

        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            auto_descending_character_adjustment=False,
            descending_character_v_scale=0.8,
            descending_character_raise=1.0,
            descending_character_clearance=0.0,
            descending_character_reciprocal_scale=1.0,
            content=[TextLine(text="X")],
        )
        assert job.auto_descending_character_adjustment is False
        assert job.descending_character_v_scale == pytest.approx(0.8)
        assert job.descending_character_raise == pytest.approx(1.0)
        assert job.descending_character_clearance == 0.0
        assert job.descending_character_reciprocal_scale == 1.0

    def test_v_scale_bounds_are_enforced(self) -> None:
        """descending_character_v_scale is bound to [0.2, 1.0]."""
        with pytest.raises(ValidationError, match="descending_character_v_scale"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_v_scale=0.1,
            )
        with pytest.raises(ValidationError, match="descending_character_v_scale"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_v_scale=1.1,
            )

    def test_raise_bounds_are_enforced(self) -> None:
        """descending_character_raise is bound to [0.0, 1.0]."""
        with pytest.raises(ValidationError, match="descending_character_raise"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_raise=-0.1,
            )
        with pytest.raises(ValidationError, match="descending_character_raise"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_raise=1.5,
            )

    def test_clearance_must_be_non_negative(self) -> None:
        """descending_character_clearance is ge=0.0 (an explicit 0.0 is legal)."""
        with pytest.raises(ValidationError, match="descending_character_clearance"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_clearance=-0.01,
            )
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            descending_character_clearance=0.0,
        )
        assert label.descending_character_clearance == 0.0

    def test_reciprocal_scale_bounds_are_enforced(self) -> None:
        """descending_character_reciprocal_scale is bound to [0.2, 1.0]."""
        with pytest.raises(ValidationError, match="descending_character_reciprocal_scale"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_reciprocal_scale=0.1,
            )
        with pytest.raises(ValidationError, match="descending_character_reciprocal_scale"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                descending_character_reciprocal_scale=1.1,
            )
        # 1.0 is the opt-out (reciprocal downscaling forbidden) and is legal.
        label = LabelSpec(
            id="lbl",
            content=[TextLine(text="X")],
            descending_character_reciprocal_scale=1.0,
        )
        assert label.descending_character_reciprocal_scale == 1.0

    @pytest.mark.parametrize(
        "field,value",
        [
            ("auto_descending_character_adjustment", False),
            ("descending_character_v_scale", 0.4),
            ("descending_character_raise", 0.25),
            ("descending_character_clearance", 0.03),
            ("descending_character_reciprocal_scale", 0.6),
        ],
    )
    def test_plate_accepts_field_for_parity(self, field: str, value: object) -> None:
        """PlateSpec should accept the fields for schema parity."""
        plate = PlateSpec(id="plate_1", width=24.0, height=12.0, **{field: value})
        assert getattr(plate, field) == value


class TestJobLevelReplacementFile:
    """Job-level ``replacement_text_file`` (labels section optional)."""

    @staticmethod
    def _job(**kwargs: object) -> JobSpec:
        """Build a job-level replacement job with the given overrides."""
        base: dict[str, object] = {
            "name": "Job Repl",
            "width": 3.0,
            "height": 1.0,
            "text_height": 0.75,
            "replacement_text_file": "data.txt",
        }
        base.update(kwargs)
        return JobSpec(**base)  # type: ignore[arg-type]

    def test_job_level_file_without_labels_is_valid(self) -> None:
        """A job-level file with job dimensions needs no ``labels``."""
        job = self._job()
        assert job.labels is None
        assert job.replacement_text_file == "data.txt"

    def test_labels_section_rejected(self) -> None:
        """A job-level file is mutually exclusive with a ``labels`` list."""
        with pytest.raises(ValidationError, match="cannot define more than one"):
            self._job(labels=cast(List[Any], [LabelSpec(id="l1", content=[TextLine(text="X")])]))

    def test_count_rejected(self) -> None:
        """Explicit ``count`` conflicts with the file's line count."""
        with pytest.raises(ValidationError, match="count.*cannot be combined"):
            self._job(count=5)

    def test_missing_width_rejected(self) -> None:
        """Job-level ``width`` is required to synthesize labels."""
        with pytest.raises(ValidationError, match="job-level width must be defined"):
            self._job(width=None)

    def test_missing_height_and_text_height_listed(self) -> None:
        """All missing required attributes are named in the error."""
        with pytest.raises(ValidationError) as exc_info:
            self._job(height=None, text_height=None)
        message = str(exc_info.value)
        assert "height, text_height must be defined" in message

    def test_content_is_attribute_template_not_conflict(self) -> None:
        """Root-level ``content`` alongside a job file is a template, not a
        second label source."""
        job = self._job(content=cast(List[Any], [TextLine(text="PLACEHOLDER", text_height=0.5)]))
        assert job.content is not None
        assert len(job.content) == 1

    def test_delimiter_requires_file(self) -> None:
        """A job-level delimiter with no file at any tier is rejected."""
        with pytest.raises(ValidationError, match="requires 'replacement_text_file'"):
            JobSpec(
                name="J",
                width=3.0,
                height=1.0,
                text_height=0.5,
                content=[TextLine(text="X")],
                replacement_text_delimiter=",",
            )

    def test_delimiter_cascades_to_label_file(self) -> None:
        """A job delimiter is legal with only a label-level file, and cascades."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.5,
            replacement_text_delimiter=",",
            labels=cast(List[Any], [LabelSpec(id="l", replacement_text_file="data.txt")]),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_delimiter == ","

    def test_comment_string_requires_file(self) -> None:
        """A job comment marker with no file at any tier is rejected."""
        with pytest.raises(ValidationError, match="replacement_text_file_comment_string"):
            JobSpec(
                name="J",
                width=3.0,
                height=1.0,
                text_height=0.5,
                content=[TextLine(text="X")],
                replacement_text_file_comment_string="//",
            )

    def test_comment_string_cascades_to_label_file(self) -> None:
        """A job comment marker cascades onto a label-level file."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.5,
            replacement_text_file_comment_string="//",
            labels=cast(List[Any], [LabelSpec(id="l", replacement_text_file="data.txt")]),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_file_comment_string == "//"

    def test_comment_string_cascades_to_plate_file(self) -> None:
        """A job comment marker cascades job -> plate -> synthesized label."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.5,
            replacement_text_file_comment_string=";;",
            plates=cast(
                List[Any],
                [PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_file="d.txt")],
            ),
        )
        assert job.plates is not None
        assert job.plates[0].replacement_text_file_comment_string == ";;"

    def test_empty_comment_string_disables_comments(self) -> None:
        """An explicit ``""`` is a declaration (comments off), not inherit."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.5,
            replacement_text_file_comment_string="",
            labels=cast(List[Any], [LabelSpec(id="l", replacement_text_file="data.txt")]),
        )
        assert job.replacement_text_file_comment_string == ""
        assert job.labels is not None
        # "" is a declaration (comments disabled), so it cascades like any
        # other value -- the label never falls back to the code default.
        assert job.labels[0].replacement_text_file_comment_string == ""

    @pytest.mark.parametrize("comment", ["#", "# ", "## ", "//", "--", ";"])
    def test_valid_comment_strings_accepted(self, comment: str) -> None:
        """Multi-character and single-character markers are all legal."""
        job = self._job(replacement_text_file_comment_string=comment)
        assert job.replacement_text_file_comment_string == comment

    @pytest.mark.parametrize("comment", ["a\nb", "a\rb", "\n", "\r"])
    def test_comment_string_with_newline_rejected(self, comment: str) -> None:
        """A marker can never occur inside one file line, so newlines fail."""
        with pytest.raises(ValidationError, match="newline"):
            self._job(replacement_text_file_comment_string=comment)

    def test_invalid_delimiter_rejected(self) -> None:
        """The shared single-special-char delimiter rule applies."""
        with pytest.raises(ValidationError):
            self._job(replacement_text_delimiter="ab")

    def test_valid_delimiter_accepted(self) -> None:
        """A valid delimiter is stored verbatim."""
        job = self._job(replacement_text_delimiter=",")
        assert job.replacement_text_delimiter == ","

    def test_parse_yaml_end_to_end(self, tmp_path: Path) -> None:
        """A YAML job with only a job-level file parses successfully."""
        spec = tmp_path / "job.yaml"
        spec.write_text(
            "job:\n"
            "  name: J\n"
            "  width: 3.0\n"
            "  height: 1.0\n"
            "  text_height: 0.75\n"
            "  replacement_text_file: data.txt\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec)
        assert job.replacement_text_file == "data.txt"
        assert job.labels is None


class TestPlateLevelReplacementFile:
    """Plate-level ``replacement_text_file`` (labels pinned to the plate)."""

    @staticmethod
    def _job(plates: list[PlateSpec], **kwargs: object) -> JobSpec:
        """Build a job with the given plates and job-level overrides."""
        base: dict[str, object] = {
            "name": "Plate Repl",
            "width": 3.0,
            "height": 1.0,
            "text_height": 0.75,
            "content": [TextLine(text="X")],
            "plates": plates,
        }
        base.update(kwargs)
        return JobSpec(**base)  # type: ignore[arg-type]

    def test_plate_file_accepted(self) -> None:
        """A plate may declare a replacement file."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_file="d.txt")
        assert plate.replacement_text_file == "d.txt"
        assert plate.replacement_text_delimiter is None

    def test_plate_delimiter_without_any_file_rejected(self) -> None:
        """A plate delimiter needs a plate file or a pinned label's file."""
        with pytest.raises(ValidationError, match="plate 'p1': 'replacement_text_delimiter'"):
            self._job([PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_delimiter=",")])

    def test_plate_delimiter_legal_with_pinned_label_file(self) -> None:
        """A plate delimiter cascades onto a label pinned to that plate."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.75,
            plates=cast(
                List[Any],
                [PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_delimiter=",")],
            ),
            labels=cast(
                List[Any], [LabelSpec(id="l", plate_id="p1", replacement_text_file="d.txt")]
            ),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_delimiter == ","

    def test_plate_comment_string_legal_with_pinned_label_file(self) -> None:
        """A plate comment marker cascades onto a label pinned to that plate."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.75,
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p1", width=24.0, height=16.0, replacement_text_file_comment_string="//"
                    )
                ],
            ),
            labels=cast(
                List[Any], [LabelSpec(id="l", plate_id="p1", replacement_text_file="d.txt")]
            ),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_file_comment_string == "//"

    def test_plate_comment_string_without_any_file_rejected(self) -> None:
        """A plate comment marker needs a plate file or a pinned label's file."""
        with pytest.raises(
            ValidationError, match="plate 'p1': 'replacement_text_file_comment_string'"
        ):
            self._job(
                [
                    PlateSpec(
                        id="p1", width=24.0, height=16.0, replacement_text_file_comment_string="//"
                    )
                ]
            )

    def test_plate_value_wins_over_job_value(self) -> None:
        """A plate-declared delimiter beats the job-level cascade."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.75,
            replacement_text_delimiter="|",
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p1",
                        width=24.0,
                        height=16.0,
                        replacement_text_file="d.txt",
                        replacement_text_delimiter=",",
                    ),
                    PlateSpec(id="p2", width=24.0, height=16.0, replacement_text_file="e.txt"),
                ],
            ),
        )
        # The plate declaring its own delimiter keeps it; the other inherits.
        assert job.plates is not None
        assert job.plates[0].replacement_text_delimiter == ","
        assert job.plates[1].replacement_text_delimiter == "|"

    def test_pinned_plate_wins_over_job_for_label(self) -> None:
        """Label cascade is plate -> job: the pinned plate's value wins."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.75,
            replacement_text_delimiter="|",
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p1",
                        width=24.0,
                        height=16.0,
                        replacement_text_file="d.txt",
                        replacement_text_delimiter=",",
                    )
                ],
            ),
            labels=cast(
                List[Any], [LabelSpec(id="l", plate_id="p1", replacement_text_file="e.txt")]
            ),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_delimiter == ","

    def test_label_value_wins_over_plate_and_job(self) -> None:
        """A label-declared delimiter is never overwritten by the cascade."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.75,
            replacement_text_delimiter="|",
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p1",
                        width=24.0,
                        height=16.0,
                        replacement_text_file="d.txt",
                        replacement_text_delimiter=",",
                    )
                ],
            ),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l",
                        plate_id="p1",
                        replacement_text_file="e.txt",
                        replacement_text_delimiter="$",
                    )
                ],
            ),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_delimiter == "$"

    def test_static_labels_never_receive_the_cascade(self) -> None:
        """Only file-bearing labels cascade (the label-tier rule needs a file)."""
        job = JobSpec(
            name="J",
            width=3.0,
            height=1.0,
            text_height=0.75,
            replacement_text_delimiter="|",
            labels=cast(
                List[Any],
                [
                    LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")]),
                    LabelSpec(id="r", width=2.0, height=1.0, replacement_text_file="e.txt"),
                ],
            ),
        )
        assert job.labels is not None
        assert job.labels[0].replacement_text_delimiter is None
        assert job.labels[1].replacement_text_delimiter == "|"

    def test_invalid_delimiter_rejected(self) -> None:
        """The shared delimiter rule applies at plate level too."""
        with pytest.raises(ValidationError):
            PlateSpec(
                id="p1",
                width=24.0,
                height=16.0,
                replacement_text_file="d.txt",
                replacement_text_delimiter="a",
            )

    def test_missing_job_dimensions_rejected(self) -> None:
        """Plate files synthesize labels from job-level attributes."""
        with pytest.raises(ValidationError, match="plate-level 'replacement_text_file'"):
            self._job(
                [PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_file="d.txt")],
                width=None,
            )

    def test_job_level_and_plate_files_conflict(self) -> None:
        """Job- and plate-level files cannot be combined."""
        with pytest.raises(ValidationError, match="cannot be combined with"):
            JobSpec(
                name="Both",
                width=3.0,
                height=1.0,
                text_height=0.75,
                replacement_text_file="job.txt",
                plates=cast(
                    List[Any],
                    [PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_file="d.txt")],
                ),
            )

    def test_plate_file_with_job_dimensions_valid(self) -> None:
        """With job dimensions present, plate files validate cleanly."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0, replacement_text_file="d.txt")
        job = self._job([plate])
        assert job.plates is not None
        assert job.plates[0].replacement_text_file == "d.txt"


class TestLabelPlateIdReference:
    """``LabelSpec.plate_id`` must reference a declared plate."""

    def test_valid_reference_accepted(self) -> None:
        """A label pinned to a declared plate parses."""
        job = JobSpec(
            name="J",
            plates=cast(List[Any], [PlateSpec(id="p1", width=24.0, height=16.0)]),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        width=2.0,
                        height=1.0,
                        content=[TextLine(text="X")],
                        plate_id="p1",
                    )
                ],
            ),
        )
        assert job.labels is not None
        assert job.labels[0].plate_id == "p1"

    def test_unknown_reference_rejected(self) -> None:
        """Pinning to an undeclared plate fails validation."""
        with pytest.raises(ValidationError, match="does not reference a declared plate"):
            JobSpec(
                name="J",
                plates=cast(List[Any], [PlateSpec(id="p1", width=24.0, height=16.0)]),
                labels=cast(
                    List[Any],
                    [
                        LabelSpec(
                            id="l1",
                            width=2.0,
                            height=1.0,
                            content=[TextLine(text="X")],
                            plate_id="nope",
                        )
                    ],
                ),
            )

    def test_reference_without_plates_rejected(self) -> None:
        """Pinning is impossible when no plates are declared."""
        with pytest.raises(ValidationError, match="does not reference a declared plate"):
            JobSpec(
                name="J",
                labels=cast(
                    List[Any],
                    [
                        LabelSpec(
                            id="l1",
                            width=2.0,
                            height=1.0,
                            content=[TextLine(text="X")],
                            plate_id="p1",
                        )
                    ],
                ),
            )


class TestMaterialField:
    """The cascading ``material`` field (job -> plate -> label)."""

    @staticmethod
    def _job(plates: list[PlateSpec], **kwargs: object) -> JobSpec:
        """Build a minimal job with the given plates and job-level overrides."""
        return JobSpec(
            name="Material Job",
            width=2.0,
            height=1.0,
            plates=plates,
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        width=2.0,
                        height=1.0,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
            **kwargs,  # type: ignore[arg-type]
        )

    def test_defaults_to_none_everywhere(self) -> None:
        """Job, label and plate all default material to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.material is None
        assert (
            LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")]).material is None
        )
        assert PlateSpec(id="p", width=24.0, height=16.0).material is None

    def test_inherited_on_label_and_job_tiers_only(self) -> None:
        """material lives on LabelAttributes (label + job), never on TextLine."""
        assert "material" in LabelAttributes.model_fields
        assert "material" in JobSpec.model_fields
        assert "material" in PlateSpec.model_fields
        assert "material" not in TextLine.model_fields
        assert "material" not in TextAttributes.model_fields

    def test_free_form_strings_accepted(self) -> None:
        """Any non-empty string is a valid material (no vocabulary)."""
        for value in ("wk", "wk(uv)", "3-layer black", "ALUMINUM 0.060"):
            label = LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                material=value,
            )
            assert label.material == value

    def test_whitespace_trimmed(self) -> None:
        """Surrounding whitespace is trimmed at validation."""
        label = LabelSpec(
            id="l",
            width=2.0,
            height=1.0,
            content=[TextLine(text="X")],
            material="  wk  ",
        )
        assert label.material == "wk"

    def test_blank_material_rejected(self) -> None:
        """Empty / whitespace-only material is a validation error."""
        for value in ("", "   ", "\t"):
            with pytest.raises(ValidationError, match="whitespace-only"):
                LabelSpec(
                    id="l",
                    width=2.0,
                    height=1.0,
                    content=[TextLine(text="X")],
                    material=value,
                )
            with pytest.raises(ValidationError, match="whitespace-only"):
                PlateSpec(id="p", width=24.0, height=16.0, material=value)

    def test_job_value_cascades_to_plates_omitting_it(self) -> None:
        """Plates without an explicit material inherit the job-level value."""
        job = self._job([PlateSpec(id="p1", width=24.0, height=16.0)], material="wk")
        assert job.plates is not None
        assert job.plates[0].material == "wk"

    def test_explicit_plate_material_wins(self) -> None:
        """An explicit plate material always beats the job-level value."""
        job = self._job(
            [
                PlateSpec(id="p1", width=24.0, height=16.0, material="wk(uv)"),
                PlateSpec(id="p2", width=24.0, height=16.0),
            ],
            material="wk",
        )
        assert job.plates is not None
        assert job.plates[0].material == "wk(uv)"
        assert job.plates[1].material == "wk"

    def test_plate_null_material_inherits_job_value(self) -> None:
        """An explicit plate ``null`` material is unset semantics: inherit."""
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            material="wk",
            plates=cast(List[Any], [{"id": "p1", "width": 24.0, "height": 16.0, "material": None}]),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        width=2.0,
                        height=1.0,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
        )
        assert job.plates is not None
        assert job.plates[0].material == "wk"

    def test_no_job_material_keeps_plate_unset(self) -> None:
        """Without a job-level material, plates stay material-agnostic."""
        job = self._job([PlateSpec(id="p1", width=24.0, height=16.0)])
        assert job.plates is not None
        assert job.plates[0].material is None

    def test_input_plates_are_not_mutated(self) -> None:
        """The job -> plate cascade copies plates instead of mutating input."""
        plate = PlateSpec(id="p1", width=24.0, height=16.0)
        self._job([plate], material="wk")
        assert plate.material is None

    def test_parse_yaml_materials(self, tmp_path: Path) -> None:
        """Job- and label-level materials survive a YAML round trip."""
        spec = tmp_path / "job.yaml"
        spec.write_text(
            """
job:
  name: Materials
  width: 3.0
  height: 1.0
  material: wk
  plates:
    - id: p1
      width: 24.0
      height: 16.0
    - id: p2
      width: 24.0
      height: 16.0
      material: wk(uv)
  labels:
    - id: plain
      content:
        - text: A
    - id: uv
      material: wk(uv)
      content:
        - text: B
""",
            encoding="utf-8",
        )
        job = parse_yaml(spec)
        assert job.material == "wk"
        assert job.plates is not None
        assert [p.material for p in job.plates] == ["wk", "wk(uv)"]
        assert job.labels is not None
        assert job.labels[0].material is None
        assert job.labels[1].material == "wk(uv)"


class TestMaterialHelpers:
    """Unit tests for the shared material normalization helpers."""

    def test_normalize_material(self) -> None:
        """normalize_material trims and passes None through."""
        assert normalize_material(None) is None
        assert normalize_material(" wk(uv) ") == "wk(uv)"

    def test_normalize_material_rejects_blank(self) -> None:
        """Blank values raise (they would create anonymous groups)."""
        with pytest.raises(ValueError, match="whitespace-only"):
            normalize_material("   ")

    def test_material_key_is_case_insensitive(self) -> None:
        """Grouping keys trim and case-fold; None maps to None."""
        assert material_key(" WK(UV) ") == material_key("wk(uv)")
        assert material_key(None) is None
        assert material_key("wk") != material_key("wk(uv)")


class TestOptimizeLineContent:
    """Tests for the optimize_line_content word-reflow field."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose optimize_line_content."""
        assert TextLine(text="X", optimize_line_content=True).optimize_line_content is True
        label = LabelSpec(id="lbl", optimize_line_content=True, content=[TextLine(text="X")])
        assert label.optimize_line_content is True
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            optimize_line_content=True,
            content=[TextLine(text="X")],
        )
        assert job.optimize_line_content is True
        # The opt-out direction works on every level too.
        assert TextLine(text="X", optimize_line_content=False).optimize_line_content is False

    def test_default_is_none(self) -> None:
        """Schema default is None (unset); resolution applies the False fallback."""
        assert TextLine(text="X").optimize_line_content is None
        assert LabelSpec(id="lbl", content=[TextLine(text="X")]).optimize_line_content is None
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).optimize_line_content
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            left_clearance=0.25,
            top_clearance=0.25,
            optimize_line_content=True,
        )
        assert plate.optimize_line_content is True


class TestOptimizeLineContentMaxLines:
    """Tests for the optimize_line_content_max_lines reflow line cap."""

    def test_inherited_on_all_levels(self) -> None:
        """TextLine, LabelSpec and JobSpec expose optimize_line_content_max_lines."""
        line = TextLine(text="X", optimize_line_content_max_lines=3)
        assert line.optimize_line_content_max_lines == 3
        label = LabelSpec(
            id="lbl",
            optimize_line_content_max_lines=3,
            content=[TextLine(text="X")],
        )
        assert label.optimize_line_content_max_lines == 3
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            optimize_line_content_max_lines=3,
            content=[TextLine(text="X")],
        )
        assert job.optimize_line_content_max_lines == 3

    def test_default_is_none(self) -> None:
        """Schema default is None (unset = no growth); no fallback value."""
        assert TextLine(text="X").optimize_line_content_max_lines is None
        assert (
            LabelSpec(id="lbl", content=[TextLine(text="X")]).optimize_line_content_max_lines
            is None
        )
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).optimize_line_content_max_lines
            is None
        )

    def test_plate_accepts_field_for_parity(self) -> None:
        """PlateSpec should accept the field for schema parity."""
        plate = PlateSpec(
            id="plate_1",
            width=24.0,
            height=12.0,
            optimize_line_content=True,
            optimize_line_content_max_lines=4,
        )
        assert plate.optimize_line_content_max_lines == 4

    def test_zero_is_rejected(self) -> None:
        """ge=1: a zero cap is a validation error, not a cascade value."""
        with pytest.raises(ValidationError):
            TextLine(text="X", optimize_line_content_max_lines=0)
        with pytest.raises(ValidationError):
            PlateSpec(id="p", width=24.0, height=12.0, optimize_line_content_max_lines=0)

    def test_plate_cap_with_disabled_reflow_is_rejected(self) -> None:
        """A plate pairing the cap with an explicit reflow opt-out is contradictory."""
        with pytest.raises(ValidationError, match="requires 'optimize_line_content'"):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                plates=cast(
                    List[Any],
                    [
                        PlateSpec(
                            id="p_disabled",
                            width=24.0,
                            height=12.0,
                            optimize_line_content=False,
                            optimize_line_content_max_lines=3,
                        )
                    ],
                ),
            )

    def test_plate_cap_with_enabled_reflow_is_accepted(self) -> None:
        """The parity self-check passes when the plate enables reflow too."""
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            content=[TextLine(text="X")],
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p_ok",
                        width=24.0,
                        height=12.0,
                        optimize_line_content=True,
                        optimize_line_content_max_lines=3,
                    )
                ],
            ),
        )
        assert job.plates is not None
        assert job.plates[0].optimize_line_content_max_lines == 3

    def test_job_cap_with_disabled_job_reflow_is_accepted(self) -> None:
        """A job-level cap is legal with the job opt-out: a label may enable reflow."""
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            optimize_line_content=False,
            optimize_line_content_max_lines=3,
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="lbl",
                        optimize_line_content=True,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
        )
        assert job.optimize_line_content_max_lines == 3


class TestNewLine:
    """Tests for the line-level ``new_line`` hard-break field."""

    def test_default_is_false(self) -> None:
        """The shipped default keeps every line where the author put it."""
        assert TextLine(text="X").new_line is False

    def test_text_line_accepts_the_field(self) -> None:
        """TextLine exposes new_line and honours an explicit True."""
        assert TextLine(text="X", new_line=True).new_line is True
        assert TextLine(text="X", new_line=False).new_line is False

    def test_line_level_only(self) -> None:
        """The field is a line-level field: it is absent from every other tier.

        ``new_line`` is deliberately NOT on ``TextAttributes`` (the shared
        line/label/job mixin), so it cannot be declared on a label, a job or a
        plate, and it never cascades.
        """
        assert "new_line" in TextLine.model_fields
        assert "new_line" not in TextAttributes.model_fields
        assert "new_line" not in LabelAttributes.model_fields
        assert "new_line" not in LabelSpec.model_fields
        assert "new_line" not in JobSpec.model_fields
        assert "new_line" not in PlateSpec.model_fields

    def test_unknown_key_is_rejected_at_the_label_level(self) -> None:
        """A label-level ``new_line`` is not a known field, so it is rejected.

        ``new_line`` is line-level only; declaring it on a label is a typo
        and every model forbids unknown keys (``extra="forbid"``).
        """
        with pytest.raises(ValidationError, match="new_line"):
            LabelSpec(
                id="lbl",
                content=[TextLine(text="X")],
                new_line=True,  # type: ignore[call-arg]
            )
        label = LabelSpec(id="lbl", content=[TextLine(text="X")])
        assert not hasattr(label, "new_line")


class TestHtmlBracketsField:
    """The cascading ``html_brackets`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Job, label, line and plate all default html_brackets to None."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.html_brackets is None
        assert (
            LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")]).html_brackets
            is None
        )
        assert TextLine(text="X").html_brackets is None
        assert PlateSpec(id="p", width=24.0, height=16.0).html_brackets is None

    def test_inherited_on_the_text_tiers(self) -> None:
        """html_brackets lives on TextAttributes (so TextLine inherits it)."""
        assert "html_brackets" in TextAttributes.model_fields
        assert "html_brackets" in TextLine.model_fields
        assert "html_brackets" in LabelSpec.model_fields
        assert "html_brackets" in JobSpec.model_fields
        assert "html_brackets" in PlateSpec.model_fields

    @pytest.mark.parametrize(
        "value",
        ["<>", "<<>>", "[[]]", "{}", "\u00ab\u00bb", "((()))", "[]", ">%", "|<", " ~"],
    )
    def test_valid_pairs_accepted(self, value: str) -> None:
        """Even-length non-alphanumeric pairs with distinct halves are legal."""
        assert TextLine(text="X", html_brackets=value).html_brackets == value

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("<", "odd length"),
            ("<>x", "odd length"),
            ("<<", "identical halves"),
            ("<><>", "identical halves"),
            ("%%", "identical halves"),
            ("//", "identical halves"),
            ("||", "identical halves"),
            ("ab", "alphanumeric"),
            ("<a", "alphanumeric"),
            ("a>", "alphanumeric"),
            ("<\n>", "newline"),
        ],
    )
    def test_invalid_pairs_rejected(self, value: str, reason: str) -> None:
        """The validator rejects malformed pairs (reason in the message)."""
        with pytest.raises(ValidationError) as excinfo:
            TextLine(text="X", html_brackets=value)
        assert "html_brackets" in str(excinfo.value)

    def test_plate_validates_the_same_rule(self) -> None:
        """The plate parity field enforces the identical rule."""
        assert PlateSpec(id="p", width=24.0, height=16.0, html_brackets="\u00ab\u00bb")
        with pytest.raises(ValidationError):
            PlateSpec(id="p", width=24.0, height=16.0, html_brackets="ab")

    def test_whitespace_delimiters_are_legal(self) -> None:
        """Whitespace is not alphanumeric, so a whitespace half is accepted."""
        assert TextLine(text="X", html_brackets=" ~").html_brackets == " ~"


class TestItalicAngleField:
    """The cascading ``italic_angle`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults italic_angle to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.italic_angle is None
        assert TextLine(text="X").italic_angle is None
        assert PlateSpec(id="p", width=24.0, height=16.0).italic_angle is None

    @pytest.mark.parametrize("value", [0.0, 12.0, 45.0])
    def test_in_range_accepted(self, value: float) -> None:
        """The [0, 45] range is accepted, bounds included."""
        assert TextLine(text="X", italic_angle=value).italic_angle == value

    @pytest.mark.parametrize("value", [-0.1, 45.1, 90.0])
    def test_out_of_range_rejected(self, value: float) -> None:
        """An angle outside [0, 45] is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", italic_angle=value)


class TestUnderlineOffsetField:
    """The cascading ``underline_offset_fraction`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults underline_offset_fraction to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.underline_offset_fraction is None
        assert TextLine(text="X").underline_offset_fraction is None
        assert PlateSpec(id="p", width=24.0, height=16.0).underline_offset_fraction is None

    @pytest.mark.parametrize("value", [0.0, 0.1, 2.5])
    def test_non_negative_accepted(self, value: float) -> None:
        """Any non-negative offset is accepted, 0.0 included."""
        assert (
            TextLine(text="X", underline_offset_fraction=value).underline_offset_fraction == value
        )

    @pytest.mark.parametrize("value", [-0.1, -1.0])
    def test_negative_rejected(self, value: float) -> None:
        """A negative offset is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", underline_offset_fraction=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, underline_offset_fraction=0.1)
        assert plate.underline_offset_fraction == 0.1


class TestUnderlineBreakClearanceField:
    """The cascading ``underline_break_clearance_fraction`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults underline_break_clearance_fraction to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.underline_break_clearance_fraction is None
        assert TextLine(text="X").underline_break_clearance_fraction is None
        assert PlateSpec(id="p", width=24.0, height=16.0).underline_break_clearance_fraction is None

    @pytest.mark.parametrize("value", [0.0, 0.1, 2.5])
    def test_non_negative_accepted(self, value: float) -> None:
        """Any non-negative clearance is accepted, 0.0 included."""
        assert (
            TextLine(
                text="X", underline_break_clearance_fraction=value
            ).underline_break_clearance_fraction
            == value
        )

    @pytest.mark.parametrize("value", [-0.1, -1.0])
    def test_negative_rejected(self, value: float) -> None:
        """A negative clearance is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", underline_break_clearance_fraction=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, underline_break_clearance_fraction=0.1)
        assert plate.underline_break_clearance_fraction == 0.1


class TestUnderlineBreakSpacesField:
    """The cascading ``underline_break_spaces`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults underline_break_spaces to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.underline_break_spaces is None
        assert TextLine(text="X").underline_break_spaces is None
        assert PlateSpec(id="p", width=24.0, height=16.0).underline_break_spaces is None

    @pytest.mark.parametrize("value", [True, False])
    def test_bool_accepted(self, value: bool) -> None:
        """Both True and False are accepted (explicit False honored)."""
        assert TextLine(text="X", underline_break_spaces=value).underline_break_spaces is value

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, underline_break_spaces=True)
        assert plate.underline_break_spaces is True


class TestStrikethroughOffsetField:
    """The cascading ``strikethrough_offset_fraction`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults strikethrough_offset_fraction to None (unset = mid-cap)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.strikethrough_offset_fraction is None
        assert TextLine(text="X").strikethrough_offset_fraction is None
        assert PlateSpec(id="p", width=24.0, height=16.0).strikethrough_offset_fraction is None

    @pytest.mark.parametrize("value", [0.0, 0.1, 2.5])
    def test_non_negative_accepted(self, value: float) -> None:
        """Any non-negative height is accepted, 0.0 (on the baseline) included."""
        assert (
            TextLine(text="X", strikethrough_offset_fraction=value).strikethrough_offset_fraction
            == value
        )

    @pytest.mark.parametrize("value", [-0.1, -1.0])
    def test_negative_rejected(self, value: float) -> None:
        """A negative height is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", strikethrough_offset_fraction=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, strikethrough_offset_fraction=0.1)
        assert plate.strikethrough_offset_fraction == 0.1


class TestStrikethroughBreakSpacesField:
    """The cascading ``strikethrough_break_spaces`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults strikethrough_break_spaces to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.strikethrough_break_spaces is None
        assert TextLine(text="X").strikethrough_break_spaces is None
        assert PlateSpec(id="p", width=24.0, height=16.0).strikethrough_break_spaces is None

    @pytest.mark.parametrize("value", [True, False])
    def test_bool_accepted(self, value: bool) -> None:
        """Both True and False are accepted (explicit False honored)."""
        assert (
            TextLine(text="X", strikethrough_break_spaces=value).strikethrough_break_spaces is value
        )

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, strikethrough_break_spaces=True)
        assert plate.strikethrough_break_spaces is True


class TestEnforceCapLineField:
    """The cascading ``enforce_cap_line`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults enforce_cap_line to None (unset = true fallback)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.enforce_cap_line is None
        assert TextLine(text="X").enforce_cap_line is None
        assert PlateSpec(id="p", width=24.0, height=16.0).enforce_cap_line is None

    @pytest.mark.parametrize("value", [True, False])
    def test_bool_accepted(self, value: bool) -> None:
        """Both True and False are accepted (explicit False honored)."""
        assert TextLine(text="X", enforce_cap_line=value).enforce_cap_line is value

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, enforce_cap_line=False)
        assert plate.enforce_cap_line is False


class TestTargetBoldnessFactorField:
    """The cascading ``target_boldness_factor`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults target_boldness_factor to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.target_boldness_factor is None
        assert TextLine(text="X").target_boldness_factor is None
        assert PlateSpec(id="p", width=24.0, height=16.0).target_boldness_factor is None

    @pytest.mark.parametrize("value", [0.05, 0.14, 0.30])
    def test_in_range_accepted(self, value: float) -> None:
        """Any factor in [0.05, 0.30] is accepted, bounds included."""
        assert TextLine(text="X", target_boldness_factor=value).target_boldness_factor == value

    @pytest.mark.parametrize("value", [0.04, 0.0, -0.1, 0.31, 1.0])
    def test_out_of_range_rejected(self, value: float) -> None:
        """A factor outside [0.05, 0.30] is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", target_boldness_factor=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, target_boldness_factor=0.2)
        assert plate.target_boldness_factor == 0.2


class TestMultistrokeOverlapRatioField:
    """The cascading ``multistroke_overlap_ratio`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults multistroke_overlap_ratio to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.multistroke_overlap_ratio is None
        assert TextLine(text="X").multistroke_overlap_ratio is None
        assert PlateSpec(id="p", width=24.0, height=16.0).multistroke_overlap_ratio is None

    @pytest.mark.parametrize("value", [0.1, 0.25, 0.5])
    def test_in_range_accepted(self, value: float) -> None:
        """Any ratio in [0.1, 0.5] is accepted, bounds included."""
        assert (
            TextLine(text="X", multistroke_overlap_ratio=value).multistroke_overlap_ratio == value
        )

    @pytest.mark.parametrize("value", [0.0, 0.05, 0.55, 1.0, -0.1])
    def test_out_of_range_rejected(self, value: float) -> None:
        """A ratio outside [0.1, 0.5] is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", multistroke_overlap_ratio=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, multistroke_overlap_ratio=0.4)
        assert plate.multistroke_overlap_ratio == 0.4


class TestBoldBoldnessMultiplierField:
    """The cascading ``bold_boldness_multiplier`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults bold_boldness_multiplier to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.bold_boldness_multiplier is None
        assert TextLine(text="X").bold_boldness_multiplier is None
        assert PlateSpec(id="p", width=24.0, height=16.0).bold_boldness_multiplier is None

    @pytest.mark.parametrize("value", [1.0, 1.5, 4.0])
    def test_in_range_accepted(self, value: float) -> None:
        """The [1.0, 4.0] range is accepted, bounds included."""
        assert TextLine(text="X", bold_boldness_multiplier=value).bold_boldness_multiplier == value

    @pytest.mark.parametrize("value", [0.9, 4.1, 0.0, -1.0])
    def test_out_of_range_rejected(self, value: float) -> None:
        """A multiplier outside [1.0, 4.0] is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", bold_boldness_multiplier=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, bold_boldness_multiplier=2.0)
        assert plate.bold_boldness_multiplier == 2.0


class TestSupersubscriptDownscaleField:
    """The cascading ``supersubscript_downscale`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults supersubscript_downscale to None (unset)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.supersubscript_downscale is None
        assert TextLine(text="X").supersubscript_downscale is None
        assert PlateSpec(id="p", width=24.0, height=16.0).supersubscript_downscale is None

    @pytest.mark.parametrize("value", [0.2, 0.5, 1.0])
    def test_in_range_accepted(self, value: float) -> None:
        """The [0.2, 1.0] range is accepted, bounds included."""
        assert TextLine(text="X", supersubscript_downscale=value).supersubscript_downscale == value

    @pytest.mark.parametrize("value", [0.1, 1.1, 2.0])
    def test_out_of_range_rejected(self, value: float) -> None:
        """A downscale outside [0.2, 1.0] is a validation error."""
        with pytest.raises(ValidationError):
            TextLine(text="X", supersubscript_downscale=value)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, supersubscript_downscale=0.8)
        assert plate.supersubscript_downscale == 0.8


class TestLabelShapeField:
    """The cascading ``type`` label-shape field (label -> job + plate parity)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Job, label and plate all default ``type`` to None (resolution -> rect)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.type is None
        assert LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")]).type is None
        assert PlateSpec(id="p", width=24.0, height=16.0).type is None

    def test_lives_on_label_attributes_not_text(self) -> None:
        """Shape is a label-container property: TextLine must NOT carry it."""
        assert "type" in LabelAttributes.model_fields
        assert "type" in LabelSpec.model_fields
        assert "type" in JobSpec.model_fields
        assert "type" in PlateSpec.model_fields
        assert "type" not in TextAttributes.model_fields
        assert "type" not in TextLine.model_fields

    def test_accepts_rect_and_round(self) -> None:
        """Both enum values parse from their string form."""
        assert (
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                type=cast(LabelShape, "round"),
            ).type
            is LabelShape.ROUND
        )
        assert (
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                type=cast(LabelShape, "rect"),
            ).type
            is LabelShape.RECT
        )

    def test_accepts_the_enum_member(self) -> None:
        """The enum member itself is accepted (Python-side construction)."""
        assert (
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                type=LabelShape.ROUND,
            ).type
            is LabelShape.ROUND
        )

    def test_rejects_unknown_shape(self) -> None:
        """An unknown shape name is a validation error."""
        with pytest.raises(ValidationError):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                type=cast(LabelShape, "hexagon"),
            )

    def test_plate_parity_field_accepts_the_enum(self) -> None:
        """The plate parity field accepts the same values (not applied at plate level)."""
        assert (
            PlateSpec(id="p", width=24.0, height=16.0, type=cast(LabelShape, "round")).type
            is LabelShape.ROUND
        )


class TestRoundedRectangleField:
    """The cascading rounded-rectangle fields (label -> job + plate parity)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Job, label and plate all default both fields to None (resolution -> 0.0/false)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.rounded_rectangle_fraction is None
        assert job.rounded_rectangle_proportional is None
        label = LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert label.rounded_rectangle_fraction is None
        assert label.rounded_rectangle_proportional is None
        plate = PlateSpec(id="p", width=24.0, height=16.0)
        assert plate.rounded_rectangle_fraction is None
        assert plate.rounded_rectangle_proportional is None

    def test_live_on_label_attributes_not_text(self) -> None:
        """The border is a label-container property: TextLine must NOT carry it."""
        for name in ("rounded_rectangle_fraction", "rounded_rectangle_proportional"):
            assert name in LabelAttributes.model_fields
            assert name in LabelSpec.model_fields
            assert name in JobSpec.model_fields
            assert name in PlateSpec.model_fields
            assert name not in TextAttributes.model_fields
            assert name not in TextLine.model_fields

    def test_accepts_the_declared_range(self) -> None:
        """The endpoints 0.0 and 1.0 are valid fractions."""
        for fraction in (0.0, 0.5, 1.0):
            label = LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                rounded_rectangle_fraction=fraction,
            )
            assert label.rounded_rectangle_fraction == fraction

    def test_rejects_out_of_range_fraction(self) -> None:
        """A fraction outside [0, 1] is a validation error."""
        for fraction in (-0.1, 1.1):
            with pytest.raises(ValidationError):
                LabelSpec(
                    id="l",
                    width=2.0,
                    height=1.0,
                    content=[TextLine(text="X")],
                    rounded_rectangle_fraction=fraction,
                )

    def test_plate_parity_fields_accept_values(self) -> None:
        """The plate parity fields accept the same values (not applied at plate level)."""
        plate = PlateSpec(
            id="p",
            width=24.0,
            height=16.0,
            rounded_rectangle_fraction=0.5,
            rounded_rectangle_proportional=True,
        )
        assert plate.rounded_rectangle_fraction == 0.5
        assert plate.rounded_rectangle_proportional is True


class TestCutterBufferFields:
    """The cascading kerf-buffer fields (line -> label -> job + plate parity)."""

    FIELDS = ("cutter_buffer_text", "cutter_buffer_routing")

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults both fields to None (resolution -> 0.0)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        label = LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")])
        line = TextLine(text="X")
        plate = PlateSpec(id="p", width=24.0, height=16.0)
        for name in self.FIELDS:
            assert getattr(job, name) is None
            assert getattr(label, name) is None
            assert getattr(line, name) is None
            assert getattr(plate, name) is None

    def test_live_on_text_attributes_so_all_tiers_inherit(self) -> None:
        """The full four-tier cascade: text, label, job, plate and content tiers."""
        for name in self.FIELDS:
            assert name in TextAttributes.model_fields
            assert name in TextLine.model_fields
            assert name in ContentEntry.model_fields
            assert name in LabelAttributes.model_fields
            assert name in LabelSpec.model_fields
            assert name in JobSpec.model_fields
            assert name in PlateSpec.model_fields

    def test_accepts_zero_and_positive_values(self) -> None:
        """0.0 (legacy engraved = nominal) and any positive buffer are valid."""
        for buffer in (0.0, 0.005, 0.045, 1.0):
            line = TextLine(text="X", cutter_buffer_text=buffer)
            assert line.cutter_buffer_text == buffer
            label = LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                cutter_buffer_routing=buffer,
            )
            assert label.cutter_buffer_routing == buffer

    def test_rejects_negative_buffer(self) -> None:
        """A buffer below 0.0 is a validation error at every tier."""
        for name in self.FIELDS:
            with pytest.raises(ValidationError):
                TextLine(text="X", **{name: -0.001})
            with pytest.raises(ValidationError):
                LabelSpec(
                    id="l",
                    width=2.0,
                    height=1.0,
                    content=[TextLine(text="X")],
                    **{name: -0.001},
                )
            with pytest.raises(ValidationError):
                JobSpec(
                    name="J",
                    width=2.0,
                    height=1.0,
                    content=[TextLine(text="X")],
                    **{name: -0.001},
                )
            with pytest.raises(ValidationError):
                PlateSpec(id="p", width=24.0, height=16.0, **{name: -0.001})

    def test_plate_parity_fields_accept_values(self) -> None:
        """The plate parity fields accept the same values (not applied there)."""
        plate = PlateSpec(
            id="p",
            width=24.0,
            height=16.0,
            cutter_buffer_text=0.01,
            cutter_buffer_routing=0.05,
        )
        assert plate.cutter_buffer_text == 0.01
        assert plate.cutter_buffer_routing == 0.05

    def test_parses_from_yaml_at_every_tier(self, tmp_path: Path) -> None:
        """A spec declaring the buffers at job, plate, label and line parses."""
        spec = tmp_path / "buffers.yaml"
        spec.write_text(
            "job:\n"
            '  name: "Buffers"\n'
            "  text_height: 0.5\n"
            "  cutter_buffer_text: 0.010\n"
            "  cutter_buffer_routing: 0.045\n"
            "  plates:\n"
            "    - id: p1\n"
            "      width: 24.0\n"
            "      height: 16.0\n"
            "      cutter_buffer_text: 0.020\n"
            "  labels:\n"
            "    - id: l1\n"
            "      width: 4.0\n"
            "      height: 2.0\n"
            "      cutter_buffer_routing: 0.050\n"
            "      content:\n"
            '        - text: "X"\n'
            "          cutter_buffer_text: 0.004\n",
            encoding="utf-8",
        )
        job = parse_yaml(spec)
        assert job.cutter_buffer_text == 0.010
        assert job.cutter_buffer_routing == 0.045
        assert job.plates[0].cutter_buffer_text == 0.020
        assert job.labels[0].cutter_buffer_routing == 0.050
        assert job.labels[0].content[0].cutter_buffer_text == 0.004


class TestRoundLabelDimensions:
    """Round labels relax the both-dimensions-required rule (one = circle)."""

    def test_round_label_with_only_width_is_valid(self) -> None:
        """A round label declaring only width is a circle of that diameter."""
        job = JobSpec(
            name="J",
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="c",
                        type=cast(LabelShape, "round"),
                        width=2.5,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
        )
        assert job.labels[0].width == 2.5
        assert job.labels[0].height is None

    def test_round_label_with_only_height_is_valid(self) -> None:
        """A round label declaring only height is equally legal."""
        LabelSpec(
            id="c",
            type=cast(LabelShape, "round"),
            height=2.5,
            content=[TextLine(text="X")],
        )

    def test_round_label_without_any_dimension_is_rejected(self) -> None:
        """A round label with no dimension at label or job level fails."""
        with pytest.raises(ValidationError, match="round labels require"):
            JobSpec(
                name="J",
                labels=cast(
                    List[Any],
                    [
                        LabelSpec(
                            id="c",
                            type=cast(LabelShape, "round"),
                            content=[TextLine(text="X")],
                        )
                    ],
                ),
            )

    def test_rect_label_still_requires_both(self) -> None:
        """The rectangular rule is untouched: one dimension is still an error."""
        with pytest.raises(ValidationError, match="must be defined"):
            JobSpec(
                name="J",
                labels=cast(
                    List[Any],
                    [LabelSpec(id="r", width=2.0, content=[TextLine(text="X")])],
                ),
            )

    def test_round_label_inherits_shape_from_job(self) -> None:
        """A job-level ``type: round`` relaxes the rule for its labels."""
        job = JobSpec(
            name="J",
            type=cast(LabelShape, "round"),
            width=3.0,
            labels=cast(List[Any], [LabelSpec(id="c", content=[TextLine(text="X")])]),
        )
        # The label has no dimensions of its own; the job's width cascades and
        # the round rule fills the missing height at resolution.
        assert job.labels[0].width is None
        assert job.type is LabelShape.ROUND

    def test_root_level_round_content_needs_one_dimension(self) -> None:
        """A root-level round job needs width and/or height, not both."""
        JobSpec(
            name="J",
            type=cast(LabelShape, "round"),
            width=3.0,
            content=[TextLine(text="X")],
        )
        with pytest.raises(ValidationError, match="round labels require"):
            JobSpec(
                name="J",
                type=cast(LabelShape, "round"),
                content=[TextLine(text="X")],
            )


class TestVCenterCharsField:
    """The cascading ``v_center_chars`` field (line -> label -> job + plate)."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Every tier defaults v_center_chars to None (unset = shipped default)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.v_center_chars is None
        assert TextLine(text="X").v_center_chars is None
        assert PlateSpec(id="p", width=24.0, height=16.0).v_center_chars is None

    def test_inherited_on_the_text_tiers(self) -> None:
        """v_center_chars lives on TextAttributes (so TextLine inherits it)."""
        assert "v_center_chars" in TextAttributes.model_fields
        assert "v_center_chars" in TextLine.model_fields
        assert "v_center_chars" in LabelSpec.model_fields
        assert "v_center_chars" in JobSpec.model_fields
        assert "v_center_chars" in PlateSpec.model_fields

    @pytest.mark.parametrize("value", ["", "-", "-:–—=<>", "=", "ab"])
    def test_string_accepted(self, value: str) -> None:
        """Any string is accepted -- including the '' auto-apply-off value."""
        assert TextLine(text="X", v_center_chars=value).v_center_chars == value

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, v_center_chars="-:")
        assert plate.v_center_chars == "-:"


class TestKernStringField:
    """The cascading ``kern_pos_string`` / ``kern_neg_string`` marker fields."""

    def test_defaults_to_none_everywhere(self) -> None:
        """Job, label, line and plate all default the markers to None (off)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert job.kern_pos_string is None
        assert job.kern_neg_string is None
        assert TextLine(text="X").kern_pos_string is None
        assert PlateSpec(id="p", width=24.0, height=16.0).kern_neg_string is None

    def test_inherited_on_the_text_tiers(self) -> None:
        """The markers live on TextAttributes (so every tier inherits them)."""
        for name in ("kern_pos_string", "kern_neg_string", "kern_width_fraction"):
            assert name in TextAttributes.model_fields
            assert name in TextLine.model_fields
            assert name in LabelSpec.model_fields
            assert name in JobSpec.model_fields
            assert name in PlateSpec.model_fields

    @pytest.mark.parametrize("value", ["<+>", "<->", "->", "~~", "s", "<-><->", "+"])
    def test_legal_markers_accepted(self, value: str) -> None:
        """A non-empty, newline-free, non-markup-shaped string is legal."""
        assert TextLine(text="X", kern_pos_string=value).kern_pos_string == value

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("<s>", "strikethrough tag shape"),
            ("<i>", "italic tag shape"),
            ("</i>", "close tag shape"),
            ("<scale:0.5>", "args tag shape"),
            ("<sup>", "sup tag shape"),
        ],
    )
    def test_markup_shaped_markers_accepted_by_schema(self, value: str, reason: str) -> None:
        """Markup-shaped markers pass the schema (the effective-bracket check
        is resolution's; the field cascades, so the brackets are unknown here)."""
        assert TextLine(text="X", kern_pos_string=value).kern_pos_string == value

    def test_empty_string_rejected(self) -> None:
        """An empty marker is rejected (omit the field to disable)."""
        with pytest.raises(ValidationError):
            TextLine(text="X", kern_neg_string="")

    def test_newline_rejected(self) -> None:
        """A marker containing a newline is rejected."""
        with pytest.raises(ValidationError):
            TextLine(text="X", kern_pos_string="a\nb")

    def test_identical_pos_and_neg_rejected(self) -> None:
        """The two markers set at one level must differ."""
        with pytest.raises(ValidationError) as excinfo:
            TextLine(text="X", kern_pos_string="<->", kern_neg_string="<->")
        assert "must differ" in str(excinfo.value)

    def test_differing_markers_accepted(self) -> None:
        """Distinct positive and negative markers are legal."""
        line = TextLine(text="X", kern_pos_string="<+>", kern_neg_string="<->")
        assert line.kern_pos_string == "<+>"
        assert line.kern_neg_string == "<->"

    def test_plate_parity_validates_the_same_rule(self) -> None:
        """The plate parity fields enforce the identical rules."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, kern_pos_string="<->")
        assert plate.kern_pos_string == "<->"
        with pytest.raises(ValidationError):
            PlateSpec(id="p", width=24.0, height=16.0, kern_pos_string="")
        with pytest.raises(ValidationError):
            PlateSpec(id="p", width=24.0, height=16.0, kern_pos_string="<->", kern_neg_string="<->")


class TestKernWidthFractionField:
    """The cascading ``kern_width_fraction`` field."""

    def test_defaults_to_none(self) -> None:
        """Every tier defaults the width fraction to None (unset -> 0.1)."""
        assert TextLine(text="X").kern_width_fraction is None
        assert (
            JobSpec(
                name="J", width=2.0, height=1.0, content=[TextLine(text="X")]
            ).kern_width_fraction
            is None
        )

    def test_zero_is_accepted(self) -> None:
        """An explicit 0.0 is a legal value (markers shift nothing)."""
        assert TextLine(text="X", kern_width_fraction=0.0).kern_width_fraction == 0.0

    def test_positive_accepted(self) -> None:
        """A positive fraction is accepted (no upper bound)."""
        assert TextLine(text="X", kern_width_fraction=0.25).kern_width_fraction == 0.25

    def test_negative_rejected(self) -> None:
        """A negative fraction is rejected (the sign comes from the string)."""
        with pytest.raises(ValidationError):
            TextLine(text="X", kern_width_fraction=-0.1)

    def test_plate_parity_accepts_the_field(self) -> None:
        """The plate tier carries the field for schema parity."""
        plate = PlateSpec(id="p", width=24.0, height=16.0, kern_width_fraction=0.2)
        assert plate.kern_width_fraction == 0.2


class TestCounterStyleEnum:
    """Tests for the CounterStyle enumeration."""

    def test_values(self) -> None:
        """The five styles carry their documented hyphenated strings."""
        assert [style.value for style in CounterStyle] == [
            "decimal",
            "lower-alpha",
            "upper-alpha",
            "lower-roman",
            "upper-roman",
        ]

    def test_accepts_the_string_form(self) -> None:
        """A spec writes the style as its plain string."""
        assert CounterStyle("lower-roman") is CounterStyle.LOWER_ROMAN


class TestListFieldsOnTextAttributes:
    """The six cascading list fields live on TextAttributes (all tiers)."""

    _FIELDS = (
        "bullet_string",
        "counter_start_index",
        "counter_style",
        "counter_prefix",
        "counter_suffix",
        "list_marker_gap_fraction",
    )

    @pytest.mark.parametrize("field", _FIELDS)
    def test_field_lives_on_every_cascading_tier(self, field: str) -> None:
        """Each field is on TextAttributes (so TextLine inherits it) and on the
        label/job tiers, plus the plate for schema parity."""
        assert field in TextAttributes.model_fields
        assert field in TextLine.model_fields
        assert field in LabelAttributes.model_fields
        assert field in LabelSpec.model_fields
        assert field in JobSpec.model_fields
        assert field in PlateSpec.model_fields

    @pytest.mark.parametrize("field", _FIELDS)
    def test_defaults_to_none_everywhere(self, field: str) -> None:
        """Every tier defaults the field to None (unset -> cascade fallback)."""
        assert TextLine.model_fields[field].default is None
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert getattr(job, field) is None
        label = LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert getattr(label, field) is None
        plate = PlateSpec(id="p", width=24.0, height=16.0)
        assert getattr(plate, field) is None

    @pytest.mark.parametrize("field", _FIELDS)
    def test_plate_accepts_the_field_for_parity(self, field: str) -> None:
        """PlateSpec accepts every list field (parity, never applied)."""
        value: object = 0.4
        if field in {"bullet_string", "counter_prefix", "counter_suffix"}:
            value = "x"
        elif field == "counter_style":
            value = "upper-alpha"
        elif field == "counter_start_index":
            value = 3
        plate = PlateSpec(id="p", width=24.0, height=16.0, **{field: value})
        assert getattr(plate, field) is not None

    def test_counter_start_index_must_be_positive(self) -> None:
        """The starting counter is >= 1 (no style defines a zero number)."""
        with pytest.raises(ValidationError):
            TextLine(text="X", counter_start_index=0)
        assert TextLine(text="X", counter_start_index=1).counter_start_index == 1

    def test_list_marker_gap_fraction_bounds(self) -> None:
        """The marker gap is >= 0 (0.0 = marker flush against the text)."""
        assert TextLine(text="X", list_marker_gap_fraction=0.0).list_marker_gap_fraction == 0.0
        with pytest.raises(ValidationError):
            TextLine(text="X", list_marker_gap_fraction=-0.1)

    def test_counter_style_canonicalizes(self) -> None:
        """The style field stores the enum member."""
        line = TextLine(text="X", counter_style=cast(CounterStyle, "upper-roman"))
        assert line.counter_style is CounterStyle.UPPER_ROMAN

    @pytest.mark.parametrize("field", ["bullet_string", "counter_prefix", "counter_suffix"])
    def test_marker_strings_reject_newlines(self, field: str) -> None:
        """A marker engraves on one line, so a newline is always a mistake."""
        with pytest.raises(ValidationError, match="newline"):
            TextLine(text="X", **{field: "a\nb"})

    @pytest.mark.parametrize("field", ["bullet_string", "counter_prefix", "counter_suffix"])
    def test_plate_parity_validates_newlines(self, field: str) -> None:
        """The plate parity fields enforce the identical newline rule."""
        with pytest.raises(ValidationError, match="newline"):
            PlateSpec(id="p", width=24.0, height=16.0, **{field: "a\nb"})


class TestItemizeBlock:
    """The nested bullet-list block."""

    def test_items_required_and_non_empty(self) -> None:
        """A block needs at least one item."""
        with pytest.raises(ValidationError):
            ItemizeBlock(items=cast(List[Any], []))
        with pytest.raises(ValidationError):
            ItemizeBlock()

    def test_items_are_text_lines(self) -> None:
        """Each item is a TextLine (so it carries the full cascading field set)."""
        block = ItemizeBlock(items=cast(List[Any], [TextLine(text="a", text_height=0.4)]))
        assert block.items[0].text == "a"
        assert block.items[0].text_height == 0.4

    def test_block_carries_the_list_settings(self) -> None:
        """The block accepts bullet_string and every cascading text field."""
        block = ItemizeBlock(
            items=cast(List[Any], [{"text": "a"}]), bullet_string="-", text_height=0.3
        )
        assert block.bullet_string == "-"
        assert block.text_height == 0.3

    def test_block_rejects_the_counter_fields_as_a_bullet_list(self) -> None:
        """A counter style is accepted structurally (the shared mixin) but the
        marker resolver ignores it for a bullet list -- pinned end-to-end in
        test_resolution."""
        block = ItemizeBlock(
            items=cast(List[Any], [{"text": "a"}]), counter_style=cast(CounterStyle, "lower-roman")
        )
        assert block.counter_style is CounterStyle.LOWER_ROMAN


class TestEnumerateBlock:
    """The nested enumerated-list block."""

    def test_items_required_and_non_empty(self) -> None:
        """A block needs at least one item."""
        with pytest.raises(ValidationError):
            EnumerateBlock(items=cast(List[Any], []))

    def test_block_carries_the_counter_settings(self) -> None:
        """The block accepts every counter field."""
        block = EnumerateBlock(
            items=cast(List[Any], [{"text": "a"}]),
            counter_start_index=3,
            counter_style=cast(CounterStyle, "upper-alpha"),
            counter_prefix="Step ",
            counter_suffix=")",
        )
        assert block.counter_start_index == 3
        assert block.counter_style is CounterStyle.UPPER_ALPHA
        assert block.counter_prefix == "Step "
        assert block.counter_suffix == ")"

    def test_counter_start_index_bound(self) -> None:
        """The block's starting counter is >= 1."""
        with pytest.raises(ValidationError):
            EnumerateBlock(items=cast(List[Any], [{"text": "a"}]), counter_start_index=0)


class TestContentEntry:
    """The content entry: a text line OR a list block, never both."""

    def test_plain_entry_keeps_the_textline_shape(self) -> None:
        """A plain entry carries text and no block."""
        entry = ContentEntry(text="X")
        assert entry.text == "X"
        assert entry.itemize is None
        assert entry.enumerate is None

    def test_text_is_optional_on_the_entry(self) -> None:
        """A list entry omits text (the plain TextLine keeps it required)."""
        entry = ContentEntry(itemize={"items": [{"text": "a"}]})
        assert entry.text is None
        with pytest.raises(ValidationError):
            TextLine.model_validate({"placeholder": False})

    def test_exactly_one_form_required(self) -> None:
        """None of the three, or more than one, is an error."""
        with pytest.raises(ValidationError, match="exactly one"):
            ContentEntry()
        with pytest.raises(ValidationError, match="exactly one"):
            ContentEntry(text="X", itemize={"items": [{"text": "a"}]})
        with pytest.raises(ValidationError, match="exactly one"):
            ContentEntry(
                itemize={"items": [{"text": "a"}]},
                enumerate={"items": [{"text": "b"}]},
            )

    def test_entry_is_a_textline_subclass(self) -> None:
        """The entry inherits every TextLine field (the coercion contract)."""
        assert issubclass(ContentEntry, TextLine)
        assert "itemize" in ContentEntry.model_fields
        assert "itemize" not in TextLine.model_fields

    def test_placeholder_rejected_inside_a_list(self) -> None:
        """A list item is authored in the spec, never substituted."""
        with pytest.raises(ValidationError, match="plain text line"):
            ContentEntry(itemize={"items": [{"text": "a", "placeholder": True}]})

    def test_entry_accepts_a_bare_textline(self) -> None:
        """A direct-API TextLine coerces to a plain entry (the back-compat
        contract: every pre-list spec validates unchanged)."""
        label = LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert isinstance(label.content[0], ContentEntry)
        assert label.content[0].text == "X"

    def test_job_root_content_accepts_a_bare_textline(self) -> None:
        """The root-level content coerces the same way."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert isinstance(job.content[0], ContentEntry)


class TestLabelSpecListValidation:
    """LabelSpec's content validator meets the list blocks."""

    def test_list_block_is_valid_static_content(self) -> None:
        """A label whose content is one list block validates."""
        label = LabelSpec(
            id="l",
            width=2.0,
            height=1.0,
            content=cast(List[Any], [{"itemize": {"items": [{"text": "a"}]}}]),
        )
        assert label.content[0].itemize is not None

    def test_list_block_rejected_as_a_replacement_template(self) -> None:
        """A replacement template's content must be plain lines."""
        with pytest.raises(ValidationError, match="itemize/enumerate"):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                replacement_text_file="x.txt",
                content=cast(List[Any], [{"itemize": {"items": [{"text": "a"}]}}]),
            )

    def test_placeholder_line_still_requires_a_replacement_file(self) -> None:
        """The pre-existing placeholder rule is untouched."""
        with pytest.raises(ValidationError, match="placeholder"):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=cast(List[Any], [TextLine(text="X", placeholder=True)]),
            )


class TestStrictUnknownFields:
    """Every schema model forbids unknown fields (``extra="forbid"``).

    A misspelled key anywhere in a job spec (or a field declared on the
    wrong tier) must fail loudly at validation time with its exact path,
    never be silently ignored: a field the user typed is a field the user
    expects to engrave.
    """

    def test_every_model_forbids_extras(self) -> None:
        """All 12 spec/config models report extra="forbid" (inheritance pinned)."""
        from plt_optimizer.generate.job_config import JobDefaults

        models = [
            HoleSpec,
            TextAttributes,
            LabelAttributes,
            TextLine,
            ListAttributes,
            ItemizeBlock,
            EnumerateBlock,
            ContentEntry,
            LabelSpec,
            PlateSpec,
            JobSpec,
            JobDefaults,
        ]
        for model in models:
            assert model.model_config.get("extra") == "forbid", model.__name__

    def test_job_level_unknown_key_rejected(self) -> None:
        """A typo at the job layer fails with the offending key name."""
        with pytest.raises(ValidationError, match="extra_forbidden"):
            JobSpec(name="J", width=2.0, height=1.0, tex_height=0.5)  # type: ignore[call-arg]

    def test_label_level_unknown_key_rejected(self) -> None:
        """A typo on a label entry is rejected with its path."""
        with pytest.raises(ValidationError, match="labels.0.maxh_compress"):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                labels=cast(
                    List[Any], [{"id": "l", "width": 2.0, "height": 1.0, "maxh_compress": 0.5}]
                ),
            )

    def test_content_line_unknown_key_rejected(self) -> None:
        """``height`` is a label/job-tier field: on a content line it is a typo."""
        with pytest.raises(ValidationError, match="content.0.height"):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=cast(List[Any], [{"text": "X", "height": 0.5}]),
            )

    def test_list_block_and_item_unknown_keys_rejected(self) -> None:
        """Typos inside a list block and inside its items are both rejected."""
        with pytest.raises(ValidationError, match="itemize.bulle"):
            ContentEntry(itemize={"items": [{"text": "a"}], "bulle": "-"})
        with pytest.raises(ValidationError, match="items.0.hight"):
            ContentEntry(itemize={"items": [{"text": "a", "hight": 0.2}]})

    def test_plate_unknown_key_rejected(self) -> None:
        """A typo on a plate entry is rejected with its path."""
        with pytest.raises(ValidationError, match="plates.0.widht"):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                plates=cast(List[Any], [{"id": "p", "width": 24.0, "widht": 16.0}]),
            )

    def test_hole_unknown_key_rejected(self) -> None:
        """A typo inside a hole entry is rejected with its path."""
        with pytest.raises(ValidationError, match="holes.0.locaton"):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                holes=cast(List[Any], [{"locaton": "top-left"}]),
            )

    def test_parse_yaml_reports_the_path(self, tmp_path: Path) -> None:
        """parse_yaml surfaces the located extra_forbidden error to the user."""
        spec = tmp_path / "typo.yaml"
        spec.write_text(
            "job:\n"
            "  name: Typo Job\n"
            "  width: 2.0\n"
            "  height: 1.0\n"
            "  content:\n"
            "    - text: Hello\n"
            "      tex_height: 0.5\n",
            encoding="utf-8",
        )
        with pytest.raises(ValidationError, match="content.0.tex_height"):
            parse_yaml(spec)

    def test_tool_options_option_keys_stay_free_form(self) -> None:
        """``tool_options`` option names are free-form: arbitrary keys are data.

        Forbidding extra *model fields* must not restrict the keys of the
        ``tool_options`` mapping (engraver header metadata keyed by option
        name), whose set is defined by ``job-config.json``, not the schema. The
        per-option *value* is the validated part: a scalar (both cutter classes)
        or a mapping keyed by cutter class.
        """
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            content=[ContentEntry(text="X")],
            tool_options={
                "cutting_velocity": 1.25,
                "shop_custom_option": {"text": 3},
            },
        )
        assert job.tool_options is not None
        assert job.tool_options["cutting_velocity"] == 1.25
        assert job.tool_options["shop_custom_option"] == {"text": 3}

    def test_tool_options_rejects_an_unknown_cutter_class(self) -> None:
        """A per-cutter-class override's keys name a cutter class, not anything."""
        with pytest.raises(
            ValidationError,
            match=r"tool_options\.cutting_velocity: unknown cutter class",
        ):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[ContentEntry(text="X")],
                tool_options={"cutting_velocity": {"command": "FS", "type": "float"}},
            )

    def test_model_copy_updates_still_validate(self) -> None:
        """Known-field updates through model_copy keep working (no friction)."""
        label = LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert label.model_copy(update={"count": 4}).count == 4


class TestReliefEngravingFields:
    """relief_engraving / quality / cutters / preserve_border fields."""

    def test_defaults_are_unset(self) -> None:
        label = LabelSpec(id="l", width=2.0, height=1.0, content=[TextLine(text="X")])
        assert label.relief_engraving is None
        assert label.relief_engraving_quality is None
        assert label.relief_engraving_cutters is None
        assert label.relief_engraving_preserve_border is None
        assert label.relief_engraving_stroke_overlap_percent is None

    def test_overlap_percent_bounds(self) -> None:
        # [0, 100): 0.0 (touching rows) is a value, 100 (zero pitch) is not.
        label = LabelSpec(
            id="l",
            width=2.0,
            height=1.0,
            relief_engraving_stroke_overlap_percent=0.0,
            content=[TextLine(text="X")],
        )
        assert label.relief_engraving_stroke_overlap_percent == 0.0
        for bad in (100.0, 101.0, -0.1):
            with pytest.raises(ValidationError, match="relief_engraving_stroke_overlap_percent"):
                LabelSpec(
                    id="l",
                    width=2.0,
                    height=1.0,
                    relief_engraving_stroke_overlap_percent=bad,
                    content=[TextLine(text="X")],
                )

    def test_overlap_percent_plate_parity_and_cascade(self) -> None:
        plate = PlateSpec(
            id="p", width=2.0, height=2.0, relief_engraving_stroke_overlap_percent=50.0
        )
        assert plate.relief_engraving_stroke_overlap_percent == 50.0
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            relief_engraving_stroke_overlap_percent=75.0,
            labels=cast(
                List[Any],
                [
                    LabelSpec(id="l1", content=[TextLine(text="X")]),
                    LabelSpec(
                        id="l2",
                        relief_engraving_stroke_overlap_percent=40.0,
                        content=[TextLine(text="X")],
                    ),
                ],
            ),
        )
        assert job.labels[0].relief_engraving_stroke_overlap_percent == 75.0
        assert job.labels[1].relief_engraving_stroke_overlap_percent == 40.0

    def test_quality_enum_validated(self) -> None:
        with pytest.raises(ValidationError, match="relief_engraving_quality"):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                relief_engraving_quality=cast(Any, "ultra"),
                content=[TextLine(text="X")],
            )

    def test_cutters_positive_validated(self) -> None:
        with pytest.raises(ValidationError, match="relief_engraving_cutters"):
            LabelSpec(
                id="l",
                width=2.0,
                height=1.0,
                relief_engraving_cutters=[0.06, 0.0],
                content=[TextLine(text="X")],
            )

    def test_plate_parity_accepts_relief_fields(self) -> None:
        plate = PlateSpec(id="p", width=2.0, height=2.0, relief_engraving=True)
        assert plate.relief_engraving is True

    def test_job_cascades_to_labels(self) -> None:
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            relief_engraving=True,
            relief_engraving_quality=cast(Any, "fine"),
            relief_engraving_cutters=[0.06, 0.005],
            labels=cast(List[Any], [LabelSpec(id="l", content=[TextLine(text="X")])]),
        )
        label = job.labels[0]
        assert label.relief_engraving is True
        assert label.relief_engraving_quality == "fine"
        assert label.relief_engraving_cutters == [0.06, 0.005]

    def test_label_wins_over_job(self) -> None:
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            relief_engraving=True,
            relief_engraving_quality=cast(Any, "fine"),
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l",
                        relief_engraving=False,
                        relief_engraving_quality=cast(Any, "coarse"),
                        content=[TextLine(text="X")],
                    )
                ],
            ),
        )
        label = job.labels[0]
        assert label.relief_engraving is False
        assert label.relief_engraving_quality == "coarse"

    def test_pinned_plate_cascades_to_label(self) -> None:
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p", width=2.0, height=2.0, relief_engraving_quality=cast(Any, "medium")
                    )
                ],
            ),
            labels=cast(
                List[Any],
                [
                    LabelSpec(id="l", plate_id="p", content=[TextLine(text="X")]),
                    LabelSpec(id="m", content=[TextLine(text="X")]),
                ],
            ),
        )
        assert job.labels[0].relief_engraving_quality == "medium"
        assert job.labels[1].relief_engraving_quality is None

    def test_plate_beats_job_for_pinned_label(self) -> None:
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            relief_engraving_quality=cast(Any, "coarse"),
            plates=cast(
                List[Any],
                [
                    PlateSpec(
                        id="p", width=2.0, height=2.0, relief_engraving_quality=cast(Any, "fine")
                    )
                ],
            ),
            labels=cast(
                List[Any],
                [LabelSpec(id="l", plate_id="p", content=[TextLine(text="X")])],
            ),
        )
        assert job.labels[0].relief_engraving_quality == "fine"


class TestReliefLabelNeedsPlateRoom:
    """A relief label must have a plate that can reserve its whole box.

    Relief rasterises the label's whole box, so the packer has to reserve the
    nominal box; a plate too small for it drops the label from the packing pass
    and exports a plate that is silently missing labels.
    """

    @staticmethod
    def _job(
        *,
        plate: PlateSpec,
        label: LabelSpec,
        allow_rotation: bool | None = None,
        relief_engraving: bool | None = None,
        width: float = 2.0,
        height: float = 1.0,
        plates: list[PlateSpec] | None = None,
    ) -> JobSpec:
        """Build a one-plate, one-label job (or a two-plate job via `plates`)."""
        fields: dict[str, object] = {}
        if allow_rotation is not None:
            fields["allow_rotation"] = allow_rotation
        if relief_engraving is not None:
            fields["relief_engraving"] = relief_engraving
        return JobSpec(
            name="J",
            width=width,
            height=height,
            plates=[plate] if plates is None else plates,
            labels=[label],
            **fields,  # type: ignore[arg-type]
        )

    @staticmethod
    def _label(**fields: object) -> LabelSpec:
        return LabelSpec(content=[ContentEntry(text="X")], **fields)  # type: ignore[arg-type]

    def test_relief_label_bigger_than_the_plate_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="no plate can reserve"):
            self._job(
                plate=PlateSpec(id="p1", width=4.0, height=4.0),
                label=self._label(id="big", width=5.0, height=3.0, relief_engraving=True),
            )

    def test_rejection_names_the_label_and_the_declared_plates(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            self._job(
                plate=PlateSpec(id="sheet01", width=4.0, height=4.0),
                label=self._label(id="big", width=5.0, height=3.0, relief_engraving=True),
            )
        message = str(excinfo.value)
        assert "'big'" in message
        assert "5 x 3" in message
        assert "sheet01: 4x4in" in message

    def test_relief_label_that_fits_is_accepted(self) -> None:
        job = self._job(
            plate=PlateSpec(id="p1", width=12.0, height=8.0),
            label=self._label(id="ok", width=5.0, height=3.0, relief_engraving=True),
        )
        labels = job.labels or []
        assert labels[0].relief_engraving is True

    def test_pinned_label_is_checked_against_its_own_plate(self) -> None:
        """A bigger plate elsewhere does not rescue a label pinned to a small one."""
        with pytest.raises(ValidationError, match="'big'"):
            self._job(
                plate=PlateSpec(id="small", width=4.0, height=4.0),
                plates=[
                    PlateSpec(id="small", width=4.0, height=4.0),
                    PlateSpec(id="large", width=24.0, height=16.0),
                ],
                label=self._label(
                    id="big",
                    plate_id="small",
                    width=5.0,
                    height=3.0,
                    relief_engraving=True,
                ),
            )

    def test_rotation_rescues_a_label_only_when_allowed(self) -> None:
        label = self._label(id="tall", width=5.0, height=3.0, relief_engraving=True)
        # 5 x 3 fits a 4 x 6 plate only with its axes swapped.
        job = self._job(
            plate=PlateSpec(id="p1", width=4.0, height=6.0),
            label=label,
            allow_rotation=True,
        )
        labels = job.labels or []
        assert labels[0].id == "tall"
        with pytest.raises(ValidationError, match="allow rotation"):
            self._job(
                plate=PlateSpec(id="p1", width=4.0, height=6.0),
                label=label,
                allow_rotation=False,
            )

    def test_unpinned_label_needs_room_on_any_plate(self) -> None:
        job = self._job(
            plate=PlateSpec(id="small", width=2.0, height=2.0),
            plates=[
                PlateSpec(id="small", width=2.0, height=2.0),
                PlateSpec(id="large", width=12.0, height=8.0),
            ],
            label=self._label(id="big", width=5.0, height=3.0, relief_engraving=True),
        )
        labels = job.labels or []
        assert labels[0].relief_engraving is True

    def test_job_level_box_is_used_when_the_label_declares_none(self) -> None:
        """The box the packer reserves cascades job -> label, so it is checked."""
        with pytest.raises(ValidationError, match="no plate can reserve"):
            self._job(
                plate=PlateSpec(id="p1", width=4.0, height=4.0),
                label=self._label(id="big", relief_engraving=True),
                width=12.0,
                height=8.0,
            )

    def test_job_level_relief_flag_is_checked_after_the_cascade(self) -> None:
        with pytest.raises(ValidationError, match="no plate can reserve"):
            self._job(
                plate=PlateSpec(id="p1", width=4.0, height=4.0),
                label=self._label(id="big", width=5.0, height=3.0),
                relief_engraving=True,
            )

    def test_non_relief_labels_are_not_checked(self) -> None:
        """Plain labels engrave their rendered footprint, not their nominal box."""
        job = self._job(
            plate=PlateSpec(id="p1", width=4.0, height=4.0),
            label=self._label(id="big", width=5.0, height=3.0),
            width=12.0,
            height=8.0,
        )
        labels = job.labels or []
        assert labels[0].relief_engraving is None

    def test_auto_fill_jobs_without_plates_are_not_checked(self) -> None:
        """`auto_fill` sizes its sheets from the labels, so room is not a question."""
        job = JobSpec(
            name="J",
            width=12.0,
            height=8.0,
            labels=[self._label(id="big", width=5.0, height=3.0, relief_engraving=True)],
        )
        labels = job.labels or []
        assert labels[0].relief_engraving is True


class TestMaterialWeightPerSquareInch:
    """``material_weight_per_square_inch`` cascades job -> plate, never label."""

    DENSITY = 0.00260417  # The shop's 16x24 sheet: approx. 1 lb per sheet.

    @staticmethod
    def _job(plates: list[PlateSpec], **kwargs: object) -> JobSpec:
        """Build a minimal job with the given plates and job-level overrides."""
        return JobSpec(
            name="Weight Job",
            width=2.0,
            height=1.0,
            plates=plates,
            labels=cast(
                List[Any],
                [
                    LabelSpec(
                        id="l1",
                        width=2.0,
                        height=1.0,
                        content=[TextLine(text="X")],
                    )
                ],
            ),
            **kwargs,  # type: ignore[arg-type]
        )

    def test_fields_default_to_none(self) -> None:
        """Unset everywhere: weight is not estimated (never 0 lb)."""
        job = JobSpec(name="J", width=2.0, height=1.0, content=[TextLine(text="X")])
        plate = PlateSpec(id="p1", width=24.0, height=16.0)
        assert job.material_weight_per_square_inch is None
        assert plate.material_weight_per_square_inch is None

    def test_plate_value_parses(self) -> None:
        plate = PlateSpec(id="p1", width=24.0, height=16.0, material_weight_per_square_inch=1.5)
        assert plate.material_weight_per_square_inch == 1.5

    def test_negative_rejected_on_both_tiers(self) -> None:
        """Both tiers enforce ``ge=0.0`` (a negative density is nonsense)."""
        with pytest.raises(ValidationError):
            PlateSpec(id="p1", width=24.0, height=16.0, material_weight_per_square_inch=-0.1)
        with pytest.raises(ValidationError):
            JobSpec(
                name="J",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                material_weight_per_square_inch=-0.1,
            )

    def test_the_field_is_not_label_level(self) -> None:
        """Labels reject it: the density is a property of the stock, not the art."""
        with pytest.raises(ValidationError):
            LabelSpec(
                id="l1",
                width=2.0,
                height=1.0,
                content=[TextLine(text="X")],
                material_weight_per_square_inch=self.DENSITY,
            )

    def test_job_value_cascades_to_plates_omitting_it(self) -> None:
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0)],
            material_weight_per_square_inch=self.DENSITY,
        )
        assert job.plates is not None
        assert job.plates[0].material_weight_per_square_inch == self.DENSITY

    def test_explicit_plate_value_wins(self) -> None:
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0, material_weight_per_square_inch=0.01)],
            material_weight_per_square_inch=self.DENSITY,
        )
        assert job.plates is not None
        assert job.plates[0].material_weight_per_square_inch == 0.01

    def test_explicit_plate_zero_wins(self) -> None:
        """A plate ``0.0`` is a value (report 0 lb), not "unset, inherit"."""
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0, material_weight_per_square_inch=0.0)],
            material_weight_per_square_inch=self.DENSITY,
        )
        assert job.plates is not None
        assert job.plates[0].material_weight_per_square_inch == 0.0

    def test_plate_null_inherits_job_value(self) -> None:
        """An explicit plate ``null`` is unset semantics: inherit (per material)."""
        job = JobSpec(
            name="J",
            width=2.0,
            height=1.0,
            content=[TextLine(text="X")],
            material_weight_per_square_inch=self.DENSITY,
            plates=cast(
                List[Any],
                [
                    {
                        "id": "p1",
                        "width": 24.0,
                        "height": 16.0,
                        "material_weight_per_square_inch": None,
                    }
                ],
            ),
        )
        assert job.plates is not None
        assert job.plates[0].material_weight_per_square_inch == self.DENSITY

    def test_resolves_a_declared_plate(self) -> None:
        job = self._job(
            [
                PlateSpec(id="p1", width=24.0, height=16.0, material_weight_per_square_inch=0.01),
                PlateSpec(id="p2", width=24.0, height=16.0, material_weight_per_square_inch=0.02),
            ]
        )
        assert job.material_weight_for_plate("p1") == 0.01
        assert job.material_weight_for_plate("p2") == 0.02

    def test_falls_back_to_the_job_level(self) -> None:
        """An id no plate declares (unbounded / jobset sheets) uses the job value."""
        job = self._job(
            [PlateSpec(id="p1", width=24.0, height=16.0)],
            material_weight_per_square_inch=self.DENSITY,
        )
        assert job.material_weight_for_plate("default_plate_3") == self.DENSITY
        assert job.material_weight_for_plate(None) == self.DENSITY

    def test_resolves_a_material_prefixed_packing_id(self) -> None:
        """``rect`` packing names pools ``<material>_<n>``; the Nth plate of that
        material supplies the density (the same rule the packer used)."""
        job = self._job(
            [
                PlateSpec(id="a", width=24.0, height=16.0, material="uv"),
                PlateSpec(id="b", width=24.0, height=16.0, material="uv"),
                PlateSpec(id="c", width=24.0, height=16.0, material="acm"),
            ],
            material_weight_per_square_inch=self.DENSITY,
        )
        with pytest.raises(ValidationError):
            PlateSpec(id="x", width=1.0, height=1.0, material_weight_per_square_inch=-1.0)
        # b is the second uv plate: uv_2 carries its (job-cascaded) density.
        assert job.material_weight_for_plate("uv_2") == self.DENSITY
        assert job.material_weight_for_plate("acm_1") == self.DENSITY
        # Case and spacing follow the packer's material comparison.
        assert job.material_weight_for_plate("UV_1") == self.DENSITY
        assert job.material_weight_for_plate("uv_9") == self.DENSITY  # past the end: job level

    def test_an_exact_id_beats_the_material_prefix_rule(self) -> None:
        job = self._job(
            [
                PlateSpec(
                    id="uv_1",
                    width=24.0,
                    height=16.0,
                    material="uv",
                    material_weight_per_square_inch=0.05,
                )
            ],
            material_weight_per_square_inch=self.DENSITY,
        )
        assert job.material_weight_for_plate("uv_1") == 0.05

    def test_a_declared_plate_without_a_density_reports_none(self) -> None:
        """Configured nowhere: a declared plate's ``None`` is not coerced to 0."""
        job = self._job([PlateSpec(id="p1", width=24.0, height=16.0)])
        assert job.material_weight_for_plate("p1") is None

    def test_a_declared_plate_with_nothing_configured_reports_none(self) -> None:
        job = self._job(
            [
                PlateSpec(id="a", width=24.0, height=16.0, material="uv"),
                PlateSpec(id="b", width=24.0, height=16.0, material="uv"),
            ]
        )
        assert job.material_weight_for_plate("uv_2") is None


class TestBordersHolesOutlineColor:
    """Tests for the ``borders_holes_outline_color`` job-spec field."""

    def _minimal(self, **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "name": "J",
            "width": 2.0,
            "height": 1.0,
            "labels": [{"id": "l1", "content": [{"text": "Hi"}]}],
        }
        base.update(overrides)
        return base

    def test_field_defaults_to_none_so_config_wins(self) -> None:
        """Unset on a spec means 'ask the shop config'; the field stays None."""
        spec = JobSpec.model_validate(self._minimal())
        assert spec.borders_holes_outline_color is None

    def test_text_token_is_accepted(self) -> None:
        """\"text\" is the special token that resolves to the material core colour."""
        spec = JobSpec.model_validate(self._minimal(borders_holes_outline_color="text"))
        assert spec.borders_holes_outline_color == "text"

    def test_named_colour_is_accepted(self) -> None:
        """Any string is accepted as a colour specifier (validation is matplotlib's job)."""
        spec = JobSpec.model_validate(self._minimal(borders_holes_outline_color="black"))
        assert spec.borders_holes_outline_color == "black"

    def test_hex_colour_is_accepted(self) -> None:
        """CSS hex strings pass through unchanged."""
        spec = JobSpec.model_validate(self._minimal(borders_holes_outline_color="#1a2b3c"))
        assert spec.borders_holes_outline_color == "#1a2b3c"
