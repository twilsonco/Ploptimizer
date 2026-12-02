r"""Label identity: the key the ``usage`` report is joined on.

``usage.by_label`` / ``usage.by_spec`` / ``usage.by_material`` and the
``distance`` / ``time`` rows are keyed on label identity, and the shop joins a
job's production accounting between runs on those keys. They used to be minted
with ``uuid4`` per call, so two runs' ``usage`` blocks of one job shared no key at
all. These tests pin the contract that replaced it
(``docs/DONE.md``, ``docs/skills/engraving-jobs/running-and-troubleshooting/
references/semantics.md``):

* a label that declares ``id`` keeps it verbatim (``key_source == "declared"``);
* a label that does not (a root-level job - ``JobSpec`` has no ``id`` field)
  gets ``label_{sha256}`` of its own content;
* identity follows the label's content, not its name, its copy count, or the
  sheet it was packed onto - placement coordinates are packer OUTPUT, and keying
  identity to them would re-import the run-sensitivity the 2026-12-02
  determinism fix removed;
* ids are minted from content, never from a salted builtin ``hash`` and never
  from a random source, so they agree across calls, processes and machines.
"""

# The language server will not re-parse plt_optimizer/generate/resolution.py
# ("file too large for LSP diagnostics (7375 lines > 5000 limit)"), so its
# cached view of ``ResolvedLabel`` predates the ``key_source`` field this module
# pins and reports it as unknown. Verified stale: every other field of the
# dataclass, including ones declared after ``key_source``, resolves. The type
# gate this repo enforces (root ``AGENTS.md`` section 1) is ``mypy`` strict on
# ``plt_optimizer``, which resolves the field; it is present at runtime (these
# tests read it).
# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import yaml

from plt_optimizer.generate.resolution import (
    LABEL_ID_DIGEST_CHARS,
    LABEL_ID_PREFIX,
    ResolvedLabel,
    generate_label_id,
    label_content_digest,
    mint_label_ids,
    resolve_job_spec,
)
from plt_optimizer.generate.schema import JobSpec, LabelSpec

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DEPS = REPO_ROOT / "tests_deps"


def _label(**overrides: Any) -> LabelSpec:
    """Return one minimal label; ``id=""`` asks the resolver to mint the id.

    Args:
        overrides: Fields to set on the authored label.

    Returns:
        A validated :class:`LabelSpec`.
    """
    payload: Dict[str, Any] = {
        "id": "",
        "width": 3.0,
        "height": 2.0,
        "content": [{"text": "WIDGET"}],
    }
    payload.update(overrides)
    return LabelSpec.model_validate(payload)


def _job(*labels: LabelSpec, **overrides: Any) -> JobSpec:
    """Return a one-plate job carrying ``labels`` (empty = a root-level job).

    Args:
        labels: The job's labels.
        overrides: Fields to set on the job.

    Returns:
        A validated :class:`JobSpec`.
    """
    payload: Dict[str, Any] = {"name": "Identity", "width": 12.0, "height": 12.0}
    if labels:
        payload["labels"] = [label.model_dump(mode="json") for label in labels]
    else:
        # A job with no `labels` is the root-level form: the job itself is the
        # label, and it is the only shape with no declared id to keep.
        payload["content"] = [{"text": "WIDGET"}]
    payload.update(overrides)
    return JobSpec.model_validate(payload)


def _twin(name: str) -> JobSpec:
    """Return one of the expression/decimal twin fixtures as a job."""
    payload = yaml.safe_load((TESTS_DEPS / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict) and isinstance(payload.get("job"), dict)
    return JobSpec.model_validate(payload["job"])


def _ids(job: JobSpec) -> List[str]:
    """Return the resolved label ids of ``job``, in job order."""
    return [label.id for label in resolve_job_spec(job)]


class TestGeneratedIds:
    """A label with no declared ``id`` is keyed by a digest of its content."""

    def test_root_level_job_mints_a_content_hash_id(self) -> None:
        """A root-level job (no ``id`` field on ``JobSpec``) is keyed by content."""
        job = _job()
        resolved = resolve_job_spec(job)
        assert resolved[0].id == f"{LABEL_ID_PREFIX}{label_content_digest(job)}"
        assert len(resolved[0].id) == len(LABEL_ID_PREFIX) + LABEL_ID_DIGEST_CHARS
        assert resolved[0].key_source == "content_hash"

    def test_ids_are_stable_across_calls(self) -> None:
        """The same spec, resolved twice in one process, yields the same ids.

        This is the property the shop joins on: ``uuid4`` per call made every
        the per-label ``usage`` key move, so two runs' ``usage`` blocks of one job
        could not be diffed at all.
        """
        assert _ids(_job(_label(), _label(width=4.0))) == _ids(_job(_label(), _label(width=4.0)))

    def test_distinct_content_gets_distinct_ids(self) -> None:
        """Two labels that engrave differently never share a key."""
        ids = _ids(_job(_label(), _label(width=4.0), _label(content=[{"text": "OTHER"}])))
        assert len(set(ids)) == 3, ids

    def test_identical_siblings_get_deterministic_distinct_ids(self) -> None:
        """Two labels with identical content get ``X`` and ``X~2``, never a random suffix.

        They are accounted separately (each is packed, each travels), and the
        suffix must be reproducible - ``_2`` is avoided because the placement-id
        join (``"{spec_id}_{i}"``) reads that as copy 2 of the colliding spec.
        """
        ids = _ids(_job(_label(), _label()))
        assert ids[0].startswith(LABEL_ID_PREFIX)
        assert ids[1] == f"{ids[0]}~2", ids
        assert len(set(ids)) == 2

    def test_ids_are_stable_across_processes(self) -> None:
        """Content-derived ids survive process boundaries (a salted ``hash`` would not)."""
        snippet = (
            "import json,yaml;"
            "from pathlib import Path;"
            "from plt_optimizer.generate.schema import JobSpec;"
            "from plt_optimizer.generate.resolution import resolve_job_spec;"
            f"job=JobSpec.model_validate(yaml.safe_load("
            f"Path({str(TESTS_DEPS / 'expr_twin_decimal_spec.yaml')!r}).read_text())['job']);"
            "print(json.dumps([l.id for l in resolve_job_spec(job)]))"
        )
        ids = [
            json.loads(
                subprocess.run(
                    [sys.executable, "-c", snippet],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=True,
                    env={"PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin"},
                ).stdout
            )
            for seed in ("0", "1")
        ]
        assert ids[0] == ids[1], ids


class TestDeclaredIds:
    """An authored ``id`` is the shop's own naming, and it always wins."""

    def test_declared_id_is_kept_verbatim(self) -> None:
        """A label that names itself is keyed by that name, unchanged."""
        assert _ids(_job(_label(id="front"), _label(id="back", width=4.0))) == ["front", "back"]

    def test_key_source_marks_a_declared_id(self) -> None:
        """Provenance is recorded so a report reader can tell the two sources."""
        assert all(
            label.key_source == "declared" for label in resolve_job_spec(_job(_label(id="front")))
        )

    def test_generated_id_never_collides_with_a_declared_one(self) -> None:
        """A generated id that would land on a declared id is suffixed, not reused.

        The pathological case: a user authors the very digest string of a
        sibling. Two labels must never share a key - merging their usage rows
        silently corrupts a joined accounting history.
        """
        sibling = _label()
        base = generate_label_id(sibling)
        ids = mint_label_ids([_label(id=base), sibling])
        assert ids == [base, f"{base}~2"], ids


class TestDigestScope:
    """What makes a label the same label - the scope of the digest."""

    def test_renaming_does_not_rekey(self) -> None:
        """A display rename engraves the same label; history stays joined."""
        assert label_content_digest(_job(name="renamed job")) == label_content_digest(_job())

    def test_adding_copies_does_not_rekey(self) -> None:
        """``count`` adds packed copies; the copies already accounted for keep their key.

        Copies carry their own index in the placement id, so a copy-count edit
        adds rows to ``distance.by_label`` and re-keys no design.
        """
        job = _job()
        assert label_content_digest(job.model_copy(update={"count": 9})) == label_content_digest(
            job
        )

    def test_editing_the_sheet_does_not_rekey(self) -> None:
        """The plate, the packer and the spacing are not the label's identity.

        Placement coordinates are packer output: a plate-size edit moves every
        label, and a key derived from them would silently re-key every
        accounting row the shop has been tracking.
        """
        job = _job()
        resized = job.model_copy(
            update={
                "plates": [plate.model_copy(update={"width": 48.0}) for plate in job.plates or []]
            }
        )
        assert label_content_digest(resized) == label_content_digest(job)

    def test_editing_content_rekeys(self) -> None:
        """A label that engraves differently is a different label."""
        job = _job()
        assert label_content_digest(job.model_copy(update={"width": 4.0})) != label_content_digest(
            job
        )
        content = job.content
        assert content is not None  # the root-level job masquerading as a label
        edited = job.model_copy(
            update={"content": [content[0].model_copy(update={"text": "OTHER"})]}
        )
        assert label_content_digest(edited) != label_content_digest(job)

    def test_expression_spellings_share_one_key(self) -> None:
        """A job rewritten in decimals is the same job.

        The twin pair (``tests_deps/expr_twin_*_spec.yaml``) authors one job as
        shop-floor fractions and as the decimals those evaluate to. The
        expression surfaces that validation deliberately leaves as text -
        ``tool_options`` (evaluated at consumption) and markup tag arguments
        (glyph text) - are canonicalized before hashing, so both spellings key
        identically.
        """
        expression = _twin("expr_twin_expression_spec.yaml")
        decimal = _twin("expr_twin_decimal_spec.yaml")
        assert label_content_digest(expression) == label_content_digest(decimal)
        assert _ids(expression) == _ids(decimal)


class TestResolvedLabelShape:
    """The id contract is visible on the resolved label, not only in the report."""

    def test_resolved_labels_carry_unique_ids(self) -> None:
        """No two resolved labels of one job share a key."""
        resolved: List[ResolvedLabel] = resolve_job_spec(
            _job(_label(id="front"), _label(), _label(), _label(width=5.0))
        )
        ids = [label.id for label in resolved]
        assert len(set(ids)) == len(ids), ids

    def test_key_source_is_only_declared_or_content_hash(self) -> None:
        """The provenance field is a closed set - a report reads it as an enum."""
        resolved = resolve_job_spec(_job(_label(id="front"), _label()))
        assert [label.key_source for label in resolved] == ["declared", "content_hash"]
