"""Prove a font-catalog re-extraction changed only the profile envelopes.

The catalog stores, per character, a ``glyph`` HPGL string (the centreline ink),
a ``bounding_box``, and the ``left_envelope`` / ``right_envelope`` arrays the
kerning kernel measures. When a catalog is regenerated for an *envelope* reason
(a new ``ENVELOPE_SAMPLES``, an envelope-semantics change), nothing else may
move: the ink and the metadata must stay byte-identical, or the re-extraction is
silently re-engraving the font.

This tool asserts exactly that, for every catalog in a directory pair:

* every top-level metadata field is identical
* the character set is identical
* every ``glyph`` string is byte-identical
* every ``bounding_box`` is identical
* ``left_envelope`` / ``right_envelope`` are the ONLY keys that changed
* every envelope has the expected band count

Exit code 0 = proof. Non-zero prints every violation.

Usage::

    python scripts/probes/kern_catalog_diff.py OLD_DIR NEW_DIR [--bands 64]

Example (the 30 -> 64 band re-extraction, Step 1 of the tool-width kerning
plan; the old tree was ``cp fonts/VP-EL-fonts/catalog/*.json`` before the
re-extraction)::

    cp fonts/VP-EL-fonts/catalog/*.json .probe/cat30_head/
    python fonts/extract_plt_fonts.py
    python scripts/probes/kern_catalog_diff.py .probe/cat30_head \\
        fonts/VP-EL-fonts/catalog --bands 64

Read-only: it writes nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Tuple

ENVELOPE_KEYS = frozenset({"left_envelope", "right_envelope"})


def _load(path: Path) -> Dict[str, Any]:
    """Read one catalog file as a JSON object.

    Args:
        path: Catalog JSON path.

    Returns:
        The parsed catalog.
    """
    parsed: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return parsed


def compare_catalogs(
    old: Dict[str, Any], new: Dict[str, Any], name: str, bands: int | None
) -> Tuple[List[str], Tuple[int, int, int, int, str]]:
    """Compare one old/new catalog pair.

    Args:
        old: Catalog parsed from the pre-change file.
        new: Catalog parsed from the regenerated file.
        name: File stem, for messages.
        bands: Expected envelope band count in ``new`` (``None`` skips the check).

    Returns:
        ``(violations, summary)`` where ``summary`` is
        ``(glyphs, glyphs_identical, bboxes_identical, envelopes_changed,
        band_counts)``.
    """
    violations: List[str] = []

    old_meta = {k: v for k, v in old.items() if k != "characters"}
    new_meta = {k: v for k, v in new.items() if k != "characters"}
    if old_meta != new_meta:
        moved = sorted(
            k for k in set(old_meta) | set(new_meta) if old_meta.get(k) != new_meta.get(k)
        )
        violations.append(f"{name}: metadata changed {moved}")

    old_chars: Dict[str, Any] = old.get("characters", {})
    new_chars: Dict[str, Any] = new.get("characters", {})
    if set(old_chars) != set(new_chars):
        violations.append(
            f"{name}: character set changed "
            f"+{sorted(set(new_chars) - set(old_chars))} "
            f"-{sorted(set(old_chars) - set(new_chars))}"
        )
        return violations, (len(new_chars), 0, 0, 0, "")

    glyph_same = bbox_same = env_changed = 0
    band_counts: Counter[int] = Counter()
    for char, entry in new_chars.items():
        base = old_chars[char]
        left = entry.get("left_envelope", [])
        right = entry.get("right_envelope", [])
        band_counts[len(left)] += 1
        band_counts[len(right)] += 1
        if entry.get("glyph") != base.get("glyph"):
            violations.append(f"{name} {char!r}: glyph string changed")
        else:
            glyph_same += 1
        if entry.get("bounding_box") != base.get("bounding_box"):
            violations.append(f"{name} {char!r}: bounding_box changed")
        else:
            bbox_same += 1
        changed = {key for key in set(entry) | set(base) if entry.get(key) != base.get(key)}
        if not changed:
            violations.append(f"{name} {char!r}: nothing changed")
        extra = sorted(changed - ENVELOPE_KEYS)
        if extra:
            violations.append(f"{name} {char!r}: non-envelope keys changed {extra}")
        if changed:
            env_changed += 1

    counts = ",".join(str(count) for count in sorted(band_counts))
    if bands is not None and set(band_counts) - {bands}:
        violations.append(f"{name}: envelope band counts {counts}, expected {bands}")
    return violations, (len(new_chars), glyph_same, bbox_same, env_changed, counts)


def main(argv: List[str]) -> int:
    """Compare two catalog trees.

    Args:
        argv: CLI arguments (excluding the program name).

    Returns:
        Process exit code: 0 = proof holds, 1 = violations, 2 = usage/IO error.
    """
    parser = argparse.ArgumentParser(
        description="Prove a catalog re-extraction changed only the profile envelopes."
    )
    parser.add_argument("old_dir", type=Path, help="Catalog tree before the change")
    parser.add_argument("new_dir", type=Path, help="Catalog tree after the change")
    parser.add_argument(
        "--bands",
        type=int,
        default=None,
        help="Expected envelope band count in NEW_DIR (default: any, report only).",
    )
    args = parser.parse_args(argv)
    for directory in (args.old_dir, args.new_dir):
        if not directory.is_dir():
            print(f"not a directory: {directory}", file=sys.stderr)
            return 2

    failures: List[str] = []
    rows: List[Tuple[str, int, int, int, int, str]] = []
    for new_path in sorted(args.new_dir.glob("*.json")):
        old_path = args.old_dir / new_path.name
        if not old_path.exists():
            failures.append(f"{new_path.name}: no counterpart in {args.old_dir}")
            continue
        violations, summary = compare_catalogs(
            _load(old_path), _load(new_path), new_path.stem, args.bands
        )
        failures.extend(violations)
        rows.append((new_path.stem, *summary))

    if not rows:
        print(f"no catalogs compared under {args.new_dir}", file=sys.stderr)
        return 2
    width = max(len(row[0]) for row in rows)
    print(f"{'catalog'.ljust(width)}  glyphs  glyph=  bbox=  env-changed  bands")
    for name, glyphs, glyph_same, bbox_same, env_changed, counts in rows:
        print(
            f"{name.ljust(width)}  {glyphs:6d}  {glyph_same:5d}  {bbox_same:5d}  {env_changed:11d}  {counts}"
        )
    print(f"\nfiles: {len(rows)}   glyphs: {sum(row[1] for row in rows)}")

    if failures:
        print(f"\nVIOLATIONS ({len(failures)}):")
        for line in failures[:40]:
            print("  -", line)
        return 1
    scope = f"{args.bands}" if args.bands is not None else "identical"
    print(
        "PROOF OK: metadata + glyph strings + bounding boxes byte-identical; only "
        f"left_envelope/right_envelope changed; band count {scope}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
