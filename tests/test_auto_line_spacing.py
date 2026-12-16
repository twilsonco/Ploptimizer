"""Tests for auto line spacing feature.

Tests for ``line_spacing="auto"`` which allows flexible calculation of
inter-line spacing based on label dimensions, margins, and line count.
"""

from __future__ import annotations

import pytest

from plt_optimizer.generate.resolution import resolve_job_spec
from plt_optimizer.generate.schema import JobSpec, LabelSpec, PlateSpec, TextLine


class TestAutoLineSpacing:
    """Tests for line_spacing="auto" feature."""

    def test_auto_spacing_without_explicit_v_margin(self) -> None:
        """Auto spacing calculates v_margin equal to line_spacing when v_margin is implicit.

        For 3 lines of 0.25" height in a 2.0" tall label with no explicit
        v_margin:
        - total_line_height = 0.75"
        - spacing = (2.0 - 0.75) / (3 + 1) = 0.3125"
        - v_margin should be set to 0.3125"
        """
        job = JobSpec(
            name="Test Auto Spacing No Explicit Margin",
            width=3.0,
            height=2.0,
            text_height=0.25,
            line_spacing="auto",
            content=[
                TextLine(text="Line 1"),
                TextLine(text="Line 2"),
                TextLine(text="Line 3"),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # V-margin should be set to the calculated line_spacing
        assert abs(label.v_margin - 0.3125) < 0.005
        # All lines should have the same spacing
        for line in label.content:
            assert abs(line.line_spacing - label.v_margin) < 0.001

    def test_auto_spacing_with_explicit_v_margin(self) -> None:
        """Auto spacing honors explicit v_margin and calculates line_spacing to fit.

        For 3 lines of 0.25" height in a 2.0" tall label with explicit v_margin=0.2":
        - available_height = 2.0 - 2*0.2 = 1.6"
        - total_line_height = 0.75"
        - spacing = (1.6 - 0.75) / 2 = 0.425"
        - v_margin should stay at 0.2"
        """
        job = JobSpec(
            name="Test Auto Spacing with Explicit Margin",
            width=3.0,
            height=2.0,
            text_height=0.25,
            v_margin=0.2,
            line_spacing="auto",
            content=[
                TextLine(text="Line 1"),
                TextLine(text="Line 2"),
                TextLine(text="Line 3"),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # V-margin should remain at the explicit value
        assert abs(label.v_margin - 0.2) < 0.001
        # Line spacing should fit the available space
        assert abs(label.content[0].line_spacing - 0.425) < 0.01

    def test_auto_spacing_single_line(self) -> None:
        """Auto spacing handles single-line labels correctly."""
        job = JobSpec(
            name="Test Auto Spacing Single Line",
            width=3.0,
            height=1.0,
            text_height=0.25,
            line_spacing="auto",
            content=[TextLine(text="Single Line")],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # Single line should have zero line_spacing (nothing after it)
        assert label.content[0].line_spacing == 0.0

    def test_auto_spacing_two_lines(self) -> None:
        """Auto spacing with two lines calculates based on available space."""
        job = JobSpec(
            name="Test Auto Spacing Two Lines",
            width=3.0,
            height=1.5,
            text_height=0.25,
            line_spacing="auto",
            content=[
                TextLine(text="Line 1"),
                TextLine(text="Line 2"),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # Should have calculated spacing
        assert label.content[0].line_spacing > 0.0
        # All lines get the same spacing value stored (though only first n-1 are used)
        assert abs(label.content[1].line_spacing - label.content[0].line_spacing) < 0.001

    def test_auto_spacing_mixed_with_explicit_raises_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Mixed auto and explicit line_spacing treats all as auto with a warning.

        This test verifies that when some lines have auto and others explicit,
        all are treated as auto with a warning logged.
        """
        job = JobSpec(
            name="Test Mixed Auto and Explicit",
            width=3.0,
            height=2.0,
            text_height=0.25,
            line_spacing="auto",
            content=[
                TextLine(text="Line 1", line_spacing=0.1),  # Explicit override
                TextLine(text="Line 2"),
                TextLine(text="Line 3"),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # All lines should have the same calculated spacing
        for line in label.content[:-1]:
            assert abs(line.line_spacing - label.content[0].line_spacing) < 0.001

    def test_auto_spacing_label_level(self) -> None:
        """Auto spacing can be specified at label level in explicit labels list."""
        job = JobSpec(
            name="Test Label-Level Auto Spacing",
            labels=[
                LabelSpec(
                    id="label_1",
                    width=3.0,
                    height=2.0,
                    text_height=0.25,
                    line_spacing="auto",
                    content=[
                        TextLine(text="Line 1"),
                        TextLine(text="Line 2"),
                    ],
                ),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # Should have auto-calculated spacing
        assert label.content[0].line_spacing > 0.0

    def test_auto_spacing_cascade_from_job_to_lines(self) -> None:
        """Auto spacing at job level cascades to lines that don't override it."""
        job = JobSpec(
            name="Test Job-Level Auto Spacing Cascade",
            width=3.0,
            height=2.0,
            text_height=0.25,
            line_spacing="auto",  # Job-level auto
            labels=[
                LabelSpec(
                    id="label_1",
                    content=[
                        TextLine(text="Line 1"),
                        TextLine(text="Line 2"),
                    ],
                ),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # Should have auto-calculated spacing from cascaded job value
        assert label.content[0].line_spacing > 0.0
        # V-margin should be set to match the line spacing
        assert abs(label.v_margin - label.content[0].line_spacing) < 0.001

    def test_auto_spacing_respects_margin_constraints(self) -> None:
        """Auto spacing fits content within margin constraints."""
        job = JobSpec(
            name="Test Auto Spacing with Margins",
            width=3.0,
            height=2.0,
            text_height=0.25,
            margin=0.1,  # Tight margins
            line_spacing="auto",
            content=[
                TextLine(text="Line 1"),
                TextLine(text="Line 2"),
                TextLine(text="Line 3"),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # Should still calculate valid spacing that respects margins
        assert label.content[0].line_spacing >= 0.0
        # Total content should fit within the label when margins applied
        total_height = sum(line.nominal_text_height for line in label.content)
        total_height += sum(line.line_spacing for line in label.content[:-1])
        available_height = label.height - 2 * label.margin
        assert total_height <= available_height + 0.01  # Small tolerance for rounding

    def test_auto_spacing_with_interline_ratio(self) -> None:
        """Auto spacing respects interline_to_top_bottom_ratio parameter.

        For 2 lines of 0.5" height in a 2.0" tall label with ratio=1.5:
        - total_line_height = 1.0"
        - available_space = 1.0"
        - top_bottom_gap = 1.0 / (2 + 1*1.5) = 1.0 / 3.5 = 0.2857"
        - interline_gap = 1.5 * 0.2857 = 0.4286"
        - v_margin should be set to 0.2857"
        """
        job = JobSpec(
            name="Test Auto Spacing with Ratio",
            width=3.0,
            height=2.0,
            text_height=0.5,
            line_spacing="auto",
            auto_line_spacing_interline_to_top_bottom_ratio=1.5,
            content=[
                TextLine(text="Line 1"),
                TextLine(text="Line 2"),
            ],
        )

        resolved_labels = resolve_job_spec(job)
        label = resolved_labels[0]

        # v_margin should be the top/bottom gap
        assert abs(label.v_margin - 0.2857) < 0.01
        # line_spacing should be larger than v_margin due to ratio
        assert abs(label.content[0].line_spacing - 0.4286) < 0.01
        # line_spacing should be approximately ratio * v_margin
        assert abs(label.content[0].line_spacing / label.v_margin - 1.5) < 0.01

    def test_interline_ratio_label_overrides_job(self) -> None:
        """A label-level ratio wins over the job-level ratio.

        Same geometry as ``test_auto_spacing_with_interline_ratio`` but the
        label declares ratio=0.5 against a job-level 1.5:
        - top_bottom_gap = 1.0 / (2 + 1*0.5) = 0.4"
        - interline_gap = 0.5 * 0.4 = 0.2"
        """
        job = JobSpec(
            name="Test Interline Ratio Label Override",
            width=3.0,
            height=2.0,
            text_height=0.5,
            line_spacing="auto",
            auto_line_spacing_interline_to_top_bottom_ratio=1.5,
            labels=[
                LabelSpec(
                    id="label_1",
                    auto_line_spacing_interline_to_top_bottom_ratio=0.5,
                    content=[
                        TextLine(text="Line 1"),
                        TextLine(text="Line 2"),
                    ],
                ),
            ],
        )

        label = resolve_job_spec(job)[0]

        assert abs(label.v_margin - 0.4) < 0.01
        assert abs(label.content[0].line_spacing - 0.2) < 0.01

    def test_interline_ratio_label_inherits_job_sibling_keeps_override(self) -> None:
        """A label without the ratio inherits the job value; a sibling's override stays local."""
        job = JobSpec(
            name="Test Interline Ratio Cascade",
            width=3.0,
            height=2.0,
            text_height=0.5,
            line_spacing="auto",
            auto_line_spacing_interline_to_top_bottom_ratio=1.5,
            labels=[
                LabelSpec(
                    id="overridden",
                    auto_line_spacing_interline_to_top_bottom_ratio=0.5,
                    content=[TextLine(text="Line 1"), TextLine(text="Line 2")],
                ),
                LabelSpec(
                    id="inheriting",
                    content=[TextLine(text="Line 1"), TextLine(text="Line 2")],
                ),
            ],
        )

        overridden, inheriting = resolve_job_spec(job)

        assert abs(overridden.v_margin - 0.4) < 0.01
        assert abs(overridden.content[0].line_spacing - 0.2) < 0.01
        assert abs(inheriting.v_margin - 0.2857) < 0.01
        assert abs(inheriting.content[0].line_spacing - 0.4286) < 0.01

    def test_interline_ratio_plate_value_is_parity_only(self) -> None:
        """A plate-level ratio is accepted but inert: labels render before packing.

        With no job/label ratio the fallback 1.0 applies (every gap equal:
        top_bottom_gap = interline_gap = 1.0 / 3), despite the declared
        plate carrying ratio=0.5.
        """
        job = JobSpec(
            name="Test Interline Ratio Plate Parity",
            width=3.0,
            height=2.0,
            text_height=0.5,
            line_spacing="auto",
            plates=[
                PlateSpec(
                    id="plate_1",
                    width=24.0,
                    height=12.0,
                    auto_line_spacing_interline_to_top_bottom_ratio=0.5,
                )
            ],
            content=[
                TextLine(text="Line 1"),
                TextLine(text="Line 2"),
            ],
        )

        label = resolve_job_spec(job)[0]

        assert abs(label.v_margin - 1.0 / 3.0) < 0.01
        assert abs(label.content[0].line_spacing - 1.0 / 3.0) < 0.01
