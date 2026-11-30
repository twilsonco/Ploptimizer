# Tool Options (HPGL Header Commands) — semantics

`tool_options` is a mapping that sets engraver parameters (velocity, spindle, dwell,
Z clearance, …) as HPGL header commands prepended to the generated PLT files. It is
declared on the **job**, on a **plate**, or on a **label**, and each value can target
one cutter class. The plotter applies a header command for the whole file, which is the
one fact every rule here follows from.

## How a value becomes a header

At export, the pipeline iterates the **`job-config.json` `tool_options`
metadata** (sorted, consistent order) and for each defined option:

1. value = the spec's `tool_options[option]` for this file's cutter class, if
   present, else the config's default for this file's layer,
2. `null` default → the header is omitted entirely,
3. numeric values are **clamped to the configured `min`/`max`** with a
   WARNING (the job still engraves, at the clamped setting),
4. the value is formatted with the option's HPGL `command`
   (e.g. `cutting_velocity: 1.5` → `VS1.50;`).

## The dual-default model

Each option's config default carries **two values**: `text` and
`borders_holes`, because the text layer and the border/hole layer are written
to **separate PLT files** and the engraver may need different settings for
each (e.g. a faster cut on fills, slower on borders). A spec value mirrors that
shape: a **scalar** applies to both classes, and a **mapping of class to
value** targets one of them.

## Targeting one cutter class

```yaml
job:
  tool_options:
    cutting_velocity: 0.5                     # both classes
    dwell_time: { text: 4, borders_holes: 2 } # each class on its own
```

A class the mapping omits keeps cascading, so partial mappings are the normal
case — this is how you slow down only the borders and holes of a job while the
text keeps the shop default:

```yaml
job:
  tool_options:
    cutting_velocity: { borders_holes: 0.5 }   # text stays at the config default
```

Only `text` and `borders_holes` are accepted inside the mapping. Any other key
there, and any list or nested mapping, is a hard validation error naming the
key and the valid set — a header command that silently misses its class is a
plate engraved at the wrong speed.

## Where it can be declared, and what wins

Per **option and cutter class** the priority is

```text
label -> plate -> job -> job-config.json default -> omit the command
```

Options resolve independently: a label that overrides `cutting_velocity`
inherits `dwell_time` from the job, which inherits it from the config. The
plate's block is the layer above the job for the labels that plate carries.

## Tool options split plates

A plate carries exactly one set of header commands, so labels whose declared
options differ cannot share one — the same rule that keeps materials apart:

- **Unpinned labels** pack onto a plate of their own material **and** their own
  tool options. Two labels differing only in `borders_holes: 0.5` land on two
  plates, numbered like any other (`p01`, `p02`): the reason a plate exists is
  on its proof title
  (`My Job borders and holes (0.015 cutter) [wk_uv] · VS 0.5 (borders/holes)`),
  not in the filename.
- **Pinned labels** (`plate_id`) whose options conflict with the plate's declared
  options are a layout error naming the plate, the option and both spellings.
- **A plate that declares no `tool_options`** is claimable by any option group
  of its `material` — which is why every job that packs today packs unchanged.
- **Restating a default is not a declaration.** A label that writes the value
  the config already uses shares plates with labels that say nothing, and
  `0.5` and `{borders_holes: 0.5}` are the same spelling of one value.

Because the split happens before packing, a job that newly uses plate- or
label-level options can produce **more plates**, and plate numbers shift.

## Jobsets

A batch packs labels of the same material **and** tool options onto shared
sheets. Each member's own job-level block stays authoritative for the segments
it owns alone, and a shared layer whose parameters disagree per owner splits
into one file per owner with the existing "the cutter engraves this sheet more
than once" warning — a header command belongs to one file, so it cannot be
shared.

## The nine options

The live table (names, HPGL commands, types, units, ranges, and both defaults
from the shop `job-config.json`) is in `../SKILL.md` under "Available
options" and in `../../engraving-job-complete-reference/references/JOB_SPEC.md`. The set is shop-defined: read the
config, do not assume.

## Strict-mode exception — the sharp edge

`tool_options` is the one mapping the schema does NOT key-check (its keys are
engraver option names, not schema fields). **An option key the config does
not define is silently ignored** — no header is emitted, no error is raised.
A typo (`cutting_speed` for `cutting_velocity`) therefore engraves at the
shop default. Spell keys from the config's `tool_options` object and verify
the header in the output PLT when a setting is safety-critical.

## Scoping notes

- Headers land in every PLT the plate produces (its text file and its
  border/hole file), so they are per-PLT, and a plate is the unit that carries them.
- `z_clearance` is the tool-up travel height; its header value uses the
  Z-units scale (1000 units/inch) — the tool converts; you author inches.
- Values outside the configured range are clamped (WARNING), never rejected.
- `usage.time` is estimated from the rates the file's own headers were written
  with, so a plate declared slower is billed slower. A line engraved at its own
  speed is written to a file of its own and billed at THAT speed, and in a jobset
  each member's file is billed at that member's speed (the batch's own rate is the
  first member's). Every file timed at a rate its plate does not declare is
  printed in the report's `usage.time.model_by_file`, so each row's seconds can be
  reproduced from the report.

```yaml
job:
  name: "Deep engrave"
  tool_options:
    cutting_velocity: 0.5     # slow, in/sec (range from config)
    spindle_speed: 18000      # rpm
    dwell_time: 120           # ms
  content:
    - text: "DEEP CUT"
plates:
  - id: slow_borders
    tool_options:
      cutting_velocity: { borders_holes: 0.4 }  # this plate only
labels:
  - id: deep_label
    tool_options:
      dwell_time: { text: 200 }                 # this label's plate only
```
