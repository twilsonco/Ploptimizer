# TODO List

- [ ] Fix the 4 red tests in the travel-split suite — all four are fixture geometry, not the attribution rule
  - Measured at HEAD `b0cb2e6`: `pytest -q -p no:randomly tests/test_usage_relayout.py tests/test_usage_stats.py` → **4 failures, the identical set in every run** (deterministic; one line was hidden behind a truncated `grep | head -3` in an earlier report, which is what made it look order-flaky). No production code is involved — they fail the same way with the travel golden (`b0cb2e6`) absent.
  - `tests/test_usage_stats.py::TestDistanceCounters::test_a_stroke_inside_a_slot_is_intra_and_a_move_between_slots_is_tour` — `rows["a_0"]["rapid_intra"]` is **3.0**, expected 0.25.
  - `tests/test_usage_stats.py::TestDistanceCounters::test_sheet_furniture_rapid_is_billed_to_the_sheet_not_to_a_label` — `usage["total"]["rapid_intra"]` is **3.0**, expected 0.25.
  - `tests/test_usage_relayout.py::TestPerCopyMeasurement::test_copies_of_one_design_are_measured_separately` — `copy_1.tour_share` = **8.232955**, identical to `copy_0`'s; the `assert <` cannot hold.
  - `tests/test_usage_relayout.py::TestHarnessCases::test_a_removed_knob_is_deleted_not_nulled` — the same knob's `own_cutting` = **14.718971** (baseline 16.102212): the case's art genuinely changes, and the case asserts `art: stable`.
  - Cause, one line for all four: every row shares **the sheet's tour rapid** by a `weight / total_weight` ratio, so the fixtures assume a separation the code does not have. `_design_usage` (`plt_optimizer/generate/usage_stats.py:1865-1881`) and `_label_usage` (`:1983-2005`) both open with `tour_rapid = plate_rapid - intra` / `plate_rapid - label_intra`, `plate_tour = max(plate_rapid - plate_intra, 0)`, then `tour_share = _project(tour_rapid * weight / total_weight)` — **no cap on `tour_rapid`**, and `plate_intra` excludes the sheet-furniture bucket, so a row with `intra = 0` always receives the full plate tour share.
  - Second mechanism: `own_cutting` is summed over ALL of the row's strokes, so a design row equals Σ its copies and a plate row equals Σ its labels **exactly** — the "sum over copies" invariant the fixtures lean on is an arithmetic identity, not a discriminator. `test_a_removed_knob_is_deleted_not_nulled` is the real one of the four: it is the only case that varies art at design scope, so its layout-invariance claim is simply false.
  - Third mechanism, slot overlap: the fixture helpers default `width: float = 4.0` (`tests/test_usage_stats.py:87`, `tests/test_usage_relayout.py` `label(...)`), and the fixtures lay rows 3.0in apart — a's slot (0.4..4.4) contains b's arrival point at 3.5, so `attribution.py`'s "the hop that ARRIVES at a slot belongs to the tour" branch bills the 0.25in in-slot hop to the tour: `rapid_intra` = 3.0.
  - `test_sheet_furniture_rapid_is_billed_to_the_sheet_not_to_a_label` is doubly impossible as written: `usage["total"]` is computed with `label_id=""` (`usage_stats.py:2273-2279`), so a sheet-furniture hop can never land in a label row; and its furniture stroke at (9.0, 6.0) falls inside a 12×12 plate's slot, so the slot-containment classifier (`usage_stats.py:~1441`) files it as `text`, not `borders`.
  - Fix (fixture-side; no production change is required to make these pass): give the helper labels a real width (≤2.0in at 3.0in spacing) so a hop that stays in a slot is measurably inside it; set `art: travel` on `a knob removed from a design is not in its art` and add a `test_a_removed_layout_knob_leaves_design_rows_identical` case that mutates **only** layout knobs (`plate`, `material`, `gap`, `margin`, `width`, `height`) with `art: stable`; assert on `own_cutting` and `rapid_intra` only — never on a single row's `tour_share`, and never on `travel_normalized_in`, which contains the tour term.
  - Also: assert the sheet furniture on its own row (`by_label["__plate_frame__"]`, `scope == "plate_art"`) and drop the `total["rapid_intra"]` / `by_class["borders"]` expectations, moving that stroke outside every slot; and correct `test_copies_of_one_design_are_measured_separately`'s docstring, which claims "a row taken from one copy … moves with the layout, which is the fact this pins" — the tour term is shared by a weight ratio, so copies of one design move identically **by construction**; the anti-single-copy proof is `own_cutting` (a sum, not a max) plus `tests/test_generate_determinism.py::TestTravelPinIsNotVacuous::test_a_multi_copy_design_row_is_the_sum_of_its_copies`.
  - Optional production decision (only if the shop wants a per-label tour): bound intra, e.g. `min(intra, plate_rapid)` and cap `tour_rapid` at `plate_tour`. It re-bills every `tour_share` in every report, and the emitted `usage` bytes are pinned, so it is a deliberate re-baseline — decide first, then re-record `GOLDEN_TRAVEL` with `record_golden()` in `tests/test_generate_determinism.py`.
  - Verify: the subset command above reaches 0 failures, then the full suite. Expect **8 design rows / 134 label rows** in `tests_deps/usage_relayout_baseline.json` (that fixture carries the adk sheet, not the 21-design seer sheet).

- [ ] Fix `usage.material`: `waste_sq_in` is negative on every multi-plate job
  - Found while measuring the `usage.layout` fingerprints on `examples/job_specs/2026-09-28 adk.yaml` (4 plates, 12x12): `sheet_sq_in` = **182.86**, `used_sq_in` = **572.57**, `waste_sq_in` = **−389.71**, `utilization_pct` = 313.22%.
  - Cause: `sheet_sq_in` is summed over UNIQUE sheet sizes (one 12×12 entry) while `used_sq_in` is summed PER PLATE (4 plates' ink). The two sides of a subtraction are counted on different denominators, so `waste` and `utilization` are meaningless as soon as a job packs more than one plate of a size.
  - Fix: `sheet_sq_in` must multiply each sheet size by the number of plates cut from it. Audit `material.by_material` for the same asymmetry, and check what `usage.material` prints in `summary.txt` for a multi-plate job (the shop reads utilization as a stock-usage number).
  - Not touched by the 2026-12-02 fingerprint work, which reads none of these fields.

- [ ] Add relief engraving support
  - A ground truth example has been created with EngraveLab and provided:
    - `examples/plt_relief_engraving/A_no_relief.plt` is the toolpath for a capital "A" centered on a 1x1 plate using single-stroke dino font, 1/2" text height (0.44" with a 0.06" cutter).
    - `examples/plt_relief_engraving/A_relief_outline_only_no_fill.plt` is the same "A" but with the single-stroke replaced with the outline of the text using the 0.06" cutter that would have been used to do a normal engraving of the "A"
    - The relief version takes two different cutters, a coarse one for the background and a fine one for the details. Only one cutter could have been used, but EngraveLab provided the option to specify a main and a fine cutter.
    - `examples/plt_relief_engraving/A_relief_s-sweep_coarse_stroke_0.06.plt` is the toolpath for the coarse stroke of the relief engraving using a 0.06" cutter. A larger cutter, e.g. a 0.125" cutter, wasn't used because the "A"'s hole is so small that the larger cutter couldn't be used at all.
    - `examples/plt_relief_engraving/A_relief_s-sweep_fine_stroke_0.005.plt` is the toolpath for the fine stroke of the relief engraving using a 0.06" cutter. This includes the corners of the plate, as well as the interior corners of the "A" (the three corners of the triangular hole, and the two corners of the "A"'s outer shape).
    - `examples/plt_relief_engraving/A_relief_s-sweep_0.005-only.plt` is the toolpath for the relief engraving using only the 0.005" cutter for all of the raster-fill, rather than just the corners where the 0.06" cutter couldn't reach.
    - `examples/job_specs/relief_simple.yaml` is a job spec yaml that should reproduce `examples/plt_relief_engraving/A_relief_s-sweep_coarse_stroke_0.06.plt` and `examples/plt_relief_engraving/A_relief_s-sweep_fine_stroke_0.005.plt`
    - `examples/job_specs/relief_simple_0.005-only.yaml` that should reproduce `examples/plt_relief_engraving/A_relief_s-sweep_0.005-only.plt`
    - `examples/job_specs/no_relief_simple.yaml` which reproduces `examples/plt_relief_engraving/A_no_relief.plt`
    - **GOAL: Your goal for this implementation is to be able to run the job spec in `examples/job_specs/relief_simple.yaml` and reproduce the reference toolpaths for the relief engraving. Not byte-for-byte, but our toolpaths should be geometricaly equivalent. Do not stop development until that goal is achieved.**
      - For geometric comparison, we will compare the actual strokes of our output to those of the provided reference toolpaths.
  - Our implementation will take inspiration from this ground truth, but ours will be simpler to use.
    - Cutter selection will be automatic based on a quality preset. The system will use the largest cutter in selection for the parts of the relief engraving that can accommodate it, and smaller cutters for the finer details, progressively down to the smallest cutter available.
  - Introduce a new optional bool field to the job spec yaml schema, `relief_engraving` (default false), to indicate whether relief engraving should be performed for the job.
    - Cascade job -> plate -> label. So some labels can be relief and others not.
  - Introduce a new optional field to specify the quality level for relief engraving, e.g. `relief_engraving_quality` with possible values "coarse", "medium", and "fine", that will automatically select cutters for relief engraving.
    - The quality level can also cascade from job -> plate -> label, allowing different levels of detail for different parts of the job.
    - Also in job-config.json set to "medium".
    - The presets' meaning is simple: they determine the maximum number of cutters that will be used for the relief engraving. Coarse is 1, medium is 2, and fine is 3.
    - Which cutters are used for a given preset is dynamic, based on the available cutters and the requirements of the relief engraving. It may be the case that the engraved text is so small that only the finest cutter can be used, even if the "fine" preset is used.
    - In general, the reason for multiple cutters is for thinks like interior holes on engraved text. If an "A" is to be engraved, then we want to be able to use a coarse cutter for the background and perhaps for part of the interior hole on the "A", and then a fine cutter in order to properly handle the sharp corners at the label and text corners.
    - We'll need to discuss the logic for selecting cutters when a low quality preset is used. For example, if "coarse" is selected, then which size should be chosen when a number of valid cutter sizes are available that could be used for the background and larger areas of the engraving.
    - The basic rule will be that there can be no regions that are entirely untouched. So for coarse, we'll use the largest cutter that can be used without needing to skip any text's interior holes. In this way, "coarse" will always be able to recover the level of detail necessary to make out the text.
    - The main reason to use "medium" over "coarse" is then not so much for increased detail, but for the ability to use a larger cutter for the background while a finer cutter can be used for letter interior regions. Thus it's more of a time saver.
    - All quality presets above "coarse" will utilize the smallest cutter in inventory for their finest cutter. So if the finest cutter is 0.005", then it is guaranteed to be used for medium and find quality.
    - The difference between medium and fine is then the ability to have an intermediate cutter that will be able to handle areas that are too small for the coarse cutter but large enough that ample time can be saved by not using the finest cutter for those areas. Thus we will use a metric defined by number of passes and/or toolpath length when determining which cutters are best.
    - The "fine" `relief_engraving_quality` should include 1) the largest cutter that can be used in inventory (i.e. the largest cutter that can fit *anywhere* to help quickly remove the background), 2) a medium-size cutter that is as large as possible but small enough to be able to fit at least one stroke within interior text holes (e.g. interior holes of "o", "A", etc.), and then 3) the finest cutter in inventory in order to get as fine of detail as possible.
  - Introduce `relief_engraving_cutters` as an optional list field, cascading job -> plate -> label. If not specified, the normal behavior based on `relief_engraving_quality` will be used.
    - e.g.
    ```yaml
    job:
      job_name: relief_simple
      relief_engraving_cutters: [0.06, 0.005]
    ```
    - Importantly, this *completely bypasses* the use of the tool inventory json file. The specified cutters will be used directly for relief engraving, regardless of what is available in the inventory.
    - This is necessary so that our tests can be written so as to reproduce the reference files exactly, regardless of the shop inventory.
    - This is also necessary so that the implementation goal can be achieved.
  - The raster filling algorithm itself will be one or more simple CNC filling algorithms. The initial algorithm to use, and that demonstrated in the provided reference files, is the "S-Sweep" algorithm.
    - See `docs/relief_engraving_approach.md` for a description and approach to the problem using the `pyclipr` library. We will prefer to use that and/or some other existing library instead of creating our own solution fully from scratch.
    - For S-Sweep, you start with an outline around the to-be-engraved text (and other symbols or markup), where the outline is determined by the text/markup and the would-be cutter diameter, such that the resulting *unengraved, remaining* material is a relief of the desired text with the correct stroke width (the stroke width that would have been produced by the normal, concave engraving).
    - Then with the outline(s) established, you fill in with a rastoring pattern, back and forth, top to bottom.
    - The rastering is done using as contiguous of strokes as possible. So one stroke might have multiple passes, left-right-down-left-down-right-etc.. Now, I say "down" here but often the direction of the "vertical" parts of the stroke between horizontal passes will be at an angle, based on what best adheres to the existing outline. In `examples/plt_relief_engraving/A_relief_s-sweep_coarse_stroke_0.06.plt` lines 12-15, we see one such case where it goes right, then down and to the right diagonally, then back left for the next horizontal pass.
    - As you can see, the reference files show that the correct result of the raster filling for the S-Sweep creates one or more raster/filled regions, and around which there is an outline that cleans up the edge of each region. See the provided example from `examples/plt_relief_engraving/A_relief_fine_stroke_0.005.plt`, where lines 104-128 are the raster/fill for one of the interior corners of the "A"'s interior triangular hole, and immediately after them comes lines 129-134 which are a clean outline of that raster filled region. This is necessary in order to get a cleaner result, which is also why the outline is engraved after the raster/fill. We're missing that explicit outline for rester/filled regions.
    - To be clear, we don't place an explicit outline around the text/objects with every cutter, but with one cutter or another, there will be a clean line around each raster/filled region, which will amount to having a clean outline around the text/markup overall.
    - This process will be carried out until all areas that can be treated with the current cutter are filled, then we repeat the process with a/the finer cutter, where now the initial outline is that of the remaining unengraved material from the previous pass.
    - There will be instances where a single raster/filled region splits into two or more as you move from top to bottom. For example, this occurs in between the "A"'s two legs in `examples/job_specs/relief_simple_alt.yaml`. When such a split occurs, the resulting split regions should be treated independently for the purposes of the raster/fill line. However, the outline of the split regions and the unified region from which they split will be one contiguous outline.
    - Drill holes are ignored by the relief filling; they're filled over.
    - Label borders may be filled or not, may be raised islands or not, depending on the value of `relief_engraving_preserve_border`, another optional field in the label spec that cascades and defaults to whatever produces the observed behavior in the reference files.
    - We'll abstract the rastering algorithm so that more rastering patterns can be easily added in the future, such as spiral rastering, without changing the core relief engraving logic.
    - Regarding stroke optimization, each contiguous raster/fill stroke will be a single "chunk". The outline around each raster/filled region will also be treated as a separate "chunk" for optimization purposes. All the chunks can then be optimized to reduce rapid travel distance and do each raster/fill region in the most efficient order.
  - During research/planning for this substantial feature, We'll include web research for CNC relief engraving techniques, optimal cutter selection strategies, and rastering algorithms to ensure efficient and high-quality engraving results.
- [ ] Add spiral rastering pattern for relief engraving. See `examples/plt_relief_engraving/A_relief_spiral_coarse_stroke_0.06.plt`, `examples/plt_relief_engraving/A_relief_spiral_fine_stroke_0.005.plt`, and `examples/plt_relief_engraving/A_relief_spiral_0.005-only.plt` for reference.
- [ ] Add "island" rastering for relief engraving. See `examples/plt_relief_engraving/A_relief_island_coarse_stroke_0.06.plt`, `examples/plt_relief_engraving/A_relief_island_fine_stroke_0.005.plt`, and `examples/plt_relief_engraving/A_relief_island_0.005-only.plt` for reference.
- [ ] Optimize unit tests so they complete faster. Let's aim for 120s or less for the entire test suite.
- [ ] Extend the `summary.txt` report to include price calculation based on the material use and size/number of characters.
  - Add an optional float `price` field to the job spec, cascading job -> plate -> label, with no default value.
  - Include the price calculation in the JSON file as well, so that it can be programmatically accessed and used by other tools or scripts.
  - Will use pricing parameters from the "OSP label pricing and optimization" Google Sheet to calculate the price based on material usage and character count.
    - Pricing formula parameters will be stored in a config file (perhaps in `job-config.json`, or a dedicated pricing config file e.g. `pricing-config.json`).
      - e.g.
      ```json
      {
        "acrylic": {
          "min_label_price": 3.0,
          "base_label_price": 2.1,
          "material_price_per_sq_in": 0.12,
          "per_label_price_rounded_cents": [0.25, 0.75],
          "character_price_per_text_height": {
            "0.375": 0.18,
            "0.75": 0.51,
            "1.25": 0.62,
            "2.0": 1.0,
            "+": 1.5
          },
          "preset_label_prices": [
            {
              "type": "rect",
              "height": [1, 2],
              "width": 3,
              "num_lines": 1,
              "price": 4.0
            },
            {
              "type": "rect",
              "height": [1, 2],
              "width": 3,
              "num_lines": 2,
              "price": 5.0
            },
            {
              "type": "rect",
              "height": [1, 2],
              "width": 3,
              "num_lines": 3,
              "price": 6.0
            }
          ]
        },
        "diamond_drag": {
          "min_label_price": 5.0,
          "base_label_price": 3.0,
          "material_price_per_sq_in": 0.15,
          "per_label_price_rounded_cents": [0.25, 0.75],
          "character_price_per_text_height": {
            "0.375": 0.25,
            "0.75": 0.65,
            "1.25": 0.80,
            "2.0": 1.2,
            "+": 2.0
          },
          "preset_label_prices": null
        }
      }
      ```
    - Will include a table (dictionary/object) that maps character sizes to per-character pricing, where text with `text_height` $\leq$ a certain value falls into the corresponding pricing tier.
      - "+" indicates any text height greater than the largest specified tier.
      - Text height prices correspond to the text height of *single-stroke* characters, e.g. $S=1$ characters. Multi-stroke character pricing is simply computed by multiplying the stroke count $S$ by the single-stroke price for the corresponding text height.
    - `preset_label_prices`: A list of partial pricing rules for labels, allowing for fixed prices based on label size and other attributes, overriding the formula-based pricing.
      - Each field of the items of the list corresponds to attributes in the job spec schema for label specifications. For each label, we'll look through the list of presets to see if there's a matching preset based on the label's attributes. If a match is found, the `price` field of the preset will be used as the label's price. Only the fields present in the preset need to match.
      - If a label in the job spec already has a `price` field specified, then that will circumvent the preset *and* formula pricing.
      - The fields in the preset behave differently from those in the label spec, in that they can specify multiple or a range of values, depending on whether the preset specified for a given field a single value or a list of values. The meaning of the list changes depending on the field type:
        - If a field is a numerical type (int or float), then the preset can specify either a single value to match or a list of two values representing a range [min, max].
        - If a field is a string or enum type, then it can specify either a single value or a list of acceptable values.
    - Other pricing formula parameters include:
      - `min_label_price`: The minimum price for any label, regardless of material usage or character count.
      - `base_label_price`: The base price for any label, before adding material usage or character count costs.
      - `material_price_per_sq_in`: The price per square inch of material used for the label.
- [ ] Implement optical/fluid kerning system.
  - See `docs/optical_fluid_kerning.md`
  - This will *fully replace* the current kerning system; all of the current kerning parameters will be removed. The cleanup of the old kerning system will be a separate task to ensure a smooth transition and avoid breaking existing functionality.
  - Because the current kerning system will be removed, do not utilize any of its existing parameters for the new system.
  - Any new parameters should cascade job -> plate -> label -> line, and have defaults in `job-config.json`.
- [ ] Add new standalone html markdown support for including a toolpath. Is standalone like the `<space>` tag, and will allow to define all the toolpath properties inside the tag, e.g. `<toolpath="path/to/file.plt" scale=1.0 rotation=0.0>`. Will allow toolpaths to be included inline.
- [ ] Add new item type for `content` lists: `shape` that allows the user to define a geometric shape to be included in the job. e.g. `- shape: rectangle`
  - The main `shape` field will be enum type, one of `rectangle`, `square`, `circle`, `ellipse`, `h-line`, `star`, `polygon`.
  - Each shape type will have its own set of required and optional parameters, such as dimensions, radius, number of sides, etc., depending on the shape. e.g. `width` (float), `height` (float), `n-sides` (int; for stars/polygons), `filled` (true/false)
- [ ] Add new standalone html markdown support for including a shape. Is standalone like the `<space>` tag, and will allow to define all the shape properties inside the tag, e.g. `<shape="rectangle" width=100 height=50 filled=true>`. Will allow shapes to be included inline.
- [ ] Add new item type for `content` lists: `image` that points to an image file to be included in the job.
  - This will work similar to the `toolpath` content item type, but it includes the processing of the image file to be included in the label.
  - The image file is expected to be a raster image format such as PNG, JPEG, or BMP.
  - The image will be transformed into a relief (filled) toolpath with one or more connected components. The image must therefore have edge-detection applied, and have a uniform background color to distinguish the foreground from the background.
  - This will be a large and potentially complex operation, as it involves image processing, edge detection, and conversion to a toolpath. Development will need to take place in multiple phases in order to ensure correctness and efficiency.
- [ ] Give the design-level travel row a travel model that does not depend on the plate's tour
  - SHIPPED (`docs/DONE.md`, 2026-12-03): `distance.by_design_travel` prices one DESIGN summed over its copies and plates, and `distance.by_label[]` carries the split `own_cutting` / `rapid_intra` / `tour_share` / `travel_normalized_in`, with `summary.txt` printing `travel_normalized_in` per label. `rapid_intra` is a hop that lifts from and lands inside one row's footprint (charged at arrival, so a merged chain splits by segment), the sheet's furniture is billed to `__plate_frame__` (`scope: "plate_art"`), and the plate's remaining tour rapid is apportioned by each row's own cutting. Every roll-up still reconciles with `distance.total`, and the attribution contract (`SLOT_TOL_IN` = 0.02in, else nearest slot within `SLOT_CENTRE_TOL_IN` = 0.25in, else `unattributed`) is unchanged. Contract: `docs/skills/engraving-jobs/running-and-troubleshooting/references/semantics.md` → "`usage.distance`: travel a re-layout cannot move".
  - THE BOUNDARY, measured and pinned by `tests/test_usage_relayout.py` + `tests_deps/usage_relayout_baseline.json`: the split makes ATTRIBUTION layout-proof, not the ART. The core optimizer's sweep and merge passes join and de-duplicate strokes that lie close together, and "close together" is a fact about where the packer put the copies — so on a job whose copies touch, a plate-size edit moves `own_cutting` because the emitted PLT really contains less cutting: `tests_deps/expr_twin_decimal_spec.yaml` moves `own_cutting` 51.3462 → 47.8547 in at 14×10 and → 46.0962 at `label_spacing: 0`, while the 23-design production job moves by exactly 0.0 under all ten mutations. Read it as: `layout.fingerprint` says the layout moved, the design row says what the art then cost. Do NOT "fix" this by modelling travel from the spec — a modelled number stops being a measurement of what the machine will do, and measurement is the product.
  - THIS ITEM: `tour_share` is an APPORTIONMENT, not a measurement. A design that contributed nothing to a layout change still inherits the plate's tour delta — measured on the same fixture at `label_spacing: 0.25 → 0.5`, `own_cutting` moves exactly 0.0 and `travel_normalized_in` moves 0.1524 in, which is pool arithmetic alone. Measuring a design's tour cost over its own art (nearest-neighbour attribution over the design's own strokes, so its tour cost is its own and not a share of the plate's) is the remaining work, and it is a modelling decision, not a bug fix. See the item below this one.

- [ ] Measure a design's tour cost instead of apportioning the plate's
  - `tour_share` today is pool arithmetic: a design's row inherits a share of the plate's tour rapid in proportion to its own cutting, so it moves when a NEIGHBOUR's layout moves. Measured on `tests_deps/expr_twin_decimal_spec.yaml` at `label_spacing: 0.25 → 0.5`: `own_cutting` moves exactly 0.0, `travel_normalized_in` moves 0.1524 in — the whole movement is apportionment, no art and no intra travel changed. The 23-design production job moves 0.0 in both, so this is a resolution limit, not a daily breakage.
  - Target: a design's tour cost measured over its OWN art (the hops a tour would make if it visited this design's strokes), which is layout-invariant by construction and needs no plate context. Keep the current pool number beside it as the machine-measured truth: the sum over designs of a per-design tour is NOT the machine's tour, and a report that implies it is would be a worse accounting instrument than the apportionment it replaces.
  - Preserve the invariant pinned since the 2026-11-16 entry in `docs/DONE.md`: every counter reconciles with `distance.total` — `by_cutter` / `by_material` / `by_plate` / `by_label` each sum to the total, and `by_design_travel` sums to `distance.total` over the job's designs. A second travel model must reconcile with the first or be reported as a separate, clearly named field.
