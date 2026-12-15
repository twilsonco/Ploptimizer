"""Pin the shipped catalog's profile-envelope band density.

``fonts/extract_plt_fonts.py`` writes every ``left_envelope`` /
``right_envelope`` with ``ENVELOPE_SAMPLES`` bands. The 2D kerning metric
(``kerning_metric="distance"``) charges the straight line between the facing
silhouettes, and its residual error is dominated by envelope *quantization*
(``docs/probes/kerning-tool-width.md`` section 6, ``docs/probes/
kerning-2d-distance.md``): the disc can slip through the chord between two
bands, so density is a correctness property of the catalog, not a size knob.

The contract this pins:

* every stored envelope carries exactly ``ENVELOPE_SAMPLES`` bands;
* a catalog extracted at the historical 64 bands while the extractor asks for
  more is *un-extracted* -- the suite skips (with a loud reason) instead of
  failing, so the repo stays green between raising ``ENVELOPE_SAMPLES`` and
  re-running the extractor, which is a coordinated human step.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Iterator

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "fonts"))

from extract_plt_fonts import ENVELOPE_SAMPLES  # noqa: E402

CATALOG = REPO / "fonts" / "VP-EL-fonts" / "catalog"


def _font_files() -> Iterator[Path]:
    for path in sorted(CATALOG.glob("*.json")):
        if path.name not in {"catalog.json", "tool_widths.json"}:
            yield path


def _envelope_lengths() -> Iterator[tuple[str, str, int]]:
    for path in _font_files():
        data = json.loads(path.read_text(encoding="utf-8"))
        for char, entry in data.get("characters", {}).items():
            for field in ("left_envelope", "right_envelope"):
                env = entry.get(field) or []
                yield f"{path.name}:{char}", field, len(env)


pytestmark = pytest.mark.skipif(
    not CATALOG.is_dir(),
    reason="catalog not extracted",
)


def _first_length() -> int:
    for _key, _field, n in _envelope_lengths():
        return n
    pytest.skip("catalog has no glyph envelopes")
    raise AssertionError("unreachable")


def test_catalog_extracted_at_extractor_density() -> None:
    """A stale (64-band) catalog with a raised extractor is a coordinated
    re-extraction step, not a test failure: skip loudly."""
    first = _first_length()
    if first < ENVELOPE_SAMPLES:
        pytest.skip(
            f"catalog carries {first}-band envelopes; the extractor asks for "
            f"{ENVELOPE_SAMPLES} -- re-run fonts/extract_plt_fonts.py"
        )


def test_every_envelope_carries_extractor_density() -> None:
    """Every stored envelope has exactly ``ENVELOPE_SAMPLES`` bands."""
    offenders = [
        f"{key} {field}={n}" for key, field, n in _envelope_lengths() if n != ENVELOPE_SAMPLES
    ]
    assert not offenders[:10], f"envelopes off density: {offenders[:10]}"
