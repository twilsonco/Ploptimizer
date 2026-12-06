"""Drift + integrity tests for the generated Hermes skill tree (docs/skills/).

Guards the contract between the Pydantic models / theme registry and the
committed skill files so the production agent can never be handed a stale,
unreachable, or field-lying reference:

- every generated file (sub-skill ``SKILL.md``, ``references/snippets.yaml``,
  ``references/fallback-defaults.md``, ``recipes/SKILL.md`` +
  ``examples/*.yaml``, the main-skill AUTO-TOC block) must byte-match a fresh
  render of ``docs/schema/generate_skills.py`` (the live-from-config
  tool-options table region is excluded, mirroring the ``JOB_SPEC.md``
  config-value immunity pin);
- the theme registry must partition EVERY job-spec schema field exactly once
  (models discovered by walking the schema, so nested models cannot escape)
  and EVERY schema enum exactly once;
- the main-skill TOC must list exactly the skill directories on disk;
- every file under the category must be referenced by name from a
  ``SKILL.md`` (Hermes installs only referenced files) and every link resolve;
- curated prose (``references/semantics.md``, the main skill, registry
  strings) may only backtick real schema fields, tool options, job-config
  keys, and allowlisted runtime identifiers;
- the inline-markup docs must track ``TAG_REGISTRY`` (every tag documented,
  the documented registry order and tag count live, mandatory-argument tags
  shown with their argument);
- every embedded YAML fragment is valid + field-real; every recipe parses
  through ``parse_yaml``.

Regenerate with::

    uv run python docs/schema/generate_skills.py
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest
import yaml

from plt_optimizer.generate.markup import TAG_REGISTRY

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = REPO_ROOT / "docs" / "schema"

# Hermes advisory soft cap on a SKILL.md body (skill_view loads the whole
# file into context; oversized bodies warn at ~24k chars).
BODY_CHAR_LIMIT = 24_000


def _load_skills_generator() -> Any:
    """Import ``docs/schema/generate_skills.py`` as a module by path.

    Returns:
        The loaded generator module.
    """
    spec = importlib.util.spec_from_file_location(
        "generate_skills", DOCS_DIR / "generate_skills.py"
    )
    # Narrow to InspectLoader: `spec.loader` is typed as the bare `Loader`, which
    # carries no `exec_module`, and `is not None` does not say otherwise.
    assert spec is not None and isinstance(spec.loader, importlib.abc.InspectLoader)
    module = importlib.util.module_from_spec(spec)
    # Register before exec: the module uses @dataclass, whose annotation
    # resolution looks the module up in sys.modules.
    sys.modules["generate_skills"] = module
    spec.loader.exec_module(module)
    return module


gen = _load_skills_generator()

# Single source of truth for the tree layout: the generator's own constants.
CATEGORY_DIR = gen.CATEGORY_DIR
REFERENCE_SKILL_DIR = gen.REFERENCE_SKILL_DIR
REFERENCE_SKILL_REFERENCES = gen.REFERENCE_SKILL_REFERENCES


def _schema() -> Dict[str, Any]:
    """Load the committed job-spec JSON Schema.

    Returns:
        The parsed schema document.
    """
    data: Dict[str, Any] = json.loads(
        (REFERENCE_SKILL_REFERENCES / "job_spec.schema.json").read_text(encoding="utf-8")
    )
    return data


def _config_schema() -> Dict[str, Any]:
    """Load the committed job-config JSON Schema.

    Returns:
        The parsed schema document.
    """
    data: Dict[str, Any] = json.loads(
        (REFERENCE_SKILL_REFERENCES / "job_config.schema.json").read_text(encoding="utf-8")
    )
    return data


def _skill_dirs() -> List[Path]:
    """List the category's skill directories (dirs containing a SKILL.md).

    Returns:
        Sorted skill directories.
    """
    return sorted(d for d in CATEGORY_DIR.iterdir() if d.is_dir() and (d / "SKILL.md").exists())


def _visible_entries(base: Path) -> List[Path]:
    """List a skill subdirectory's real files, ignoring Python's bytecode.

    Importing the mirrored ``scripts/`` helpers (which the suite does, via the
    mirror-identity pins) drops a ``__pycache__/`` beside them, and a fresh
    clone never has one. These pins compare a directory's *contents*, so the
    byproducts are filtered rather than committed to a fixture.

    Args:
        base: The directory to list.

    Returns:
        Sorted entries that are not ``__pycache__`` / ``.pyc`` artifacts.
    """
    return sorted(p for p in base.iterdir() if p.name != "__pycache__" and p.suffix != ".pyc")


def _frontmatter(skill_md: Path) -> Dict[str, Any]:
    """Parse a SKILL.md's YAML frontmatter.

    Args:
        skill_md: Path to the SKILL.md.

    Returns:
        The frontmatter mapping.
    """
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{skill_md}: missing frontmatter"
    end = text.index("\n---\n", 4)
    data: Dict[str, Any] = yaml.safe_load(text[4 : end + 1])
    return data


def _schema_enum_values(*schemas: Dict[str, Any]) -> Set[str]:
    """Collect every string enum value a JSON schema declares.

    Prose names ranking terms and layout modes by their YAML spelling
    (`plate_fill`, `fill_axis`, `ink_bbox`), which are enum VALUES rather than
    field names — the audit needs to accept them the same way it accepts field
    names. Single-word values never reach the audit (its token pattern requires
    an underscore), so this only ever widens it to real identifiers.

    Args:
        *schemas: Parsed JSON schemas (job spec, job config, jobset).

    Returns:
        The set of enum values, skipping color literals.
    """

    def walk(node: Any) -> Set[str]:
        found: Set[str] = set()
        if isinstance(node, dict):
            enum = node.get("enum")
            if isinstance(enum, list):
                found |= {
                    item for item in enum if isinstance(item, str) and not item.startswith("#")
                }
            for value in node.values():
                found |= walk(value)
        elif isinstance(node, list):
            for value in node:
                found |= walk(value)
        return found

    values: Set[str] = set()
    for schema in schemas:
        values |= walk(schema)
    return values


def _allowed_tokens() -> Set[str]:
    """Build the set of snake_case identifiers prose may name.

    Returns:
        Schema fields + schema enum values + job-config keys + tool-option
        names + allowlist.
    """
    allowed = set(gen.all_field_names(_schema()))
    config = json.loads(
        (REFERENCE_SKILL_REFERENCES / "job_config.schema.json").read_text(encoding="utf-8")
    )
    allowed |= set(config.get("properties", {}))
    allowed |= _schema_enum_values(
        _schema(),
        config,
        json.loads((REFERENCE_SKILL_REFERENCES / "jobset.schema.json").read_text(encoding="utf-8")),
    )
    allowed |= set(gen._ai._load_tool_options())
    allowed |= _EXTRA_ALLOWED
    return allowed


#: Runtime identifiers prose may name that are not schema fields.
_EXTRA_ALLOWED = {
    "parse_yaml",  # validation entry point
    "load_job_config",  # job-config validation entry point
    "normalize_font_name",  # font registry canonicalizer
    "plt_optimizer",  # package name (prose module paths)
    "expand_job_spec",
    "resolve_job_spec",
    "available_cutters",  # tools.json keys
    "boundary_hole_cutter_size",
    "plate_width",
    "plate_height",
    "hole_diameter",
    "stroke_count",  # font catalog keys
    "font_name",
    "pass_spacing",  # boldness-ladder term (field descriptions)
    "job_id",  # output naming
    "tex_height",  # intentional typo example (schema descriptions)
    "cutting_speed",  # intentional typo example (tool-options semantics)
    "data_a",  # example data filename
    "cutter_diameter",  # resolved-line attribute (bold-font mechanism)
    "borders_holes",  # tool-option dual-default layer name
    "label_1",  # example label id
    "cutter_buffer",  # resolved-line attribute (kerf buffer)
    "per_char_buffers",  # resolved-line property (<cb:D> per-character buffers)
    "effective_per_char_cutters",  # resolved-line property (engraved widths)
    "effective_used_cutters",  # resolved-line property (widest engraved strokes)
    "toolpath_text_height",  # resolved-line field (rendered cap height)
    "toolpath_optimization",  # report.json block (toolpath pre-pass aggregate)
    "label_id",  # usage block row key (one packed copy / placement)
    "spec_id",  # usage block row key (the design, a resolved label id)
    "by_label",  # usage block row family (per label)
    "by_cutter",  # usage block row family (per cutter)
    "by_material",  # usage block row family (per stock)
    "by_plate",  # usage block row family (per plate)
    "by_design_travel",  # usage block row family (per design, layout-stable grain)
    "own_cutting",  # usage travel split: the row's own art
    "rapid_intra",  # usage travel split: air travel inside the row's footprint
    "tour_share",  # usage travel split: apportioned share of the plate's tour
    "tour_model_in",  # usage travel model: tour air measured over the row's own art
    "tour_model_capped",  # usage travel model: the row was over the model's price cap
    "travel_normalized_in",  # usage travel split: the re-layout-stable sum
    "plate_frame",  # usage row key: marks the sheet-furniture row
    "per_copy_count",  # usage row key: one placed copy
    "plate_art",  # usage row scope: the sheet's own furniture
    "plate_total",  # usage row scope: a whole plate
    "measure_label_travel",  # per-copy ground truth behind the report rows
    "usage_relayout_harness",  # the dev harness that reads it
}

#: `badge_0000`-style synthesized label ids are legal prose tokens.
_ID_SUFFIX_RE = re.compile(r"_[0-9]{4}$")
_SNAKE_RE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`")


# ---------------------------------------------------------------------------
# Generated-file drift (--check semantics, in-process)
# ---------------------------------------------------------------------------


class TestGeneratedArtifacts:
    """Committed skill files must byte-match a fresh render."""

    def test_check_mode_clean(self) -> None:
        """Every generated file matches the registry render (CI drift pin)."""
        stale = gen.check_all(gen.build_file_plan())
        names = [str(p.relative_to(REPO_ROOT)) for p in stale]
        assert not stale, f"stale skill files; run generate_skills.py: {names}"

    def test_semantics_files_exist(self) -> None:
        """Every sub-skill has curated references/semantics.md.

        The main skill is exempt: its prose is the TOC-bearing SKILL.md.
        The complete-reference skill is exempt: it is fully generated
        (its references/ holds the generate_ai_docs artifacts).
        """
        exempt = {"generate-engraving-job", REFERENCE_SKILL_DIR.name}
        missing = [
            str(d.relative_to(REPO_ROOT))
            for d in _skill_dirs()
            if d.name not in exempt and not (d / "references" / "semantics.md").exists()
        ]
        assert not missing, f"skills without semantics.md: {missing}"

    def test_no_stub_semantics(self) -> None:
        """No semantics.md is left as a generator stub."""
        stubs = [
            str(path.relative_to(REPO_ROOT))
            for path in CATEGORY_DIR.glob("*/references/semantics.md")
            if "TODO" in path.read_text(encoding="utf-8")
        ]
        assert not stubs, f"stub semantics files: {stubs}"


# ---------------------------------------------------------------------------
# Registry partition + fragment/recipe validity
# ---------------------------------------------------------------------------


class TestRegistry:
    """The theme registry is a sound, complete partition of the schema."""

    def test_registry_problems_none(self) -> None:
        """Coverage (exact partition), fragments, and recipes are all clean."""
        assert gen.registry_problems() == []

    def test_model_nodes_discovers_all_defs_models(self) -> None:
        """Every object model reachable in the schema is a rendered model.

        ``model_nodes`` walks the schema (``$ref``/``items``/``anyOf``)
        instead of trusting ``_MODEL_ORDER``, so a model added to
        ``schema.py`` can never escape the field-coverage gate.
        """
        schema = _schema()
        defs = schema.get("$defs", {})
        reachable = {
            name for name, node in defs.items() if isinstance(node, dict) and "properties" in node
        }
        assert set(gen.model_nodes(schema)) == reachable | {"JobSpec"}

    def test_nested_model_fields_are_coverage_checked(self) -> None:
        """A new model reached through an EXISTING field is flagged uncovered.

        Simulates the historical hole: swapping ``holes.items`` to a new
        model whose inner fields no theme claims. The registry check must
        hard-fail so the fields cannot ship undocumented.
        """
        import copy

        schema = copy.deepcopy(_schema())
        schema["$defs"]["HoleSpec2"] = {
            "type": "object",
            "properties": {"diameter": {"type": "number"}, "inner_gap": {"type": "number"}},
        }
        schema["$defs"]["LabelSpec"]["properties"]["holes"]["items"] = {"$ref": "#/$defs/HoleSpec2"}
        assert "HoleSpec2" in gen.model_nodes(schema)
        assert "inner_gap" in gen.all_field_names(schema)
        problems = gen.coverage_problems(schema)
        assert any("inner_gap" in problem for problem in problems), problems

    def test_every_schema_enum_covered_exactly_once(self) -> None:
        """Each enum in the schema is claimed by exactly one theme."""
        schema = _schema()
        enums = {
            name
            for name, node in schema.get("$defs", {}).items()
            if isinstance(node, dict) and "enum" in node
        }
        counts: Dict[str, int] = {}
        for theme in gen.THEMES:
            for name in theme.enums:
                counts[name] = counts.get(name, 0) + 1
        assert set(counts) == enums, (
            f"uncovered: {sorted(enums - set(counts))}; unknown: {sorted(set(counts) - enums)}"
        )
        duplicated = sorted(name for name, count in counts.items() if count > 1)
        assert not duplicated, f"enums claimed by multiple themes: {duplicated}"

    def test_enum_coverage_problems_catches_unclaimed_enum(self) -> None:
        """A new schema enum with no theme surfaces as a registry problem."""
        import copy

        schema = copy.deepcopy(_schema())
        schema["$defs"]["EdgeStyle"] = {"enum": ["a", "b"], "type": "string"}
        problems = gen.enum_coverage_problems(schema)
        assert any("EdgeStyle" in problem for problem in problems), problems

    def test_semantics_stub_is_detectable(self) -> None:
        """A seeded stub carries the marker ``test_no_stub_semantics`` greps."""
        assert "TODO" in gen.semantics_stub("Some Theme")

    def test_every_schema_field_covered_exactly_once(self) -> None:
        """Each property of each model appears in exactly one theme."""
        counts: Dict[str, int] = {}
        for theme in gen.THEMES:
            for name in theme.fields:
                counts[name] = counts.get(name, 0) + 1
        fields = gen.all_field_names(_schema())
        assert set(counts) == fields, (
            f"uncovered: {sorted(fields - set(counts))}; unknown: {sorted(set(counts) - fields)}"
        )
        duplicated = sorted(name for name, count in counts.items() if count > 1)
        assert not duplicated, f"fields claimed by multiple themes: {duplicated}"

    def test_recipes_examples_match_generated_files(self) -> None:
        """recipes/examples/ holds exactly the registry YAMLs + their data files."""
        expected = {gen.recipe_slug(r.source) for r in gen.RECIPES}
        for recipe in gen.RECIPES:
            expected |= set(gen.recipe_data_files(recipe.source))
        actual = {p.name for p in (CATEGORY_DIR / "recipes" / "examples").iterdir()}
        assert actual == expected

    def test_recipes_parse(self) -> None:
        """Every recipe parses through parse_yaml."""
        assert gen.recipe_problems() == []

    def test_config_group_order_matches_registry(self) -> None:
        """JOB_CONFIG.md's group order IS the theme registry's order.

        ``generate_ai_docs`` cannot import ``generate_skills`` (the reverse
        import exists, so that direction is circular), so the duplication is
        pinned here: a theme added, removed, or reordered in the registry
        must be mirrored in ``_CONFIG_THEME_ORDER``.
        """
        assert gen._ai._CONFIG_THEME_ORDER == tuple(t.name for t in gen.THEMES)

    def test_config_group_fields_match_registry(self) -> None:
        """Each JOB_CONFIG.md group matches its theme's config-field subset.

        The config tables group fields by theme; this pins that a field
        moved between themes in the registry is moved in
        ``_CONFIG_GROUP_FIELDS`` too (plus the config-only extras).
        """
        config_fields = set(_config_schema().get("properties", {}))
        expected: Dict[str, Set[str]] = {}
        for theme in gen.THEMES:
            owned = set(theme.fields) & config_fields
            if owned:
                expected[theme.name] = owned
        for field_name, group in gen._ai._CONFIG_EXTRA_GROUPS.items():
            expected.setdefault(group, set()).add(field_name)
        actual = {g: set(f) for g, f in gen._ai._CONFIG_GROUP_FIELDS.items() if f}
        assert actual == expected, (
            f"missing: { {g: sorted(v - actual.get(g, set())) for g, v in expected.items() if v - actual.get(g, set())} }; "
            f"stale: { {g: sorted(v - expected.get(g, set())) for g, v in actual.items() if v - expected.get(g, set())} }"
        )

    def test_every_config_field_covered_exactly_once(self) -> None:
        """JOB_CONFIG.md partitions every ``job-config.json`` schema field.

        Closes the asymmetry with the job-spec partition check: a new
        ``JobDefaults`` field must be assigned to a group (theme or
        ``_CONFIG_EXTRA_GROUPS``) or explicitly hidden, never left
        undocumented.
        """
        assert gen._ai.config_group_problems() == []


# ---------------------------------------------------------------------------
# Main-skill TOC
# ---------------------------------------------------------------------------


class TestMainSkillToc:
    """The AUTO-TOC block lists exactly the skill directories on disk."""

    def test_markers_present(self) -> None:
        """The main skill carries exactly one well-formed marker pair."""
        text = (CATEGORY_DIR / "generate-engraving-job" / "SKILL.md").read_text(encoding="utf-8")
        assert text.count(gen.TOC_BEGIN) == 1
        assert text.count(gen.TOC_END) == 1
        assert text.index(gen.TOC_BEGIN) < text.index(gen.TOC_END)

    def test_toc_lists_every_skill_dir(self) -> None:
        """TOC links == skill dirs on disk (minus the main skill itself)."""
        text = (CATEGORY_DIR / "generate-engraving-job" / "SKILL.md").read_text(encoding="utf-8")
        block = text[text.index(gen.TOC_BEGIN) : text.index(gen.TOC_END)]
        linked = set(re.findall(r"\]\(\.\./([a-z0-9-]+)/SKILL\.md\)", block))
        on_disk = {d.name for d in _skill_dirs()} - {"generate-engraving-job"}
        assert linked == on_disk, (
            f"TOC missing: {sorted(on_disk - linked)}; TOC stale: {sorted(linked - on_disk)}"
        )


# ---------------------------------------------------------------------------
# Frontmatter + body size
# ---------------------------------------------------------------------------

_ALL_SKILLS = sorted(CATEGORY_DIR.glob("*/SKILL.md"))


class TestSkillFrontmatter:
    """Hermes frontmatter shape on every skill."""

    @pytest.mark.parametrize("skill_md", _ALL_SKILLS, ids=lambda p: str(p.parent.name))
    def test_frontmatter_shape(self, skill_md: Path) -> None:
        """name matches the dir; description carries triggers; category set."""
        data = _frontmatter(skill_md)
        assert data["name"] == skill_md.parent.name
        description = data["description"]
        assert isinstance(description, str) and len(description) > 20
        assert "Use when:" in description and "Keywords:" in description
        assert data["metadata"]["hermes"]["category"] == "engraving-jobs"

    @pytest.mark.parametrize("skill_md", _ALL_SKILLS, ids=lambda p: str(p.parent.name))
    def test_body_within_hermes_limit(self, skill_md: Path) -> None:
        """skill_view loads the whole body; keep it under the soft cap."""
        text = skill_md.read_text(encoding="utf-8")
        assert len(text) < BODY_CHAR_LIMIT, (
            f"{skill_md.relative_to(REPO_ROOT)}: {len(text)} chars > {BODY_CHAR_LIMIT}"
        )


# ---------------------------------------------------------------------------
# Link integrity / install referencability
# ---------------------------------------------------------------------------

_LINK_RE = re.compile(r"\]\(([^)#\s]+)\)")
_LOCAL_REF_RE = re.compile(r"`((?:references|scripts)/[A-Za-z0-9_.\-]+)`")


class TestLinkIntegrity:
    """Every referenced path exists; every file is referenced (Hermes rule)."""

    def test_markdown_links_resolve(self) -> None:
        """No SKILL.md links to a missing file."""
        broken: List[str] = []
        for skill_md in CATEGORY_DIR.glob("*/SKILL.md"):
            for link in _LINK_RE.findall(skill_md.read_text(encoding="utf-8")):
                if link.startswith(("http://", "https://")):
                    continue
                target = (skill_md.parent / link).resolve()
                if not target.exists():
                    broken.append(f"{skill_md.parent.name}: {link}")
        assert not broken, f"broken skill links: {broken}"

    def test_every_file_referenced_by_name(self) -> None:
        """references//examples//scripts/ files are named in their own SKILL.md.

        Hermes installs only files referenced by name from a SKILL.md, so an
        unreferenced file is dead weight in the repo and invisible to the
        production agent.
        """
        unref: List[str] = []
        for skill_dir in _skill_dirs():
            text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
            named = set(_LOCAL_REF_RE.findall(text))
            named |= {
                f"examples/{m}"
                for m in re.findall(r"examples/([A-Za-z0-9][A-Za-z0-9_.\- ]*)", text)
            }
            for subdir in ("references", "examples", "scripts"):
                base = skill_dir / subdir
                if not base.exists():
                    continue
                for path in _visible_entries(base):
                    if f"{subdir}/{path.name}" not in named:
                        unref.append(f"{skill_dir.name}/{subdir}/{path.name}")
        assert not unref, f"files not referenced from a SKILL.md: {unref}"

    def test_subskill_read_next_names_references(self) -> None:
        """Each generated sub-skill's Read next names its reference files."""
        for theme in gen.THEMES:
            text = (CATEGORY_DIR / theme.name / "SKILL.md").read_text(encoding="utf-8")
            assert "references/semantics.md" in text, theme.name
            assert "references/snippets.yaml" in text, theme.name
            for ref in theme.extra_refs:
                assert f"`{ref}`" in text, f"{theme.name}: {ref}"


# ---------------------------------------------------------------------------
# Skill-scripts mirror (validating-jobs/scripts/)
# ---------------------------------------------------------------------------


class TestSkillScriptsMirror:
    """The validation helpers ship inside the skill that documents them."""

    def test_mirror_set_matches_registry(self) -> None:
        """validating-jobs/scripts/ contains exactly the mirrored basenames."""
        expected = set(gen.SKILL_SCRIPT_SOURCES)
        actual = {p.name for p in _visible_entries(gen.SKILL_SCRIPTS_DIR)}
        assert actual == expected

    def test_mirrors_are_byte_identical_to_sources(self) -> None:
        """The mirror contract: no rewrites, so drift is a copy-paste bug."""
        for name in gen.SKILL_SCRIPT_SOURCES:
            source = REPO_ROOT / "scripts" / name
            mirror = gen.SKILL_SCRIPTS_DIR / name
            assert mirror.read_bytes() == source.read_bytes(), name

    @pytest.mark.skipif(os.name != "posix", reason="the exec bit is a POSIX concept")
    def test_mirrors_are_executable(self) -> None:
        """`./scripts/<name>` must work for an installed agent on POSIX."""
        for name in gen.SKILL_SCRIPT_SOURCES:
            mode = (gen.SKILL_SCRIPTS_DIR / name).stat().st_mode
            assert mode & stat.S_IXUSR, name

    def test_skill_md_names_its_scripts(self) -> None:
        """Hermes installs only files referenced by name from the SKILL.md."""
        text = (gen.VALIDATING_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        for name in gen.SKILL_SCRIPT_SOURCES:
            assert f"`scripts/{name}`" in text, name

    def test_registry_problems_catch_missing_source(self, tmp_path: Path) -> None:
        """A mirrored script whose repo source vanished is a registry problem."""
        original = gen.REPO_ROOT
        try:
            gen.REPO_ROOT = tmp_path  # empty tree: no scripts/ at all
            problems = gen.skill_script_problems()
        finally:
            gen.REPO_ROOT = original
        assert len(problems) == len(gen.SKILL_SCRIPT_SOURCES)


# ---------------------------------------------------------------------------
# Prose token audit (curated semantics + registry strings)
# ---------------------------------------------------------------------------


class TestProseTokens:
    """Backticked snake_case tokens in prose must name real things."""

    def _texts(self) -> Dict[str, str]:
        """Collect every prose text under audit (path/scope -> text).

        Returns:
            Mapping of source label to prose text.
        """
        texts: Dict[str, str] = {}
        for path in sorted(CATEGORY_DIR.glob("*/references/semantics.md")):
            texts[str(path.relative_to(REPO_ROOT))] = path.read_text(encoding="utf-8")
        main = CATEGORY_DIR / "generate-engraving-job" / "SKILL.md"
        texts[str(main.relative_to(REPO_ROOT))] = main.read_text(encoding="utf-8")
        for theme in gen.THEMES:
            texts[f"registry:{theme.name}"] = "\n".join(
                [theme.core, theme.title, *theme.use_when, *theme.pitfalls]
            )
        return texts

    def test_tokens_resolve(self) -> None:
        """Every backticked snake_case token is a real field/option/identifier."""
        allowed = _allowed_tokens()
        bad: List[str] = []
        for where, text in self._texts().items():
            for token in _SNAKE_RE.findall(text):
                if token in allowed or _ID_SUFFIX_RE.search(token):
                    continue
                bad.append(f"{where}: `{token}`")
        assert not bad, f"prose names unknown fields/identifiers: {bad}"


# ---------------------------------------------------------------------------
# Markup tag docs <-> TAG_REGISTRY drift
# ---------------------------------------------------------------------------

#: Spelled cardinals accepted in a theme's ``core`` tag count.
_CARDINALS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "twenty-one": 21,
    "twenty-two": 22,
    "twenty-three": 23,
    "twenty-four": 24,
    "twenty-five": 25,
}

#: The curated semantics file that enumerates the shipped markup tags.
_MARKUP_SEMANTICS = CATEGORY_DIR / "inline-markup" / "references" / "semantics.md"

_REGISTRY_ORDER_RE = re.compile(r"Registry order: `([^`]*)`")


def _theme(name: str) -> Any:
    """Look up a theme registry entry by name.

    Args:
        name: The theme (skill directory) name.

    Returns:
        The :class:`Theme` entry.
    """
    return next(t for t in gen.THEMES if t.name == name)


class TestMarkupTagDocs:
    """The inline-markup docs must track ``TAG_REGISTRY`` exactly.

    Schema fields are pinned to the theme registry by
    :class:`TestRegistry`; tags have no schema field, so without this pin a
    newly registered tag can ship undocumented (the ``<cb:D>`` gap).
    """

    def test_every_registry_tag_is_documented(self) -> None:
        """Each shipped tag appears as an open/close pair in the semantics."""
        text = _MARKUP_SEMANTICS.read_text(encoding="utf-8")
        missing = [name for name in TAG_REGISTRY if f"</{name}>" not in text]
        assert not missing, f"markup tags undocumented in {_MARKUP_SEMANTICS.name}: {missing}"

    def test_registry_order_line_matches_registry(self) -> None:
        """The documented serialization order is the live registry order."""
        text = _MARKUP_SEMANTICS.read_text(encoding="utf-8")
        match = _REGISTRY_ORDER_RE.search(text)
        assert match, "semantics.md lost its 'Registry order: `...`' line"
        documented = [name.strip() for name in match.group(1).split(",")]
        assert documented == list(TAG_REGISTRY), (
            f"documented tag order {documented} != registry order {list(TAG_REGISTRY)}"
        )

    def test_documented_tag_count_matches_registry(self) -> None:
        """The theme ``core`` and the semantics heading count the shipped tags."""
        core = _theme("inline-markup").core
        heading = _MARKUP_SEMANTICS.read_text(encoding="utf-8")
        found = re.findall(r"([A-Za-z-]+) in-text tags", core) + re.findall(
            r"^## The ([a-z-]+) tags$", heading, re.MULTILINE
        )
        assert found, "no spelled tag count found in the inline-markup docs"
        for spelled in found:
            key = spelled.lower()
            assert key in _CARDINALS, f"unknown cardinal {spelled!r} in the markup docs"
            assert _CARDINALS[key] == len(TAG_REGISTRY), (
                f"docs say {spelled} tags, TAG_REGISTRY ships {len(TAG_REGISTRY)}"
            )

    def test_mandatory_argument_tags_documented_with_argument(self) -> None:
        """Tags whose argument is mandatory are shown in their ``<name:arg>`` form."""
        text = _MARKUP_SEMANTICS.read_text(encoding="utf-8")
        missing = [
            spec.name
            for spec in TAG_REGISTRY.values()
            if spec.accepts_args and not spec.args_optional and f"<{spec.name}:" not in text
        ]
        assert not missing, f"args tags documented without their argument: {missing}"


# ---------------------------------------------------------------------------
# Snippet YAML validity
# ---------------------------------------------------------------------------


class TestSnippetsYaml:
    """Generated snippets.yaml files are valid YAML with real fields."""

    def test_all_snippets_parse_and_reference_real_fields(self) -> None:
        """Each fragment parses, is a `job:` mapping, uses real field names."""
        allowed = _allowed_tokens()
        problems: List[str] = []

        def walk(node: Any, where: str) -> None:
            if isinstance(node, dict):
                for key, value in node.items():
                    if (
                        isinstance(key, str)
                        and _SNAKE_RE.fullmatch(f"`{key}`")
                        and key not in allowed
                    ):
                        problems.append(f"{where}: unknown field `{key}`")
                    walk(value, where)
            elif isinstance(node, list):
                for item in node:
                    walk(item, where)

        for theme in gen.THEMES:
            path = CATEGORY_DIR / theme.name / "references" / "snippets.yaml"
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert isinstance(data, dict), path
            for slug, entry in data.items():
                where = f"{theme.name}/{slug}"
                try:
                    parsed = yaml.safe_load(entry["yaml"])
                except (yaml.YAMLError, KeyError, TypeError) as exc:
                    problems.append(f"{where}: bad fragment: {exc}")
                    continue
                if not isinstance(parsed, dict) or "job" not in parsed:
                    problems.append(f"{where}: no `job:` mapping")
                    continue
                walk(parsed["job"], where)
        assert not problems, f"snippet problems: {problems}"
