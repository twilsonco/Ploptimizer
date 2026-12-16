---
name: cascade-and-config
description: 'How null inherits, shop defaults inject, and config gates bite. Use when: a value is not taking effect; deciding which tier to set a field on; `JobConfigError` about a required field; reading the cascade precedence table. Keywords: cascade, inherit, default, job-config, tools.json, fallback, precedence, proof plot, proof padding, border outline, hole outline, bevel reveal, outline color.'
version: 1.0.0
metadata:
  hermes:
    category: engraving-jobs
    tags: [plt, engraving, toolpath, generate]
---

# Cascade Rules, job-config.json and tools.json

## When to use

- a value is not taking effect
- deciding which tier to set a field on
- `JobConfigError` about a required field
- reading the cascade precedence table

## Fields

| Field | Type | Default | Constraints | Tiers | Description |
|---|---|---|---|---|---|
| `proof_plot_padding` | ? \| null | null (unset) | — | job | Empty inches between the ink and the edge of every proof plot (the per-cutter and per-plate PDFs and the collage panel), PER SIDE; 0.0 frames the ink exactly. Unset uses `job-config.json` `defaults.proof_plot_padding`. |
| `borders_holes_outline_color` | str \| null | null (unset) | — | job | Proof-preview outline colour drawn around label borders and drill holes. Accepts any matplotlib/CSS colour string (e.g. `"black"`, `"#333333"`, `"red"`), or the special value `"text"` to inherit the material's text/core-layer colour (e.g. black for orange/black `ok` stock), matching the bevel reveal a cutter creates when it cuts through two-colour stock. When `"text"` is active but the material encodes only one colour, the automatic contrast rule is used as a fallback (black outline on white stock, white on every other background). Unset defers to `job-config.json` `defaults.borders_holes_outline_color`. |

## Required-when-unconfigured (job-config gate)

With a `--job-config` in play, these must come from the config **or** the spec, else parsing aborts with `JobConfigError`:

- `hole_margin`
- `hole_text_collision_distance`
- `max_h_compress`
- `min_hole_margin`
- `plate_width` / `plate_height` (only when the job declares no plates)

## Example

Job sets defaults, label overrides, line overrides again.

```yaml
job:
  name: "Cascade demo"
  text_height: 0.5
  labels:
    - id: big
      text_height: 0.8
      content:
        - text: "inherits 0.8 from label"
        - text: "overrides to 0.4"
          text_height: 0.4
```

## Pitfalls

- `null`/omitted always means inherit; an explicit value (including 0.0) always wins at its level — set null to inherit, never delete-and-hope.
- `job-config.json` sits below the YAML but above the code fallbacks: shop defaults are injected at the job layer, so any label can still override them.
- With a job-config in play, the required-when-unconfigured fields must come from config OR spec; missing everywhere aborts with `JobConfigError`.
- A spec-declared `margin` (job level, or on any label) suppresses the config's `h_margin`/`v_margin` injection — the cascade checks the axis keys before `margin`.
- `tools.json` supplies the cutter inventory the ladder snaps to; without it the ideal cutters are used and the physical tooling may not match.

## Read next

- `references/semantics.md` — the full semantics for this topic: mechanisms, thresholds, tier interactions and worked examples the tables above cannot express. Read it before authoring anything non-trivial in this area.
- `references/snippets.yaml` — more YAML fragments for this topic.
- `references/fallback-defaults.md` — The complete resolved-fallback-constants table (every `DEFAULT_*`, scraped live from source).
- [`../engraving-job-complete-reference/references/JOB_SPEC.md`](../engraving-job-complete-reference/references/JOB_SPEC.md) — exhaustive field/enum/default reference for the whole spec.
- [`../engraving-job-complete-reference/references/JOB_CONFIG.md`](../engraving-job-complete-reference/references/JOB_CONFIG.md) — exhaustive reference for the `job-config.json` shop-default fields.
- [`../engraving-job-complete-reference/references/job_spec.schema.json`](../engraving-job-complete-reference/references/job_spec.schema.json) — machine-readable schema for structural validation.
- Related skills: [job-forms](../job-forms/SKILL.md); [cutters](../cutters/SKILL.md); [label-geometry](../label-geometry/SKILL.md); [running-and-troubleshooting](../running-and-troubleshooting/SKILL.md).
