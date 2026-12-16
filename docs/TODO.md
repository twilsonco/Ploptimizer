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

- [ ] Optimize unit tests so they complete faster. Let's aim for 120s or less for the entire test suite. First figure out which tests are the slowest and identify potential bottlenecks or redundant operations that can be optimized.

- [ ] Profile and optimize the generation pipeline based on the timing information collected from the enhanced `run_integration_test.py` CSV output. Identify slow-running jobs and optimize their processing to improve overall test suite performance.
  - Data: `test_output/integration_test/timing.csv` - one row per run, ranked by `duration_s`, drilled into with the `stage_*_s` columns. See `docs/INTEGRATION_TESTING.md` §"Per-run timing CSV" for the ranking one-liners; the schema matches the existing profiling history CSVs, so `scripts/plot_profiling_history.py --csv …` plots it as-is and `scripts/profile_generate.py` (tracked history `profiling/summary.csv`, see `docs/PROFILING.md`) is the deep profiler for whatever surfaces on top.
  - Follow-up in the same area: `scripts/plot_profiling_history.py` and `.github/skills/generate-pipeline-optimization/scripts/iteration_report.py` open their CSVs with the platform's locale codec, so a `timing.csv` whose `name` cells carry non-ASCII (the report writes UTF-8) reads back as mojibake on the Windows plotter box - open them as `utf-8-sig`.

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
  - This will supplement the current kerning system, so we'll add a new enum parameter `kerning_type` one of `optical` or `simple`. This will cascade job -> plate -> label -> line and default in job-config.json to `simple`.

- [ ] Improve kerning system by switching to a 2d distance check using glyph profile envelopes. **(attempted 2026-12-14, reverted the same day)** — shipped as `kerning_metric="distance"` in `bb6f5f66`..`702c3911`, then fully reverted: the straight-line target is met at the closest points *while the ink still overlaps* wherever the envelopes face each other across a real vertical offset (`L-`, `C-3`) — it improves oblique-equal pairs (`L4`) without removing the overlap the rectilinear floor catches. Direction judged not viable; see the optical/fluid redesign above. Full write-up, probe (`scripts/probes/kerning_2d_distance.py`, `docs/probes/kerning-2d-distance.md`) and the 128-band catalog ship live in git history if ever needed; production is back to 64 bands + the rectilinear kernel. Original request preserved below.
  - Our current approach uses the glyph profile envelopes (which tell you how far to the left/right a glyph extends at a given vertical position) to detect neighboring glyph proximity, and then we apply horizontal translation adjustments in order to achieve a desired spacing between glyphs. This works *ok*, but it doesn't handle vertical overlaps well. 
  - To deal with vertical overlaps, we introduced `kerning_window_fraction` (in [0,1], as a fraction of the total profile envelope height), whereby for a given vertical position on the left glyph, we compare not only to the same vertical position on the right glyph, but also to other vertical positions on the right glyph within the specified window fraction. Then we apply the horizontal shift based on the closest distance found within that window. The problem here is that, in order to catch all potential *unwanted* overlaps, e.g. the pair "L-", the `kerning_window_fraction` has to be increased to a very high value, which results in it being too sensitive and adding too much space between pairs like "OX" or "Y4". This problem results from that fact that the *vertical distance* between the close vertical positions in the profile envelopes isn't taken into consideration, so the `kerning_window_fraction` has the effect of flattening the vertical dimension for the sake of proximity checks and then adding/removing horizontal space as if the close profile envelope bands were at the same vertical position.
  - Which leads us to the 2d distance system I'd like to implement. I want the `kerning_window_fraction` mechanism to consider the vertical distance between profile envelope bands of the glyphs being compared, so that in effect we are computing the straight-line distance between the closest points of the profile envelopes, regardless of their vertical positions (though still within the specified window fraction), rather than flattening the vertical dimension. This should allow for more accurate kerning adjustments that account for both horizontal and vertical proximity of glyphs. Then, the `character_spacing` that (along with `kerning_min_gap_fraction`) defines the desired spacing between glyphs will become the target straight-line distance between the closest points of the profile envelopes.

- [ ] Add new item type for `content` lists: `shape` that allows the user to define a geometric shape to be included in the job. e.g. `- shape: rectangle`
  - The main `shape` field will be enum type, one of `rectangle`, `square`, `circle`, `ellipse`, `h-line`, `star`, `polygon`.
  - Each shape type will have its own set of required and optional parameters, such as dimensions, radius, number of sides, etc., depending on the shape. e.g. `width` (float), `height` (float), `n-sides` (int; for stars/polygons), `filled` (true/false)

- [ ] Add new standalone html markdown support for including a shape. Is standalone like the `<space>` tag, and will allow to define all the shape properties inside the tag, e.g. `<shape="rectangle" width=100 height=50 filled=true>`. Will allow shapes to be included inline.

- [ ] Add new item type for `content` lists: `image` that points to an image file to be included in the job.
  - This will work similar to the `toolpath` content item type, but it includes the processing of the image file to be included in the label.
  - The image file is expected to be a raster image format such as PNG, JPEG, or BMP.
  - The image will be transformed into a relief (filled) toolpath with one or more connected components. The image must therefore have edge-detection applied, and have a uniform background color to distinguish the foreground from the background.
  - This will be a large and potentially complex operation, as it involves image processing, edge detection, and conversion to a toolpath. Development will need to take place in multiple phases in order to ensure correctness and efficiency.

- [x] When a `jobset` is processed, it should generate standalone proofs (collages if a job in the set has itself more than one plate) for each job. They should be placed adjacent to the whole jobset proof.
  - Done: each member gets `<member>_proof.jpeg` beside `<jobset>_proof.jpeg` (1 panel for a single-plate job, collage for multi-plate), member-only ink; solo plates get a fresh member-titled render that also writes `all_<member>.pdf`. See `.plans/2026-12-16-jobset-standalone-member-proofs.md`.

- [x] BUG: when running `examples/job_specs/job_sets/2026-12-12 coolsys WM 3x.yaml` (a jobset), in the list of PDFs that are produced, one of the "all" PDF files is missing for the WM5367 job: the file `kw_p03_all_2026_12_12_coolsys_WM5367` should be created but isn't.
  - Fixed by addition (not rename): a solo plate now also writes its per-job `all_<member>.pdf` (e.g. `kw_p03_all_2026_12_12_coolsys_WM5367.pdf`) beside the retained batch-named whole-sheet PDF, as part of the standalone per-member proofs above.

- [ ] Make `available_cutters` and `boundary_hole_cutter_size` (which reside in tools.json) optionally specifiable in a job spec as a cascading parameter job > plate > label. Default if unspecified should fall back to the values in `tools.json`.
