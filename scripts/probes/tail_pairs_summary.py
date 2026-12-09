"""Summarise the corpus-wide tail-plate sweep (subsets of size <= 2).

Reads the JSON written by `scripts/probes/tail_sweep2.py` (copied to
`docs/probes/results/tail_pairs_corpus.json`) and answers, per ranking policy:
how many specs the tail search improves, on which term, and by how much. All
deltas are TAIL-PLATE numbers - `row["ref"]` is the incumbent tail and
`row[policy]["best_bbox"]` is the policy-preferred winner's tail, so the job
total in `row["ink"]` is deliberately unused for deltas.

"Accepts" counts candidates whose rank key beats the incumbent's under that
policy; the winner is that policy's own preference (minimum rank key), so it can
carry more ink and fewer rotations - ink_bbox sits sixth in the shop priority.

Usage: .venv/bin/python scripts/probes/tail_pairs_summary.py [json]
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Tuple

TREATMENTS = ("shipped", "rot_exact", "ink_exact")


def _tail_delta(row: Dict[str, Any], label: str) -> float:
    """Return the tail-plate ink the policy saved (positive = less ink).

    Args:
        row: One swept spec record.
        label: Treatment name.

    Returns:
        Incumbent tail ink minus the winner's tail ink; 0.0 when the treatment
        accepted nothing.
    """
    reference = row.get("ref") or {"bbox": 0.0}
    treat = row.get(label) or {}
    best = treat.get("best_bbox")
    if best is None or not treat.get("accepts"):
        return 0.0
    return float(reference["bbox"]) - float(best)


def _rot_delta(row: Dict[str, Any], label: str) -> int:
    """Return the tail-plate rotations the policy saved (positive = fewer).

    Args:
        row: One swept spec record.
        label: Treatment name.

    Returns:
        Incumbent rotation count minus the winner's; 0 when nothing was accepted.
    """
    reference = row.get("ref") or {"rot": 0}
    treat = row.get(label) or {}
    best = treat.get("best_rot")
    if best is None or not treat.get("accepts"):
        return 0
    return int(reference["rot"]) - int(best)


def main() -> None:
    """Print the corpus roll-up."""
    source = sys.argv[1] if len(sys.argv) > 1 else "docs/probes/results/tail_pairs_corpus.json"
    rows: List[Dict[str, Any]] = json.loads(open(source).read())
    packed = [r for r in rows if "shipped" in r]
    print(f"{len(rows)} inputs: {len(packed)} swept, {len(rows) - len(packed)} skipped/failed\n")

    header = (
        f"{'policy':10s} {'specs w/ wins':>13s} {'ink wins':>9s} {'ink saved':>10s}"
        f" {'ink cost':>9s} {'rot wins':>9s} {'rot saved':>10s}"
    )
    print(header)
    print("-" * len(header))
    for label in TREATMENTS:
        improved = ink_wins = rot_wins = 0
        ink_saved = ink_cost = 0.0
        rot_saved = 0
        for row in packed:
            if not (row.get(label) or {}).get("accepts"):
                continue
            improved += 1
            delta = _tail_delta(row, label)
            if delta > 0.5:
                ink_wins += 1
                ink_saved += delta
            elif delta < -0.5:
                ink_cost += -delta
            rotations = _rot_delta(row, label)
            if rotations > 0:
                rot_wins += 1
                rot_saved += rotations
        print(
            f"{label:10s} {improved:13d} {ink_wins:9d} {ink_saved:10.0f} {ink_cost:9.0f}"
            f" {rot_wins:9d} {rot_saved:10d}"
        )

    for label in TREATMENTS:
        ranked: List[Tuple[float, Dict[str, Any]]] = sorted(
            ((_tail_delta(row, label), row) for row in packed),
            key=lambda pair: pair[0],
            reverse=True,
        )[:8]
        print(f"\nlargest tail-ink improvements under {label}:")
        for delta, row in ranked:
            treat = row.get(label) or {}
            if delta <= 0.5:
                break
            reference = row.get("ref") or {"bbox": 0.0, "rot": 0, "cross": 0.0}
            print(
                f"  {delta:+8.1f} ink  {row['name'][:42]:42s} tail {row['tail']:>14s}"
                f" {reference['bbox']:6.1f} -> {treat.get('best_bbox'):6.1f}"
                f"  rot {reference['rot']}->{treat.get('best_rot')}"
                f"  cross {reference['cross']:.3f}->{treat.get('best_cross')}"
            )

    print(
        "\nink cost is not a bug: with ink_bbox sixth in the shop priority, the"
        " ranker prefers a tail that fills the fill axis and keeps the cross axis"
        " narrow, and will trade ink for that shape."
    )


if __name__ == "__main__":
    main()
