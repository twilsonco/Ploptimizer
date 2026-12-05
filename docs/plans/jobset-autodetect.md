# Plan: Auto-detect jobset YAMLs — make `--jobset` optional

Status: IMPLEMENTED 2026-12-04 (goal `b67c903b-7b98-465c-9264-47967939bca0`;
CLI byte-parity verified, harness live runs green, full suite green).

> **Follow-up (same day):** the branch is unreleased, so backward
> compatibility was dropped — `--jobset` is now fully **removed** from
> `plt-optimizer generate` and `run_integration_test.py` (and every doc,
> docstring, usage text, and generated reference). The root element alone
> selects the pipeline; passing `--jobset` is an unrecognized-option error.
> This plan's flag-parity wording (“stays as an alias”) is historical.

Source: `docs/TODO.md:65` — "Can we enhance `run_integration_test.py` and
`plt-optimizer generate` so that the `--jobset` arg is no longer necessary.
Should be able automatically identify jobset yaml files because the top-most
field is `jobset`."

## Motivation

Both entry points currently require an explicit `--jobset` flag to enter the
batch pipeline:

- `plt-optimizer generate` (`plt_optimizer/cli/generate.py`) dispatches on
  `args.jobset is not None` (`_run_generate`, line ~499). Passing a jobset as
  the positional spec falls into the single-job flow and fails schema
  validation with a confusing spec error.
- `scripts/run_integration_test.py` `main()` *rejects* a jobset passed without
  `--jobset` (lines ~1973–1981: "is a jobset, not a job spec … run it with
  --jobset", pinned by `tests/test_run_integration_report.py::
  TestReportOptions::test_a_set_without_the_flag_is_refused` at ~line 600).

The user must remember which file is which, even though the file itself
declares its kind. Detecting the root key makes the flag a redundant
incantation.

## Background — what already exists

- **Detection primitive (done):** `plt_optimizer.generate.jobset.is_jobset_file()`
  (`plt_optimizer/generate/jobset.py:685`) — loads raw YAML, returns `True`
  when the root mapping has a `jobset` key; returns `False` on OSError/YAMLError.
  Already used by `run_integration_test.py` (`_collect_jobset_paths`,
  directory default-scan), `scripts/validate_job_spec.py`, and tests.
- `parse_jobset_yaml()` (jobset.py:601) already reports a single-job spec fed
  to `--jobset` ("this is a single-job spec (root key 'job') …").
- CLI jobset entry: `_run_generate_jobset(args)` (generate.py:862) reads
  `args.jobset` for the path, enforces mutual exclusivity with a positional
  spec (lines ~896–903), checks file existence (~905), defaults output dir to
  the jobset's parent (~909).
- Harness jobset entry: `_run_single_jobset(jobset_yaml: Path) -> int`
  (run_integration_test.py:1583). `main()` parses argv manually; `--jobset`
  sets `jobset_mode`; positional path(s) follow.
- Pinned tests to touch: `tests/test_cli.py` (`TestGenerateSubcommand`,
  `--jobset` parse + e2e + mutual exclusion, lines ~145–260) and
  `tests/test_run_integration_report.py` (jobset-mode block ~555–620,
  arg-validation block ~768–790).

## Assumptions (flag these in review)

1. **`--jobset` stays, as an accepted alias** — the TODO says "no longer
   necessary", not "remove". Deleting it would break the README/README_DEV/
   skills invocations, the generated `JOBSET.md`, and existing shop scripts.
   After this change it is optional: batch mode auto-runs from the path, and
   `--jobset` (including `--jobset` with *no* path, defaulting to
   `examples/job_specs/job_sets`) keeps working verbatim.
2. **Passing a jobset file where a job spec was required flips from
   error/refusal to "run the batch pipeline"** in both tools. This is the
   requested behavior change; record it in `CHANGELOG.md` under Changed.
3. **Detection = root mapping has a `jobset` key** (exactly the TODO's rule),
   implemented by reusing `is_jobset_file()`. A malformed-YAML file returns
   False and falls through to the normal spec path, where the YAML error
   surfaces — acceptable, no new error taxonomy.
4. **Harness directory sweeps classify each file**: jobset files run through
   `_run_single_jobset`, job specs through `_run_single_spec`, in sorted
   order. `--jobset <dir>` keeps its current "only the sets" semantics
   (`_collect_jobset_paths` unchanged).
5. `generate <jobset.yaml> --jobset other.yaml` (both given) keeps the
   existing "mutually exclusive" error — auto-detection only kicks in when
   `--jobset` is absent.

## Design

### A. `plt_optimizer/cli/generate.py`

In `_run_generate` (after the existing "spec exists / is_file" checks, so the
probe only sees existing files):

```python
if is_jobset_file(spec_path):
    args.jobset = spec_path
    args.spec = None          # keeps _run_generate_jobset's exclusivity check green
    return _run_generate_jobset(args)
```

Clearing `args.spec` matters: `_run_generate_jobset` reads `args.jobset` as
the spec path for reports, output-dir default, and name default — routing
through it verbatim makes `generate batch.yaml` byte-identical to
`generate --jobset batch.yaml` (reports record `spec_path` the same file).

Help text: positional `spec` → "Path to a job specification YAML, or a
jobset YAML (auto-detected by its `jobset` root element)". `--jobset` help →
note it is an explicit override, "equivalent to passing the jobset as the
positional spec". Import `is_jobset_file` lazily inside the branch (matches
the existing lazy `from plt_optimizer.generate.jobset import ...` style at
line ~880, keeps CLI startup light for the Win7 constraint).

### B. `scripts/run_integration_test.py`

`main()`:

1. Replace the refusal block (jobset passed without `--jobset`) with
   `return _run_single_jobset(spec_override)`.
2. Directory mode (no `--jobset`): after `_collect_spec_paths`, dispatch each
   file through a small auto-runner — `_run_single_jobset` when
   `is_jobset_file(path)`, else `_run_single_spec` — so mixed directories run
   everything correctly. Title reflects the split (N spec(s) + M jobset(s)).
3. `--jobset` mode unchanged (flag forces batch semantics; no-path default
   dir preserved; `--jobset <dir>` still takes only the sets).
4. Update the module docstring (lines 13–26) and `_usage()` (lines ~1840–60):
   PATH is auto-classified; `--jobset` is optional/explicit-batch.

Detection cost is one `yaml.safe_load` per file — negligible at spec sizes,
same probe the directory collector already performs.

### C. Tests (written immediately with each code change, per AGENTS.md)

`tests/test_cli.py`:
- New: `generate <jobset.yaml>` (positional, no flag) runs the batch pipeline
  end-to-end — mirror `test_generate_jobset_runs_the_jobset_pipeline`
  fixture (`tests_deps` jobset export batch), assert the same reports +
  shared PLTs, and that `report.json`'s `spec_path` is the jobset file.
- New: a job-spec positional is NOT treated as a jobset (spec path unchanged;
  existing `test_generate_accepts_spec_file` covers, add the explicit
  negative if it doesn't assert the single-job flow).
- Keep unchanged: `--jobset` parse, e2e, mutual-exclusion test.

`tests/test_run_integration_report.py`:
- Replace `test_a_set_without_the_flag_is_refused` with
  `test_a_set_without_the_flag_routes_to_batch` (path reaches
  `_run_single_jobset`).
- New: mixed directory — one `job:` root and one `jobset:` root file; the
  sweep dispatches each to its runner (monkeypatched recorders), sorted
  order preserved, summary lists both.
- Keep: `--jobset` flag tests, `--jobset a.yaml b.yaml` refusal, usage/help
  assertions.

### D. Docs & record

- `README.md` `generate --jobset` section (~line 171): add the plain-path
  synopsis `plt-optimizer generate batch.yaml`.
- `docs/INTEGRATION_TESTING.md` Jobset Mode section (~line 61): auto-detect
  examples; note mixed directory sweeps.
- `plt_optimizer/cli/AGENTS.md`: update the `--jobset` flag-list entry.
- Generated references: update the synopsis string in
  `docs/schema/generate_ai_docs.py` (~line 1294: "Run it with
  `plt-optimizer generate --jobset batch.yaml`") then regenerate
  (`python docs/schema/generate_ai_docs.py` → `python docs/schema/generate_skills.py`)
  so the drift pins in `tests/test_job_spec_docs.py` /
  `tests/test_job_spec_skills.py` pass.
- `CHANGELOG.md`: Added (auto-detection) + Changed (jobset-as-positional no
  longer refused; harness auto-classifies directories).
- `docs/TODO.md:65`: check off / move the entry per the repo's DONE.md
  convention.
- `docs/plans/jobset.md` stays historical (contract record of the original
  feature) — not edited.

## Task order

1. CLI auto-detect + its tests (A + C-cli).
2. Harness auto-detect + its tests (B + C-harness).
3. Docs + changelog + TODO/DONE bookkeeping + generated-ref regeneration (D).
4. Full verification sweep.

## Verification / completion criteria

- `uv run pytest tests/test_cli.py tests/test_run_integration_report.py` — all
  pass, including the new auto-detect tests and every kept `--jobset` test.
- Manual e2e (with `MPLBACKEND=Agg`, `--no-plots`):
  - `python main.py generate "examples/job_specs/job_sets/jobset example.yaml" -o /tmp/jsad/ --no-plots`
    → exit 0, writes `generation_report/jobset.json` + batch `report.json`
    (identical shape to the `--jobset` run).
  - `python main.py generate tests_deps/test123_spec.yaml -o /tmp/jsad2/ --no-plots`
    → single-job path unchanged.
  - `python scripts/run_integration_test.py "examples/job_specs/job_sets/jobset example.yaml" --no-plots`
    → exit 0 through the batch phases (the old refusal is gone).
  - `python scripts/run_integration_test.py --jobset --no-plots` → unchanged
    default-directory batch behavior.
  - `python main.py generate "examples/job_specs/job_sets/jobset example.yaml" --jobset <other jobset> `
    → still the "mutually exclusive" error.
- Full `uv run pytest` green; `ruff check .` + `ruff format --check .` clean;
  `mypy plt_optimizer/` clean (scripts/ is lint-scope, not mypy-scope).
- Docs drift tests pass after regeneration; `--jobset` remains fully
  documented as the explicit alias.
