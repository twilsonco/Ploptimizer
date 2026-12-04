# `usage.material`: make the multi-plate stock number unmixable

Status: **proposed** (2026-12-03, HEAD `4f661f7`). Addresses `docs/TODO.md:3-7`
("Fix `usage.material`: `waste_sq_in` is negative on every multi-plate job").

---

## 1. Motivation

The shop reads the usage report to answer one purchasing question: *how much
material did this job cost me, and how much of it did I throw away?* Today the
report gives them a sheet area **per plate** (`usage.layout.by_plate[].sheet_sq_in`)
and an ink area **per job** (`usage.material.label_bbox_area.sq_in`,
`usage.layout.total.coverage_pct`) with nothing next to the sheet number saying
which grain it is on. The TODO entry is what happens when those two grains are
subtracted: a "waste" of **−389.71 in²** and a "utilization" of **313.22 %** on a
4-plate job.

The fix is not to move a number. It is to make every sheet figure in the report
carry its own plate count and its own decomposition, so the subtraction a
reader wants to do is the subtraction the report already did.

## 2. What the TODO claims, and what the code actually does (measured)

### 2.1 The named fields do not exist

`grep -rn "waste_sq_in\|utilization_pct"` over the whole repo hits **only**
`docs/TODO.md:3-7` and `docs/DONE.md:31,41`. No code, no test, no fixture emits
those keys. The real fields are:

| Block | Per-plate fields | Job-total fields |
|---|---|---|
| `usage.material` (`_material_usage`, `plt_optimizer/generate/usage_stats.py:1392-1470`) | `by_material[].{plates, sq_in, label_instances, label_bbox_sq_in}` | `total.{plates, sq_in, sq_ft}`, `label_nominal_area.sq_in`, `label_bbox_area.sq_in` |
| `usage.layout` (`_layout_usage`, `usage_stats.py:1473-1570`) | `by_plate[].{sheet_sq_in, used_sq_in, envelope_sq_in, coverage_pct, empty_sq_in, rotated_labels, fingerprint}` | `total.{plates, rotated_labels, empty_sq_in, coverage_pct, fingerprint}` |

### 2.2 The alleged cause (unique sheet size vs per-plate ink) is not in the code

`_material_usage` walks plates and accumulates per material
(`usage_stats.py:1421-1427`):

```python
span_x = float(plate.left_clearance) + float(plate.width)
span_y = float(plate.top_clearance) + float(plate.height)
area = span_x * span_y
total_area += area
area_by_material[material] = area_by_material.get(material, 0.0) + area
plates_by_material[material] += 1
```

Both sides are summed **per plate**, and `by_material[].plates` is the plate
count. `_layout_usage` is per plate by construction (`by_plate` has one row per
plate; `total.sheets = sum(row["sheet_sq_in"])`, `usage_stats.py:1549`). No
unique-size collapsing exists on either side of any subtraction.

### 2.3 Where the reported numbers really come from

`182.86 in²` is **one** sheet: `(12 + 1.52) × (12 + 1.52) = 182.79 in²` — a
12×12 plate with the shop's 1.52 in clearance, measured by the sheet-span
formula. `572.57 in²` is a **job's** ink. Subtracting/dividing those two gives
exactly the TODO's `−389.71` and `313.22 %`.

Reproduced on `examples/job_specs/2026-09-28 adk.yaml` (job `ADK 111577 UPS2`,
`layout: columns`, material `kw`, 8 label instances, 192.0 in² ink) through the
production path (`prepare_job` → list-marker/line-content/h-compress/compression
pre-passes → `generate_layout_with_bounds` → `_material_usage` / `_layout_usage`),
with a `/tmp` copy of `job-config.json` (plate + clearance overridden; the repo
was not written to):

| plate / clearance | plates | `material.total.sq_in` | `layout.total.coverage_pct` | `by_plate[1].sheet_sq_in` | `by_plate[1].used_sq_in` | one plate's sheet − job ink | "utilization" |
|---|---|---|---|---|---|---|---|
| 12×12, clr 0 | 2 | 288.00 | 66.667 % | 144.00 | 144.00 | **−48.00** | **133.33 %** |
| 12×12, clr 1.52/1.52 | 2 | 365.5808 | 52.519 % | 182.7904 | 144.00 | **−9.21** | **105.04 %** |
| 24×16, clr 0 (shop default) | 1 | 384.00 | 50.000 % | 384.00 | 192.00 | +192.00 | 50.00 % |

Every multi-plate row in the first two rows of that table yields a negative
"waste" and a >100 % "utilization" when a reader does the arithmetic the TODO
did. The report's own totals stay consistent (`coverage_pct` 66.667 % / 52.519 %,
never >100) — the report is *internally* correct and *externally* misreadable.

Probe (read-only, writes to `/tmp` only): `/tmp/plt_probe/probe2.py`,
`python3 /tmp/plt_probe/probe2.py 12 12 1.52 1.52`.

### 2.4 The real defects found while measuring

- **D1 — grains are unlabelled.** No sheet figure in `usage.material` states the
  plate count next to the *per-sheet* area, and no figure anywhere gives the
  sheet's **dimensions** (only `usage.layout.by_plate[].fingerprint`/`sheets`
  strings, which are digests for diffing, not reading). `summary.txt` prints
  `material: 2 plates 365.581 sq in` (`_material_lines`, `usage_stats.py:5190-5195`)
  — plate count yes, per-sheet area and dimensions no.
- **D2 — clearance is invisible.** The sheet span includes the left/top
  clearance strips (`usage_stats.py:1416-1419`, `1509-1512`) — material the shop
  buys and never engraves, 21.2 % of a 12×12 sheet at 1.52 in — and nothing in
  the report separates it. Same engraving: 100 % coverage at clearance 0,
  78.8 % at 1.52.
- **D3 — the clamps are silent.** `_layout_usage` (`usage_stats.py:1522-1527`)
  caps coverage at 100 and floors `empty_sq_in` at 0 to keep a packer-tight
  plate from printing 100.0000001 %. That is right for rounding and wrong for
  real overflow (an oversized label placed on a plate too small for it): a
  genuinely over-full plate now prints `coverage 100 %`, `empty 0`, and the
  negative number disappears with no trace.
- **D4 — sheet weight is left as an exercise.** `_weight_usage`
  (`usage_stats.py:1620-1640`) deliberately weighs labels only; `summary.txt`
  closes with *"Sheet weight = usage.material area x the same density"*
  (`_weight_lines`, `usage_stats.py:5331-5335`). The shop has to do the
  multiplication on the sheet side of D1/D2.
- **D5 — the harness header is one plate too.** `JobMetrics.plate_w_in` /
  `plate_h_in` are read off `packed[0]` (`scripts/packing_benchmark.py:461-462`,
  printed at `:481`), so a mixed-size job prints `sheet=13.52x13.12in` above
  totals summed over every plate. The most plausible origin of the "4 plates,
  12x12" note in the TODO.

## 3. Decisions (agreed 2026-12-03)

1. **Denominator stays the sheet including clearance** — that is the material
   the shop buys, and it is what both `_material_usage` and
   `packing_benchmark.measure_plate` already charge. The usable box and the
   clearance strips become **explicit additive terms**; no existing key changes
   meaning, so no reported number moves.
2. **Surfaces**: `by_material` plate-count/sheet-dimension visibility, the
   `summary.txt` sheet lines, `summary.json` keys pinned by tests, and the
   `usage.weight` sheet row.
3. **Overflow guard**: clamp (already the behaviour for coverage/empty) **plus a
   `logging.warning`** and an auditable `overflow_sq_in`, so a real over-full
   plate is loud and visible instead of silently 100 %.
4. **Docs**: rewrite the `docs/TODO.md` entry with the measured repro and the
   real field names, and record the outcome in `docs/DONE.md`.

## 4. Design

All new keys are **additive**; every existing key keeps its exact value and
meaning. Naming follows the block it lives in (`coverage_pct` in `material` is
defined identically to `usage.layout`'s, so the shop sees one coverage number).

### 4.1 `usage.material` (per plate summed, as today)

`total` and each `by_material[]` row gain:

| Key | Definition | 12×12 + 1.52 clr, 2 plates |
|---|---|---|
| `sheet_sq_in` | one sheet's area when every plate in the bucket shares one size, else `None` | 182.7904 |
| `sheet_dims` | `"<n>x <span_w>x<span_h> in"` in the fingerprint's sheet-string format | `"2x 13.5x13.1 in"` |
| `usable_sq_in` | `Σ plate.width × plate.height` (the box the packer may engrave) | 288.0 |
| `clearance_sq_in` | `Σ (sheet − usable)` | 77.5808 |
| `clearance_pct` | `clearance_sq_in / sq_in × 100` | 21.222 |
| `coverage_pct` | `label_bbox_sq_in / sq_in × 100` (job row: same ratio over the job) — **must equal `usage.layout.total.coverage_pct`** | 52.519 |
| `usable_coverage_pct` | `label_bbox_sq_in / usable_sq_in × 100` | 66.667 |

`by_material[].plates` is already the plate count the TODO asked for; it is
documented, not duplicated. `total.plates` likewise.

### 4.2 `usage.layout.by_plate[]` (self-labelling sheet + overflow guard)

| Key | Definition |
|---|---|
| `sheet_usable` | `"<w>x<h> in"` — the declared/allocated usable box |
| `sheet_span` | `"<w>x<h> in"` — the material span incl. left/top clearance |
| `clearance_in` | `[left, top]` as configured on that plate |
| `usable_sq_in`, `clearance_sq_in` | as above, per plate |
| `sheet_source` | `"declared:<plate_id>"` for a plate declared in the spec, `"job_default_plate"` for an auto-allocated one (e.g. `kw_default_plate_1`) |
| `overflow_sq_in` | `max(0, used_sq_in − sheet_sq_in)` — non-zero ⇒ the plate was over-full and `coverage_pct` was clamped |

`sheet_source` needs the declared plate ids, so `_layout_usage` gains an
optional `declared_plate_ids: Collection[str] = ()` keyword; callers that do not
pass it get `sheet_source: null` (no guessing from `plate_id` strings).

When `overflow_sq_in > 0`: one `logging.warning` per plate,
`"Plate %s: labels cover %.2f in2 on a %.2f in2 sheet (+%.2f in2 over) - coverage clamped to 100%%"`.
The watch daemon logs warnings only, which is the intended channel
(`AGENTS.md` §4 Silent Execution).

### 4.3 `usage.weight` sheet row

`total.sheet_lb` / `total.sheet_oz` and each `by_material[].sheet_lb` /
`sheet_oz`: `Σ (plate sheet area incl. clearance × that plate's density)`.
Same opt-in semantics as the label weights — `null` and the `available: false`
convention when no density is configured. `_weight_usage`
(`usage_stats.py:1663-1700`) already resolves a per-plate density map, so no new
plumbing. The `summary.txt` footnote (`usage_stats.py:5331-5335`) is replaced by
the printed number.

### 4.4 `summary.txt` (`_material_lines`, `usage_stats.py:5178-5210`)

```text
  material: 2 plates  365.581 sq in (2.539 sq ft)
    sheet: 2x 13.5x13.1 in = 182.79 sq in each  (12.0x12.0 usable + 1.52/1.52 clearance)
    coverage 52.519% of sheet  |  66.667% of usable  |  21.222% of every sheet is clearance
    kw: 2 plates  365.581 sq in (2.539 sq ft)  8 label(s)  boxes 192.0 sq in
```

The per-material rows keep their current line, so existing greps on
`summary.txt` (and the `jobset` rollups, `plt_optimizer/generate/jobset_report.py:456-567`)
keep working.

### 4.5 Geometry rules

- One definition of "sheet" everywhere: `(left_clearance + width) × (top_clearance + height)`,
  matching `packing_benchmark.measure_plate` (`scripts/packing_benchmark.py:394-429`)
  and `PackedPlate`'s documented frame (`plt_optimizer/generate/packing/layout.py:120-165`).
  Factor it into one helper and have `_material_usage`, `_layout_usage` and the
  weight row call it.
- Rounding stays `USAGE_FLOAT_DECIMALS` (report determinism, `docs/DONE.md:25`).
- A `usable_sq_in` of 0 (zero-size plate) reports `usable_coverage_pct: null`,
  never a division by zero, mirroring today's `sheet == 0 → coverage 0.0` guard.

## 5. Steps (ordered; one conventional commit each)

1. **Baseline.** Record the suite baseline (done: full suite green at `4f661f7`,
   10 m 35 s; `tests/test_usage_stats.py` + `tests/test_usage_relayout.py` green —
   the 4 failures noted in `docs/DONE.md:31` are gone) and the pre-change probe
   table (§2.3) into this file.
   *Verify:* `.venv/bin/python -m pytest -q --no-cov` exit 0. Note: `uv run`
   currently fails in this environment (`failed to open file
   /Users/haiiro/.cache/uv/sdists-v9/.git: Operation not permitted`) — use the
   repo `.venv` and report that to the user, do not "fix" it silently.
2. **Sheet-geometry helper + `_material_usage` terms (§4.1)** with unit tests in
   `tests/test_usage_stats.py` (the material block's tests live there;
   `:856` and `:883` already pin per-row sheet areas).
   *Verify:* for the 12×12 + 1.52 config: `total.sq_in 365.5808`,
   `usable_sq_in 288.0`, `clearance_sq_in 77.5808`, `coverage_pct 52.519`,
   `usable_coverage_pct 66.667`, `sheet_sq_in 182.7904`, `by_material[0].plates 2`;
   `total.coverage_pct == usage.layout.total.coverage_pct`; a 4-plate job's
   `total.sq_in == 4 × sheet_sq_in`.
3. **`_layout_usage` sheet terms + `sheet_source` + `overflow_sq_in` + warning
   (§4.2)** with tests, including a synthetic over-full plate asserting
   `overflow_sq_in > 0`, `coverage_pct == 100.0` and one `caplog` WARNING.
   *Verify:* existing layout tests unchanged (per-plate
   `sheet_sq_in`/`coverage_pct`/`empty_sq_in` values byte-identical).
4. **`usage.weight` sheet row (§4.3)** + tests (configured, partially
   configured, unconfigured → `null`/`available: false`).
   *Verify:* `sheet_lb == Σ plate sheet_sq_in × density`; unconfigured job keeps
   `available: false`, `total.sheet_lb: null`; `jobset_report` rollups unchanged.
5. **`summary.txt` renderers (§4.4)** + text tests.
   *Verify:* the new lines appear for a 2-plate job; `tests/test_cli.py`,
   `tests/test_jobset_export.py`, `tests/test_substitution.py` material greps
   still pass.
6. **The TODO regression test**: a 4-plate 12×12 + 1.52-clearance job pinned end
   to end at the `usage` block — `total.sq_in == 4 × 182.7904`,
   `total.coverage_pct ≤ 100`, and no key anywhere in `usage.material` /
   `usage.layout` negative. Name it after the TODO (e.g.
   `test_multiplate_sheet_area_is_per_plate_todo_2026_12`).
   *Verify:* the test fails against a deliberately unique-size-summing variant
   (mutation check, then revert).
7. **Docs.** Rewrite `docs/TODO.md:3-7` (fields that do not exist, the real
   repro, the fix); append the `docs/DONE.md` entry with the §2.3 table; mark the
   "Labels, not sheets" decision in `docs/plans/material-weight.md` as
   superseded by §4.3.
   *Verify:* no schema field was added → `docs/schema/generate_ai_docs.py` /
   `generate_skills.py` output is unchanged (`git diff --stat` empty for
   `docs/skills/`, `docs/schema/`).
8. **Gate.** Full suite, `ruff check .` + `ruff format --check .` (repo-wide per
   `AGENTS.md` §1), `mypy plt_optimizer` (strict).
   *Verify:* all green; `tests/test_generate_determinism.py` green (report keys
   are additive; `*.plt` bytes untouched — no parser/writer change, so the
   identity suite is not in the blast radius).

## 6. Completion criteria

- [ ] `usage.material` `total` and `by_material[]` carry `sheet_sq_in`,
      `sheet_dims`, `usable_sq_in`, `clearance_sq_in`, `clearance_pct`,
      `coverage_pct`, `usable_coverage_pct`; documented in the block's docstring.
- [ ] `usage.layout.by_plate[]` carries `sheet_usable`, `sheet_span`,
      `clearance_in`, `usable_sq_in`, `clearance_sq_in`, `sheet_source`,
      `overflow_sq_in`.
- [ ] No reported sheet figure anywhere in the report can be read as a
      single-sheet number for a multi-plate job: every one sits next to its
      plate count.
- [ ] Over-full plate ⇒ `overflow_sq_in > 0` **and** one WARNING in the log;
      rounding-only overfill (the 12×12 clr 0 plate at exactly 100 %) does
      **not** warn (epsilon-guarded, e.g. `1e-9` like
      `scripts/packing_benchmark.py:419`).
- [ ] `usage.weight` reports sheet pounds/ounces (and `null` when unconfigured).
- [ ] `usage.material.total.coverage_pct == usage.layout.total.coverage_pct`,
      pinned by a test.
- [ ] 4-plate multi-plate regression test green; no negative area/coverage in
      the whole `usage` block for that job.
- [ ] Full suite, repo-wide ruff (check + format), strict mypy green.
- [ ] `docs/TODO.md` corrected, `docs/DONE.md` records the fix with the measured
      table, `docs/plans/material-weight.md` decision marked superseded.

## 7. Compatibility & risks

- **Additive JSON only.** No key renamed, removed, or redefined;
  `jobset_report.py:456-567` and the `usage_relayout` harness keep reading the
  same values.
- **Determinism.** Report-only; placement, packing and `*.plt` bytes are
  untouched. `layout.total.fingerprint` is computed from slots, not from these
  keys, so cross-run join semantics are unchanged (`docs/DONE.md:25`).
- **Python 3.8 / Windows 7** (`AGENTS.md` §5): `plt_optimizer/` keeps
  `typing.Dict/List/Optional` annotations — no PEP 604 `X | Y` at runtime in the
  package (dev-only `scripts/packing_benchmark.py` already uses modern syntax
  and stays out of the Win7 import path).
- **Silence.** Exactly one warning per over-full plate, never per label
  (`AGENTS.md` §4).
- **Logging in a pure function.** `_material_usage` / `_layout_usage` are pure
  aggregators today; the warning needs a module logger (the module already
  imports `logging`? verify in step 3 — if not, add `logger = logging.getLogger(__name__)`).
- **Risk: goldens.** No test pins `usage.material` totals today
  (`grep -rn "waste_sq_in" tests/` empty; `sheet_sq_in` only at
  `tests/test_usage_stats.py:856,883` and `tests/test_packing_benchmark.py`), and
  no value changes, so golden churn is expected to be zero. Step 8 is the arbiter.
- **Out of scope:** the benchmark header (`D5`) fix is one line and welcome, but
  it changes `--json` output; do it only if the user wants it. Jobset-level
  sheet-weight rollup, and the `usage.weight` `by_plate` sheet split.

## 8. Files touched

| Path | Change |
|---|---|
| `plt_optimizer/generate/usage_stats.py` | `_material_usage` (:1392), `_layout_usage` (:1473), `_weight_usage` (:1663), `_material_lines` (:5178), `_weight_lines` (:5275), sheet-geometry helper |
| `plt_optimizer/generate/jobset_report.py` | none (consumer — verified unchanged) |
| `tests/test_usage_stats.py` | material/layout/weight term tests, overflow-warning test, §5.6 multi-plate regression |
| `tests/test_packing_benchmark.py` | untouched (its invariants `:413`, `:420` are the cross-check that sheet geometry agrees) |
| `docs/TODO.md`, `docs/DONE.md`, `docs/plans/material-weight.md`, this file | docs |
