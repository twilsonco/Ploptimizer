"""Gate: no unit-test input may live under ``examples/``.

Root ``AGENTS.md`` (Fixture Location) says "Any file read by a unit test must
live in ``tests_deps/`` (adjacent to ``tests/``), never in ``examples/`` or its
subdirectories ... ``examples/`` remains user-facing sample material that is
safe to tweak". The sentence did not hold: seven places read sample material,
so editing a sample turned CI red. That is not hypothetical — editing three
lines of ``examples/job_specs/2026-07-22 sunwest.yaml`` reddened
``tests/test_job_spec_skills.py::TestGeneratedArtifacts::test_check_mode_clean``,
because a *generated* skill file was byte-mirrored from that operator sample.

Two checks, because the failure had two shapes:

* :func:`test_no_test_source_references_examples` scans every file under
  ``tests/`` for the word ``examples``. Anything not allowlisted fails, with
  the file and line quoted. The token is the bare word on purpose: a local
  variable named ``examples`` hides a fixture list just as well as a path
  literal, and a test-only name is free to rename.
* :func:`test_generated_artifacts_read_frozen_fixtures` asks the generator
  itself where it reads from, so the byte-mirror coupling cannot come back
  behind a renamed constant.

The allowlist carries the sanctioned exception — the two sample smoke
validators, whose subject under test IS the shipped samples — plus prose
mentions that only *name* a sample. Adding a site here is a deliberate act:
state the reason.
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any, List, NamedTuple, cast

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
FIXTURES = REPO_ROOT / "tests_deps"

#: The scanned token: the bare word, in any casing, anywhere in a test file.
_TOKEN = re.compile(r"\bexamples\b", re.IGNORECASE)

#: File extensions under the scan (test sources and the suite's own docs).
_SUFFIXES = frozenset({".py", ".md"})


class Allowed(NamedTuple):
    """One allowlisted reference to ``examples``.

    Attributes:
        path: Repo-relative POSIX path of the file allowed to mention it.
        line_contains: Substring that must appear on the hitting line, so the
            entry pins the *use*, not just the file.
        reason: Why this reference is legitimate. Required — an entry without
            a reason is the same hole the rule had.
    """

    path: str
    line_contains: str
    reason: str


#: The sanctioned references, grouped by purpose. Each reason is load-bearing.
_ALLOWLIST: tuple[Allowed, ...] = (
    # --- Sample smoke validators: the shipped samples ARE the subject. ---
    Allowed(
        "tests/test_job_spec_docs.py",
        "",
        "Sample smoke validator: globs every shipped example and asserts it parses / "
        "conforms to the committed JSON Schema. Self-consistency only, never byte "
        "equality with a generated artifact; skips when the directory is missing or "
        "empty, so deleting a sample is not a failure.",
    ),
    Allowed(
        "tests/test_validate_job_spec.py",
        "",
        "Sample smoke validator: runs the pre-flight gate over every shipped example. "
        "Self-consistency only; skips when the directory is missing or empty.",
    ),
    # --- The skill's OWN shipped mirrors (generated artifacts, not input). ---
    Allowed(
        "tests/test_job_spec_skills.py",
        "",
        "Every mention is the recipes skill's own mirror directory, "
        "docs/skills/engraving-jobs/recipes/examples/ — the generated artifacts this "
        "drift test pins. Not the repo's user-facing examples/.",
    ),
    # --- Handbook builder: real specs as VALID input to failure-path tests. ---
    Allowed(
        "tests/test_build_pipeline_pdf.py",
        "",
        "The builder is fed real specs so its failure paths are proven on valid input "
        "(the glyph corpus deliberately excludes examples/, and every mutation test "
        "uses written fixtures, so editing a sample cannot redden the suite); plus the "
        "skill's own recipes/examples/ mirrors, which it renders as real input.",
    ),
    # --- Prose that documents the boundary by naming the sample it left. ---
    Allowed(
        "tests/test_layout.py",
        "examples/job_specs",
        "Docstring names the real production spec its written fixture models; the test "
        "builds its labels in code and reads no file.",
    ),
    Allowed(
        "tests/test_run_integration_report.py",
        "examples/job_specs",
        "Docstring records that the job-set fixture is a byte copy of the demo set, "
        "which stays in examples/ for README.md and docs/INTEGRATION_TESTING.md.",
    ),
    Allowed(
        "tests/test_units.py",
        "``examples/``",
        "Comment records that the device-scale fixture is byte-identical to the "
        "user-facing sample of the same name.",
    ),
    Allowed(
        "tests/test_phase3_export.py",
        "examples/ex_",
        "Docstring names the reference tool's output samples whose EN/PU structure the "
        "test reproduces from data built in code; it reads no file.",
    ),
    Allowed(
        "tests/test_prose_markdown.py",
        "examples engrave tags literally",
        'English prose ("shop examples engrave tags literally"), not a path.',
    ),
    Allowed(
        "tests/test_usage_stats.py",
        "Measured on ``examples/job_specs/2026-09-28",
        "Docstring prose naming the production sample a regression was measured "
        "on before it was pinned; the test builds every input in code and reads "
        "no file under examples/.",
    ),
    # --- The rule and its gate. ---
    Allowed(
        "tests/test_no_examples_fixtures.py",
        "",
        "The gate itself: naming the rule, the scanned token, the needles and the "
        "fixture roots is its job.",
    ),
    Allowed(
        "tests/AGENTS.md",
        "",
        "The rule itself, stated where the suite is documented.",
    ),
)


def _hits() -> List[str]:
    """Every non-allowlisted ``examples`` reference under ``tests/``.

    Returns:
        One ``path:line: text`` string per unallowed hit (empty when clean).
    """
    allowed = {(entry.path, entry.line_contains) for entry in _ALLOWLIST}
    found: List[str] = []
    files = sorted(
        path
        for path in TESTS_DIR.rglob("*")
        if path.is_file() and path.suffix in _SUFFIXES and "__pycache__" not in path.parts
    )
    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
        ):
            if not _TOKEN.search(line):
                continue
            if any(rel == where and (needle == "" or needle in line) for where, needle in allowed):
                continue
            found.append(f"{rel}:{number}: {line.strip()}")
    return found


def test_no_test_source_references_examples() -> None:
    """No test may read user-facing sample material (root ``AGENTS.md``)."""
    found = _hits()
    assert not found, (
        "a test references user-facing sample material; a unit-test input "
        "belongs in tests_deps/ (root AGENTS.md, Fixture Location). Offending "
        "lines:\n  " + "\n  ".join(found) + "\n\n"
        "If a reference is genuinely legitimate (a sample smoke validator, or "
        "prose that only names a sample), add an Allowed entry to "
        "tests/test_no_examples_fixtures.py stating the reason."
    )


def _generator() -> Any:
    """Import ``docs/schema/generate_skills.py`` as a module by path.

    Returns:
        The generator module.
    """
    path = REPO_ROOT / "docs" / "schema" / "generate_skills.py"
    spec = importlib.util.spec_from_file_location("generate_skills_gate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # ``spec_from_file_location`` types the loader as the abstract ``Loader``;
    # only ``InspectLoader`` carries ``exec_module``.
    cast(importlib.abc.InspectLoader, spec.loader).exec_module(module)
    return module


def test_generated_artifacts_read_frozen_fixtures() -> None:
    """The skill generator's recipe sources are fixtures, not samples.

    The byte-mirror that broke CI read ``examples/job_specs/`` through one
    constant. This pins the replacement at the generator itself: the source
    root is ``tests_deps/job_specs/``, every entry of the copy plan resolves
    inside ``tests_deps/``, and every shipped mirror is byte-identical to the
    fixture it claims to mirror.
    """
    gen = _generator()
    assert gen.RECIPE_SOURCE_DIR == FIXTURES / "job_specs"
    assert (FIXTURES / "job_sets").is_dir()

    external = [str(src) for src, _dst in gen.recipe_copy_plan() if FIXTURES not in src.parents]
    assert not external, f"recipe copy plan reads outside tests_deps/: {external}"

    mirrors_dir = gen.CATEGORY_DIR / "recipes" / "examples"
    unfaithful = [
        recipe.source.name
        for recipe in gen.RECIPES
        if not gen.source_matches(recipe.source, mirrors_dir / gen.recipe_slug(recipe.source))
    ]
    assert not unfaithful, f"shipped recipe mirrors differ from their fixtures: {unfaithful}"


def test_generator_prose_names_the_fixture_root() -> None:
    """The generator's own documentation points at fixtures, not samples.

    ``source=`` was documented as "Filename under ``examples/job_specs/``". A
    path change behind stale prose invites the next contributor to point the
    constant back at the sample directory, which is exactly how the byte-mirror
    coupling was introduced.
    """
    text = (REPO_ROOT / "docs" / "schema" / "generate_skills.py").read_text(encoding="utf-8")
    assert "Filename under ``examples/job_specs/``" not in text
    assert "tests_deps/job_specs/" in text


def test_copied_fixtures_match_their_documented_samples() -> None:
    """Copied fixtures stay byte-identical to the samples they document.

    ``examples/job_specs/job_sets/`` is kept because the README and
    ``docs/INTEGRATION_TESTING.md`` point at it; the suite reads the copy in
    ``tests_deps/job_sets/``. Byte equality is the copy contract — a fixture
    that drifts from its documented sample documents a demo nobody can run.
    """
    gen = _generator()
    demo_dir = REPO_ROOT / "examples" / "job_specs" / "job_sets"
    names = ("jobset example.yaml", "jobset example A.yaml", "jobset example B.yaml")
    for name in names:
        fixture = FIXTURES / "job_sets" / name
        assert fixture.is_file(), f"missing fixture: {fixture.relative_to(REPO_ROOT)}"
        demo = demo_dir / name
        if demo.is_file():
            assert gen.source_matches(gen.JobSpecSource(path=fixture), demo), name


def test_device_scale_proof_is_a_frozen_fixture() -> None:
    """The 1016 units/inch evidence is a fixture, not a mutable sample.

    Root ``AGENTS.md`` section 4 cites this sheet by path as the proof of the
    device scale, and ``tests/test_units.py`` measures it. Both must name the
    same frozen file.
    """
    spec = importlib.util.spec_from_file_location(
        "test_units_gate", (TESTS_DIR / "test_units.py").resolve()
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(importlib.abc.InspectLoader, spec.loader).exec_module(module)

    grid: Path = module.REFERENCE_GRID
    assert grid.is_file(), f"missing device-scale evidence: {grid}"
    assert "examples" not in grid.relative_to(REPO_ROOT).parts, grid
    assert (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").count(
        "tests_deps/test_rect_grid13sheet0.plt"
    ) >= 1, "root AGENTS.md section 4 must cite the fixture, not the sample"
