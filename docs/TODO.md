# TODO List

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
- [x] In the job spec schema, rename `job_name` to `name` (shipped; see `docs/DONE.md`)
- [ ] Implement optical/fluid kerning system.
  - See `docs/optical_fluid_kerning.md`
  - This will *fully replace* the current kerning system; all of the current kerning parameters will be removed. The cleanup of the old kerning system will be a separate task to ensure a smooth transition and avoid breaking existing functionality.
  - Because the current kerning system will be removed, do not utilize any of its existing parameters for the new system.
  - Any new parameters should cascade job -> plate -> label -> line, and have defaults in `job-config.json`.
- [x] Add new item type for `content` lists: `toolpath` that points to a plt file that will be included in the job. e.g. `- toolpath: "path/to/file.plt"` (shipped; see `docs/DONE.md`)
  - We can currently specify `text` items, where each text item is on its own line on the label.
  - The new `toolpath` item type will allow us to include pre-existing plt files as part of the job, rather than generating text items line by line. The specified plt file will be read in an parsed, so that it can be transformed and used in the label in which it's specified.
  - Transforms will include rotation, and scaling, allowing the included plt content to be positioned and sized appropriately within the label.
    - Translation is not necessary because it will always come on the "next line" from the previous content, and so only h alignment need be specified if different from that of the label.
    - `scale` will be an optional float >= 0.01, with a default value of 1.0 if not specified meaning no scaling will be applied. Values less than 1.0 will shrink the content, and values greater than 1.0 will enlarge it.
    - `rotation` will be an optional float in (-360.0, 360.0), representing the rotation angle in degrees, with a default value of 0.0 if not specified meaning no rotation will be applied. Positive values will rotate the content clockwise, and negative values will rotate it counterclockwise.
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
- [ ] Add material to job proof title (in parentheses next to plate name)
- [x] Bill a tool-option split file at ITS rate in `usage.time` (shipped; see `docs/DONE.md`). A content line (or label) that
  declares its own `tool_options` engraves in a text file of its own -- e.g. a plate's `60_txt_job.plt`
  at the plate's `VS1.50` beside its `60_txt_2_job.plt` at `VS0.80` -- and `usage.time` times EVERY
  text file of the plate at the plate's text rate, so the split file's minutes are computed at the
  wrong speed. Rates are resolved per *(plate, layer)*, never per file: `_distance_usage`
  (`usage_stats.py:2586-2594`) takes `layer = PLT_TYPE_BY_KIND[stem.kind]` then
  `rates_by_plate[(plate_number, layer)]` -> `rates_by_layer[layer]`, and both maps are built from
  **plate** blocks in `build_usage_stats` (`:2980-2995`) via
  `_build_layer_rates(job_spec, job_config, plt_type, overrides=plate_block)`.
  - The data is already there: `PerCutterExport.file_tool_options` maps each written `Path` to the
    normalized block its header was written with. `build_usage_stats` does NOT take it today -- add a
    `file_tool_options` parameter and pass it from `cli/generate.py` (next to the existing
    `plate_tool_options=export.tool_options_by_plate`) and from `scripts/run_integration_test.py`,
    which builds usage stats separately.
  - Key the new rates by the block's `tool_options_signature`, not by path: build
    `rates_by_signature: Dict[Tuple[str, str], _LayerRates]` (signature, `plt_type`) beside
    `rates_by_plate_layer`, and in `_distance_usage` prefer
    `rates_by_signature[(signature, layer)]` for a file that declares a block, falling back to the
    existing `(plate, layer)` then job-level rates. Signature-keying makes files that declare the
    same block share one entry (and one `params` dict) instead of one per file.
  - **Class targeting is the semantics, not "the file's values":** a block is per cutter class, so a
    `{borders_holes: 0.5}` plate block changes the *bh* file's rate and leaves the text file at the
    text default. `_build_layer_rates(..., plt_type=...)` already picks the right class -- pass the
    file's own `layer`, never the block's raw numbers.
  - `usage.time` must stay auditable: a file timed at a rate that appears in neither `model` nor
    `model_by_plate` is unauditable. Add `model_by_file` listing the rate model of every file whose
    rates differ from its plate's (same `params` shape, keyed by path), so each row's seconds can be
    reproduced from a printed model.
  - Invariants to pin with tests (extend `tests/test_usage_stats.py`, which already builds a real
    export through a helper, and read defaults from `job-config.json` -- never pin 1.5/0.8):
    a plate with two text files at two speeds bills each at its own (`seconds == distance x rate`
    per file, and the two files' `seconds/distance` differ); `time.total` still equals the sum of
    `by_operation`, `by_cutter`, `by_material`, `by_plate` and `by_label`; a block that resolves no
    `cutting_velocity` must not drop the whole `time` block (keep
    `files_with_rates == measured -> available`); a jobset member report measures the same files as
    the batch, so it takes per-file rates from the same map.
- [ ] In the generation pipeline, I want all float parameters in the job schema to also accept math expressions (e.g. `5/16`, `sqrt(2)/2`, `sin(pi/4)`) instead of just literal floats.
- [ ] Overwrite old pdf and generation report directories, and add new generation and `run_integration_test.py` cli args (to accompany `--keep-old-plt-dir`) in order to keep the old dirs.
- [ ] When a `toolpath` content line is specified in a label, as a pre-pass we should do a "full" optimization of the imported toolpath (i.e. no chunks; optimize all strokes). Then the optimized toolpath can be used in the subsequent generation steps.
    **Implemented (2026-11-30).** `optimize_toolpath` (label + content entry, default
    `true`) runs a full stroke-level pre-pass — `plt_optimizer/generate/toolpath_optimize.py`,
    applied in `toolpath._load_transformed` as the LAST step (after the read, the mirror,
    the scale, the rotation and the origin-normalize), so the tour is planned over the
    geometry the item will actually engrave, and it is fail-open: any escape from the
    router degrades to the file's own stroke order with a WARNING, never a job failure.
    In the pre-pass every
    stroke of the imported file is one routing node (no chunking, no entrance/exit
    candidates):
    nearest-neighbour + 2-opt re-order the strokes and a direction sweep reverses them (arcs
    negate, bulges flip), then tip-to-tail junctions stitch into one continuous cut. It reorders
    and re-orients only: no point moves, no curve is flattened, the engraved bounds are
    bit-for-bit unchanged (which is why normalizing before the pass costs nothing) — and a pass
    that cannot beat the file's own order is declined, so an
    import never engraves a slower path than the one it authored. The `optimize()` core mode is
    unchanged (it uses no junctions today; stitching those would have shifted existing optimize
    output). A junction is stitched only when its gap falls inside
    `TOOLPATH_MERGE_TOLERANCE_IN` — the writer's own PU-suppression tolerance
    (`COORD_TOLERANCE` in plotter units, i.e. 1e-3/1016 in), so a stitch can only ever remove
    a rapid the writer would not have emitted and the pass is a no-op on the points the
    machine sees. (A round 1e-4in was rejected: 2.5 emission units, i.e. dragging a live
    cutter across 0.0025in of material.)
    Measured on the shipped
    fixtures: `dino_word_sample.plt` 855.022in -> 58.884in of rapid travel (93.1%, 149 strokes ->
    148) and `toolpath_logo.plt` 4.244in -> 2.857in (32.7%). Each pass logs one INFO line in the
    `[Sweep phase]` shape and the job's aggregate is the top-level `toolpath_optimization`
    block of `generation_report/report.json` (totals + `items_detail`, absent for a job that
    imported no toolpath), with the per-label view on
    `ResolvedLabel.toolpath_optimizations` (additive;
    `REPORT_SCHEMA_VERSION` stays 1). Pinned by `tests/test_toolpath_optimize.py` (bounds
    invariance, travel never regresses, geometry preserved within 1e-6in on real fixtures, a
    degenerate zero-length stroke is routed and still engraved, a 100-stroke import stays under
    1.0s, a second pass is a no-op, the 0.005in fixture pins 0.010in).
- [x] Add a new optional float job spec parameter, `label_spacing` to control the spacing between labels on the generated layout. (shipped 2026-11-30; see `docs/DONE.md` — rect packs run in an inflated frame so neighbour gaps are exactly the value and the outermost labels sit half of it inside the plate's clearance rectangle; round labels take it as a floor on the border kerf; a pool of plates, and a jobset's shared sheets, pack at the largest declaration and the divergence is logged.) It cascades job -> plate, ≥ 0.0 with a default of 0.0 (inches) in job-config.json. This spacing at least affects `type: rect` layouts (and if it's not too much work, it should also apply to `type: round` layouts as well. Otherwise, if specified for a `type: round` job, then it should throw an error.). The spacing will apply in the x and y directions. Need to consider what the behavior should be with jobsets whose members have different `label_spacing` values.
- [ ] Check what happens if a jobset contains members with different `type` values (e.g., some `rect` and some `round`). Ensure that the layout generation handles this scenario correctly, either by applying the appropriate spacing rules for each type or by throwing an error if incompatible types are mixed.
- [ ] Move every test input out of `examples/` into `tests_deps/`, then enforce the rule with a test. The rule is already written down (root `AGENTS.md:40`: "Any file read by a unit test must live in `tests_deps/` ... never in `examples/` or its subdirectories ... `examples/` remains user-facing sample material that is safe to tweak") but seven places break it, so editing sample material turns CI red. That is not hypothetical: editing three lines of `examples/job_specs/2026-07-22 sunwest.yaml` on 2026-11-30 reddened `tests/test_job_spec_skills.py::TestGeneratedArtifacts::test_check_mode_clean`, because a *generated* skill file is byte-mirrored from that operator sample. Fix the sites by category, worst first:
  - **Byte-mirror (the one that broke).** `docs/schema/generate_skills.py` declares 13 recipes with `source="..."` (lines 1515-1622), documented at `:1641` as "Filename under `examples/job_specs/`" — `S.yaml`, `S-compressed.yaml`, `lists_demo.yaml`, `replacement_job.yaml`, `round_labels_demo.yaml`, `rounded_rect_demo.yaml`, `descender_adjust_demo.yaml`, `2026-10-06 seer.yaml`, `2026-10-30 CES vons 1735.yaml`, `2026-10-06 seer wk-uv.yaml`, `2026-10-15 coolsys round tags target 910.yaml`, `2026-07-22 sunwest.yaml`, `2026-10-07 coolsys 1 big label sc.yaml`. Each renders a `docs/skills/engraving-jobs/recipes/examples/*.yaml` mirror and `test_check_mode_clean` (`tests/test_job_spec_skills.py:216`) compares the mirror to the live sample. Copy the 13 specs into `tests_deps/` (e.g. `tests_deps/recipe_sources/`) as frozen fixtures and point `source=` at the fixture; `examples/job_specs/` keeps the operator-facing copy it has today. The generated recipes' frontmatter `source:` value changes, so regenerate: `python docs/schema/generate_ai_docs.py && python docs/schema/generate_skills.py`, then `--check`.
  - **Named-file copies.** `tests/test_run_integration_report.py:546` (`SET_DIR`) plus its `set_files` fixture copy `examples/job_specs/job_sets/jobset example.yaml`, `... A.yaml`, `... B.yaml` into tmp_path, so renaming any one of the three breaks the suite. Move them to `tests_deps/job_sets/`.
  - **The device-scale proof (highest stakes).** `tests/test_units.py:27` sets `REFERENCE_GRID = REPO_ROOT / "examples" / "test_rect_grid13sheet0.txt"` — the sheet that proves the 1016 units/inch plotter scale, cited by path in root `AGENTS.md` §4. A device-scale proof must not live in a mutable sample. Copy to `tests_deps/` and update the path in the same commit, *and* the sentence that cites it in root `AGENTS.md` §4 (grep `test_rect_grid13sheet0` across `docs/` for the rest).
  - **Corpus sweep.** `tests/test_build_pipeline_pdf.py:349-350` globs `examples/job_specs/*.yaml` and `*.txt` into the glyph-coverage corpus, so which glyphs the handbook is proven to render depends on mutable content. Build the corpus from `docs/` and `tests_deps/` instead.
  - **Deliberate sample validators: keep, label, harden.** `tests/test_job_spec_docs.py:286` and `tests/test_validate_job_spec.py:330` glob every `examples/job_specs/*.yaml` and assert each one parses and conforms to the committed JSON Schema. That is the one legitimate use of `examples/` in a test — the shipped samples are the subject under test, and tweaking a sample cannot redden them. Keep both, state that in their docstrings ("smoke test over user-facing samples: assert self-consistency, never byte equality with a generated artifact"), and make them skip cleanly when the directory is missing or empty so *deleting* a sample is not a failure either.
  - **Not a dependency — do not "fix".** `tests/test_layout.py:418` only *names* `examples/job_specs/2026-11-18 air controls.yaml` in a docstring; the test builds its labels in code.
  - **Then enforce it, because a written rule did not hold.** Add a test that fails when any file under `tests/` references a path under `examples/` (a source scan for `"examples"` / `examples/` is enough), with an explicit allowlist carrying only the two sample validators and the reason for each. Without the gate this becomes eight sites again.
  - `tests_deps/` is frozen (`tests/AGENTS.md`): this change ADDS fixtures, which is the sanctioned direction — do not move, rename, or edit what is already there.
  - Verification: the full suite exits 0, and the regression proof this item exists to make possible — edit one line of any `examples/job_specs/*.yaml`, run the full suite, and require it to stay green (today that edit reddens `test_check_mode_clean`).