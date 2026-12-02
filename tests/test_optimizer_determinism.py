"""Determinism of the stochastic TSP strategies (identical input -> identical tour).

Why this module exists
----------------------
Determinism is a product requirement (root ``AGENTS.md`` section 4: identical
input must engrave identical output), and the plotter shop hot-processes files
unattended: re-running yesterday's job must engrave yesterday's toolpath.

Measured before the fix (2026-12-02, one process, one fixed 12-block layer):
``SimulatedAnnealingStrategy`` returned distances 29.916532 / 30.304257 /
31.496203 / 30.823359 / 29.916532 / 29.938195 on six calls and
``GeneticAlgorithmStrategy`` 29.40688 / 30.113986 / 32.773166 on three, because
both drew from the **global, unseeded** ``random`` module. The whole ensemble's
winner then flipped between runs (``logs_generate/generate.log`` showed
``Genetic Algorithm`` / ``Simulated Annealing`` / ``Insertion Heuristic`` winners
rotating for the same spec), which reorders the strokes of the emitted PLT. The
fix seeds a per-strategy ``random.Random`` from the work itself
(:func:`stable_strategy_seed`), reseeded at every ``optimize()`` entry.

Scope note: the deterministic strategies (NearestNeighbor + 2-Opt, Insertion
Heuristic, Christofides) were already reproducible, and ensemble winner
selection is a total order (``optimizer._benchmark_sort_key``), so neither is
re-pinned here beyond the ensemble-level check below. The end-to-end artifact
pin is ``tests/test_generate_determinism.py``.
"""

from __future__ import annotations

import os
import random as pyrandom
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Sequence, Tuple

import pytest

from plt_optimizer.core import optimizer as optimizer_module
from plt_optimizer.core.chunker import MacroBlock
from plt_optimizer.core.models import Coordinate, StrokePath, StrokeSegment
from plt_optimizer.core.optimizer import (
    GeneticAlgorithmStrategy,
    OptimizationResult,
    ParallelEnsembleStrategy,
    SimulatedAnnealingStrategy,
    stable_strategy_seed,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _block(block_id: int, start: Tuple[float, float], end: Tuple[float, float]) -> MacroBlock:
    """Build a single-segment MacroBlock from entrance/exit coordinates."""
    segment = StrokeSegment(
        start=Coordinate(x=start[0], y=start[1]),
        end=Coordinate(x=end[0], y=end[1]),
        is_cutting=True,
    )
    path = StrokePath(pen_up_position=None, segments=(segment,))
    return MacroBlock(
        block_id=block_id,
        paths=(path,),
        entrance=segment.start,
        exit=segment.end,
    )


def _blocks() -> List[MacroBlock]:
    """A 12-block layer scattered enough that SA/GA actually have to search.

    Coordinates are deliberately not grid-aligned: a symmetric layout hides
    order-sensitivity behind exact-distance ties, which the ensemble resolves by
    strategy name rather than by tour.
    """
    layout: Sequence[Tuple[Tuple[float, float], Tuple[float, float]]] = [
        ((0.0, 0.0), (1.75, 0.5)),
        ((9.25, 3.125), (11.0, 3.0)),
        ((2.5, 6.75), (4.25, 6.25)),
        ((7.5, 0.25), (8.75, 1.5)),
        ((0.5, 4.5), (1.25, 5.75)),
        ((10.5, 6.5), (11.5, 5.25)),
        ((5.5, 2.25), (6.25, 3.5)),
        ((3.75, 1.25), (5.0, 0.75)),
        ((8.25, 7.25), (9.5, 7.0)),
        ((1.5, 2.75), (2.75, 2.0)),
        ((6.75, 5.5), (7.25, 4.25)),
        ((11.25, 1.75), (11.75, 0.25)),
    ]
    return [_block(i, start, end) for i, (start, end) in enumerate(layout)]


def _fingerprint(result: OptimizationResult) -> Tuple[float, Tuple[Tuple[int, bool], ...]]:
    """Identity of a tour: its length and its exact (block, direction) order.

    Distance alone is not enough -- two different tours can tie -- so the block
    sequence and each block's reversal flag are compared too.
    """
    return (
        result.total_travel_distance,
        tuple((state.block_id, state.reversed) for state in result.traverse_order),
    )


def _capture_seeds(monkeypatch: pytest.MonkeyPatch) -> List[int]:
    """Record every seed passed to ``random.Random`` inside the optimizer module.

    The tour's distance is a weak probe of seeding: SA/GA finish with a 2-opt
    refinement that converges to the same optimum for every seed on a layer this
    small (measured: seeds 7/8/9 all give 23.840599 at 12 blocks, and 30 blocks
    give 47.829293 for all three), so a distance inequality would be testing the
    search, not the seed. Observing the constructed stream is exact.

    Args:
        monkeypatch: The pytest fixture for the current test.

    Returns:
        The list the test asserts on, in construction order. Building a strategy
        contributes the first entry (the base class's default ``Random(0)``);
        ``optimize()`` contributes the next one (the reseed under test).
    """
    seeds: List[int] = []

    class _SpyRandom(pyrandom.Random):
        def __init__(self, seed: Any = None) -> None:
            super().__init__(seed)
            if isinstance(seed, int):
                seeds.append(seed)

    monkeypatch.setattr(optimizer_module, "random", SimpleNamespace(Random=_SpyRandom))
    return seeds


class TestStochasticStrategiesAreReproducible:
    """The bug: repeated calls on one fixed layer produced different tours."""

    def test_simulated_annealing_is_reproducible(self) -> None:
        """Three SA calls on identical input give an identical tour."""
        blocks = _blocks()
        fingerprints = [
            _fingerprint(SimulatedAnnealingStrategy(iterations_per_temp=200).optimize(blocks))
            for _ in range(3)
        ]
        assert fingerprints[0] == fingerprints[1] == fingerprints[2]

    def test_genetic_algorithm_is_reproducible(self) -> None:
        """Three GA calls on identical input give an identical tour."""
        blocks = _blocks()
        fingerprints = [
            _fingerprint(
                GeneticAlgorithmStrategy(population_size=12, generations=20).optimize(blocks)
            )
            for _ in range(3)
        ]
        assert fingerprints[0] == fingerprints[1] == fingerprints[2]

    def test_repeated_calls_on_one_instance_are_identical(self) -> None:
        """Re-seeding happens at every ``optimize()`` entry, not per instance.

        ``optimizer.run_strategy_benchmark`` keeps shared module-level strategy
        instances, and the watch daemon runs one process across many jobs, so a
        second call on a *reused* instance must not continue the previous call's
        random stream.
        """
        blocks = _blocks()
        sa = SimulatedAnnealingStrategy(iterations_per_temp=200)
        assert _fingerprint(sa.optimize(blocks)) == _fingerprint(sa.optimize(blocks))

        ga = GeneticAlgorithmStrategy(population_size=12, generations=20)
        assert _fingerprint(ga.optimize(blocks)) == _fingerprint(ga.optimize(blocks))

    def test_explicit_seed_is_the_stream_seed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The ``seed`` constructor knob really is the seed of the run's stream.

        Entry 0 is the base class's default stream, built in ``__init__``; entry 1
        is the per-call reseed, which is what the knob must control.
        """
        seeds = _capture_seeds(monkeypatch)
        SimulatedAnnealingStrategy(iterations_per_temp=1, seed=7).optimize(_blocks())
        assert seeds == [0, 7]

    def test_derived_seed_is_used_when_no_seed_is_given(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The default path seeds from the layer, name, and both terminals."""
        blocks = _blocks()
        seeds = _capture_seeds(monkeypatch)
        SimulatedAnnealingStrategy(iterations_per_temp=1).optimize(blocks, (1.5, 2.5), (9.0, 0.5))
        assert seeds == [
            0,
            stable_strategy_seed("Simulated Annealing", blocks, (1.5, 2.5), (9.0, 0.5)),
        ]

    def test_genetic_algorithm_uses_the_derived_seed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GA reseeds the same way: the two strategies share the contract."""
        blocks = _blocks()
        seeds = _capture_seeds(monkeypatch)
        GeneticAlgorithmStrategy(population_size=3, generations=1).optimize(blocks)
        assert seeds == [0, stable_strategy_seed("Genetic Algorithm", blocks, None, None)]

    def test_ensemble_is_reproducible_in_process(self) -> None:
        """The ensemble (the path generate/watch/optimize all use) is stable.

        12 blocks is under ``ENSEMBLE_SEQUENTIAL_BLOCK_THRESHOLD`` so the jobs run
        in-process; ``tests/test_generate_determinism.py`` covers the spawn path
        end to end.
        """
        blocks = _blocks()
        baseline = sum(b.exit.x - b.entrance.x for b in blocks)
        results = [
            ParallelEnsembleStrategy(baseline_distance=baseline).optimize(blocks, (0.0, 0.0))
            for _ in range(2)
        ]
        assert results[0].winner_name == results[1].winner_name
        assert results[0].total_travel_distance == results[1].total_travel_distance, (
            "the winning tour changed between identical runs"
        )
        assert tuple(s.block_id for s in results[0].traverse_order) == tuple(
            s.block_id for s in results[1].traverse_order
        )


# Run in a fresh interpreter with a chosen PYTHONHASHSEED. ``hash()`` over str is
# salted per process, so a seed derived that way would change run to run; the
# seed must be a pure function of the geometry, machine- and process-independent.
_SEED_SNIPPET = """
import sys

sys.path.insert(0, sys.argv[1])
from plt_optimizer.core.chunker import MacroBlock
from plt_optimizer.core.models import Coordinate, StrokePath, StrokeSegment
from plt_optimizer.core.optimizer import stable_strategy_seed

blocks = []
for i in range(6):
    segment = StrokeSegment(
        start=Coordinate(x=float(i), y=float(i * 2)),
        end=Coordinate(x=float(i) + 1.5, y=float(i) - 0.5),
        is_cutting=True,
    )
    blocks.append(
        MacroBlock(
            block_id=i,
            paths=(StrokePath(pen_up_position=None, segments=(segment,)),),
            entrance=segment.start,
            exit=segment.end,
        )
    )

if sys.argv[2] == "perturb":
    old = blocks[3]
    blocks[3] = MacroBlock(
        block_id=old.block_id,
        paths=old.paths,
        entrance=old.entrance,
        exit=Coordinate(x=old.exit.x + 0.125, y=old.exit.y),
    )

terminals = (None, None) if sys.argv[2] == "no_terminals" else ((0.0, 0.0), None)
print(stable_strategy_seed(sys.argv[3], blocks, terminals[0], terminals[1]))
"""


def _seed_in_subprocess(
    hash_seed: str, mode: str = "plain", name: str = "Simulated Annealing"
) -> int:
    """Return :func:`stable_strategy_seed` as computed in a fresh interpreter."""
    env = dict(os.environ, PYTHONHASHSEED=hash_seed)
    completed = subprocess.run(
        [sys.executable, "-c", _SEED_SNIPPET, str(REPO_ROOT), mode, name],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        check=True,
    )
    return int(completed.stdout.strip())


class TestSeedDerivation:
    """``stable_strategy_seed`` is a pure, process-independent function."""

    def test_seed_is_independent_of_python_hash_seed(self) -> None:
        """Every interpreter agrees on the seed for one layer.

        ``PYTHONHASHSEED=random`` is CPython's own salting mode, i.e. exactly the
        production condition (the shop never pins it), so it must agree with the
        pinned values.
        """
        seeds = [_seed_in_subprocess(seed) for seed in ("0", "1", "7", "random")]
        assert len(set(seeds)) == 1, f"seed varies with PYTHONHASHSEED: {seeds}"

    def test_seed_is_sensitive_to_geometry(self) -> None:
        """A 0.125in move of one block's exit changes the seed.

        Guards against a derivation that ignores the coordinates -- it would be
        "deterministic" while correlating every job's search trajectory.
        """
        plain = _seed_in_subprocess("0")
        perturbed = _seed_in_subprocess("0", mode="perturb")
        assert plain != perturbed

    def test_seed_distinguishes_terminals(self) -> None:
        """``None`` terminals and ``(0.0, 0.0)`` are not the same invocation."""
        explicit = _seed_in_subprocess("0")
        implicit = _seed_in_subprocess("0", mode="no_terminals")
        assert explicit != implicit

    def test_seed_distinguishes_strategies(self) -> None:
        """SA and GA on one layer get different streams, not correlated ones."""
        sa = _seed_in_subprocess("0", name="Simulated Annealing")
        ga = _seed_in_subprocess("0", name="Genetic Algorithm")
        assert sa != ga

    def test_seed_handles_degenerate_input(self) -> None:
        """Zero blocks and absent terminals must not raise (single-stroke layers)."""
        assert isinstance(stable_strategy_seed("Simulated Annealing", [], None, None), int)
        assert isinstance(stable_strategy_seed("Genetic Algorithm", _blocks()[:1], None, None), int)
