# `scripts/probes/` — measurement probes

Probe scripts that **back a published number**. If a measurement in
[`docs/probes/`](../../docs/probes) cites it, the script lives here, tracked, so
the claim stays reproducible from a fresh clone (that is the explicit promise at
the top of [`packing-rotation-arms.md`](../../docs/probes/packing-rotation-arms.md)).

Disposable scratch goes in the gitignored [`.probe/`](../../.probe) at the repo
root instead — throwaway scripts, sweep logs, `uv` caches, anything safe to
`rm -rf`. `.probe/` is hidden because "wipe me anytime" is the signal to send;
this directory is visible because "reproduce me" is.

## Which directory does a probe belong in?

| Situation | Home |
| --- | --- |
| A number in `docs/probes/` (or a plan doc) cites this script | `scripts/probes/`, committed |
| The script will be rewritten once the question is answered | `.probe/` |
| Raw output that gets cited as evidence | `docs/probes/results/`, committed |
| Raw output nobody cites | `.probe/` |

When a probe graduates (its measurement lands in `docs/probes/`), commit the
script and copy the log it produced into `docs/probes/results/`. When a
methodology fix invalidates a number, fix the script in the same commit as the
doc — precedent: `458d6cf`.

## Conventions

- **Bootstrap:** `REPO = Path(__file__).resolve().parents[2]`, then insert
  `REPO` (and `REPO / "scripts"` when reusing `packing_benchmark.py`) on
  `sys.path` before importing `plt_optimizer`. That is why the probes can be run
  from any cwd and why they are not a package (no `__init__.py`).
- **Sharing between probes:** `sys.path.insert(0, str(REPO / "scripts/probes"))`
  — see `yield_sweep.py` and `planA_plots.py`.
- **Output defaults point at `.probe/`**, never the repo tree, and never
  `/tmp` (off-repo, and not a real path on the Windows plotter box). A
  disposable run leaves no git dirt; the copy worth keeping is `cp`-ed into
  `docs/probes/results/`.
- **Cite the evidence path in the docstring** of summarising scripts, the way
  `tail_pairs_summary.py` points at `docs/probes/results/tail_pairs_corpus.json`.
- **Python 3.8 syntax** (`target-version = "py38"`): probes import the same
  pipeline the Windows 7 watcher runs, so keep the syntax it can parse.

## Lint status

Tracked, but excluded from `ruff check`/`ruff format` by
[`pyproject.toml`](../../pyproject.toml) (`[tool.ruff].extend-exclude`): a probe
exists to be rewritten, and formatting it only adds diff noise. `mypy` is scoped
to `plt_optimizer/`, so probes are never type-checked. That exclusion is about
formatting churn only — it is **not** a statement that this directory is
gitignored.

Nothing here ships: probes import the pipeline, they are never imported by it.
