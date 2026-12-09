"""Full arm-ladder sweep on the seer job, shop config as it stands.

Only `rotation_arms` is overridden, so every row is the user's current policy.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO)); sys.path.insert(0, str(REPO / "scripts"))

import packing_benchmark as bench  # noqa: E402

SPEC = REPO / "examples/job_specs/2026-10-29 seer 1811.yaml"
CONFIG = REPO / "job-config.json"
TOOLS = REPO / "tools.json"
LADDER = (0, 1, 2, 3, 4, 5, 8, 13, 21, 34)

for arms in LADDER:
    bench.quiet_logging()
    prepared = bench.prepare(SPEC, (f"job.rotation_arms={arms}",), config_path=CONFIG, tools_path=TOOLS)
    plates = bench.pack(prepared, None, config_path=CONFIG, tools_path=TOOLS)
    cells = []
    rot_total = 0
    bbox_total = 0.0
    for plate in plates:
        if not plate.labels:
            continue
        right = max(item.x + item.width for item in plate.labels)
        top = max(item.y + item.height for item in plate.labels)
        rot = sum(1 for item in plate.labels if item.rotated)
        rot_total += rot
        bbox_total += right * top
        cells.append(f"{len(plate.labels)}lb {right:.0f}x{top:.0f} r{rot}")
    print(f"arms {arms:2d}: rotations={rot_total:3d} bbox={bbox_total:6.0f}  |  " + "  |  ".join(cells), flush=True)
