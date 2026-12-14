"""Schema contract of the ``toolpath`` content item.

Pins the accepted shape (``toolpath`` + ``scale`` + ``rotation``), the
mutual exclusion against ``text``/``itemize``/``enumerate``, the declarative
gate that rejects every field which can only shape a rendered text run, the
fields that keep working on an imported item, and the ``toolpath``-only knob
gate on every other content form.

Run: pytest tests/test_toolpath_schema.py -v
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from plt_optimizer.generate.schema import (
    _TOOLPATH_INCOMPATIBLE_FIELDS,
    ContentEntry,
    JobSpec,
    LabelSpec,
)

#: A valid, distinct probe value for every gated field. The matrix test pins
#: that this dict and :data:`_TOOLPATH_INCOMPATIBLE_FIELDS` stay in step, so a
#: new gated field cannot slip into the schema untested.
GATED_FIELD_PROBES: Dict[str, Any] = {
    "font": "Helv3",
    "italic_angle": 12.0,
    "character_spacing": 0.1,
    "html_brackets": "<>",
    "kern_pos_string": "\x01",
    "kern_neg_string": "\x02",
    "kern_width_fraction": 0.5,
    "kerning_min_gap_fraction": 0.1,
    "kerning_penetration_scale": 1.0,
    "kerning_recession_scale": 1.0,
    "kerning_max_recession_fraction": 0.5,
    "kerning_window_fraction": 0.5,
    "min_glyph_width_fraction": 0.2,
    "fallback_advance_fraction": 0.5,
    "sc_scale": 0.8,
    "supersubscript_downscale": 0.6,
    "space_width_fraction": 0.5,
    "underline_offset_fraction": 0.1,
    "underline_break_clearance_fraction": 0.1,
    "underline_break_spaces": True,
    "strikethrough_offset_fraction": 0.3,
    "strikethrough_break_spaces": True,
    "target_boldness_factor": 0.25,
    "bold_boldness_multiplier": 2.0,
    "multistroke_overlap_ratio": 0.5,
    "enforce_cap_line": True,
    "v_center_chars": "ab",
    "max_h_compress": 0.9,
    "arc_preserve_compression": True,
    "h_compress_global": True,
    "h_compress_global_same_height_only": True,
    "cutter_downsize": True,
    "cutter_downsize_global": True,
    "cutter_downsize_global_job_wide": True,
    "max_cutter_downsizes": 1,
    "min_line_spacing": 1.0,
    "optimize_line_content": True,
    "optimize_line_content_max_lines": 2,
    "new_line": True,
    "placeholder": True,
    "bullet_string": "-",
    "counter_prefix": "(",
    "counter_start_index": 1,
    "counter_style": "decimal",
    "counter_suffix": ")",
    "list_marker_gap_fraction": 1.0,
}

#: Fields an imported item keeps: they act on ink (placement, spacing, cutter,
#: colour, hole clearances) or select the cutter, never on rendered glyphs.
INK_LEVEL_FIELDS: Dict[str, Any] = {
    "text_height": 0.5,
    "line_spacing": 1.25,
    "text_h_alignment": "right",
    "cutter_size": 0.09,
    "cutter_buffer_text": 0.02,
    "text_color": "red",
    "hole_text_collision_distance": 0.08,
    "min_hole_margin": 0.06,
}


def _entry(**fields: Any) -> ContentEntry:
    """Validate one content entry from raw YAML-shaped fields.

    Args:
        **fields: The entry's mapping as authored in a job spec.

    Returns:
        The validated entry.
    """
    return ContentEntry.model_validate(dict(fields))


def _error(**fields: Any) -> str:
    """Return the first validation message for a raw entry mapping.

    Args:
        **fields: The entry's mapping as authored in a job spec.

    Returns:
        The first Pydantic validation error message.

    Raises:
        AssertionError: If the mapping validates (the test expected a reject).
    """
    with pytest.raises(ValidationError) as exc_info:
        ContentEntry.model_validate(dict(fields))
    return str(exc_info.value.errors()[0]["msg"])


class TestToolpathItemAccepted:
    """The accepted shape of a ``toolpath`` entry."""

    def test_minimal_item_uses_code_defaults(self) -> None:
        """A bare path validates; scale/rotation stay unset for the loader."""
        entry = _entry(toolpath="art/logo.plt")
        assert entry.toolpath == "art/logo.plt"
        assert entry.scale is None
        assert entry.rotation is None
        assert entry.text is None

    def test_scale_and_rotation_accepted(self) -> None:
        """Shrink, enlarge and both rotation signs validate as authored."""
        for scale, rotation in ((0.5, 90.0), (3.0, -90.0), (1.0, 0.0)):
            entry = _entry(toolpath="art/logo.plt", scale=scale, rotation=rotation)
            assert (entry.scale, entry.rotation) == (scale, rotation)

    @pytest.mark.parametrize("scale", [0.01, 0.5, 1.0, 4.0, 1000.0])
    def test_scale_accepts_the_documented_range(self, scale: float) -> None:
        """Every scale at or above the documented floor validates."""
        assert _entry(toolpath="a.plt", scale=scale).scale == scale

    @pytest.mark.parametrize("scale", [0.009, 0.0, -1.0])
    def test_scale_rejects_below_the_floor(self, scale: float) -> None:
        """A scale under 0.01 (including zero and negatives) is rejected."""
        assert "greater than or equal" in _error(toolpath="a.plt", scale=scale)

    @pytest.mark.parametrize("rotation", [-359.9, -90.0, -0.001, 0.0, 0.001, 90.0, 359.9])
    def test_rotation_accepts_the_open_interval(self, rotation: float) -> None:
        """Every rotation strictly inside ``(-360, 360)`` validates."""
        assert _entry(toolpath="a.plt", rotation=rotation).rotation == pytest.approx(rotation)

    @pytest.mark.parametrize("rotation", [-360.0, 360.0, -360.1, 360.1, 720.0])
    def test_rotation_rejects_outside_the_open_interval(self, rotation: float) -> None:
        """The interval is open: exactly +/-360 (and beyond) is rejected."""
        message = _error(toolpath="a.plt", rotation=rotation)
        assert "less than 360" in message or "greater than -360" in message

    def test_path_is_trimmed(self) -> None:
        """Surrounding whitespace never reaches the filesystem."""
        assert _entry(toolpath="  art/logo.plt\n").toolpath == "art/logo.plt"

    @pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
    def test_blank_path_is_rejected(self, raw: str) -> None:
        """An empty or whitespace-only path is a hard error."""
        message = _error(toolpath=raw)
        assert "toolpath" in message.lower()

    def test_label_spec_and_yaml_round_trip(self, tmp_path: Path) -> None:
        """A label (and a whole job) accepts a toolpath item from YAML."""
        spec_path = tmp_path / "job.yaml"
        spec_path.write_text(
            """
name: toolpath-schema
width: 4.0
height: 2.0
content:
  - text: "SERIAL"
  - toolpath: art/logo.plt
    scale: 0.5
    rotation: 90
""".lstrip(),
            encoding="utf-8",
        )
        job = JobSpec.model_validate(YAML().safe_load(spec_path.read_text(encoding="utf-8")))
        assert job.content is not None
        entry = job.content[1]
        assert entry.toolpath == "art/logo.plt"
        assert entry.scale == 0.5
        assert entry.rotation == 90.0

    def test_label_model_accepts_the_item(self) -> None:
        """A single-label spec (no job wrapper) accepts the item."""
        label = LabelSpec.model_validate(
            {
                "id": "L1",
                "width": 4,
                "height": 2,
                "content": [{"toolpath": "art/logo.plt"}],
            }
        )
        assert label.content is not None
        assert label.content[0].toolpath == "art/logo.plt"


class TestToolpathItemMutualExclusion:
    """Exactly one of the four content forms."""

    def test_toolpath_with_text_is_rejected(self) -> None:
        """A path and text in one entry is ambiguous: rejected."""
        message = _error(toolpath="a.plt", text="X")
        assert "exactly one of" in message
        assert "toolpath" in message

    @pytest.mark.parametrize("block", ["itemize", "enumerate"])
    def test_toolpath_with_a_list_block_is_rejected(self, block: str) -> None:
        """A path cannot ride along with a list block."""
        message = _error(toolpath="a.plt", **{block: {"items": [{"text": "a"}]}})
        assert "exactly one of" in message

    def test_entry_with_no_form_is_rejected(self) -> None:
        """An entry carrying none of the four forms is rejected."""
        assert "exactly one of" in _error(cutter_size=0.06)

    @pytest.mark.parametrize("block", ["itemize", "enumerate"])
    def test_toolpath_inside_a_list_is_rejected(self, block: str) -> None:
        """A list item is a text line: it has no toolpath slot at all."""
        with pytest.raises(ValidationError) as exc_info:
            ContentEntry.model_validate({block: {"items": [{"toolpath": "a.plt"}]}})
        message = str(exc_info.value)
        # The item model is a plain text line: it asks for `text` at the item's
        # own path and never sees a toolpath (extra keys are forbidden there).
        assert f"{block}.items.0.text" in message
        assert "text" in message.lower()


class TestToolpathItemRejectsTextFieldMatrix:
    """Every knob that shapes a rendered text run is rejected on a toolpath."""

    @pytest.mark.parametrize("field", sorted(_TOOLPATH_INCOMPATIBLE_FIELDS))
    def test_gated_field_is_rejected(self, field: str) -> None:
        """Declaring a text-rendering field on a toolpath item fails loudly."""
        message = _error(toolpath="a.plt", **{field: GATED_FIELD_PROBES[field]})
        assert "toolpath" in message
        assert field in message

    def test_probe_matrix_covers_the_gate_exactly(self) -> None:
        """The probe matrix and the declarative gate stay in step."""
        assert set(GATED_FIELD_PROBES) == set(_TOOLPATH_INCOMPATIBLE_FIELDS)

    def test_every_gated_field_is_a_real_field(self) -> None:
        """No gated name points at a field the entry does not have."""
        assert set(_TOOLPATH_INCOMPATIBLE_FIELDS) <= set(ContentEntry.model_fields)

    def test_the_gate_is_a_declaration_not_scattered_noqas(self) -> None:
        """The gate is one named, importable tuple (the maintenance contract)."""
        assert isinstance(_TOOLPATH_INCOMPATIBLE_FIELDS, tuple)
        assert _TOOLPATH_INCOMPATIBLE_FIELDS, "the gate must name at least one field"
        assert len(set(_TOOLPATH_INCOMPATIBLE_FIELDS)) == len(_TOOLPATH_INCOMPATIBLE_FIELDS)


class TestToolpathItemKeepsInkFields:
    """The fields an imported item keeps working with."""

    @pytest.mark.parametrize("field", sorted(INK_LEVEL_FIELDS))
    def test_ink_level_field_is_accepted(self, field: str) -> None:
        """Placement, cutter, colour and clearance fields stay available."""
        entry = _entry(toolpath="a.plt", **{field: INK_LEVEL_FIELDS[field]})
        assert getattr(entry, field) is not None

    def test_text_height_selects_the_cutter_group(self) -> None:
        """A toolpath may declare a text height (its cutter group), no text."""
        entry = _entry(toolpath="a.plt", text_height=0.75)
        assert entry.text_height == 0.75
        assert entry.text is None


class TestToolpathOnlyKnobsOnOtherForms:
    """``scale``/``rotation`` belong to a toolpath entry only."""

    @pytest.mark.parametrize("knob", ["scale", "rotation"])
    def test_text_entry_rejects_the_knobs(self, knob: str) -> None:
        """A text line is sized by text_height, never by scale/rotation."""
        value = 1.0 if knob == "scale" else 45.0
        message = _error(text="X", **{knob: value})
        assert "toolpath" in message

    @pytest.mark.parametrize("block", ["itemize", "enumerate"])
    @pytest.mark.parametrize("knob", ["scale", "rotation"])
    def test_list_block_rejects_the_knobs(self, block: str, knob: str) -> None:
        """A list block has no imported geometry to size."""
        value = 1.0 if knob == "scale" else 45.0
        message = _error(**{block: {"items": [{"text": "a"}]}, knob: value})
        assert "toolpath" in message
        assert "list block" in message

    def test_yaml_rejects_scale_on_a_text_line(self) -> None:
        """The same gate fires on a spec parsed from YAML."""
        payload: Dict[str, Any] = {
            "id": "L1",
            "width": 4,
            "height": 2,
            "content": [{"text": "X", "scale": 2.0}],
        }
        with pytest.raises(ValidationError) as exc_info:
            LabelSpec.model_validate(payload)
        assert "toolpath" in str(exc_info.value)


def YAML() -> Any:
    """Return the YAML module (imported lazily so the module stays light).

    Returns:
        The ``yaml`` module.
    """
    import yaml

    return yaml


class TestToolpathGateShape:
    """Shape of the declarative gate itself."""

    def test_ink_fields_are_not_gated(self) -> None:
        """No field an imported item keeps is in the gate."""
        gated: List[str] = list(_TOOLPATH_INCOMPATIBLE_FIELDS)
        assert not (set(INK_LEVEL_FIELDS) & set(gated))

    def test_the_item_slots_are_not_gated(self) -> None:
        """The four mutually exclusive slots are gated by their own validator."""
        for slot in ("text", "itemize", "enumerate", "toolpath", "scale", "rotation"):
            assert slot not in _TOOLPATH_INCOMPATIBLE_FIELDS
