"""Drift tests for the generated AI-friendly job-spec docs artifacts.

Guards the contract between the Pydantic models and the committed
artifacts so an AI consumer can never be handed a stale reference. The
artifacts live in the ``engraving-job-complete-reference`` skill's
``references/`` directory (``docs/skills/engraving-jobs/``):

- ``job_spec.schema.json`` / ``jobset.schema.json`` /
  ``job_config.schema.json`` / ``JOB_SPEC.md`` / ``JOBSET.md``
  must match a fresh render of the current models.
- Every schema field must carry a ``description`` (the generator renders
  field docs straight from ``Field(description=...)``).
- Every example job spec under ``examples/job_specs/`` must still parse
  (single-job files; the jobset examples are parsed by
  ``tests/test_jobset_schema.py`` and validated by
  ``tests/test_validate_jobset_skill.py``).

Regenerate with::

    uv run python docs/schema/generate_ai_docs.py
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import json
from pathlib import Path
from typing import Any, cast

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = REPO_ROOT / "docs" / "schema"
# The generated artifacts live inside the engraving-job-complete-reference
# skill of the Hermes category (docs/skills/engraving-jobs/...), so a
# production agent installs the full reference with one skill.
ARTIFACTS_DIR = (
    REPO_ROOT
    / "docs"
    / "skills"
    / "engraving-jobs"
    / "engraving-job-complete-reference"
    / "references"
)


def _load_generator() -> Any:
    """Import ``docs/schema/generate_ai_docs.py`` as a module by path.

    The script is not part of the installed package, so it is loaded via
    ``importlib`` (its own ``sys.path`` bootstrap makes the
    ``plt_optimizer`` imports inside it work).

    Returns:
        The loaded generator module.
    """
    spec = importlib.util.spec_from_file_location(
        "generate_ai_docs", DOCS_DIR / "generate_ai_docs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # ``spec_from_file_location`` types the loader as the abstract ``Loader``;
    # only ``InspectLoader`` carries ``exec_module``.
    cast(importlib.abc.InspectLoader, spec.loader).exec_module(module)
    return module


generator = _load_generator()


def _assert_current(artifact: Path, rendered: str) -> None:
    """Fail with a regeneration hint when a committed artifact is stale.

    Args:
        artifact: Path to the committed artifact file.
        rendered: Freshly rendered expected content.

    Raises:
        AssertionError: If the file is missing or differs from ``rendered``.
    """
    assert artifact.exists(), (
        f"{artifact.name} is missing; run: uv run python docs/schema/generate_ai_docs.py"
    )
    assert artifact.read_text(encoding="utf-8") == rendered, (
        f"{artifact.name} is stale; run: uv run python docs/schema/generate_ai_docs.py"
    )


class TestGeneratedArtifacts:
    """Committed artifacts must byte-match a fresh render of the models."""

    def test_job_spec_schema_json_is_up_to_date(self) -> None:
        """job_spec.schema.json matches JobSpec.model_json_schema()."""
        _assert_current(ARTIFACTS_DIR / "job_spec.schema.json", generator.build_job_spec_schema())

    def test_job_config_schema_json_is_up_to_date(self) -> None:
        """job_config.schema.json matches JobDefaults.model_json_schema()."""
        _assert_current(
            ARTIFACTS_DIR / "job_config.schema.json", generator.build_job_config_schema()
        )

    def test_job_spec_markdown_is_up_to_date(self) -> None:
        """The model-derived part of JOB_SPEC.md matches a fresh render.

        The trailing "Available Tool Options" table is rendered from
        ``job-config.json`` (shop-tuned values), so it is deliberately
        EXCLUDED from the byte-exact comparison: retuning ``job-config.json``
        must never break this pin (config-value immunity -- tests/AGENTS.md).
        The section is still checked structurally (present in both).
        """
        committed = (ARTIFACTS_DIR / "JOB_SPEC.md").read_text(encoding="utf-8")
        rendered = generator.build_job_spec_markdown()
        committed_model, committed_options = generator.split_tool_options(committed)
        rendered_model, rendered_options = generator.split_tool_options(rendered)
        assert committed_model == rendered_model, (
            "JOB_SPEC.md is stale; run: uv run python docs/schema/generate_ai_docs.py"
        )
        if rendered_options.strip():
            assert committed_options.strip(), "JOB_SPEC.md lost its tool-options section"

    def test_job_config_markdown_is_up_to_date(self) -> None:
        """The model-derived part of JOB_CONFIG.md matches a fresh render.

        The trailing "Field audit" + "Available Tool Options" sections are
        rendered from the live ``job-config.json`` (key presence + shop-tuned
        values), so they are deliberately EXCLUDED from the byte-exact
        comparison: retuning, adding, or removing config keys must never
        break this pin (config-value immunity -- tests/AGENTS.md).
        """
        committed = (ARTIFACTS_DIR / "JOB_CONFIG.md").read_text(encoding="utf-8")
        rendered = generator.build_job_config_markdown()
        committed_pinned, committed_live = generator.split_config_tool_options(committed)
        rendered_pinned, rendered_live = generator.split_config_tool_options(rendered)
        assert committed_pinned == rendered_pinned, (
            "JOB_CONFIG.md is stale; run: uv run python docs/schema/generate_ai_docs.py"
        )
        if rendered_live.strip():
            assert committed_live.strip(), "JOB_CONFIG.md lost its live-config sections"

    def test_config_group_partition_is_exact(self) -> None:
        """Every JobDefaults property is rendered in exactly one section.

        A new field with no group must fail here, not silently vanish from
        JOB_CONFIG.md (the same failure mode the curated-note test guards
        for fallback constants).
        """
        assert generator.config_group_problems() == []

    def test_config_schema_strips_the_editor_pointer(self) -> None:
        """The generated schema carries no ``$schema`` property.

        ``$schema`` is a reserved JSON Schema keyword; the document is also
        the editor's hover source, so it must describe real fields only.
        """
        schema = json.loads(generator.build_job_config_schema())
        assert "$schema" not in schema.get("properties", {})
        # The pointer field must not be required either.
        assert "$schema" not in schema.get("required", [])

    def test_fallback_constants_are_scraped_live(self) -> None:
        """The fallback table carries the real current constant values.

        Guards the ``packing/layout.py`` regex scrape specifically: a renamed or
        retyped constant must surface here rather than silently dropping
        out of the docs.
        """
        from plt_optimizer.generate import resolution
        from plt_optimizer.generate.packing import layout

        constants = generator._scrape_constants()
        for name in dir(resolution):
            if name.startswith("DEFAULT_"):
                assert constants[name] == repr(getattr(resolution, name))
        assert constants["DEFAULT_PLATE_WIDTH"] == repr(layout.DEFAULT_PLATE_WIDTH)
        assert constants["DEFAULT_PLATE_HEIGHT"] == repr(layout.DEFAULT_PLATE_HEIGHT)

    def test_every_fallback_constant_has_a_curated_note(self) -> None:
        """Every scraped constant carries a curated explanation.

        The fallback tables render ``_FALLBACK_NOTES[name]`` (the values are
        scraped live, the prose is curated), so a new cascade constant with no
        note silently degrades to an em-dash in ``JOB_SPEC.md`` and every
        sub-skill's Defaults table -- exactly the gap a field addition leaves
        behind. A new constant must be documented, not just added.
        """
        constants = generator._scrape_constants()

        missing = sorted(name for name in constants if name not in generator._FALLBACK_NOTES)
        assert not missing, (
            "add curated notes to generate_ai_docs._FALLBACK_NOTES for: " + ", ".join(missing)
        )
        # And no note may outlive its constant (a renamed constant would
        # otherwise leave stale prose behind, invisible to the render).
        stale = sorted(name for name in generator._FALLBACK_NOTES if name not in constants)
        assert not stale, f"remove stale _FALLBACK_NOTES entries for: {', '.join(stale)}"


class TestSchemaSelfDescribing:
    """The JSON schema must stay self-describing for AI consumers."""

    @pytest.mark.parametrize(
        ("schema_text", "model_name"),
        [
            (generator.build_job_spec_schema(), "JobSpec"),
            (generator.build_job_config_schema(), "JobDefaults"),
        ],
        # Explicit ids: the schema texts are hundreds of KB, and the
        # auto-generated ids (the whole JSON) blow past the 32767-char
        # environment-variable limit on Windows, erroring collection.
        ids=["JobSpec", "JobDefaults"],
    )
    def test_every_field_has_a_description(self, schema_text: str, model_name: str) -> None:
        """Every property in every model/enum node carries a description.

        Args:
            schema_text: The generated JSON Schema text.
            model_name: Model name, for assertion messages.
        """
        schema = json.loads(schema_text)
        nodes = {model_name: schema, **schema.get("$defs", {})}
        missing = [
            f"{model}.{field_name}"
            for model, node in nodes.items()
            for field_name, field_schema in node.get("properties", {}).items()
            if not field_schema.get("description")
        ]
        assert not missing, f"fields missing Field(description=...): {missing}"


class TestFontDocumentation:
    """The ``font`` field's documented discovery path must stay live.

    The schema descriptions deliberately do NOT embed the font list (it
    changes whenever a glyph sheet is extracted or a ``*.ttf`` is dropped
    into ``fonts/``); they point at ``generate_schema_docs.py --show-fonts``
    instead. These tests guard that pointer.
    """

    @staticmethod
    def _load_docs_script() -> Any:
        """Import ``docs/schema/generate_schema_docs.py`` as a module by path.

        Returns:
            The loaded script module.
        """
        spec = importlib.util.spec_from_file_location(
            "generate_schema_docs", DOCS_DIR / "generate_schema_docs.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        cast(importlib.abc.InspectLoader, spec.loader).exec_module(module)
        return module

    def test_show_fonts_lists_every_registry_choice(self) -> None:
        """``--show-fonts`` output covers the live registry, name by name."""
        from plt_optimizer.generate.font_registry import font_name_choices

        script = self._load_docs_script()
        rendered = "\n".join(script.format_fonts_list())
        for name in font_name_choices():
            assert f"**{name}**" in rendered, f"{name} missing from --show-fonts"

    def test_committed_docs_point_at_the_flag(self) -> None:
        """JOB_SPEC.md keeps the ``--show-fonts`` pointer for ``font`` users."""
        markdown = (ARTIFACTS_DIR / "JOB_SPEC.md").read_text(encoding="utf-8")
        assert "--show-fonts" in markdown


class TestExampleSpecsParse:
    """Every checked-in example job spec must parse against the schema.

    Smoke test over user-facing samples: assert self-consistency, never byte
    equality with a generated artifact. This is the sanctioned use of
    ``examples/`` in a test — the shipped samples ARE the subject under test —
    so editing a sample cannot redden it, and neither can deleting one: the
    parametrization skips when the directory is missing or empty.
    """

    @staticmethod
    def _example_job_specs() -> list[Path]:
        """The example specs that are single-job files, sorted by name.

        Returns:
            Every ``examples/job_specs/*.yaml`` whose root is ``job:``.
            Jobset documents (root ``jobset:``) are excluded — they are
            parsed by ``parse_jobset_yaml`` and covered by
            ``tests/test_jobset_*.py``; ``parse_yaml`` refuses them by
            design with a pointer to ``generate --jobset``. An empty list
            (directory deleted) skips the parametrized tests.
        """
        from plt_optimizer.generate.jobset import is_jobset_file

        specs = (REPO_ROOT / "examples" / "job_specs").glob("*.yaml")
        return sorted(p for p in specs if not is_jobset_file(p))

    @pytest.mark.parametrize(
        "spec_path",
        _example_job_specs(),
        ids=lambda path: path.name,
    )
    def test_example_parses(self, spec_path: Path) -> None:
        """examples/job_specs/*.yaml validate through parse_yaml().

        Self-consistency only: the sample is the subject, so an operator edit
        changes which fixtures run, never what a fixture must contain.

        Args:
            spec_path: The example YAML file (parametrized).
        """
        from plt_optimizer.generate.schema import parse_yaml

        # No job-config path: examples keep the historical all-optional
        # contract (the required-when-unconfigured gate is exercised in
        # test_job_config.py).
        job = parse_yaml(spec_path)
        assert job.name

    @pytest.mark.parametrize(
        "spec_path",
        _example_job_specs(),
        ids=lambda path: path.name,
    )
    def test_example_validates_against_committed_json_schema(self, spec_path: Path) -> None:
        """examples/job_specs/*.yaml conform to the committed JSON Schema.

        Exercises the artifact as a *machine-usable* contract (the workflow
        documented in docs/schema/README.md), catching e.g. broken ``$ref``
        pointers that ``parse_yaml`` alone would not surface. Checks the
        sample against the schema only — no generated artifact is compared.

        Args:
            spec_path: The example YAML file (parametrized).
        """
        import jsonschema  # type: ignore[import-untyped]  # no stubs published
        import yaml

        schema = json.loads((ARTIFACTS_DIR / "job_spec.schema.json").read_text(encoding="utf-8"))
        raw = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        jsonschema.validate(raw["job"], schema)
