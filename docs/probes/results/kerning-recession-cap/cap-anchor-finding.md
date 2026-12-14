# Recession cap: measured, and it is the wrong instrument for the reported pairs

Goal e3d6607b / plan 2026-12-13-kerning-recession-cap. Control = the shipped
renderer (tool-width envelope dilation). Ink gap measured disc-for-disc with the
job's engraved tool (0.0625in cutter + 0.015in buffer = 0.0775in diameter), so a
negative gap means the two tools' ink overlaps on the machine. Spec:
`.probe/spec_fontkern_roomy.yaml` (the demo spec at 1.5in text, 288 captured
pairs). Probes: `scripts/probes/kern_ceiling.py` (anchor + direction sweep),
`scripts/probes/kern_cap_anchor.py` (bearing diagnostics).

## 1. Direction: a cap on the recession is a FLOOR on the advance

`recession = ink_advance - advance`, so `recession <= cap` is `advance >= ink_advance - cap`
-- a **floor**. The opposite operator (a ceiling, `min`) enforces a *minimum*
recession: measured at 0.10 cap heights on this spec it moved 228 of 288 pairs,
drove the mean advance -0.31in, and produced **144 negative gaps** (worst
-0.0750in). Recorded because it is the trap in this knob's name.

## 2. Anchor: measure from the advance's right edge, not the ink extent

Anchoring on the ink extent (`max(right envelope, bbox right)`) subtracts the
leading glyph's **positive side bearing**, and the bearing is not room to slide.
Dino `L`: ink width 0.631 em, catalogue advance 0.757 em -- a closed pair already
keeps ~0.13 em of air over the `4`'s foot. The kernel therefore anchors at
`bbox right - min(all ink xs, bbox right) + pair diameter`, which is exactly the
quantity its *exclusive* branch (negative penetration) already floors the advance
at, so the knob is inert at its 1.0 default by construction.

## 3. The floor does not fix the reported pairs

Worst kerned engraved gap, sweeping the cap (`kern_ceiling.py --models
base,floor_em0.05..0.20`):

| cap (cap heights) | overlap pairs | worst kerned gap | mean advance cost | pairs moved |
|---|---|---|---|---|
| production | 0 | +0.0235 in | 0 | 0/288 |
| 0.05 | 0 | +0.0235 in | +0.0527 in | 84/288 |
| 0.10 | 0 | +0.0235 in | +0.0411 in | 60/288 |
| 0.15 | 0 | +0.0235 in | +0.0307 in | 60/288 |
| 0.20 | 0 | +0.0235 in | +0.0215 in | 48/288 |

The worst pair is **unchanged at every cap** while 48-84 ordinary pairs pay
+0.02..+0.05 in of advance. Mechanism: the tight pairs are tight *because their
advance is far below the ink advance* (a hyphen under a bowl sits 0.5 em inside
the `C`'s advance), so a floor at `ink_advance - cap` sits above the *loose*
pairs (which it inflates) and below the tight ones (which it ignores).

## 4. What each pair would need (the decisive table)

`cap*` = how far production receded below the ink advance.
`cap@0.04air` = the cap that would leave the pair 0.04 in of engraved air; **negative
means the pair must be pushed WIDER than its un-kerned advance**, which no
recession cap can express.

| pair | font | kerned adv | ink adv | air now | adv for 0.04in air | cap* | cap@0.04air |
|---|---|---|---|---|---|---|---|
| `L-` | Helv3 | 0.1966 | 0.6979 | +0.0134 | 0.3263 | 0.5013 | **+0.3717** |
| `L-` | Romaine | 0.3068 | 0.7919 | -0.0148 | 1.5238 | 0.4851 | -0.7319 |
| `L4` | Helv3 | 0.2813 | 0.6979 | -0.0077 | 1.3537 | 0.4167 | -0.6558 |
| `C-` | Helv3 | 0.2092 | 0.9348 | +0.0207 | (none <=1.7) | 0.7257 | n/a |
| `C-` | Romaine | 0.2017 | 0.7955 | +0.0197 | (none <=1.7) | 0.5938 | n/a |
| `-3` | Romaine | 0.3883 | 0.7110 | +0.0043 | 0.7619 | 0.3226 | -0.0509 |
| `-3` | Helv3 | 0.3060 | 0.5454 | -0.0142 | 1.0650 | 0.2394 | -0.5196 |
| `-3` | Dino | 0.3396 | 0.5198 | +0.0300 | 0.6108 | 0.1801 | -0.0910 |
| `4.` | Helv3 | 0.6591 | 0.7728 | -0.0450 | 1.5368 | 0.1137 | -0.7639 |
| `4.` | Helv1 | 0.6957 | 0.8006 | -0.0590 | 1.4223 | 0.1048 | -0.6217 |

15 of the 20 sub-0.04in pairs need a **negative** cap. `L-` Helv3 is the only
reported pair a positive cap fixes (+0.37 cap heights); `C-` Helv3 / Romaine need
an advance past 1.7 em -- wider than the glyph -- because the hyphen sits under
the bowl, where x-advance buys no air until the trailing ink clears the leading
glyph's whole ink extent.

## 5. Reading

The reported pairs are **vertically stacked** contacts: the trailing glyph's ink
sits under/over the leading glyph's ink, so the engraved air is set by the
vertical clearance, and x-advance cannot create it at any sane spacing. A
recession cap bounds the slide; it cannot manufacture air where the contact is
vertical. Pairs whose air is *negative* and whose advance already exceeds the ink
advance (`4.` Romaine -0.0450 at advance 0.7506 > ink 0.7407; `-C` Helv3 -0.0450)
are not receding at all -- the silhouette model does not see their contact, which
is a contact-model gap, not a recession gap.
