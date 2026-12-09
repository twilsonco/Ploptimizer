"""Plot the seer's two candidate shapes side by side, with their rank keys.

TASK AS OF THIS FILE: the shop and the agent keep saying "plan A" for a tail-plate
shape discussed in prose, so this renders it. Panel 1 is the production plan;
panel 2 is the same job with the tail plate's labels packed into the TRANSPOSED
tail region (16 wide x 12 tall instead of 12 wide x 16 tall). Both panels use the
same two 24x16 plates, so ``material`` is identical; both tail packings cover the
same 192 sq_in, so ``ink_bbox`` ties. The only difference is which axis the tail
plate's ink runs along.

Usage: .venv/bin/python scripts/probes/planA_plots.py [--out DIR]

Default --out is the gitignored .probe/planA_plots/ at the repo root; copy the
png to docs/probes/results/ when the plot becomes cited evidence.
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts/probes"))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import packing_benchmark as bench  # noqa: E402
from tail_sweep2 import entries, envelope, pack, plan_totals, pool  # noqa: E402
from plt_optimizer.generate.packing import layout as L  # noqa: E402


def tail_variants(spec: Dict[str, Any], tail: Any) -> Dict[str, List[Any]]:
    """Repack the tail plate's labels into upright, transposed and free bins.

    Args:
        spec: Pool dict from ``tail_sweep2.pool``.
        tail: The production plan's least-filled plate.

    Returns:
        Variant name -> that plate's placements.
    """
    labels = [lb.source_label for lb in tail.labels if lb.source_label is not None]
    rects = entries(labels)
    pad = spec["label_spacing"]
    variants: Dict[str, List[Any]] = {}
    for name, bins, allow in (
        ("upright", [(tail.width, tail.height, "tail")], False),
        ("transposed", [(tail.height, tail.width, "tail")], False),
        ("free", [(tail.width, tail.height, "tail")], True),
    ):
        packer = L._pack_best(
            list(rects),
            bins,
            allow_rotation=allow,
            layout=spec["layout"].value,
            policy=dataclasses.replace(spec["policy"], rotation_arms=0),
            label_spacing=pad,
        )
        plates = L._extract_packed_plates(packer, transpose=spec["layout"].value == "columns")
        variants[name] = plates
    return variants


def draw(ax: plt.Axes, plates: Sequence[Any], title: str) -> None:
    """Draw plates and their label placements on ``ax``.

    Args:
        ax: Matplotlib axes.
        plates: Plates to draw, laid out left to right.
        title: Panel title.
    """
    offset = 0.0
    ink = 0.0
    for plate in plates:
        if not plate.labels:
            continue
        ax.add_patch(plt.Rectangle((offset, 0), plate.width, plate.height, fill=False, lw=1.6, ec="#333"))
        right, top, area = envelope(plate)
        ink += area
        for lb in plate.labels:
            ax.add_patch(
                plt.Rectangle(
                    (offset + lb.x, lb.y),
                    lb.width,
                    lb.height,
                    facecolor="#cfe3f7" if not lb.rotated else "#f7dccf",
                    edgecolor="#2b6cb0" if not lb.rotated else "#c05621",
                    lw=0.8,
                )
            )
        ax.plot(
            [offset, offset + right],
            [top + 0.35] * 2,
            color="#c05621",
            lw=1.2,
            ls="--",
        )
        ax.text(
            offset + right / 2.0,
            top + 0.7,
            f"used {right:.0f} x {top:.0f}  ink {area:.0f}",
            ha="center",
            fontsize=9,
        )
        offset += plate.width + 1.5
    ax.set_title(title, fontsize=11)
    ax.set_xlim(-1, offset)
    ax.set_ylim(-1, 18.5)
    ax.set_aspect("equal")
    ax.axis("off")
    ax.text(0, -0.6, f"total ink {ink:.0f} sq in", fontsize=10)


def main() -> None:
    """Render the comparison plot."""
    bench.quiet_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", default="examples/job_specs/2026-10-29 seer 1811.yaml")
    parser.add_argument("--out", default=str(REPO / ".probe" / "planA_plots"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    spec = pool(REPO / args.spec)
    base_policy = dataclasses.replace(spec["policy"], rotation_arms=0)
    production = pack(spec, base_policy)
    used = [p for p in production if p.labels]
    tail = min(used, key=lambda p: envelope(p)[2])
    head = [p for p in used if p is not tail]
    variants = tail_variants(spec, tail)

    panels: List[Tuple[str, List[Any]]] = [("production plan (tail upright: 12 wide x 16 tall)", list(production))]
    for name in ("transposed", "free"):
        plates = variants[name]
        if not plates or not plates[0].labels:
            print(f"{name}: no full fit")
            continue
        keys = [p for p in plates if p.labels]
        ink, rot, _ = plan_totals(keys)
        panels.append((f"tail '{name}': {ink:.0f} sq in ink, {rot} rotated", head + keys))

    fig, axes = plt.subplots(1, len(panels), figsize=(7.0 * len(panels), 8.2))
    axes = list(axes) if len(panels) > 1 else [axes]
    for ax, (title, plates) in zip(axes, panels):
        draw(ax, plates, title)
        metrics = L._plan_metrics_from_plates(plates, fill_is_height=spec["layout"].value == "columns")
        plate_area = metrics.sheet_area / max(1, len(metrics.fill_ratios))
        for row, term in enumerate(
            (L.PackingTerm.PLATE_FILL, L.PackingTerm.COVERAGE, L.PackingTerm.FILL_AXIS, L.PackingTerm.CROSS_AXIS, L.PackingTerm.INK_BBOX)
        ):
            ax.text(
                0,
                -2.0 - 0.9 * row,
                f"{term.value:11s} {L._term_reading(term, metrics, plate_area)[0]:+.4f}",
                fontsize=9,
                family="monospace",
            )
    fig.suptitle(f"{Path(args.spec).name}: same plates, same ink, different shape", fontsize=13)
    fig.tight_layout()
    target = out / "planA_comparison.png"
    fig.savefig(target, dpi=130, bbox_inches="tight")
    print(f"wrote {target}")
    for title, plates in panels:
        metrics = L._plan_metrics_from_plates(plates, fill_is_height=spec["layout"].value == "columns")
        print(
            f"{title[:34]:34s} bbox {metrics.bbox_area:7.1f} rot {metrics.rotations:3d} "
            f"fill_ratios {tuple(round(v, 3) for v in metrics.fill_ratios)} "
            f"fill_axis {metrics.fill_axis:.3f} cross {metrics.cross_axis:.3f}"
        )


if __name__ == "__main__":
    main()
