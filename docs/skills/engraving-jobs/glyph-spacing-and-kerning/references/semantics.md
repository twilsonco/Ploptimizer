# Glyph Spacing and Kerning — semantics

These fields tune the horizontal advance between glyphs. They are shop-level
knobs: **most jobs set none of them.** If a line reads too tight/too loose,
`character_spacing` is the first (and usually last) field to touch; the
`kerning_*` family re-tunes the automatic kerning algorithm itself.

All of these are in inches or fractions of the **rendered cap height**
(`capline - baseline`) — not of `text_height` — so they scale with the text.

## The basics

- `character_spacing` — extra spacing between characters, in **inches**.
  Fallback when unset: `1.5 × the resolved cutter diameter` (so it scales
  with the tool automatically; an explicit inch value does not).
- `space_width_fraction` (fallback `0.3`) — a space advances
  `space_width_fraction * text_height + character_spacing` (PLT-extracted
  fonts).
- `min_glyph_width_fraction` — floors the per-glyph advance (fraction of cap
  height) so a zero-width glyph still reserves real space; clamps the
  profile-envelope kerning.

## Automatic kerning (PLT-extracted fonts)

Kerning is measured from each glyph's height **profile envelope**: for each
sample height the pair's facing silhouettes are compared and the worst
detected penetration closes the advance. The `kerning_metric` field selects
the gap model that comparison runs under.

- `kerning_metric` (`flat` | `distance`) — the pair-gap model. `distance`
  (the production default, set in `job-config.json`) treats ink as the
  engraved centreline silhouette: the minimum clean tool-center distance for
  a pair (the "disc") is the target ink air plus both engraved radii,
  `D = character_spacing + kerning_min_gap_fraction * text height + r_l +
  r_r`, and the charge is the excess of the closest-approach sweep over that
  disc. `flat` is the historical rectilinear scan (windowed x-separation of
  the dilated envelopes, every band in the look charged as if at the same
  height) — the config-only rollback for Windows 7 runtimes, where a metric
  change must not require a code deploy.
- At equal heights (`dy = 0`) `distance` reduces bit-for-bit to the `flat`
  charge (the disc's `sqrt` term is exactly `D`), so equal-height pairs kern
  identically under both metrics — jobs tuned under `flat` keep their exact
  kerning when the metric flips. Only oblique pairs move, and they move onto
  the straight line: the ink-to-ink gap at the closest points becomes exactly
  `character_spacing + kerning_min_gap_fraction * text height`, which is
  what those two knobs now literally mean.
- The sampling grid is the overlap of the two envelopes' **y supports**
  widened half a band step — pairs whose strokes cross (`AV`, `Te`, `L-`)
  sample where their ink actually passes near each other — and a right
  sample with no left sample inside the disc's reach charges nothing.
- Window: under `distance` the look is pinned to the disc's reach,
  `min(max(window, target), target)` — identically `target`. The knob can
  never blind the metric below the disc (unfloored at 0.0 the 23-pair census
  under-separates by 1.914 em) and never widens the look past it (a disc of
  radius `target` cannot touch a contact further than `target` away in y).
- Shop defaults: `distance`, `kerning_window_fraction: 0.9`,
  `kerning_min_gap_fraction: 0.0` (the disc carries the tool allowance
  exactly, so the historical gap pad double-charges). On the 23-pair
  real-glyph census total over-separation falls 1.969 em -> 0.087 em at
  h = 0.5. The metric's residual is envelope quantization, so shipping
  catalogs carry 128 envelope bands (`ENVELOPE_SAMPLES`); the band count is
  pinned by `tests/test_catalog_envelope_density.py`.
- `kerning_window_fraction` (`0–1`, fraction of text height) — how far left/
  right the envelopes are compared: `±(fraction/2)`.
- `kerning_penetration_scale` (fallback `1.0`) — multiplier on the detected
  penetration: `>1` over-kerns tight pairs proportionally, `<1` under-kerns,
  `0.0` ignores detected closeness entirely.
- `kerning_recession_scale` — multiplier on a *recessed* (negative)
  penetration: `1.0` keeps the historical linear behavior (where lowering
  `kerning_penetration_scale` also pulled already-gapped pairs closer),
  `0.0` makes a recessed pair contribute nothing (gaps stay open when you
  loosen tight pairs).
- `kerning_min_gap_fraction` (fallback `0.0`) — extra air added to EVERY
  kerned pair's advance, on top of the cutter diameter and
  `character_spacing`. Under `distance` it enters the disc radius instead
  of adding on top: gaps below it are what the disc charges against.
- `fallback_advance_fraction` (fallback `1.0`) — multiplier on the
  bounding-box fallback advance used for pairs with no overlapping height
  (or no envelopes).

## Manual kerning markers

`kern_pos_string` / `kern_neg_string` are literal marker strings (default
unset = disabled). Every occurrence in a text line is **stripped** (it never
engraves) and the FOLLOWING character's cursor shifts by
`kern_width_fraction` of the cap height — forward for the positive marker,
back for the negative.

```yaml
job:
  name: "Hand-kerned"
  kern_pos_string: "<->"
  kern_neg_string: "<-<"
  kern_width_fraction: 0.08
  content:
    - text: "T<->O   W<-<A"
```

Constraints: each marker must be non-empty, contain no newline, and not be
markup-shaped — a letters-only body like `<s>` would be consumed by the tag
scan, so the schema rejects it. Multi-character markers are legal. Works on
PLT and TTF fonts.

## When to reach for what

| Symptom | Field |
|---|---|
| Everything reads tight/loose | `character_spacing` |
| Specific pairs touch | `kerning_penetration_scale` (down), `kerning_min_gap_fraction` (up) |
| Oblique pairs (`AV`, `LA`, `LT`) kern off | `kerning_metric: "distance"` (shop default; true tool-center path) |
| Loosening tight pairs also opens gapped pairs | `kerning_recession_scale: 0.0` |
| One exact pair needs a nudge | manual kerning markers |
| Spaces too wide/narrow | `space_width_fraction` |
