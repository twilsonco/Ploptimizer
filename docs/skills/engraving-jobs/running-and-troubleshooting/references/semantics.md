# Running the CLI and Fixing Failures — semantics

## The command

```bash
plt-optimizer generate <spec.yaml> [-o OUT] [--job-config job-config.json]
                   [--tools tools.json] [--fast-mode] [--no-plots]
                   [--keep-old-plt-dir] [--keep-old-pdf-dir]
                   [--keep-old-report-dir] [--default-plots] [-v]
```

- `<spec.yaml>` — the job spec (positional, required).
- `-o/--output` — output root (default: the spec's directory); creates `plt/`
  and `pdf/` beneath it (a `plt/` that exists is **recreated**, see Outputs).
- `--job-config` — shop defaults JSON (default `job-config.json` in the CWD;
  missing file = silent code fallbacks + no required-field gate).
- `--tools` — cutter inventory JSON (default `tools.json` in the CWD; missing
  = ideal cutters, no compression-driven downsize).
- `--fast-mode` — single travel strategy (fast, longer rapid travel).
- `--no-plots` — PLTs only, skip PDF previews.
- `--keep-old-plt-dir` — keep the sheets already in `plt/` (by default the
  directory is recreated, see Outputs).
- `--keep-old-pdf-dir` — keep the proofs already in `pdf/` (same rule).
- `--keep-old-report-dir` — keep the files already in `generation_report/`
  (same rule).
- `--default-plots` — also write the rapid-travel diagnostic PDFs.
- `-v/--verbose` — DEBUG logging.

Exit code 0 = success; non-zero = failure with the reason logged.

## Validating without running

```python
from plt_optimizer.generate.schema import parse_yaml

parse_yaml("my_job.yaml")   # raises ValueError with the exact path on failure
```

`parse_yaml` is the authoritative gate: schema structure + every cross-field
rule (form exclusivity, delimiter guards, placeholder rules, markup
validation, font names, hole expansion). The JSON Schemas
(`job_spec.schema.json`, `job_config.schema.json`) cover structure only —
use them in IDEs/validators for fast structural feedback, `parse_yaml`
before a production run.

For the CLI form of the same check (plus data-file existence and the
cutter-inventory shape), use the validating-jobs skill's
`scripts/validate_job_spec.py` / `scripts/validate_job_config.py` helpers.

## Numbers may be math expressions

Every numeric field of a job spec and of `job-config.json`, every numeric markup
tag argument, and every `tool_options` value (and its configured `min`/`max`
bound) accepts a math expression, not only a literal:

```yaml
width: 5/16                    # 0.3125
margin: 1/4 + 1/8              # 0.375
text_height: "sqrt(2)/2"
count: 5/2                     # 3 copies: halves round away from zero
relief_engraving_cutters: ["1/8", 0.0625]
tool_options: {cutting_velocity: 3/4}
```

- Evaluation happens at validation, so every report, proof and emitted PLT
  carries the resulting number — the spec is the only place a fraction appears.
- Language: `+ - * / // % **`, parentheses, the constants `pi`/`tau`/`e`/`phi`,
  radians (`sin`, `cos`, `atan2`, the hyperbolics), degrees (`sind`, `cosd`,
  `tand`, …) and `sqrt`/`cbrt`/`pow`/`min`/`max`/`round`/`floor`/`ceil`/`log`/
  `hypot`/…. `%` is modulo, **not** percent (`50%` is a syntax error; write
  `50/100`), and `**` is right-associative (`2**3**2` is 512).
- Write a fraction bare (`width: 5/16`); quote the value only when YAML would
  consume its first character.
- Inside a markup tag an argument cannot contain spaces: `<scale:3/2>` is one
  argument, `<scale:3 / 2>` is not — the open tag then stays literal text and
  its closing tag raises `MarkupError`.
- Anything the evaluator rejects — an unknown name, `1/0`, `sqrt(-1)`,
  `9**9**9`, `open('x')` — is a hard validation error naming the field path.
  Fix the expression; never let a value fall back to a default, because a
  silently defaulted speed engraves a scrapped plate.

## Error taxonomy → agent action

All spec errors raise `ValueError` subclasses with the failing path in the
message. Match the class (or the message prefix) and apply the fix:

| Error | Meaning | Agent action |
|---|---|---|
| schema validation (`ValueError` w/ path like `labels.0.content.0.tex_height`) | unknown key, wrong type, out-of-bounds value, or a math expression that does not evaluate | fix the field at that exact path; check spelling against `JOB_SPEC.md`; for `is not a valid math expression`, fix the arithmetic (`%` is modulo, not percent; no names beyond `pi`/`tau`/`e`/`phi`) |
| `JobConfigError` | required-when-unconfigured field missing from config AND spec; or config file invalid | add the field to the spec (or the shop config): `max_h_compress`, `hole_margin`, `min_hole_margin`, `hole_text_collision_distance`, `plate_width`/`plate_height` |
| `CutterSizeError` | `cutter_size` >= the line's `text_height` | raise `text_height` or lower `cutter_size` |
| `MarkupError` | broken inline markup (unopened/unlosed tag) | balance the tags; a literal `<` pair that is not markup engraves verbatim only when it does not name a tag |
| `LineContentConfigError` | two different `optimize_line_content_max_lines` caps inside one reflow group | separate the groups with `new_line: true` or unify the cap |
| `SubstitutionError` | replacement-file line has fewer items than the template's `placeholder` lines | fix the data file or the template |
| `FontNotFoundError` | unknown font name (spec or `<f:>`) | list valid names: `python docs/schema/generate_schema_docs.py --show-fonts` |
| `LabelRenderError` | a collision (text-text / text-hole) nothing can clear | give the text room: bigger label, `max_h_compress`, `min_hole_margin`, fewer/smaller holes, shorter text |
| `LayoutFitError` | a label (or its pinned plate) cannot fit the declared plates | grow the plates, shrink labels, allow rotation, add plates |
| file-empty errors (replacement file with no data lines) | the batch file is all comments/blank | fix the data file/delimiter/comment marker |

## Outputs

- `plt/[<material>_][p<plate>_]<cutter>[_<color>]_<kind>_<job_id>.plt` — one
  tool per file; `kind` = `txt` (text layer) / `bh` (borders + holes).
- `pdf/<same stem>.pdf` — proof per PLT;
  `pdf/[<material>_][p<plate>_]all_<job_id>.pdf` — combined per-plate proof
  (with `--default-plots`: `..._all_<job_id>_default.pdf` rapid-travel view).
  Every combined proof's **title names the stock** beside the plate number
  (`My Job (plate 2, wk(uv))`) — the sheet you sign records the material it
  proves, which matters on a job that mixes stocks or a batch plate carrying
  jobs cut from different ones. A plate with no `material` names none.
- The **layout report** (run log, and the `--verbose` output) lists per
  label: plate + position + rotation, final cutter per line (incl.
  downsizes), compressions, descender relief, hole sweeps. Read it before
  blaming the geometry.

**`plt/`, `pdf/` and `generation_report/` are recreated directories.** By default the
`plt/` directory is removed and recreated once this run's render, packing and
relief have succeeded, so the sheets in it are exactly this run's output: a label
revised and re-run leaves no superseded sheet behind, and a run that fails leaves
the last good sheets untouched. `pdf/` follows the same rule — a proof is the
picture of the job you hand over, so a retired revision's proof is not left beside
the current one — wiped after the sheets are on disk, and skipped entirely by a
`--no-plots` run, which writes no PDFs and would otherwise empty the proofs it
cannot replace. `generation_report/` is cleared at the **start** of the run, so
the report you read is this run's (including the failure report of a run that
blew up) and never the report of a job that has since been renamed; in a batch
every member's `<job_id>/generation_report/` is cleared with it.
`--keep-old-plt-dir` / `--keep-old-pdf-dir` / `--keep-old-report-dir` keep the
previous contents of that one tree (overwrite by name only) and are independent —
the first is the switch to reach for when re-running one label of a batch you have
already partly engraved. Clearing is best-effort: a sheet the plotter controller
still holds open is a WARNING and the run continues.

## `usage`: the keys you join on

`plt/` is what the machine gets; the `usage` block of
`generation_report/report.json` (and the `Job usage:` lines of `summary.txt`) is
what the shop keeps. Its keys
are a contract: two runs of the same job produce the same keys, so per-label
consumption can be tracked run over run.

- **Label identity is the `id` you author.** A label that declares `id` is keyed
  by that string, verbatim — it is the `label_id` / `spec_id` on every
  `distance.by_label`, `time.by_label`, `time.by_spec` and `weight.by_label` row.
- **A label with no `id`** (a job file used directly as one label — a job has no
  `id` field) is keyed `label_<8 hex>`, a SHA-256 digest of that label's own
  content: same content, same key, in any process and on any machine. Nothing in
  the report is random per run.
- **Same label = same content.** Renaming a job (`name`), asking for more copies
  (`count`), changing the sheet (`plates`, `packing_priority`, `layout`,
  `label_spacing`, `allow_rotation`, the clearance fields) or the density behind
  the weight estimate re-keys nothing — a copy count adds rows, a plate-size
  edit moves the label on the sheet, and neither is a new label. Editing what the
  label engraves (text, fonts, sizes, cutters, holes, markup, relief, the cutter
  header settings) is a new label and gets a new key, and the old row stays as
  the history of the old art.
- **A spec rewritten in decimals is the same spec.** `width: 3 + 1/2` and
  `width: 3.5` share a key: identity is taken after validation, so the
  shop-notation form and the evaluated form account together.
- **Two labels with identical content** are keyed `X` and `X~2`, in job order —
  they are packed and travelled separately, so they are accounted separately.
  Their copies are keyed `X_0`, `X_1`, … (the placement ids). A declared `id`
  always wins, and a generated key never lands on a declared one.
- **Everything sums to `distance.total`.** `by_cutter`, `by_material`,
  `by_plate` and `by_label` each add up to the total. A stroke that falls in no
  label slot is reported under `unattributed` (`plate_id: "unplaced"` for the
  plate counters) — never silently dumped on the nearest label.
- **`own_cutting`, not `cutting`, is the number that means the art.** A row's
  `cutting` includes the sheet's own furniture (border and clearance strips)
  that happens to lie nearest to it, so growing the sheet's furniture moves it.
  `own_cutting` is the row's own art, with the furniture billed to the sheet
  (`label_id: "__plate_frame__"`, `scope: "plate_art"`).
- **A row's `scope` says what its grain is.** `"label"` = one placed copy
  (`per_copy_count: 1`); `"plate_art"` = the sheet's furniture; `"plate_total"`
  = a whole plate, in `distance.by_plate` and `time.by_plate`; `"design"` = one
  design summed over all its copies and all the plates it sits on, in
  `distance.by_design_travel` — the travel grain whose *attribution* a re-layout
cannot move (the art itself is the art; see “The travel that survives a
re-layout”).

## `usage.layout`: the fingerprint that gates a join

A stable key says nothing about the **geometry** a per-label row was attributed
through, and `distance.by_label` / `time.by_label` / `by_plate` are attributed
through the placement slots of that run. Every `layout.by_plate` row therefore
carries a `fingerprint` of the slots on that plate — which label sits in each one
(label id + spec id) and that slot's ink rectangle and orientation, the exact
geometry attribution reads — and `layout.total` carries one for the whole layout
(`summary.txt` prints the job's on the `layout:` line, as the trailing `[lay_…]`).

**How to use it — it is a gate, not a metric.** Compare `layout.total.fingerprint`
between two runs *before* comparing per-label rows:

| Fingerprints | The per-label / per-plate rows are… |
|---|---|
| **equal** | comparable — the two runs laid the same slots, so a difference in `distance.by_label` is a real consumption change |
| **different** | **not** comparable — the layout moved, and the diff is a LAYOUT change wearing a consumption change's clothes |

The job total covers every plate's slots **and which plate each slot is on**, so a
label that migrates to another sheet moves it even when its own slot is identical
(which is exactly what makes `by_plate` non-comparable). Two labels of identical
size trading places moves it too: their slots are byte-identical and their travel
has swapped. A plate row's fingerprint covers that plate's slots and deliberately
NOT its number, size, stock, clearance strips, or the `packing_priority` that ranks them:
none of those moves a slot, so including them would flag joins that are valid. The
exclusion is measured, not assumed — changing `packing_priority` on a four-plate
job moves **none** of its 31 fingerprints, while a sheet 1 inch wider moves all 27
slot rows. Re-running an unchanged job always reproduces both values.

What moves a fingerprint is anything that moves a slot, or moves a label between
slots: the plate `width` / `height`, `label_spacing`, `allow_rotation`, a content
edit that changes a label's engraved size (a content edit also mints a new key, so
the rows are new, not moved), a copy added or removed, a label that changes
material (so the batch re-packs it), or labels that swap sheet. Packing is
job-wide, so one of those edits on ONE label usually moves EVERY plate's
fingerprint, not just the plate that label sits on.

## The travel that survives a re-layout

A fingerprint says whether two runs are comparable; it does not make a row that
isn't. `distance.by_label[].rapid` is a **tour** number — the air travel the
optimizer spent reaching that copy — and moving the copy moves the number. Three
copies of one design measured 0.32 / 3.88 / 4.29 in on one plate and 1.85 / 1.92
/ 4.71 in on a sheet 2 inches wider: same art, same label id, nothing about the
job changed. Every `distance.by_label` and `distance.by_plate` row therefore
ships the parts of its travel separately:

| Key | What it prices | Moves under a re-layout? |
|---|---|---|
| `own_cutting` | the row's own art, sheet furniture billed to the sheet | No, given the same emitted art — see the caveat below the table |
| `rapid_intra` | pen-up hops that lifted from and landed inside the row's footprint — the gaps the art itself owes | No, given the same emitted art |
| `tour_share` | the plate's remaining rapid, apportioned across its rows in proportion to their own cutting | No (it is an apportionment, not a measurement) |
| `travel_normalized_in` | `own_cutting + rapid_intra + tour_share` | No, given the same emitted art — **join on this** |
| `tour_model_in` | the pen-up air a tour would spend visiting ONLY this design's own art, measured on that art (see *The tour a design would cost on its own*) | No — it has no layout input at all, so only an art change moves it |
| `tour_model_capped` | `true` when the design is over the model's price cap and `tour_model_in` is `null` | — |
| `cutting` / `rapid` | what the plate's route cost this row as laid out | Yes — a tour number, and the reason the gate exists |

**The one thing the split cannot freeze is the emitted art, and it is right not
to.** What the split makes layout-proof is *attribution*: which segments and which
hops are billed to which row. It cannot make the art itself layout-proof, because
the pipeline rewrites strokes on the way out — the sweep and merge passes join and
de-duplicate strokes that lie close together, and "close together" is a fact about
where the packer put the copies. Measured on
`tests_deps/expr_twin_decimal_spec.yaml` (three copies of one design packed on one
12×12 plate, copies touching): a 14×10 plate moves that design's `own_cutting`
51.3462 → 47.8547 in and `label_spacing: 0` moves it to 46.0962 in, while the same
edits on the 23-design job below move it by exactly 0.0. The PLT really does
contain less cutting there, so a row that followed the number down is accounting
correctly, not drifting. Shop rule: a design whose copies are laid with clear
separation has a stable row; a design whose copies touch has a row that tracks the
art, and a layout edit that merges their strokes is a real consumption change —
engraving them that way is the point.

**Join a history on `distance.by_design_travel`, not on `by_label`.** A
`by_label` row is one *placed copy* and carries the `plate` it sits on, so even a
perfectly split number on it is a fact about one placement; a repack renumbers the
copies. `by_design_travel` is one **design** (`spec_id`, `scope: "design"`) summed
over its copies and its plates, and it deliberately carries **no `plate` and no
material key** — a design that moves sheets is the same design. Its row is
`own_cutting` / `rapid_intra` / `tour_share` / `travel_normalized_in` + `holes`
(per copy, counted from the design) + `copies` + `placements`, and it is the same
roll-up as `time.by_spec`, in inches. The job totals carry the same split as
`distance.total.rapid_intra` / `.rapid_tour` / `.travel_normalized_in`, and
`summary.txt` prints the job's normalized travel on its own line. Measured on a
23-design production job: every design row is **identical** under a plate-size,
`label_spacing`, `margin`, `allow_rotation`, stock and `packing_priority` change, while
the raw `rapid` of the same rows moves 2.3–4.3 in; only a real design change (a
`count` edit) moves `own_cutting`. On a job whose copies are packed touching, the
same fields move `own_cutting` because the emitted art changes — see the caveat
above.

The split is exact, not an estimate: `rapid_intra` + `tour_share` +
`unattributed.rapid` is the job's `rapid`, and it re-projects measured travel, so
it never changes a count, a `total`, or the reconciliation rule above. Apportion
by **cutting**, not by time: `time.by_label` charges a row the travel of *every*
cutter assigned to it, so time-weighting would bill an art label a share of a
relief label's pocket-routing. `distance.by_label` is per **placed copy**, so the
per-copy comparison a shop can run is
`python -m scripts.usage_relayout_harness --spec <job.yaml>`: it runs the job
under the layout mutations a shop actually makes (plate size, spacing, margin,
rotation, stock, `packing_priority`, `count`) and prints which rows drifted.

## The tour a design would cost on its own: `tour_model_in`

`tour_share` is the one number in the split that is not a measurement. The tour
rapid is a per-plate pool, and each row inherits a share of it in proportion to its
own cutting — so a design's row moves when a NEIGHBOUR's layout moves, with nothing
on that row to explain it. The smallest job that shows it: two designs on one sheet,
grow the second one's art by three strokes and read the FIRST design's row. Its art
is untouched, its slot is untouched, and the plate's whole tour rapid is identical to
six decimals (0.700787 in) — yet its `tour_share` falls `0.350394 → 0.194642` and
`travel_normalized_in` falls with it, because a share of a fixed pool shrank when the
neighbour's cutting grew. `tour_model_in` on that row moves exactly 0.0.
(`tests/test_usage_tour_model.py::TestTourModelRows::test_the_model_ignores_a_neighbour_that_moves_the_apportionment`
pins every number in that sentence.)

`tour_model_in` answers the question `tour_share` cannot: **what would a tour cost if
it visited only this design's art?** It is computed from the design's own emitted
strokes — one *chain* per stroke, one hop per visit, from where the previous chain
ended to where this one starts — and it takes no plate, no neighbour, no packing and
no pool input at all. The rule for reading it is the rule for reading `own_cutting`
and `rapid_intra`: **it moves when the copy's emitted art moves and never because a
neighbour moved.** Measured over the re-layout harness's shipped cases on
`tests_deps/expr_twin_decimal_spec.yaml`, every case that moved a copy's model also
moved that copy's `own_cutting` and/or `rapid_intra` — the art moved first, and the
model moved second, on the same row. This fixture's copies are packed touching, so
spacing, margin, plate size and `packing_priority` all rewrite the art at the sweep and
merge pass; the stock case rewrites it too, because a different material engraves a
different cutter set (one copy's own cutting: 17.1140 → 13.6140 in), and the model follows the
art down in every one of them. At `label_spacing: 0.25 → 0.5` the design row moves
`own_cutting` 0.0, `rapid_intra` −0.283870, `tour_share` +0.131479,
`travel_normalized_in` −0.152391 and `tour_model_in` −0.215815 in — the hops really
changed, so a row that followed them is accounting correctly, not drifting (see the
caveat above about the emitted art).

It is reported on every design, per-copy and per-plate row beside `tour_share`, and
`tour_share` remains the machine-measured truth: **the model does not reconcile with
`rapid_intra + tour_share` and must never be added to `travel_normalized_in`.**
`distance.total` and the reconciliation invariant are untouched by it.

**Never add `tour_model_in` across designs.** A real tour shares one hop between two
designs; the model prices each of them as if it travelled alone. On the two-design job
above the measured tour rapid is 0.7008 in while the two design models sum to 0.5984
in; give the second design three more strokes and the models sum to 2.24 in against
the same unchanged 0.7008 in tour. The gap's sign and size are properties of the job,
so no arithmetic may be built on the sum — the field is a per-design signal, not a
ledger line. (`by_design_travel` keeps reconciling through `travel_normalized_in`,
which contains no model at all.)

How the model prices a design, and the four conventions that make it reproducible:

- **One chain per stroke, entered at one end and exited at the other.** A *closed* contour is one
  chain too, and it is priced with its closing hop, which the plotter really does fly (the export
  emits `PD` for it). Measured on a 13-glyph run of the production font, counting closures adds 3.587
  in of tour hops and reorders the visit sequence.
- **No entry and no exit hop.** The plate's tour pays to reach a design and, for the
  last design on a cutter's plate, to leave it. That cost belongs to the tour, not to
  the design, so this model starts at the design's own art and stops there. (Every
  convention here mirrors how the tour is measured on the way in, so the two numbers
  are the same kind of number.)
- **The entry end is fixed, not chosen by the tour.** A chain is drawn from its start,
  so it is exited at its end; the canonical start is whichever end sits nearer the
  design's lower-left corner. Without this rule a design's cost would depend on the
  order its neighbours were routed in.
- **Greedy nearest-neighbour, refined with 2-opt.** Plain nearest-neighbour is a poor
  tour on dispersed art: against an exact Held-Karp optimum on 60 random artworks of
  5–9 chains it ran 1.080x the optimum on average and 1.666x at worst. With 2-opt the
  same 60 run 1.042x on average and 1.356x at worst, 18 of them exactly optimal, and
  2-opt never made a route longer, so the sweep converges. A design over the price cap
  (`_TOUR_MODEL_MAX_CHAINS = 4096` chains, `_TOUR_MODEL_MAX_HOPS = 1_000_000` greedy hops) reports
  `null` with `tour_model_capped: true` rather than a truncated route: 2-opt is quadratic, a
  truncated tour is not a bound on the full one (a 320-chain relief pocket measures 86.51 in with
  2-opt against ~300 in of raw greedy hops), and a silently cheap row would be read as a cheap
  design.

Two reading rules: a curve-heavy design reads high on this field for its cutting,
because arcs come out as many short chains and a tour over many short chains is
expensive — compare a design against its own versions, not against designs of a
different kind. And the field is a *model*: use it to rank designs by the air their
own art costs, and use `tour_share` when the question is what the machine spent.

Two numbers a row does NOT carry, and why: a material row has no travel share
(the tour crosses stocks, so no stock may claim a share of it), and a per-label
`holes` count is per *copy*, counted from the design — a row that grew when
`count` grew would read as a design change.

## Determinism

Identical spec + `job-config.json` + `tools.json` + version ⇒ identical
engraving. The pipeline is seeded and ordered deterministically; re-running
an unchanged job produces byte-equal PLTs and a `usage` block whose keys AND
layout fingerprints are the same, run over run (see above — the shop's accounting
joins on the keys and gates the join on the fingerprint). If the shop reports a
label "changed", diff the spec/config, not the run.
