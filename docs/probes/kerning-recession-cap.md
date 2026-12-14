# Recession cap: measured effect through the shipped kernel

Goal e3d6607b / plan `2026-12-13-kerning-recession-cap.md`. Probe:
`scripts/probes/kern_cap_kernel.py`. It calls the shipped `kerning_offset` with the
renderer's own floors (window floored at the engraved pair diameter, structural pair floor,
`min_glyph_width`), for every adjacent pair of a 12-string corpus in all 17 catalogue
fonts, and measures the **engraved silhouette air** = advance minus the penetration of the
two dilated envelopes at the height where they come closest. Negative = the two engraved
tools' ink overlaps on the machine. Tool: 0.0625 in cutter + 0.015 in
`cutter_buffer_text` = 0.0775 in engraved diameter. Text height 0.5 in.

Full corpus: `pair-census-h0.5.log` (323 rows), the cap sweep at two text heights in
`pair-census-cap0.10-h0.5.log` and `pair-census-cap0.10-h1.5.log`. Earlier anchor/direction
findings: `cap-anchor-finding.md`. Plan of record: `.plans/2026-12-13-kerning-recession-cap.md`.

## The cap does exactly what the knob says, 1:1

Per-pair advance / engraved air (inches), columns = cap 1.0 (inert), 0.2, 0.1, 0.05, 0.0:

| pair | font | production | cap 0.2 | cap 0.1 | cap 0.0 |
|---|---|---|---|---|---|
| `L4` | Dino | 0.1333 / **+0.0000** | 0.2554 / +0.1221 | 0.3054 / +0.1721 | 0.3554 / +0.2221 |
| `L-` | Helv1 | 0.0825 / **-0.0006** | 0.2807 / +0.1975 | 0.3307 / +0.2475 | 0.3807 / +0.2975 |
| `L-` | Helv3 | 0.1269 / **-0.0006** | 0.3040 / +0.1766 | 0.3540 / +0.2266 | 0.4040 / +0.2766 |
| `L-` | Romaine | 0.3221 / -0.1288 | 0.3509 / -0.1000 | 0.4009 / -0.0500 | 0.4509 / +0.0000 |
| `-3` | Dino | 0.1488 / -0.1511 | 0.1999 / -0.1000 | 0.2499 / -0.0500 | 0.2999 / +0.0000 |
| `4.` | Helv1 | 0.3369 / -0.0895 | 0.3403 / -0.0861 | 0.3903 / -0.0361 | 0.4403 / +0.0139 |
| `C-` | Helv3 | 0.5203 / -0.0014 | 0.5203 / -0.0014 | 0.5203 / -0.0014 | 0.5224 / +0.0008 |
| `AV` | Dino | 0.3290 / +0.0002 | 0.3691 / **+0.0404** | 0.4191 / +0.0904 | 0.4691 / +0.1404 |
| `VA` | Helv3 | 0.3408 / +0.0000 | 0.4011 / **+0.0603** | 0.4511 / +0.1103 | 0.5011 / +0.1603 |

Three things fall out, and they are the whole decision:

1. **The stacked pairs recede to exactly zero air.** `L4` (Dino), `L-` (Helv1/Helv3), `AV`
   and `VA` land at +0.0000 in of engraved air at the production cap: the dilated
   silhouettes are in contact, which is what `kerning_penetration_scale: 1.0` asks for and
   what the eye reads as "the characters are touching".
2. **The cap converts recession into air exactly 1:1.** Every 0.1 cap height of recession
   taken away is +0.05 in of advance and +0.05 in of air (0.1 x 0.5 in text height). No
   saturation, no clipping: the cap is the knob the plan claimed it was.
3. **The cap cannot be surgical.** `AV`/`VA` are *also* at ~0 air, so any cap that lifts
   `L4` lifts them by the same amount -- +0.040 in at cap 0.2, +0.090 in at cap 0.1. A
   pair that is tight because its inks genuinely nest (`L`'s foot under the `4`) is
   indistinguishable, to a recession cap, from a pair that is tight because it is a good
   tight pair (`AV`). This is why the knob fixes `L4`/`L-`/`C-`/`-3` at the cost of `VA`,
   and it is a property of the quantity being capped, not of the implementation.

Pairs that never recede are untouched at every cap (`L4` Romaine 0.4509 flat, `C-` Dino
0.3969 flat, `-3` Helv1 0.3246 flat) -- the cap is inert for them, as designed.

## Deep-recession pairs the cap must reach

Some pairs recede so far that no cap in the useful range clears zero air: `-3` Dino
starts at **-0.1511 in**, `L-` Romaine at -0.1288, `4.` Helv1 at -0.0895. For those the
cap needs to be near 0.0 to reach contact-free spacing (`-3` Dino reaches +0.0000 only at
cap 0.0), i.e. the same setting that destroys `AV`/`VA`.

## Verdict

The knob works and is faithful to its definition, and **it is not the right fix for the
reported problem**: on the shop's four fonts the pairs named in the report sit at zero air
*because the kernel is doing its job* (close the pair until the engraved silhouettes
touch), and the only way to widen them is to widen every zero-air pair, `AV`/`VA`
included. Spacing these pairs is a per-pair-pairings decision (a kerning table, or a
rule keyed on the contact geometry -- "the trailing glyph's ink sits above the leading
glyph's ink overhang"), not a global recession budget.

Shipped state: the knob exists in the kernel and cascades line -> label -> job as
`kerning_max_recession_fraction` (fraction of the cap-to-baseline distance; `1.0` = the
module fallback and inert, `0.0` = no recession kerning at all). `job-config.json` ships
`0.0`, which finding (3) shows is the harshest setting in the table: it inflates every
well-kerned diagonal pair by 0.10-0.18 in at 0.5 in text and stops kerning entirely. The
recommended shop value while the stacked-pair objective is open is the inert `1.0`.

## Reproduce

```bash
MPLBACKEND=Agg .venv/bin/python -u scripts/probes/kern_cap_kernel.py \
    --caps 1.0,0.2,0.1,0.0 --heights 0.5 --min-gap 0.07
```
