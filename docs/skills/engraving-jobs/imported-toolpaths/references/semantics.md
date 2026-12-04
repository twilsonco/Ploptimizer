# Imported Toolpaths — semantics

A `content` entry may carry **`toolpath`** instead of `text`: the path of a
PLT/HPGL file whose geometry engraves as that item. The file is read, parsed and
transformed once, and its ink is then stacked, aligned, packed and exported
exactly like a text line's — it is the same engraving pipeline, with artwork
instead of glyphs.

## Size: the device scale, never the design frame

Coordinates are read at the plotter's **device scale of 1016 units per inch**
(HPGL's default 0.025 mm step). A rectangle 3048 units wide is 3.0 inches. The
font library's 1000-per-design-inch frame is a different, self-normalizing
scale and is never used here: reading a sheet at 1000/inch engraves 1.6 %
oversized.

The import is **arc-preserving**: an `AA`/`AR`/`CI` command stays a true arc
with its own radius and sweep, so it survives scaling, rotation, the
cutter-compensated sweep/merge passes and the Y flip at export. It is never
pre-flattened into chords.

## Frame: an engraved file is mirrored upright

The file is read in the **device frame, `+y` pointing downward** — the
convention of the sheets this shop engraves (the reference sheet the font
catalog was extracted from, and every file this pipeline emits). The render
frame is `+y` upward, so the import mirrors the geometry (and negates every arc
sweep with it). A file authored `+y` upward therefore imports upside-down:
there is no auto-detection, and the source must be authored in the device
convention.

## Transform order: mirror, scale, rotate, anchor

1. Mirror into the render frame.
2. Multiply by `scale` (uniform; `1.0` = the file's natural size).
3. Rotate by `rotation` **about the geometry's own bounding-box center**,
   **clockwise positive as viewed** (the plotter convention, the same sign as
   the plate's 90-degree rotation).
4. Translate the rotated bounding box so its minimum is the item's origin.
5. Shift the placed line by `translate_x` / `translate_y`, in the **label's**
   axes — applied last, on top of the alignment and the baseline ladder.

Uniform scale and a center rotation commute, so the result depends only on the
two values. Because the rotation happens before the anchor step, the **rotated**
box is what stacks on the line and what the label's content area must contain:
turning a 3.0 x 2.0 item 90 degrees makes it a 2.0 x 3.0 item.

## Stroke order: the optimization pre-pass (`optimize_toolpath`)

A file arrives with a stroke order its author chose, and a plotter pays for the
pen-up travel *between* strokes — an authored order is rarely a short one. So as
the **last** step of loading an item — after the mirror, the `scale`, the
`rotation` and the drop onto the baseline — a pre-pass
re-plans that order over **every** stroke of the file at once: each stroke is one
routing node (no chunking, no entrance/exit candidates — the whole file is the
tour), nearest-neighbour builds a first tour, 2-opt shortens it, a direction
sweep reverses the strokes that pay for themselves (an arc's sweep negates and its
bulge flips, so a reversed curve engraves the same ink backwards), and a final
sweep stitches tip-to-tail junctions into one continuous cut. Running it last is
what makes the numbers below mean what they say: the tour is planned over the
geometry the item will actually engrave.

It reorders and re-orients **only**. No point moves, no curve is flattened, no
overlapping ink is merged, so the engraved bounding box — and therefore the
placement, the fit check, and every step of the transform order above — is
identical to the unoptimized item. What changes is the pen-up count and the
distance travelled with the pen up: on the shipped fixtures a 149-stroke word
import drops from 855.022in to 58.884in of rapid travel (93.1%) and becomes 148
strokes as one junction stitches.

Three properties are why this stays on by default:

- **It never makes a job slower.** The saved order is accepted only when it beats
  the file's own order, so an import cannot engrave a path slower than the one it
  authored, and a pass with nothing to gain says so at DEBUG and leaves the
  geometry alone.
- **A stitch cannot bridge a gap.** Two contours join only when their junction
  falls inside `TOOLPATH_MERGE_TOLERANCE_IN`, which is the writer's own pen-up
  suppression tolerance expressed in inches — at that width a stitch can only
  remove a rapid the writer would not have emitted anyway, so the pass is a no-op
  on the points the machine sees. (A round 1e-4 in was rejected for exactly this
  reason: 2.5 emission units, i.e. dragging a live cutter across 0.0025 in of
  material.)
- **It is deterministic.** Fixed start, fixed tie-breaks, no RNG and no thread
  pool, so one file yields one order in every run on every machine.

The pass also **fails open**: a routing problem degrades to the file's own stroke
order with a warning naming the file, and the job still produces. Import artwork
is never a reason to produce nothing.

Set `optimize_toolpath` to false — per item, or per label as the default for its
items — to engrave the file's stroke order verbatim. That is the knob for artwork
whose order is deliberate (an authored engraving sequence, a fill laid in a
designed direction, a cut list a downstream process reads), and it is also what
makes a many-stroke import cost nothing to pre-process.

## Placement: an ordinary line, anchored on the baseline

The item is its own content line — stacked below the entry above it, spaced by
the label's `line_spacing`, and aligned by `text_h_alignment` (the same
`left`/`center`/`right` the text lines use). Its bounding box's bottom edge sits
on that line's **baseline**, exactly like a descender-free glyph, so auto line
spacing and margin fitting treat it as a line that rises by its full height and
hangs nothing below the baseline.

**`translate_x` / `translate_y` nudge it from there.** The item has no absolute
`x`/`y` slot — it owns a line, and the entries above and below it plus
`text_h_alignment` decide where that line sits. The two offsets are additive
shifts in inches, applied **after** `scale`, `rotation`, the alignment and the
baseline stack, always in the label's axes: `translate_x` positive moves the ink
**right**, `translate_y` positive moves it **down** the label, and a rotated item
still shifts right rather than along its own turned axis. Because the shift is
applied after the alignment, it survives centering (which anchors on the ink and
would cancel a shift baked into the geometry), and it is measured everywhere the
ink is measured: the overflow report sees the nudged position (an offset that
runs the artwork off the label is a hard error under every
`toolpath_overflow_policy`), and the pitch charges the gap below the item with
ink hung below its baseline, so a downward nudge pushes the line under it down
too. The magnitude is bounded by the job's largest plate dimension — a shift
past the biggest sheet is a typo, not a layout.

**Spacing is charged from the item's own box.** `line_spacing` is the engraved
air gap a line leaves for the next line's ink, and the pipeline charges that gap
with the band that borders it — the cap height between two text lines. An
imported item carries no cap band: its ink is its bounding box, rising the full
height above its baseline. So a gap that touches an item is charged with the
*lower* line's band (the item's full height when it sits below, the next line's
own band when the item is above), which makes the air gap **above and below an
item the same as everywhere else in the label**. Charging it the way a text line
is charged — the upper line's cap height — leaves the gap above short by the
item's excess height and makes the gap below twice the requested spacing, so a
tall logo under a small tagline engraves as an overlap with a void under it.
Text-only labels are charged exactly as before, so existing jobs are unchanged.

The item engraves at its authored size, always: it is **never** horizontally
compressed (neither by the per-line `max_h_compress` / global compression ladder
nor by collision-avoidance compression, which would anisotropically squash it),
never resized to fit, and never reflowed. Every knob that shapes a rendered text
run — `font`, markup, kerning, decoration, the bold ladder, the cutter-downsize
walk, `optimize_line_content`, `placeholder` — is rejected on the entry, as is
`scale`/`rotation` on a text entry.

Its ink participates in the normal passes: hole-avoidance shifts it with the
rest of the label's content, packing rotates the whole plate (the plate's
rotation is a sheet transform applied after this item is placed), and the
`<space>` / decoration passes skip it because it has no word structure.

## Inline slots: art inside a text line (`<toolpath=...>`)

The content item above owns a **line**. The `<toolpath=...>` markup tag is the
other shape of the same feature: imported artwork embedded **inside** a text
line, flowing and kerning with the glyphs around it, so a logo can sit between
two words (`ENGRAVE <toolpath="logo.plt" scale=1.5> TODAY`) and reflow with
them. It is the only tag that takes an attribute list, and it is self-closing:
the bare, colon and closing forms engrave literally, exactly like the `<space>`
rule.

```yaml
job:
  name: "Inline logo"
  content:
    - text: "ENGRAVE <toolpath=\"logo.plt\" scale=1.5 rotation=90> TODAY"
```

**Four attributes, and the fifth is deliberately missing.** The path
(`<toolpath="logo.plt">`, also `<toolpath='logo.plt'>`; single or double quotes,
spaces allowed inside the quotes) is the only required one; `scale`, `rotation`
(degrees) and `translate_y` (inches) are optional and default to the job-config
the compiled-in toolpath defaults (the same defaults a content item inherits when it leaves a pose field out).
`translate_x` is **not** accepted - an inline slot's horizontal position belongs
to the text cursor, so writing it is an unknown-key `MarkupError` naming the tag
position, not a silently dropped offset. The item's `translate_x`/`translate_y`
pair above has no inline twin for exactly that reason: only the vertical nudge
is the author's to give. `optimize` is not exposed either - a slot is optimized
like any other imported artwork.

**The pose is the tag's, not the row's.** `scale` multiplies the artwork's own
authored size in device inches (1016 units per inch - see "Size: the device
scale, never the design frame"); a row's `text_height` plays no part, and
`<scale:N>` markup does not touch the art. Mirror, scale, rotate and shift run
in the same order as for a content item, and imported geometry is never inflated
by the tool radius - a 1.0in square engraves 1.0in wide, so the slot's advance is
exactly its rotated box's width.

**The box is CENTRED on the baseline.** A content item puts its bottom edge on
the baseline; a slot is art inside a line of glyphs, so its box straddles the
baseline (half rises, half hangs) and `translate_y` moves that centred box -
positive moves the ink **down** the engraved label, the same sign as the item's.
Because the ink leaves the text bands, the slot's rise is charged to the gap
**above** its line (as a maximum against the band that already borders that gap,
so art that fits inside the cap band costs nothing) and its hang to the gap
below, which is what stops a slot from colliding with the line above it.

**A slot is a glyph for layout and art for everything else.** It is an
unbreakable token, so reflow never splits a path (`<toolpath="my logo.plt">`
stays one token); it participates in the line's pen and colour layers (a slot
inside `<tc:red>` engraves on the red layer's pen, in the red cutter's `_txt_`
file); and a `<u>`/`<s>` decoration run breaks at it - no underline is drawn
through artwork. It is exempt from horizontal compression (its geometry would be
squashed anisotropically) and it consumes no glyph slot, so the per-character
cutter/colour arrays, the relief glyph groups and usage statistics treat it as
art, not as a letter.

**Fit, relief and reporting.** A slot is gated by the same
`toolpath_overflow_policy` (label over job, default `warn`) as a content item:
`warn` logs the overflow and engraves the art as authored, `error` raises
`ToolpathFitError` naming the file and the fix. Ink crossing the label's
**outline** - not just its content margin - is a hard error under every policy,
as it is for an item, and relief-engraved labels **reject** slots at resolve
time (`relief engraving cannot render imported toolpath geometry`): the relief
stage walks glyph lines only, so slot art would engrave with no pocket cut
around it. Reports never show the markup's control character: every text view
writes the slot as `[toolpath: logo.plt]`, the layout report prints a per-line
finding naming the file, its rotated footprint in inches and its pose
(`inline toolpath logo.plt 0.532 x 0.506in (scale 2, rotation 0deg,
translate_y +0.000in)`), and a slot's stroke-reordering record rides
`report.json`'s `toolpath_optimization` block beside the content items'
(a one-stroke star reports `strokes_before == strokes_after == 1` with
`skipped: ["too_few_strokes"]`).

Pinned by `tests/test_inline_toolpath_resolution.py`,
`tests/test_inline_toolpath_fit.py`, `tests/test_inline_toolpath_marker_audit.py`
and `tests/test_phase3_export.py::TestInlineToolpathDemoExample`
(`tests_deps/inline_toolpath_job.yaml`).

## Which cutter, and which pens

An imported item engraves with the label's **text** cutter, or with
`cutter_size` when the entry declares one — that is how a graphic is routed
rather than engraved. `text_height` on the entry selects the cutter the same way
it does for a text line, and it is also the fallback height used when the
geometry is empty. Every pen the source file used (`SPn` layers) merges into the
single cutter/color layer the item engraves with; multi-pen artwork is not split
across cutters.

## Fit is an error, never an overflow

After resolution the item's rotated size is compared with the label's **content
area** — the label inside its declared `margin` (an ellipse's inscribed box and
a rounded rectangle's corner inset are both taken into account). An item that
does not fit **fails the job**, naming the label, the content index, both sizes
and the remedies (reduce `scale`, rotate the item, enlarge the label, reduce its
margins). The check uses the declared margin, not a margin the auto-spacing
fitter gave up to make text fit.

A relief-engraved label rejects a `toolpath` entry outright: relief raises
islands and fills the label with a raster, which has no defined interaction with
authored artwork.

## Failures, determinism and cost

Missing, unparseable, pen-up-only, and degenerate (every stroke a point) files
all fail the job, naming the label, the content index and the path — never
silently skipped. The path resolves against the job specification's directory
first, then the current working directory (the same rule a replacement-text file
uses; a jobset folder resolves each member against that member's own file, and
separators authored on Windows -- `art\\logo.plt` -- are accepted, so a spec and its
artwork directory travel together). Production specs should keep artwork on a
relative path inside the job folder. A caller that runs the resolution step
directly (not through the CLI) must hand it the specification's directory for
the spec-relative frame; without it a relative path resolves against the process
working directory and the pipeline warns.

Each file is parsed **once per (path, scale, rotation) per run** and the result
is shared, so a large plate reusing one graphic costs one read. The optimization
pre-pass runs on that read, so it too is paid once per key. It is quadratic in
the stroke count (2-opt): a 100-stroke import costs about a hundredth of a second
and a word import of a few hundred strokes costs well under a second, which is
why a production spec with a handful of graphics never notices it — and why
`optimize_toolpath: false` exists for a pathological file.

Every pass that improves an order logs one INFO line — `toolpath pre-pass
<path>: N strokes, rapid travel A -> B (P%), R reversed, M merged` — and the
job's aggregate lands in `report.json` as a top-level `toolpath_optimization`
block (totals plus one row per imported item) and in `summary.txt` beside the
`Job usage:` section, so a proof report shows what the pre-pass bought and a slow
job says so in its own log. A job that imports no artwork carries no block at all. Because no
timestamp is part of that key, a file edited in place mid-run is picked up at
the next clear, never silently mid-job.

## Overflow is a warning, not an abort

`toolpath_overflow_policy` decides what happens when the scaled, rotated box
crosses the label's content area (its margin box):

- **warn** (default) -- the job runs and the overflow is logged as a warning
  naming the label, the item, the sizes and the overrun. Artwork is authored by
  the shop and judged by eye on the proof image, so a graphic that runs into the
  margin is a review decision, not a reason to produce nothing.
- **error** -- the job fails at resolve time with the same message. Use it for
  compliance work, and on a `toolpath` item itself to hold one graphic to that
  rule while the rest of the job stays on warn.

Set it at job level in the job defaults, per label, or per item; the item wins
over the label, the label over the job. A warning about a `toolpath` item is
routed to the label's own warning list, so it reaches the proof report and the
per-label log beside the other warnings for that label.

Crossing the **label outline** is different: artwork that leaves the label
engraves on nothing, so that case is always a hard error, whatever the policy.
The same label, warned and failed:

```yaml
  # warn: "Label 'TAG': content item 1: toolpath 'art/logo.plt' ... engraves
  # 3.800 x 2.500 in and overflows the label's content area 3.500 x 2.500 in
  # (0.300 in wide, 0.000 in tall): lower `scale`, reduce `rotation`, ..."
  - toolpath: "art/logo.plt"
    scale: 1.25        # past the margin box, inside the label -> warned
  - toolpath: "art/logo.plt"
    scale: 2.0         # past the label itself -> the job fails
    toolpath_overflow_policy: "warn"
```

## Round and rounded labels

On a round label the gate charges the artwork's own reach, not the corners of
its bounding box. Circular art fills its bounding box's edges and leaves its
corners empty, so a corner is empty air: measuring it rejects artwork that
engraves well inside the disc. The reach is the farthest point of the real
geometry from the centre -- including the far edge of a swept arc, which is
farther out than the arc's endpoints -- and a graphic authored as a circle is
measured by its true radius, not by a polygon that approximates it. Rounded
labels use the same measure against the corner arcs. On any other shape the box
comparison is exact, because there the box *is* the label.

```yaml
job:
  name: "Valve tag with logo"
  width: 4.0
  height: 3.0
  margin: 0.25
  text_height: 0.5
  content:
    - text: "SERVICED"
    - toolpath: "art/logo.plt"   # device units, +y downward
      scale: 0.5                 # half the authored size
      rotation: 90               # clockwise, about its own center
      text_h_alignment: center
```
