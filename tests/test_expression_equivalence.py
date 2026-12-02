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

Why every artifact is compared byte for byte
-------------------------------------------
Every PLT this pipeline emits is byte-pinned, for both twins and across repeated
runs of one spec. That used to be impossible: measured on 2026-12-01, the plate
borders/holes file changed bytes between two calls of one spec, so geometry had
to be compared with a translation-invariant signature. The cause was the
unseeded stochastic TSP strategies, fixed on 2026-12-02 (see ``docs/DONE.md`` and
``tests/test_generate_determinism.py``); the signature machinery is gone with it.

The only run-volatile content left is identity: auto label ids are ``uuid4`` per
call, so the report's ``label_id`` / ``spec_id`` keys, the ``placements`` lists
derived from them, and the absolute output ``path`` of each measured file are
stripped before the report is compared (``_VOLATILE_USAGE_KEYS``). Everything
else -- including the measured ``distance`` / ``time`` / ``travels`` families --
must agree, and does (measured 2026-12-02 after the fix: 5 of 333 usage leaves
differ, all five of them the identity/path keys stripped below).
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest
import yaml

from plt_optimizer.cli.generate import run as generate_run
from plt_optimizer.core.expression import coerce_number, evaluate_expression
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


# Per-run plumbing: ``distance.files[].path`` is the absolute path of this run's
# output directory, which says nothing about the job.
_VOLATILE_USAGE_KEYS = frozenset({"path"})

# Every top-level family of the usage block. Measured 2026-12-02 (after the
# determinism fix), the twins agree on all of them -- including ``distance``,
# ``time`` and ``travels``, the families derived from the emitted toolpath. Before
# the fix those three carried 21 of 349 leaves that moved with the run.
_USAGE_TWIN_KEYS = (
    "labels",
    "characters",
    "holes",
    "material",
    "weight",
    "distance",
    "time",
    "layout",
)


def _stable_usage(usage: object) -> object:
    """Usage block with the per-run output paths stripped from every level.

    Everything else is pinned, label identity included: the ids are a digest of
    the label's content, so the twins - one job authored in two notations - share
    their ``by_label`` / ``by_spec`` / ``by_material`` keys, and the whole
    accounting block is comparable. Identity used to be a fresh ``uuid4`` per
    call, which forced this comparison to strip ``label_id`` / ``spec_id`` /
    ``placements`` and left the shop's join keys unpinned.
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

    def test_bh_file_is_byte_identical(self, twin: Tuple[_Run, _Run]) -> None:
        """Diameter 1/16 == 0.0625, 3 copies, same borders -- bytes, not shapes.

        Borders, holes, and the label's position on the plate are all pinned by
        the file's bytes. This is the assertion that used to be impossible: the
        borders/holes file was byte-unstable run to run while the stochastic TSP
        strategies were unseeded (``docs/DONE.md``), which made it the canary for
        any loss of determinism.
        """
        expr, decimal = twin
        expr_bh = expr.path("_bh_")
        decimal_bh = decimal.path("_bh_")
        assert expr_bh.name == decimal_bh.name
        assert expr_bh.read_bytes() == decimal_bh.read_bytes()

    def test_all_plts_are_byte_identical_between_self_runs(
        self, expr_twice: Tuple[_Run, _Run]
    ) -> None:
        """One spec, generated twice in one process, emits identical bytes.

        The in-process half of the determinism contract (the subprocess half is
        ``tests/test_generate_determinism.py``). Comparing the whole ``plt/`` set
        rather than only ``*_txt_`` catches a regression in the plate files, whose
        instability was the original symptom.
        """
        first, second = expr_twice
        assert set(first.files) == set(second.files)
        for name, data in first.files.items():
            assert data == second.files[name], f"{name} is not deterministic"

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
        """Counts, areas, distances, and times agree between the twins."""
        expr, decimal = twin
        assert expr.report.get("usage") is not None
        expr_usage = _stable_usage(expr.report["usage"])
        decimal_usage = _stable_usage(decimal.report["usage"])
        assert isinstance(expr_usage, dict) and isinstance(decimal_usage, dict)
        picked = {key: expr_usage[key] for key in _USAGE_TWIN_KEYS}
        assert picked == {key: decimal_usage[key] for key in _USAGE_TWIN_KEYS}

    def test_label_identity_keys_match_between_twins(self, twin: Tuple[_Run, _Run]) -> None:
        """The shop's join keys are shared: the two notations are one label.

        Identity is a digest of evaluated content, so ``by_label`` / ``by_spec`` /
        ``by_material`` and the ``spec_id`` the per-label distance and time rows
        carry are identical between the twins. Pinned separately from
        :meth:`test_usage_totals_match` so a regression names label identity
        instead of surfacing as a diff over the whole usage block.
        """
        expr, decimal = twin
        expr_usage = expr.report["usage"]
        decimal_usage = decimal.report["usage"]
        assert isinstance(expr_usage, dict) and isinstance(decimal_usage, dict)

        def keys(usage: object) -> Set[str]:
            """Every label / spec / placement id anywhere in the accounting block.

            Walked rather than addressed by path: the rows are keyed on identity
            all over the block (``distance.by_label[].label_id`` is a placement,
            ``time.by_spec[].label_id`` a spec, ``characters.by_label`` a spec),
            and a pin of identity should not be coupled to that shape.
            """
            found: Set[str] = set()

            def walk(node: object) -> None:
                if isinstance(node, dict):
                    for key, value in node.items():
                        if key in ("label_id", "spec_id"):
                            found.add(str(value))
                        elif key == "placements" and isinstance(value, list):
                            found.update(str(item) for item in value)
                        else:
                            walk(value)
                elif isinstance(node, list):
                    for item in node:
                        walk(item)

            walk(usage)
            return found

        assert keys(expr_usage) == keys(decimal_usage)
        assert all(key.startswith("label_") for key in keys(expr_usage)), keys(expr_usage)

    def test_layout_fingerprints_match_between_twins(self, twin: Tuple[_Run, _Run]) -> None:
        """The join GATE agrees too, not just the keys it guards.

        ``layout.by_plate[].fingerprint`` digests the placement slots that
        ``distance.by_label`` was attributed through. Two notations of one job
        pack identically, so the fingerprints must match - which is what licenses
        an accountant to diff the per-label travel between them at all.
        """
        expr, decimal = twin

        def fingerprints(usage: object) -> Dict[str, object]:
            """``{plate_number: fingerprint}`` from the layout block."""
            assert isinstance(usage, dict)
            layout = usage["layout"]
            assert isinstance(layout, dict)
            rows = layout["by_plate"]
            assert isinstance(rows, list)
            return {str(row["plate"]): row["fingerprint"] for row in rows}

        expr_fingerprints = fingerprints(expr.report["usage"])
        assert expr_fingerprints == fingerprints(decimal.report["usage"])
        # A real gate, not a constant: scheme-tagged, and keyed by plate (this job
        # packs to a single sheet; per-plate distinctness is pinned in
        # tests/test_usage_stats.py).
        assert expr_fingerprints, expr_fingerprints
        assert all(str(value).startswith("lay_") for value in expr_fingerprints.values())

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

        Kept separate from ``test_all_plts_are_byte_identical_between_self_runs``
        because it is the narrower claim: if the full-set test fails on a plate
        file, this one says whether the engraved text itself is still stable.
        """
        first, second = expr_twice
        assert first.txt_files() == second.txt_files()
