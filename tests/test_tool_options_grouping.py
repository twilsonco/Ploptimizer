"""Tests for tool-option plate grouping in the packing layout.

Labels that declare different ``tool_options`` cannot share a plate, exactly
like labels that declare different ``material``: one job's borders can run at a
slower cutter speed than its text only when the two end up on separate sheets.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from plt_optimizer.generate.packing.layout import (
    LayoutFitError,
    _describe_tool_block,
    _entry_group_key,
    _material_bin_prefix,
    _plate_group_key,
    _split_material_entries,
    _tool_bin_token,
    generate_layout,
    unroll_labels,
)
from plt_optimizer.generate.resolution import ResolvedLabel, ResolvedTextLine
from plt_optimizer.generate.schema import LayoutMode, PlateSpec
from plt_optimizer.generate.tool_options import normalize_tool_options, tool_options_key

ROWS = LayoutMode.ROWS
SLOW_BORDERS: Dict[str, Any] = {"cutting_velocity": {"borders_holes": 0.3}}
FAST_BORDERS: Dict[str, Any] = {"cutting_velocity": {"borders_holes": 0.8}}


def _block(declared: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Normalize a declaration the way resolution does before packing."""
    return normalize_tool_options(declared)


def _label(
    label_id: str = "lbl",
    width: float = 2.0,
    height: float = 1.0,
    count: int = 1,
    tool_options: Optional[Dict[str, Any]] = None,
    material: Optional[str] = None,
) -> ResolvedLabel:
    """Build a minimal resolved label, optionally declaring a tool block."""
    return ResolvedLabel(
        id=label_id,
        count=count,
        width=width,
        height=height,
        margin=0.0,
        h_margin=0.0,
        v_margin=0.0,
        tool_options=tool_options,
        material=material,
        content=[
            ResolvedTextLine(
                text="X",
                nominal_text_height=0.5,
                toolpath_text_height=0.47,
                cutter_diameter=0.03,
                character_spacing=0.0,
                line_spacing=0.0,
            )
        ],
    )


def _entry(label: ResolvedLabel, index: int = 0) -> Any:
    """Return the packing entry of one unrolled label.

    An entry is ``(pack_width, pack_height, (rect_id, source_label, width,
    sequence))``; the group key reads the label out of the payload.
    """
    width, height, rect_id, _source = unroll_labels([label])[index]
    return (width, height, (rect_id, label, width, index))


def _ids(plate: Any) -> List[str]:
    return sorted(packed.source_label.id for packed in plate.labels)


class TestGroupKey:
    def test_declaration_order_does_not_split_a_group(self) -> None:
        """Two spellings of one set of commands are one packing group."""
        first_block = normalize_tool_options({"z_axis_speed": 20, **SLOW_BORDERS})
        second_block = normalize_tool_options({**SLOW_BORDERS, "z_axis_speed": 20})
        first = _entry_group_key(_entry(_label("a", tool_options=first_block)))
        second = _entry_group_key(_entry(_label("b", tool_options=second_block)))
        assert first == second

    def test_undeclared_labels_share_the_baseline_signature(self) -> None:
        keys = {
            _entry_group_key(_entry(_label("a"))),
            _entry_group_key(_entry(_label("b"))),
        }
        assert len(keys) == 1
        assert keys.pop() == (None, ())

    def test_a_partial_declaration_is_its_own_group(self) -> None:
        scalar = tool_options_key(normalize_tool_options({"cutting_velocity": 0.5}))
        partial = tool_options_key(
            normalize_tool_options({"cutting_velocity": {"borders_holes": 0.5}})
        )
        assert scalar != partial

    def test_a_full_scalar_matches_its_fully_keyed_form(self) -> None:
        assert tool_options_key(normalize_tool_options({"cutting_velocity": 0.5})) == (
            tool_options_key(
                normalize_tool_options({"cutting_velocity": {"text": 0.5, "borders_holes": 0.5}})
            )
        )

    def test_an_integer_and_a_float_are_one_signature(self) -> None:
        assert tool_options_key(normalize_tool_options({"z_axis_speed": 20})) == (
            tool_options_key(normalize_tool_options({"z_axis_speed": 20.0}))
        )

    def test_the_signature_is_json_friendly(self) -> None:
        key = tool_options_key(normalize_tool_options({"cutting_velocity": {"text": 0.5}}))
        assert json.loads(json.dumps([list(triple) for triple in key])) == [
            ["cutting_velocity", "text", 0.5]
        ]

    def test_the_material_axis_is_part_of_the_key(self) -> None:
        acrylic = _entry_group_key(_entry(_label("a", material="acrylic")))
        plain = _entry_group_key(_entry(_label("b")))
        assert acrylic != plain
        assert acrylic[0] == "acrylic"

    def test_a_plate_claims_the_group_it_declares(self) -> None:
        plate = PlateSpec(id="p1", width=6.0, height=4.0, tool_options=SLOW_BORDERS)
        label = _label("a", tool_options=dict(SLOW_BORDERS))
        assert _plate_group_key(plate) == _entry_group_key(_entry(label))

    def test_a_plate_declaring_nothing_is_claimable_by_any_group(self) -> None:
        assert _plate_group_key(PlateSpec(id="p1", width=6.0, height=4.0)) == (None, ())

    def test_split_groups_entries_by_both_axes(self) -> None:
        groups = _split_material_entries(
            [
                _entry(_label("a", material="acrylic", tool_options=SLOW_BORDERS)),
                _entry(_label("b", material="acrylic", tool_options=FAST_BORDERS)),
                _entry(_label("c", material="delrin", tool_options=SLOW_BORDERS)),
                _entry(_label("d")),
            ]
        )
        assert len(groups) == 4


class TestBinNaming:
    def test_the_baseline_group_keeps_its_historical_token(self) -> None:
        assert _tool_bin_token(None) == ""
        assert _material_bin_prefix("wk", None) == "wk_"

    def test_a_tool_split_group_gets_a_stable_token(self) -> None:
        first = _tool_bin_token(SLOW_BORDERS)
        assert first == _tool_bin_token(dict(SLOW_BORDERS))
        assert first != _tool_bin_token(FAST_BORDERS)
        assert first.startswith("opt")

    def test_the_token_keeps_material_prefixes_apart(self) -> None:
        assert _material_bin_prefix("wk", SLOW_BORDERS) != _material_bin_prefix("wk", FAST_BORDERS)


class TestToolOptionGrouping:
    def test_labels_sharing_a_block_share_a_plate(self) -> None:
        plates = generate_layout(
            [_label("a", tool_options=SLOW_BORDERS), _label("b", tool_options=dict(SLOW_BORDERS))],
            [PlateSpec(id="p1", width=12.0, height=12.0)],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 1
        assert _ids(plates[0]) == ["a", "b"]
        assert plates[0].tool_options == SLOW_BORDERS

    def test_undeclared_labels_share_a_plate_and_carry_no_block(self) -> None:
        plates = generate_layout(
            [_label("a"), _label("b")],
            [PlateSpec(id="p1", width=12.0, height=12.0)],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 1
        assert plates[0].tool_options is None

    def test_labels_with_different_speeds_land_on_different_plates(self) -> None:
        plates = generate_layout(
            [_label("fast", tool_options=FAST_BORDERS), _label("slow", tool_options=SLOW_BORDERS)],
            [
                PlateSpec(id="p1", width=12.0, height=12.0),
                PlateSpec(id="p2", width=12.0, height=12.0),
            ],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 2
        by_group = {tuple(_ids(plate)): tool_options_key(plate.tool_options) for plate in plates}
        assert by_group == {
            ("fast",): tool_options_key(FAST_BORDERS),
            ("slow",): tool_options_key(SLOW_BORDERS),
        }

    def test_a_declaration_splits_one_material_into_two_plates(self) -> None:
        plates = generate_layout(
            [
                _label("a", material="acrylic", tool_options=SLOW_BORDERS),
                _label("b", material="acrylic", tool_options=FAST_BORDERS),
            ],
            [
                PlateSpec(id="p1", width=12.0, height=12.0),
                PlateSpec(id="p2", width=12.0, height=12.0),
            ],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 2
        assert {plate.material for plate in plates} == {"acrylic"}

    def test_a_plate_declaring_a_block_joins_exactly_that_group(self) -> None:
        plates = generate_layout(
            [
                _label("slow", tool_options=SLOW_BORDERS),
                _label("fast", tool_options=FAST_BORDERS),
            ],
            [
                PlateSpec(id="p_slow", width=12.0, height=12.0, tool_options=SLOW_BORDERS),
                PlateSpec(id="p_fast", width=12.0, height=12.0, tool_options=FAST_BORDERS),
            ],
            allow_rotation=False,
            layout=ROWS,
        )
        by_id = {plate.plate_id: plate for plate in plates}
        assert _ids(by_id["p_slow"]) == ["slow"]
        assert _ids(by_id["p_fast"]) == ["fast"]
        assert tool_options_key(by_id["p_slow"].tool_options) == tool_options_key(SLOW_BORDERS)

    def test_a_declaring_plate_never_takes_the_baseline_group(self) -> None:
        with pytest.raises(LayoutFitError, match="no plate to pack onto"):
            generate_layout(
                [_label("plain"), _label("slow", tool_options=SLOW_BORDERS)],
                [PlateSpec(id="p1", width=12.0, height=12.0, tool_options=SLOW_BORDERS)],
                allow_rotation=False,
                layout=ROWS,
            )

    def test_a_label_declaring_more_than_its_plate_is_a_group_of_its_own(self) -> None:
        """A superset block is a different set of commands, so it needs a sheet."""
        with pytest.raises(LayoutFitError, match="no plate to pack onto"):
            generate_layout(
                [_label("a", tool_options={**SLOW_BORDERS, "dwell_time": {"text": 3}})],
                [PlateSpec(id="p1", width=12.0, height=12.0, tool_options=SLOW_BORDERS)],
                allow_rotation=False,
                layout=ROWS,
            )

    def test_an_undeclared_plate_joins_the_first_group_it_packs(self) -> None:
        plates = generate_layout(
            [_label("slow", tool_options=SLOW_BORDERS), _label("plain")],
            [
                PlateSpec(id="p1", width=12.0, height=12.0),
                PlateSpec(id="p2", width=12.0, height=12.0),
            ],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 2
        assert sorted(tool_options_key(plate.tool_options) for plate in plates) == sorted(
            [tool_options_key(SLOW_BORDERS), ()]
        )

    def test_the_split_survives_automatic_plate_ids(self) -> None:
        """Unbounded mode allocates its own plates, so groups need distinct bins."""
        plates = generate_layout(
            [_label("fast", tool_options=FAST_BORDERS), _label("slow", tool_options=SLOW_BORDERS)],
            None,
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 2
        assert len({plate.plate_id for plate in plates}) == 2

    def test_a_job_without_declarations_is_grouped_as_one(self) -> None:
        plates = generate_layout(
            [_label("a", count=2), _label("b")],
            [PlateSpec(id="p1", width=12.0, height=12.0)],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 1
        assert _ids(plates[0]) == ["a", "a", "b"]


class TestToolOptionCapacity:
    def test_more_groups_than_plates_reports_the_shortage(self) -> None:
        with pytest.raises(LayoutFitError, match="no plate to pack onto") as excinfo:
            generate_layout(
                [
                    _label("fast", tool_options=FAST_BORDERS),
                    _label("slow", tool_options=SLOW_BORDERS),
                ],
                [PlateSpec(id="p1", width=12.0, height=12.0, tool_options=SLOW_BORDERS)],
                allow_rotation=False,
                layout=ROWS,
            )
        assert "tool options" in str(excinfo.value)

    def test_the_message_quotes_the_declaration(self) -> None:
        with pytest.raises(LayoutFitError) as excinfo:
            generate_layout(
                [_label("fast", tool_options=FAST_BORDERS)],
                [PlateSpec(id="p1", width=12.0, height=12.0, tool_options=SLOW_BORDERS)],
                allow_rotation=False,
                layout=ROWS,
            )
        assert "cutting_velocity borders_holes=0.8" in str(excinfo.value)

    def test_a_material_only_shortage_stays_about_material(self) -> None:
        with pytest.raises(LayoutFitError) as excinfo:
            generate_layout(
                [_label("a", material="acrylic"), _label("b", material="delrin")],
                [PlateSpec(id="p1", width=12.0, height=12.0, material="acrylic")],
                allow_rotation=False,
                layout=ROWS,
            )
        assert "tool options" not in str(excinfo.value)


class TestDescribeBlock:
    def test_the_baseline_reads_as_a_baseline(self) -> None:
        assert _describe_tool_block(None) == "the job baseline (no tool_options)"
        assert _describe_tool_block({}) == "the job baseline (no tool_options)"

    def test_numbers_render_compactly(self) -> None:
        assert _describe_tool_block({"cutting_velocity": {"borders_holes": 0.30}}) == (
            "cutting_velocity borders_holes=0.3"
        )

    def test_the_description_is_order_independent(self) -> None:
        first = _describe_tool_block({"z_axis_speed": {"text": 20}, **SLOW_BORDERS})
        second = _describe_tool_block({**SLOW_BORDERS, "z_axis_speed": {"text": 20}})
        assert first == second

    def test_a_full_scalar_describes_both_classes(self) -> None:
        assert _describe_tool_block(normalize_tool_options({"cutting_velocity": 0.3})) == (
            "cutting_velocity text=0.3; cutting_velocity borders_holes=0.3"
        )


class TestMultiCopyLabels:
    def test_the_copies_keep_the_block(self) -> None:
        """Copies of one label engrave identically, so they stay one group."""
        plates = generate_layout(
            [_label("a", count=3, tool_options=SLOW_BORDERS)],
            [PlateSpec(id="p1", width=12.0, height=12.0)],
            allow_rotation=False,
            layout=ROWS,
        )
        assert plates[0].tool_options == SLOW_BORDERS

    def test_copies_of_a_declaration_stay_one_group(self) -> None:
        plates = generate_layout(
            [
                _label("a", count=3, tool_options=SLOW_BORDERS),
                _label("b", tool_options=SLOW_BORDERS),
            ],
            [PlateSpec(id="p1", width=12.0, height=12.0)],
            allow_rotation=False,
            layout=ROWS,
        )
        assert len(plates) == 1
        assert len(plates[0].labels) == 4
