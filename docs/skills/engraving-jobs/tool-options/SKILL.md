---
name: tool-options
description: 'Engraver velocity, spindle, dwell and Z via `tool_options`. Use when: setting cut speed, spindle rpm, dwell, Z clearance; text and borders need different engraver settings; a tool option value gets clamped. Keywords: tool_options, cutting_velocity, spindle_speed, dwell_time, z_clearance, hpgl, header.'
version: 1.0.0
metadata:
  hermes:
    category: engraving-jobs
    tags: [plt, engraving, toolpath, generate]
---

# Tool Options (HPGL Header Commands)

## When to use

- setting cut speed, spindle rpm, dwell, Z clearance
- text and borders need different engraver settings
- a tool option value gets clamped

## Fields

| Field | Type | Default | Constraints | Tiers | Description |
|---|---|---|---|---|---|
| `tool_options` | dict \| null | null (unset) | — | job | Optional engraver tool options (header commands) for the whole job. Keys are underscored header names (e.g., `cutting_velocity`, `dwell_time`, `spindle_speed`). Values override job-config.json defaults for those parameters. Supported options and their ranges are defined in job-config.json `tool_options` metadata, which includes `command`, `type`, `units`, `default` (with dual text/borders_holes values), and for numeric types `min`/`max` bounds. A value may be a scalar, which applies to both cutter classes, or a mapping of cutter class (`text` and/or `borders_holes`) to value, so a job can slow down only its borders and holes; a class the mapping omits keeps cascading to the job-config `default`. The same field is accepted per `plates` and per label, where it also decides which plate a label packs onto. Omitted options use job-config defaults or are omitted from the PLT if the default is `null`. Out-of-bounds values are clamped to the configured range with a WARNING logged. |
| `tool_options` | dict \| null | null (unset) | — | plate | Engraver tool options (header commands) engraved on this plate; cascades job -> plate (an explicit plate value wins). Same keys and cutter-class shape as the label-level `tool_options`. A plate carries exactly one set of header commands: labels whose declared options match pack onto it and no other set shares it, and a plate that omits `tool_options` is claimable by any option group of its `material`. A label pinned to this plate with conflicting options is a layout error. |
| `tool_options` | dict \| null | null (unset) | — | label | Engraver tool options (header commands) for this label; cascades job -> label. Keys are underscored header names (e.g. `cutting_velocity`) registered in job-config.json `tool_options`; each value is a scalar, which applies to both cutter classes, or a mapping of cutter class (`text` and/or `borders_holes`) to value, mirroring the config's dual `default`. Per option and class the priority is label -> plate -> job -> job-config `default` -> omit, and out-of-range values are clamped with a WARNING. Labels whose declared options differ pack onto separate plates -- the rule that keeps materials apart -- because a plate engraves with exactly one set of header commands. |
| `tool_options` | dict \| null | null (unset) | — | content entry / line | Engraver header commands for THIS LINE's strokes, e.g. `{cutting_velocity: 0.8}` or the equivalent `{cutting_velocity: {text: 0.8}}`. Cascade: the line overrides the label, the plate, the job, then the `job-config.json` default of the same option, and the option's `min`/`max` range clamps an out-of-range value with a warning. A line's strokes always engrave on a text pen, so the per-cutter-class form may name only `text`; `borders_holes` is rejected (borders and holes are set at the label, plate, or job level). Strokes whose resolved commands differ from the rest of their cutter's text engrave on their own pen and export to their own PLT file (`25_txt.plt`, `25_txt_2.plt`) so the operator can run that file with the slower setup. Layout is unaffected: the option changes no cutter and no glyph size, and labels with different line options may share a plate. |

## Available options

<!-- BEGIN TOOL OPTIONS (live from job-config.json) -->


These options control HPGL header commands prepended to PLT files.
Each can be set at the job level via `tool_options` dict in the job YAML;
defaults come from `job-config.json` with separate values for text vs
borders/holes layers. All numeric options are clamped to their configured
bounds with a WARNING logged if clamped.

| Key | Command | Type | Units | Text Default | Borders/Holes Default |
|---|---|---|---|---|---|
| `cutting_velocity` | `VS` | float | in/sec [0.05–3.0] | 1.5 | 0.8 |
| `dwell_time` | `ZO124,` | int | milliseconds [10–1000] | 50 | 50 |
| `plunge_velocity` | `VZ` | float | in/sec [0.1–3.0] | 2.0 | 2.0 |
| `proximity` | `ZO104,` | bool | on/off | True | True |
| `spindle` | `ZO123,` | bool | on/off | True | True |
| `spindle_speed` | `ZO100,` | int | rpm [3000–18000] | 12000 | 12000 |
| `vacuum` | `ZO102,` | bool | on/off | True | True |
| `z_clearance` | `ZU` | float | in [0.05–1.0] | 0.2 | 0.2 |
| `z_up_velocity` | `ZO105,` | int | milliseconds [100–3000] | 1000 | 1000 |

<!-- END TOOL OPTIONS -->

## Example

Faster cut and higher spindle, at the job level.

```yaml
job:
  name: "Custom Speeds"
  tool_options:
    cutting_velocity: 1.5
    spindle_speed: 15000
  content:
    - text: "FAST CUT"
```

## Pitfalls

- `tool_options` is the one intentional exception to strict mode: its keys are engraver option names, not schema fields. A key the shop `job-config.json` does not define is SILENTLY IGNORED (no header, no error), so spell options exactly as the config defines them.
- Each option carries DUAL defaults (text vs borders_holes) from `job-config.json`; setting one key in the spec applies to both layers.
- Out-of-range values are clamped to the configured range with a WARNING — the job still engraves, at the clamped setting.
- The values become HPGL header commands prepended to every generated PLT file, so they affect the whole file, not one label.

## Read next

- `references/semantics.md` — the full semantics for this topic: mechanisms, thresholds, tier interactions and worked examples the tables above cannot express. Read it before authoring anything non-trivial in this area.
- `references/snippets.yaml` — more YAML fragments for this topic.
- [`../engraving-job-complete-reference/references/JOB_SPEC.md`](../engraving-job-complete-reference/references/JOB_SPEC.md) — exhaustive field/enum/default reference for the whole spec.
- [`../engraving-job-complete-reference/references/JOB_CONFIG.md`](../engraving-job-complete-reference/references/JOB_CONFIG.md) — exhaustive reference for the `job-config.json` shop-default fields.
- [`../engraving-job-complete-reference/references/job_spec.schema.json`](../engraving-job-complete-reference/references/job_spec.schema.json) — machine-readable schema for structural validation.
- Related skills: [cutters](../cutters/SKILL.md); [cascade-and-config](../cascade-and-config/SKILL.md); [running-and-troubleshooting](../running-and-troubleshooting/SKILL.md).
