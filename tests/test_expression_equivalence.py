"""Expression / decimal twin fixtures: one job, two spellings, one output.

Why this module exists
----------------------
The per-surface tests (``test_expr_fields.py``, ``test_markup_expressions.py``,
``test_tool_options_expressions.py``) each prove that ONE surface evaluates a
math expression. None of them can prove the surfaces AGREE: a change that keeps
evaluating in the schema but stringifies the raw YAML value in the cascade, the
report writer, or an exporter passes every one of them. This module pins the
whole ``generate`` pipeline instead: ``tests_deps/expr_twin_expression_spec.yaml``
(shop-floor fractions) and ``tests_deps/expr_twin_decimal_spec.yaml`` (the same
job in plain decimals) must engrave the same label.

Why the comparison is split in two
----------------------------------
Measured on 2026-12-01 across 10 fresh, unpinned-``PYTHONHASHSEED`` processes,
four ``generate`` calls each: the per-cutter ``*_txt_`` files are byte-identical
for a given spec, so the twin claim is asserted as byte identity there. The
plate borders/holes file (``*_bh_*.plt``) is NOT byte-stable run to run: the same
spec, twice in one process, lands the label at 5.09in once and 4.70in the next,
so its bytes differ while its geometry does not. Comparing that file's bytes
would be a permanently flaky test, and pinning the seed does not help -- the
variation is per call, not per process. So ``*_bh_`` is compared with a
translation-invariant signature (every stroke reduced to segment deltas and
arc radii relative to its own start point), which pins exactly what the
expressions feed -- hole diameter, hole count, border size -- and ignores where
the packer put the label. ``test_text_path_is_self_consistent`` guards the
premise that the ``*_txt_`` byte comparison rests on.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
import yaml

from plt_optimizer.cli.generate import run as generate_run
from plt_optimizer.core.expression import coerce_number, evaluate_expression
from plt_optimizer.core.parser import PLTParser
from plt_optimizer.generate.schema import JobSpec

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests_deps"
EXPR_SPEC = FIXTURES / "expr_twin_expression_spec.yaml"
DECIMAL_SPEC = FIXTURES / "expr_twin_decimal_spec.yaml"
TOOLS_JSON = REPO_ROOT / "tools.json"
# The shop config is what makes an engraver header exist at all: the CLI's
# ``job_config=None`` means "no registry", and ``generate_tool_option_headers``
# then returns nothing, so a run without it cannot pin the tool_options seam.
JOB_CONFIG = REPO_ROOT / "job-config.json"

# A markup tag argument is a non-whitespace run, so an expression in a tag has
# no spaces around it; only these numeric tags need normalizing in the twin check.
_NUMERIC_TAG = re.compile(r"<(scale|sup|sub|c|cb|space):([^>]+)>")


@dataclass(frozen=True)
class _Run:
    """One ``generate`` invocation: its per-cutter PLT bytes and report."""

    root: Path
    files: Dict[str, bytes]
    report: Dict[str, object]

    def txt_files(self) -> Dict[str, bytes]:
        return {name: data for name, data in self.files.items() if "_txt_" in name}

    def path(self, needle: str) -> Path:
        matches = sorted(p for p in (self.root / "plt").glob("*.plt") if needle in p.name)
        assert len(matches) == 1, f"expected one *{needle}* plt, got {[m.name for m in matches]}"
        return matches[0]


def _generate(spec: Path, outdir: Path) -> _Run:
    """Run the real CLI generate path (no plots) and collect its artifacts."""
    args = argparse.Namespace(
        spec=spec,
        jobset=None,
        output=outdir,
        verbose=False,
        no_plots=True,
        default_plots=False,
        tools=TOOLS_JSON,
        job_config=JOB_CONFIG,
        fast_mode=False,
    )
    code = generate_run(args)
    assert code == 0, f"generate failed for {spec.name} (exit {code})"
    files = {p.name: p.read_bytes() for p in sorted((outdir / "plt").glob("*.plt"))}
    assert files, f"{spec.name} produced no PLT files"
    report_path = outdir / "generation_report" / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    return _Run(root=outdir, files=files, report=report)


@pytest.fixture(scope="module")
def twin(tmp_path_factory: pytest.TempPathFactory) -> Tuple[_Run, _Run]:
    """Generate both twins once per module (expression first, decimals second)."""
    root = tmp_path_factory.mktemp("expr_twin")
    return _generate(EXPR_SPEC, root / "expr"), _generate(DECIMAL_SPEC, root / "decimal")


@pytest.fixture(scope="module")
def expr_twice(tmp_path_factory: pytest.TempPathFactory) -> Tuple[_Run, _Run]:
    """The expression spec generated twice, in this process, for self-consistency."""
    root = tmp_path_factory.mktemp("expr_twin_self")
    return _generate(EXPR_SPEC, root / "a"), _generate(EXPR_SPEC, root / "b")


def _load_spec(path: Path) -> JobSpec:
    return JobSpec.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))["job"])


def _content_texts(spec: JobSpec) -> List[str]:
    """Glyph text of every content entry (entries without text carry none)."""
    return [entry.text for entry in spec.content or [] if entry.text is not None]


def _normalized_content(spec: JobSpec) -> List[str]:
    """Content text with numeric tag arguments evaluated to their decimal."""
    return [_normalize_markup(text) for text in _content_texts(spec)]


def _normalize_markup(text: str) -> str:
    """Rewrite numeric tag arguments to their evaluated decimal.

    A tag argument is glyph text, not a schema field, so ``<scale:3/4>`` and
    ``<scale:0.75>`` are two spellings of one instruction and must compare equal
    while the characters around them must not be touched.
    """

    def replace(match: re.Match[str]) -> str:
        return f"<{match.group(1)}:{evaluate_expression(match.group(2))!r}>"

    return _NUMERIC_TAG.sub(replace, text)


def _stroke_signature(path: object) -> _Shape:
    """Translation-invariant shape of one stroke path.

    Each segment becomes deltas from its own start point (plus arc radius,
    center offset and sweep), so moving a label across the plate cannot change
    the signature while a different hole diameter, hole count, border size, or
    point count can.
    """
    signature: List[Tuple[object, ...]] = []
    for segment in path.segments:  # type: ignore[attr-defined]
        start = segment.start
        entry: Tuple[object, ...] = (
            type(segment).__name__,
            bool(segment.is_cutting),
            round(segment.end.x - start.x, 6),
            round(segment.end.y - start.y, 6),
        )
        center = getattr(segment, "center", None)
        if center is not None:
            entry += (
                round(center.x - start.x, 6),
                round(center.y - start.y, 6),
                round(segment.radius, 6),
                round(segment.sweep_angle, 6),
            )
        signature.append(entry)
    return tuple(signature)


_Shape = Tuple[Tuple[object, ...], ...]


def _shape_multiset(plt_path: Path) -> Counter[_Shape]:
    document = PLTParser().parse_file(plt_path)
    return Counter(_stroke_signature(path) for path in document.stroke_paths)


class TestTwinFixturePair:
    """The pair must stay a twin: same job, two spellings, field for field."""

    def test_twin_pair_is_a_true_twin(self) -> None:
        """Every evaluated field agrees, so the output tests compare twins.

        ``tool_options`` and markup tag arguments are the two places a raw
        spelling legitimately survives in the model -- ``tool_options`` values
        are evaluated at consumption (in ``tool_options``' clamp helpers) and a
        tag argument is glyph text -- so they are compared after evaluation.
        """
        expr, decimal = _load_spec(EXPR_SPEC), _load_spec(DECIMAL_SPEC)

        assert expr.count == decimal.count == 3  # count: 5/2 rounds to three copies
        for field in sorted(expr.model_fields_set | decimal.model_fields_set):
            if field in {"tool_options", "content"}:
                continue
            assert getattr(expr, field) == getattr(decimal, field), f"twin drifted: {field}"

        # tool_options: A keeps the raw strings, B the numbers; both evaluate to
        # the same values the clamps will emit.
        assert expr.tool_options is not None and decimal.tool_options is not None
        for key, decimal_value in decimal.tool_options.items():
            assert coerce_number(expr.tool_options[key]) == pytest.approx(decimal_value), key

        # content: glyph text is identical except for numeric tag arguments.
        assert _normalized_content(expr) == _normalized_content(decimal)
        assert any("7/8" in text for text in _content_texts(expr))
        assert any("7/8" in text for text in _content_texts(decimal))

    def test_fixture_spellings_are_what_the_tests_claim(self) -> None:
        """Guard the fixtures themselves: A is expressions, B is decimals."""
        expr_text = EXPR_SPEC.read_text(encoding="utf-8")
        decimal_text = DECIMAL_SPEC.read_text(encoding="utf-8")
        assert "width: 3 + 1/2" in expr_text
        assert "sqrt(2)/4" in expr_text
        assert "count: 5/2" in expr_text
        assert "width: 3.5" in decimal_text
        assert "0.3535533905932738" in decimal_text
        assert "count: 3" in decimal_text
        for expression in ("3 + 1/2", "count: 5/2", "sqrt(2)/4", "150/2"):
            assert expression not in decimal_text.split("job:")[1].split("content:")[0]
        # Decimal B carries no expression, and A is not secretly decimal.
        assert "width: 3.5" not in expr_text


# Per-run identity: auto label ids are ``uuid4`` per call, so the ``by_label``
# breakdowns re-key every run while the counts under them stay put.
_VOLATILE_USAGE_KEYS = frozenset({"label_id", "spec_id"})

# Measured 2026-12-01 on the twin pair: 21 of 349 usage leaves differ, and all
# 21 are under ``distance`` / ``time`` / ``travels``. Those are measured from the
# emitted files *and* attributed to slots, so they move with the label's
# placement (``by_class.unattributed`` included) -- the same per-call placement
# variation that makes the borders/holes PLT byte-unstable. The families below
# are counts and areas: what the expressions actually feed.
_USAGE_TWIN_KEYS = ("labels", "characters", "holes", "material", "weight")


def _stable_usage(usage: object) -> object:
    """Usage block with per-run identity stripped from every nesting level.

    Auto label ids are ``uuid4`` per call, so ``usage.by_label`` entries are
    re-keyed every run; the counts and distances under them are what a twin
    comparison can pin.
    """
    if isinstance(usage, dict):
        return {
            key: _stable_usage(value)
            for key, value in usage.items()
            if key not in _VOLATILE_USAGE_KEYS
        }
    if isinstance(usage, list):
        return [_stable_usage(value) for value in usage]
    return usage


class TestTwinOutput:
    """The seam the per-surface tests cannot reach: the emitted artifacts."""

    def test_txt_plts_are_byte_identical(self, twin: Tuple[_Run, _Run]) -> None:
        """Fractions and their decimals draw the same strokes, byte for byte."""
        expr, decimal = twin
        assert set(expr.txt_files()) == set(decimal.txt_files())
        assert expr.txt_files(), "the fixture produced no *_txt_ cutter file"
        for name, data in expr.txt_files().items():
            assert data == decimal.txt_files()[name], f"{name} differs"

    def test_bh_file_exists_for_both_twins(self, twin: Tuple[_Run, _Run]) -> None:
        expr, decimal = twin
        expr_bh = expr.path("_bh_")
        decimal_bh = decimal.path("_bh_")
        assert expr_bh.name == decimal_bh.name

    def test_hole_and_border_geometry_matches_ignoring_placement(
        self, twin: Tuple[_Run, _Run]
    ) -> None:
        """Diameter 1/16 == 0.0625, 3 copies, same borders -- position aside.

        The borders/holes file is the one artifact whose absolute placement
        varies per call (see this module's docstring), so geometry is compared
        as a translation-invariant multiset of stroke shapes.
        """
        expr, decimal = twin
        expr_shapes = _shape_multiset(expr.path("_bh_"))
        decimal_shapes = _shape_multiset(decimal.path("_bh_"))
        assert sum(expr_shapes.values()) == sum(decimal_shapes.values())
        assert expr_shapes == decimal_shapes

    def test_engraver_commands_carry_the_evaluated_values(self, twin: Tuple[_Run, _Run]) -> None:
        """The tool_options seam, end to end: VS0.75 / ZO75 in both spellings.

        ``tool_options`` values are evaluated at consumption (the clamp helpers),
        not by the schema, so the device commands in the emitted file are the
        only place the expression's value is observable.
        """
        expr, decimal = twin
        for run, label in ((expr, "expression"), (decimal, "decimal")):
            text = run.path("_txt_").read_text(encoding="ascii", errors="replace")
            bh = run.path("_bh_").read_text(encoding="ascii", errors="replace")
            header = text + bh
            # cutting_velocity is the HPGL velocity command; dwell_time is a
            # generic code option, so it is emitted as ``ZO<code>,<value>``
            # (job-config.json gives dwell_time code 124).
            assert "VS0.75;" in header, f"{label} twin lost the evaluated velocity"
            assert "ZO124,75;" in header, f"{label} twin lost the evaluated dwell time"

    def test_usage_totals_match(self, twin: Tuple[_Run, _Run]) -> None:
        """Counts and areas agree; placement-derived distance/time is excluded."""
        expr, decimal = twin
        assert expr.report.get("usage") is not None
        expr_usage = _stable_usage(expr.report["usage"])
        decimal_usage = _stable_usage(decimal.report["usage"])
        assert isinstance(expr_usage, dict) and isinstance(decimal_usage, dict)
        picked = {key: expr_usage[key] for key in _USAGE_TWIN_KEYS}
        assert picked == {key: decimal_usage[key] for key in _USAGE_TWIN_KEYS}

    def test_hole_geometry_used_the_evaluated_diameter(self, twin: Tuple[_Run, _Run]) -> None:
        """``holes: 1/16`` drilled 0.0625in, four corners x three copies."""
        expr, _ = twin
        usage = expr.report["usage"]
        assert isinstance(usage, dict)
        holes = usage["holes"]
        assert isinstance(holes, dict)
        assert holes["total"] == 12
        assert holes["by_diameter"] == [
            {"diameter": 0.0625, "engraved_diameter": 0.0625, "count": 12}
        ]


class TestSelfConsistency:
    """Guard the premise the byte comparison rests on."""

    def test_text_path_is_self_consistent(self, expr_twice: Tuple[_Run, _Run]) -> None:
        """The same spec, twice in one process, draws the same text strokes.

        If this ever fails, the ``*_txt_`` byte identity asserted above stops
        meaning anything and the comparison has to move to the translation-
        invariant signature used for the borders/holes file.
        """
        first, second = expr_twice
        assert first.txt_files() == second.txt_files()
