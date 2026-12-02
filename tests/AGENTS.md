# AGENTS.md - Test Suite (`tests/`)

Parent contract: [`../AGENTS.md`](../AGENTS.md) - §2 (Testing & Coverage) is the
governing standard: 100% coverage for core parsing/writing/optimization,
identity round-trips for `parser.py`/`writer.py` changes, run the suite
autonomously after modifying the codebase.

## Conventions

- **Label identity is content-derived; never pin the digest bytes.** A label
  with no declared `id` is keyed `label_{sha256-of-its-content}`
  (`resolution.py::generate_label_id`), and that key is what the `usage` report
  is joined on - so tests assert the FORM (`startswith("label_")`, equal between
  two runs, equal between the expression/decimal twins) and never a literal
  digest like `label_99d69b7b`: the literal changes with the digest scheme
  (`LABEL_ID_SCHEME`) and with any new schema field, which is by design.
  `tests/test_label_identity.py` owns the contract; see
  `docs/skills/engraving-jobs/running-and-troubleshooting/references/semantics.md`
  for the key contract the shop reads.

- 83 `test_<module_or_feature>.py` files; every module in `plt_optimizer/` plus
  CLI, UI, and integration coverage. `pytest` + `pytest-cov`.
- **Fixtures live in `tests_deps/` (frozen)** - see its README. Never move,
  rename, or edit fixture contents unless deliberately updating the fixtures
  together with the tests that pin them. Adding fixtures is the sanctioned
  direction.
- **`examples/` is user-facing sample material and no test may read it** -
  enforced by `tests/test_no_examples_fixtures.py`, which scans every `.py`/`.md`
  under `tests/` for the token `examples`. A new reference needs an `Allowed`
  entry carrying a reason; the sanctioned categories are the two sample smoke
  validators (`test_job_spec_docs.py`, `test_validate_job_spec.py` - self-consistency
  of the shipped samples, never byte equality with a generated artifact, skipping
  when the directory is missing/empty), tests that feed a real spec to a
  failure-path test as VALID input, and prose that only names a sample. The same
  test pins that the skill generator reads its recipes from `tests_deps/job_specs/`
  and that every shipped mirror equals its fixture.
- **Fixtures copied from `examples/` are byte copies** (`tests_deps/job_specs/`,
  `tests_deps/job_sets/`, `tests_deps/test_rect_grid13sheet0.plt`). The sample
  copy stays in `examples/` whenever docs/README point at it, and the copies are
  allowed to drift from it - the fixture is the test's source of truth, never the
  sample.
- Feature fixtures follow the `tests_deps/<feature>_job.yaml` pattern, pinned
  by a `Test<Feature>DemoExample` export test in
  `test_phase3_export.py` (the component AGENTS.md files list the exact pins).
- `conftest.py` mocks Tkinter (`MockStringVar`/`MockBooleanVar` wired into
  `TkinterModule`; add `MockDoubleVar` for float fields) - required by
  `ui/settings.py` tests.
- Win7 import constraint: CLI import structure is verified with a matplotlib
  import-blocker (`import main` and `plt-optimizer watch --help` must succeed
  without matplotlib) - see [`../plt_optimizer/cli/AGENTS.md`](../plt_optimizer/cli/AGENTS.md).
- Tests monkeypatch `plt_optimizer.generate.vectorize.export_per_cutter_plts`
  (the source module), not the CLI module attribute.
- **Logging isolation (`conftest.py`).** Two autouse fixtures keep log
  verbosity deterministic regardless of test order:
  `isolate_log_level_env` snapshots/restores the logging-policy env vars
  (`PLT_LOG_LEVEL` / `PLT_LOG_CONSOLE` / `PLT_LOG_FILE`), and
  `isolate_logger_level` snapshots/restores the `plt_optimizer` logger's
  level and its handlers' levels. The second one matters because the
  logger is a process-wide singleton and its level gates whether a
  record is *created* at all -- a test that leaves it at WARNING
  silences the INFO records of every later test, and a `caplog`
  assertion (which hooks the root logger) then fails only in a full-suite
  run. A test that fails alone but fails in the suite is almost always
  this leak.
- **A CLI must not leave a shared logger retuned.** `cli/generate.py::run`
  wraps the body in `_run_generate` and restores the logger's level in a
  `finally`, so the command does not permanently quiet the singleton for
  whatever runs next in the same process.

## Known failure patterns

- **Layout fingerprints are digests too: pin the RELATION, never the value.**
  `usage.layout.by_plate[].fingerprint` / `layout.total.fingerprint`
  (`usage_stats.py::layout_fingerprint`) gate a join of the slot-attributed
  `usage` rows, and the useful assertions are relations: equal between two runs
  of one layout, moved by an edit that moves a slot (spacing, rotation, plate
  size, a plate swap), unmoved by an edit that does not (plate number, sheet
  size, stock, clearance strips). One literal is pinned on purpose - the
  empty-layout value, which is the input to `LAYOUT_FINGERPRINT_SCHEME`, so a
  scheme bump fails loudly instead of silently re-labelling every report.

- **`job-config.json` is shop-tuned: tests must be ADAPTIVE to its values.**
  The shipped `job-config.json` is hand-tuned for the real shop, and retuning
  it must NEVER break a previously working test - do not pin its numbers.
  - `test_job_config.py::test_repo_config_fills_job_layer` asserts the
    injection *mechanism* (every configured job-layer field reaches the parsed
    `JobSpec` with the config's own value; the required set resolves) - never
    a literal value.
  - `test_tool_options.py` derives every header expectation from the config's
    own `tool_options` metadata (command/type/range/default) through the same
    `_clamp_*`/`_format_*` helpers the generator uses, and takes spec values
    from the frozen `tests_deps/` fixtures. A missing option skips, not fails.
  - The `JOB_SPEC.md` drift pin compares only the model-derived part and
    EXCLUDES the config-rendered "Available Tool Options" table
    (`generate_ai_docs.split_tool_options`). The `JOB_CONFIG.md` pin
    likewise excludes everything from its "Field audit (live shop config)"
    heading on (key-presence column + tool options,
    `generate_ai_docs.split_config_tool_options`) - see
    [`../docs/AGENTS.md`](../docs/AGENTS.md).
  - Spec-declared values (`tests_deps/test123_spec.yaml`: `margin` 0.1,
    `text_height` 0.5) and the suppression contract are test-owned and stay
    pinned. If you ever catch a test failing on a config-value change, fix the
    TEST to derive the value - never revert the config.
- **Demo AA-arc counts** in `test_phase3_export.py` move whenever kerning or
  arc-flattening changes - re-pin only when counts actually move.
- Generated-docs drift is pinned by `test_job_spec_docs.py` - see
  [`../docs/AGENTS.md`](../docs/AGENTS.md).
- CLI arg test template: `test_watch.py::TestParseArgsDebounceSeconds`.
- `tests_deps/test123_spec.yaml` is the default spec of
  `scripts/run_integration_test.py` and holds exactly 3 reference labels -
  consumers assume 3 labels.
