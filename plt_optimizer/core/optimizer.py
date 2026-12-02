"""Optimizer engine for routing MacroBlocks.

This module implements the Strategy Pattern to allow seamless switching between
different routing algorithms. The optimizer operates on MacroBlock objects,
determining both the optimal traversal sequence and whether each block should
be traversed forward or in reverse.

Determinism (root ``AGENTS.md`` section 4: identical input must engrave
identical output): the stochastic strategies (:class:`SimulatedAnnealingStrategy`,
:class:`GeneticAlgorithmStrategy`) draw from a per-instance
:class:`random.Random` that :meth:`optimize` reseeds from
:func:`stable_strategy_seed` -- a digest of the strategy name, the layer's block
geometry, and the run's terminals. They must never touch the ``random`` module
globals: an unseeded global stream made every call a new tour, which flipped the
ensemble winner and reordered the strokes of the emitted PLT run to run. Pinned
by ``tests/test_optimizer_determinism.py`` and
``tests/test_generate_determinism.py``.
"""

from __future__ import annotations

import hashlib
import math
import multiprocessing
import random
import sys
import time
from abc import ABC, abstractmethod
from concurrent.futures import (
    Future,
    ProcessPoolExecutor,
    as_completed,
)
from concurrent.futures import (
    TimeoutError as FuturesTimeoutError,
)
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from multiprocessing.context import BaseContext
from typing import Dict, List, Optional, Sequence, Set, Tuple, Type

from plt_optimizer.core.chunker import MacroBlock
from plt_optimizer.utils.logging import get_text_logger

# Maximum worker processes used when retrying the parallel ensemble after a
# broken process pool. The first attempt uses the caller-provided worker count
# (auto = one worker per strategy job); the retry caps the pool so a crash that
# was caused by resource pressure (many spawn workers booting at once inside a
# frozen executable) is less likely to recur.
ENSEMBLE_RETRY_MAX_WORKERS = 4

# Number of times the whole worker pool is re-run when it breaks mid-flight
# (worker processes dying abruptly, e.g. crashes or antivirus kills inside a
# PyInstaller frozen executable on Windows).
ENSEMBLE_POOL_BREAK_RETRIES = 1

# Layers with at most this many MacroBlocks run every strategy job IN-PROCESS
# instead of in a worker pool. The pool is a per-layer spawn: on Windows
# (spawn context) each worker re-imports the strategy module graph, so a small
# layer pays seconds of fixed spawn cost to run jobs that take milliseconds.
# Measured crossover (macOS, fork-cheap pool, 14 jobs): sequential wins up to
# ~48 blocks (0.17s vs 0.15s pool at 48; 0.24s vs 0.16s at 60), and the pool's
# spawn cost on Windows is seconds, so the crossover there is far higher - 48
# is a safe macOS-neutral, Windows-beneficial floor. Every strategy is
# polynomially bounded at this size (2-opt caps at n^2 iterations; SA runs 50
# moves per temperature; GA 20x30), so the sequential path's missing per-job
# kill timer costs nothing: no job can approach the 10s pool timeout at n<=48.
# The jobs, results, and canonical selection are identical on both paths; the
# threshold is a constructor knob (``0`` forces the pool, for tests that patch
# it). Large layers stay parallel: a 481-block layer is ~35s sequential vs
# ~10s pooled.
ENSEMBLE_SEQUENTIAL_BLOCK_THRESHOLD = 48

# One ensemble work item: a strategy to run plus the fixed start/end terminals
# for that run. ``(strategy_name, start_position, end_position)``.
_StrategyJob = Tuple[str, Tuple[float, float], Optional[Tuple[float, float]]]


def _first_min_insertion(row: List[Tuple[float, bool]]) -> Tuple[int, float, bool]:
    """Return the first-minimum entry of an insertion-cost row.

    Mirrors the selection rule of
    :meth:`InsertionHeuristicStrategy._find_best_insertion_position`: scan
    left to right and keep a candidate only on a strict improvement, so ties
    resolve to the **lowest** position index. Used by the incremental
    cheapest-insertion cache, whose winners must match the naive full scan
    bit-for-bit.

    Args:
        row: ``(cost, should_reverse)`` per tour position; must be non-empty.

    Returns:
        Tuple of ``(position, cost, should_reverse)`` for the first minimum.
    """
    best_pos = 0
    best_cost, best_reversed = row[0]
    for pos in range(1, len(row)):
        cost, should_reverse = row[pos]
        if cost < best_cost:
            best_pos = pos
            best_cost = cost
            best_reversed = should_reverse
    return (best_pos, best_cost, best_reversed)


def _is_pool_broken_error(error: BaseException) -> bool:
    """Return True when ``error`` indicates worker processes died abruptly.

    :class:`concurrent.futures.process.BrokenProcessPool` is raised by
    :class:`ProcessPoolExecutor` when a worker exits unexpectedly. The check
    also matches the exception's canonical message because the exception can
    be re-raised as a different class after crossing a process boundary
    (e.g. when a nested pool inside a worker breaks).

    Args:
        error: Exception raised while consuming a strategy job's future.

    Returns:
        True if the error signifies a broken process pool.
    """
    if isinstance(error, BrokenProcessPool):
        return True
    return "process pool was terminated abruptly" in str(error)


def stable_strategy_seed(
    strategy_name: str,
    blocks: Sequence[MacroBlock],
    initial_position: Optional[Tuple[float, float]] = None,
    end_point: Optional[Tuple[float, float]] = None,
) -> int:
    """Return the deterministic random seed for one stochastic strategy run.

    The seed is a pure function of the work: the strategy's name, the layer's
    block geometry (id, entrance, exit) in chronological order, and the run's
    start/end terminals. Two runs of the same layer therefore explore the same
    neighbourhoods and converge on the same tour, which is what makes the emitted
    toolpath byte-reproducible across processes, machines, and the ensemble's
    spawned workers (each worker recomputes the seed from the blocks it
    reconstructs, so it never depends on worker identity, count, or job order).

    Why a digest and not :func:`hash`: builtin string hashing is salted per
    process, so a ``hash``-derived seed would change run to run -- the very defect
    this function removes. ``repr`` of the coordinates is exact and round-trips,
    and ``blake2b`` (Python 3.6+, so Windows 7 / Python 3.8 safe) keeps the seed
    independent of the platform's float formatting.

    Args:
        strategy_name: The strategy's ``name``; keeps two strategies on one layer
            from sharing a search trajectory.
        blocks: The layer to optimize, in chronological order. May be empty.
        initial_position: Fixed start terminal, or ``None`` when the strategy
            derives its own candidates. ``None`` and ``(0.0, 0.0)`` differ.
        end_point: Fixed end terminal, or ``None``.

    Returns:
        A 64-bit non-negative integer suitable for :meth:`random.Random.seed`.
    """
    digest = hashlib.blake2b(digest_size=8)
    digest.update(strategy_name.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(f"{len(blocks)}\x00".encode("ascii"))
    for block in blocks:
        digest.update(
            (
                f"{block.block_id}:{block.entrance.x!r},{block.entrance.y!r},"
                f"{block.exit.x!r},{block.exit.y!r};"
            ).encode("ascii")
        )
    digest.update(b"\x00")
    for terminal in (initial_position, end_point):
        if terminal is None:
            digest.update(b"None;")
        else:
            digest.update(f"{terminal[0]!r},{terminal[1]!r};".encode("ascii"))
    return int.from_bytes(digest.digest(), "big")


class OptimizationError(Exception):
    """Exception raised when optimization fails.

    Attributes:
        message: Human-readable error description.
    """

    def __init__(self, message: str) -> None:
        """Initialize an OptimizationError.

        Args:
            message: Error description.
        """
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class BlockConnection:
    """Represents a connection between two MacroBlocks in the optimized route.

    Attributes:
        source_block_id: ID of the source block.
        target_block_id: ID of the target block.
        travel_distance: Distance of the tool-up jump between blocks.
        entry_at_source: Coordinate at source where we arrive (entrance or exit).
        entry_at_target: Coordinate at target where we enter (entrance or exit).
    """

    source_block_id: int
    target_block_id: int
    travel_distance: float
    entry_at_source: Tuple[float, float]
    entry_at_target: Tuple[float, float]


@dataclass(frozen=True)
class BlockTraverseState:
    """Represents whether a MacroBlock should be traversed forward or reverse.

    Attributes:
        block_id: ID of the block.
        reversed: True if block segments should be traversed in reverse order.
        entrance: The coordinate to use as entry point (may differ from original).
        exit: The coordinate to use as exit point (may differ from original).
    """

    block_id: int
    reversed: bool
    entrance: Tuple[float, float]
    exit: Tuple[float, float]


@dataclass(frozen=True)
class OptimizationResult:
    """Results from optimizing the traversal order of MacroBlocks.

    Attributes:
        traverse_order: List of BlockTraverseState describing how each block
            should be traversed (direction and entry point).
        connections: List of BlockConnection describing tool-up jumps between blocks.
        total_travel_distance: Sum of all travel distances.
        initial_position: Starting position for the optimization run.
    """

    traverse_order: Tuple[BlockTraverseState, ...]
    connections: Tuple[BlockConnection, ...]
    total_travel_distance: float
    initial_position: Optional[Tuple[float, float]]

    @property
    def block_count(self) -> int:
        """Return number of blocks in the optimized route."""
        return len(self.traverse_order)


def build_block_connections(
    blocks: List[MacroBlock],
    traverse_order: List[BlockTraverseState],
    initial_pos: Optional[Tuple[float, float]],
) -> Tuple[BlockConnection, ...]:
    """Build the connection list from a traverse order.

    Module-level so that post-processing passes (e.g. the direction sweep) can
    rebuild connections with exactly the same math the strategies use.

    Args:
        blocks: All macro blocks.
        traverse_order: Optimized traversal order.
        initial_pos: Starting position before first block. Accepted for call
            symmetry; the initial move is intentionally *not* a connection.

    Returns:
        Tuple of BlockConnections between consecutive blocks.
    """
    del initial_pos  # Intentionally unused; see note in the loop below.

    connections: List[BlockConnection] = []

    # Build a lookup map from block_id to MacroBlock for correct indexing
    block_by_id: Dict[int, MacroBlock] = {b.block_id: b for b in blocks}

    for i, state in enumerate(traverse_order):
        target_block = block_by_id[state.block_id]

        # Determine entry and exit coordinates based on reversal
        if state.reversed:
            actual_entrance = (target_block.exit.x, target_block.exit.y)
        else:
            actual_entrance = (target_block.entrance.x, target_block.entrance.y)

        if i > 0 and traverse_order[i - 1].block_id != state.block_id:
            # Connect from previous block's exit to current block's entrance
            prev_state = traverse_order[i - 1]
            travel_dist = math.sqrt(
                (actual_entrance[0] - prev_state.exit[0]) ** 2
                + (actual_entrance[1] - prev_state.exit[1]) ** 2
            )

            connections.append(
                BlockConnection(
                    source_block_id=prev_state.block_id,
                    target_block_id=state.block_id,
                    travel_distance=travel_dist,
                    entry_at_source=prev_state.exit,
                    entry_at_target=actual_entrance,
                )
            )
        # Note: connections from initial_pos to first block are not included here;
        # they are tracked separately via total_travel_distance calculation.

    return tuple(connections)


def sum_travel_distance(connections: Tuple[BlockConnection, ...]) -> float:
    """Sum the inter-block travel distance of a connection tuple.

    This is the objective every strategy reports as
    ``OptimizationResult.total_travel_distance``: the jump from the initial
    position to the first block is excluded.

    Args:
        connections: Connections built by :func:`build_block_connections`.

    Returns:
        Total inter-block rapid travel distance.
    """
    return sum(c.travel_distance for c in connections if c.source_block_id >= 0)


class OptimizationStrategy(ABC):
    """Abstract base class for optimization strategies.

    This defines the interface that all concrete strategy implementations must follow.
    Strategies are responsible for determining both the sequence and direction of
    block traversal to minimize total tool-up travel distance.

    Attributes:
        name: Human-readable name of the strategy.
        supports_end_point: Whether this strategy actively uses the ``end_point``
            terminal argument in its optimization. Strategies that accept but
            ignore ``end_point`` leave this as False so callers (e.g. the
            parallel ensemble) avoid re-running them once per end candidate.
        _rng: Random source for stochastic strategies. Determinism contract: a
            stochastic strategy draws from this instance and NEVER from the
            ``random`` module globals, and :meth:`optimize` reseeds it at entry
            from :func:`stable_strategy_seed` so identical input engraves an
            identical toolpath (reseeding per call is what makes a reused
            instance -- the ensemble keeps shared module-level ones -- independent
            of the calls that came before it).
    """

    supports_end_point: bool = False

    def __init__(self) -> None:
        """Initialize the optimization strategy with a deterministic RNG."""
        self._logger = get_text_logger()
        # Seed 0: an instance that never reseeds (a deterministic strategy, or a
        # unit test calling a helper directly) still has a stable stream.
        self._rng = random.Random(0)
        # Explicit seed override for stochastic strategies (constructor knob);
        # ``None`` means "derive it from the layer", see _reseed_for_run.
        self._seed: Optional[int] = None

    def _reseed_for_run(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[Tuple[float, float]] = None,
        end_point: Optional[Tuple[float, float]] = None,
    ) -> None:
        """Rebuild :attr:`_rng` for one ``optimize`` call (determinism contract).

        Stochastic strategies call this at the top of every :meth:`optimize`: the
        stream is then a pure function of the layer and terminals, so identical
        input yields an identical tour and identical PLT bytes. An explicit
        ``seed`` (constructor) wins over the derived value.

        Args:
            blocks: The layer being optimized.
            initial_position: Fixed start terminal for this run, if any.
            end_point: Fixed end terminal for this run, if any.
        """
        seed = self._seed
        if seed is None:
            seed = stable_strategy_seed(self.name, blocks, initial_position, end_point)
        self._rng = random.Random(seed)

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the human-readable name of this strategy.

        Returns:
            Strategy name for logging and identification.
        """
        ...  # pragma: no cover

    @abstractmethod
    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[Tuple[float, float]] = None,
        end_point: Optional[Tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Optimize the traversal order of MacroBlocks.

        Args:
            blocks: List of MacroBlocks to optimize (in original chronological order).
            initial_position: Optional starting position as (x, y) tuple.
                If None, uses the first block's entrance.
            end_point: Optional fixed ending position as (x, y) tuple. Only
                strategies with ``supports_end_point = True`` act on it; the
                remaining strategies accept and ignore it.

        Returns:
            An OptimizationResult with optimal traverse order and connections.

        Raises:
            OptimizationError: If optimization cannot be completed.
        """
        ...  # pragma: no cover

    def _find_nearest_origin_endpoints(
        self,
        blocks: List[MacroBlock],
        origin: Tuple[float, float] = (0.0, 0.0),
        n_candidates: int = 5,
    ) -> List[Tuple[Tuple[float, float], int, bool, float]]:
        """Find the N block endpoints nearest to a reference point.

        This ensures the optimization evaluates multiple starting candidates
        when there are ties or near-ties for closest endpoint to origin.

        Args:
            blocks: List of MacroBlocks to search.
            origin: Reference point for distance calculation (default origin).
            n_candidates: Number of closest endpoints to return.

        Returns:
            List of tuples sorted by distance: [(position, block_index, is_exit, distance), ...].
            - position: (x, y) coordinates of the endpoint
            - block_index: index of the block containing this endpoint
            - is_exit: True if endpoint is block's exit (needs reversal)
            - distance: Euclidean distance from origin
        """
        return _endpoints_sorted_by_distance(blocks, origin, reverse=False)[:n_candidates]

    def _find_farthest_origin_endpoints(
        self,
        blocks: List[MacroBlock],
        origin: Tuple[float, float] = (0.0, 0.0),
        n_candidates: int = 5,
    ) -> List[Tuple[Tuple[float, float], int, bool, float]]:
        """Find the N block endpoints farthest from a reference point.

        This is used to evaluate candidate ending points for optimization,
        ensuring the tour ends at a point far from machine origin when desired.

        Args:
            blocks: List of MacroBlocks to search.
            origin: Reference point for distance calculation (default origin).
            n_candidates: Number of farthest endpoints to return.

        Returns:
            List of tuples sorted by distance descending: [(position, block_index, is_exit, distance), ...].
            - position: (x, y) coordinates of the endpoint
            - block_index: index of the block containing this endpoint
            - is_exit: True if endpoint is block's exit (needs reversal)
            - distance: Euclidean distance from origin
        """
        return _endpoints_sorted_by_distance(blocks, origin, reverse=True)[:n_candidates]

    def _find_nearest_origin_endpoint(
        self,
        blocks: List[MacroBlock],
        origin: Tuple[float, float] = (0.0, 0.0),
    ) -> Tuple[Tuple[float, float], int, bool]:
        """Find the block endpoint nearest to the origin.

        This ensures the optimization always starts from the stroke end closest
        to where the tool begins (typically at machine origin).

        Args:
            blocks: List of MacroBlocks to search.
            origin: Reference point for distance calculation (default origin).

        Returns:
            Tuple of (nearest_position, block_index, is_exit).
            - nearest_position: (x, y) coordinates closest to origin
            - block_index: index of the block containing this endpoint
            - is_exit: True if nearest position is block's exit (needs reversal)
        """
        candidates = self._find_nearest_origin_endpoints(blocks, origin, n_candidates=1)
        pos, idx, is_exit, _ = candidates[0]
        return (pos, idx, is_exit)

    def _calculate_block_cost(
        self,
        from_pos: Tuple[float, float],
        to_entrance: Tuple[float, float],
        to_exit: Tuple[float, float],
    ) -> Tuple[float, bool]:
        """Calculate the cost of traveling to a block considering both entry options.

        Determines whether it is cheaper to enter a block at its entrance (traverse
        forward) or at its exit (traverse in reverse after arriving from the opposite
        side).

        Args:
            from_pos: Current position as (x, y).
            to_entrance: Block's original entrance coordinate.
            to_exit: Block's original exit coordinate.

        Returns:
            Tuple of (minimum_cost, should_reverse). If should_reverse is True,
            the block should be entered at its exit (and traversed backward).
        """
        cost_to_entrance = math.sqrt(
            (to_entrance[0] - from_pos[0]) ** 2 + (to_entrance[1] - from_pos[1]) ** 2
        )
        cost_to_exit = math.sqrt((to_exit[0] - from_pos[0]) ** 2 + (to_exit[1] - from_pos[1]) ** 2)

        if cost_to_entrance <= cost_to_exit:
            return (cost_to_entrance, False)
        else:
            return (cost_to_exit, True)

    def _build_connections(
        self,
        blocks: List[MacroBlock],
        traverse_order: List[BlockTraverseState],
        initial_pos: Optional[Tuple[float, float]],
    ) -> Tuple[BlockConnection, ...]:
        """Build the connection list from a traverse order.

        Args:
            blocks: All macro blocks.
            traverse_order: Optimized traversal order.
            initial_pos: Starting position before first block.

        Returns:
            Tuple of BlockConnections between consecutive blocks.
        """
        connections: List[BlockConnection] = []

        # Build a lookup map from block_id to MacroBlock for correct indexing
        block_by_id: Dict[int, MacroBlock] = {b.block_id: b for b in blocks}

        for i, state in enumerate(traverse_order):
            target_block = block_by_id[state.block_id]

            # Determine entry and exit coordinates based on reversal
            if state.reversed:
                actual_entrance = (target_block.exit.x, target_block.exit.y)
            else:
                actual_entrance = (target_block.entrance.x, target_block.entrance.y)

            if i > 0 and traverse_order[i - 1].block_id != state.block_id:
                # Connect from previous block's exit to current block's entrance
                prev_state = traverse_order[i - 1]
                travel_dist = math.sqrt(
                    (actual_entrance[0] - prev_state.exit[0]) ** 2
                    + (actual_entrance[1] - prev_state.exit[1]) ** 2
                )

                connections.append(
                    BlockConnection(
                        source_block_id=prev_state.block_id,
                        target_block_id=state.block_id,
                        travel_distance=travel_dist,
                        entry_at_source=prev_state.exit,
                        entry_at_target=actual_entrance,
                    )
                )
            # Note: connections from initial_pos to first block are not included here;
            # they are tracked separately via total_travel_distance calculation.

        return tuple(connections)


class NoOpStrategy(OptimizationStrategy):
    """No-operation strategy that returns blocks in original chronological order.

    This strategy serves as a baseline for benchmarking and testing. It returns
    the blocks exactly as they were chunked, with no optimization applied.
    """

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "NoOp (Baseline)"

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[Tuple[float, float]] = None,
        end_point: Optional[Tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Return blocks in original order without optimization.

        Args:
            blocks: List of MacroBlocks to process.
            initial_position: Ignored for NoOp strategy.
            end_point: Ignored for NoOp strategy.

        Returns:
            OptimizationResult with original ordering and zero improvement.
        """
        self._logger.info(f"Running {self.name} on {len(blocks)} blocks")

        traverse_order: List[BlockTraverseState] = []

        # Determine starting position
        if initial_position is not None:
            start_pos = initial_position
        elif blocks:
            first_block = blocks[0]
            start_pos = (first_block.entrance.x, first_block.entrance.y)
        else:
            start_pos = None

        for block in blocks:
            traverse_order.append(
                BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )
            )

        connections = self._build_connections(blocks, traverse_order, start_pos)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=tuple(traverse_order),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_pos,
        )


class NearestNeighbor2OptStrategy(OptimizationStrategy):
    """Greedy nearest neighbor followed by 2-opt local search optimization.

    This strategy implements a two-phase approach:
    1. Greedy phase: Start from initial position, always visit the closest unvisited
       block (considering both entrance and exit for each).
    2. Refinement phase: Apply 2-opt swaps to improve the route by reversing segments.

    The 2-opt algorithm iteratively reverses segments of the tour when doing so
    reduces total distance, effectively eliminating crossing paths.

    When no initial position is specified, this strategy evaluates multiple candidate
    starting points (the N closest endpoints to origin) and selects the one that
    yields the minimum total travel distance.
    """

    DEFAULT_N_CANDIDATES: int = 2

    def __init__(self, same_row_preference: float = 1.0) -> None:
        """Initialize the strategy.

        Args:
            same_row_preference: Penalty multiplier for y-differences during greedy
                selection. Default 1.0 applies no penalty (backward compatible).
                Values > 1.0 increase cost for blocks with different y-values,
                biasing traversal to prefer blocks on the same row.
        """
        super().__init__()
        self._same_row_preference = same_row_preference

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "NearestNeighbor + 2-Opt"

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[tuple[float, float]] = None,
        end_point: Optional[tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Optimize using nearest neighbor greedy algorithm with 2-opt refinement.

        When no initial_position is specified, this method evaluates multiple
        candidate starting points (the N closest endpoints to origin) and selects
        the one that yields minimum total travel distance.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Starting position for optimization.
            end_point: Ignored by this strategy (accepted for interface parity).

        Returns:
            OptimizationResult with optimized traversal order.
        """
        self._logger.info(f"Running {self.name} on {len(blocks)} blocks")

        if not blocks:
            return OptimizationResult(
                traverse_order=(),
                connections=(),
                total_travel_distance=0.0,
                initial_position=None,
            )

        # Determine starting position - find endpoint closest to origin if not specified
        if initial_position is None:
            candidates = self._find_nearest_origin_endpoints(
                blocks, origin=(0.0, 0.0), n_candidates=self.DEFAULT_N_CANDIDATES
            )
            self._logger.debug(f"Evaluating {len(candidates)} starting candidates")

            best_result: Optional[OptimizationResult] = None

            for start_pos, first_block_idx, start_at_exit, _dist in candidates:
                tour = self._greedy_nearest_neighbor_from_start(
                    blocks,
                    start_pos,
                    forced_first_block=first_block_idx,
                    forced_first_reversed=start_at_exit,
                )

                if len(tour) > 3:
                    tour = self._two_opt_refinement(tour, blocks)

                connections = self._build_connections(blocks, tour, start_pos)
                total_distance = sum(
                    c.travel_distance for c in connections if c.source_block_id >= 0
                )

                candidate_result = OptimizationResult(
                    traverse_order=tuple(tour),
                    connections=connections,
                    total_travel_distance=total_distance,
                    initial_position=start_pos,
                )

                if (
                    best_result is None
                    or candidate_result.total_travel_distance < best_result.total_travel_distance
                ):
                    best_result = candidate_result
                    self._logger.debug(
                        f"New best: distance={candidate_result.total_travel_distance:.3f} from candidate at {start_pos}"
                    )

            return best_result  # type: ignore[return-value]
        else:
            start_pos = initial_position
            tour = self._greedy_nearest_neighbor(blocks, start_pos)

            if len(tour) > 3:
                tour = self._two_opt_refinement(tour, blocks)

            connections = self._build_connections(blocks, tour, start_pos)
            total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

            return OptimizationResult(
                traverse_order=tuple(tour),
                connections=connections,
                total_travel_distance=total_distance,
                initial_position=start_pos,
            )

    def _greedy_nearest_neighbor(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Build initial tour using greedy nearest neighbor heuristic.

        Args:
            blocks: All macro blocks.
            start_pos: Starting position.

        Returns:
            Initial traverse order from greedy construction.
        """
        unvisited = set(range(len(blocks)))
        tour: List[BlockTraverseState] = []
        current_pos = start_pos

        while unvisited:
            best_block_idx = -1
            best_cost = float("inf")
            best_reversed = False

            for block_idx in unvisited:
                block = blocks[block_idx]
                cost, reversed_flag = self._calculate_block_cost(
                    current_pos,
                    (block.entrance.x, block.entrance.y),
                    (block.exit.x, block.exit.y),
                )

                if cost < best_cost:
                    best_cost = cost
                    best_block_idx = block_idx
                    best_reversed = reversed_flag

            # Add to tour
            block = blocks[best_block_idx]
            if best_reversed:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=True,
                    entrance=(block.exit.x, block.exit.y),
                    exit=(block.entrance.x, block.entrance.y),
                )
                current_pos = (block.entrance.x, block.entrance.y)
            else:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )
                current_pos = (block.exit.x, block.exit.y)

            tour.append(traverse_state)
            unvisited.remove(best_block_idx)

        return tour

    def _greedy_nearest_neighbor_from_start(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
        forced_first_block: int,
        forced_first_reversed: bool,
    ) -> List[BlockTraverseState]:
        """Build tour starting with a specific block in a specific direction.

        This variant forces the first block to be visited first (potentially
        reversed) regardless of greedy distance cost, ensuring we always start
        from the endpoint nearest the origin.

        Args:
            blocks: All macro blocks.
            start_pos: Starting position.
            forced_first_block: Index of block to visit first.
            forced_first_reversed: Whether to traverse first block in reverse.

        Returns:
            Initial traverse order with guaranteed starting point.
        """
        unvisited = set(range(len(blocks)))
        tour: List[BlockTraverseState] = []

        # Handle the forced first block
        first_block = blocks[forced_first_block]
        if forced_first_reversed:
            current_pos = (first_block.entrance.x, first_block.entrance.y)
            traverse_state = BlockTraverseState(
                block_id=first_block.block_id,
                reversed=True,
                entrance=(first_block.exit.x, first_block.exit.y),
                exit=(first_block.entrance.x, first_block.entrance.y),
            )
        else:
            current_pos = (first_block.exit.x, first_block.exit.y)
            traverse_state = BlockTraverseState(
                block_id=first_block.block_id,
                reversed=False,
                entrance=(first_block.entrance.x, first_block.entrance.y),
                exit=(first_block.exit.x, first_block.exit.y),
            )

        tour.append(traverse_state)
        unvisited.remove(forced_first_block)

        # Continue with standard greedy for remaining blocks
        while unvisited:
            best_block_idx = -1
            best_cost = float("inf")
            best_reversed = False

            for block_idx in unvisited:
                block = blocks[block_idx]
                cost, reversed_flag = self._calculate_block_cost(
                    current_pos,
                    (block.entrance.x, block.entrance.y),
                    (block.exit.x, block.exit.y),
                )

                if cost < best_cost:
                    best_cost = cost
                    best_block_idx = block_idx
                    best_reversed = reversed_flag

            # Add to tour
            block = blocks[best_block_idx]
            if best_reversed:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=True,
                    entrance=(block.exit.x, block.exit.y),
                    exit=(block.entrance.x, block.entrance.y),
                )
                current_pos = (block.entrance.x, block.entrance.y)
            else:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )
                current_pos = (block.exit.x, block.exit.y)

            tour.append(traverse_state)
            unvisited.remove(best_block_idx)

        return tour

    def _calculate_block_cost(
        self,
        from_pos: Tuple[float, float],
        to_entrance: Tuple[float, float],
        to_exit: Tuple[float, float],
    ) -> Tuple[float, bool]:
        """Calculate cost with y-difference penalty for same-row preference.

        Args:
            from_pos: Current position as (x, y).
            to_entrance: Block's original entrance coordinate.
            to_exit: Block's original exit coordinate.

        Returns:
            Tuple of (minimum_cost, should_reverse). If should_reverse is True,
            the block should be entered at its exit (and traversed backward).
        """
        dx = to_entrance[0] - from_pos[0]
        dy = to_entrance[1] - from_pos[1]
        base_distance_to_entrance = math.sqrt(dx**2 + dy**2)
        y_penalty = (self._same_row_preference - 1.0) * abs(dy)
        cost_to_entrance = base_distance_to_entrance + y_penalty

        dx = to_exit[0] - from_pos[0]
        dy = to_exit[1] - from_pos[1]
        base_distance_to_exit = math.sqrt(dx**2 + dy**2)
        y_penalty = (self._same_row_preference - 1.0) * abs(dy)
        cost_to_exit = base_distance_to_exit + y_penalty

        if cost_to_entrance <= cost_to_exit:
            return (cost_to_entrance, False)
        else:
            return (cost_to_exit, True)

    def _two_opt_refinement(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
    ) -> List[BlockTraverseState]:
        """Improve tour using 2-opt local search.

        The 2-opt algorithm considers every pair of edges and checks if swapping
        them (which effectively reverses the segment between them) reduces total
        distance. This continues until no improvement can be made.

        Args:
            tour: Current traverse order.
            blocks: All macro blocks for coordinate lookups.

        Returns:
            Improved traverse order.
        """
        improved = True
        iterations = 0
        max_iterations = len(tour) ** 2  # Safety limit

        while improved and iterations < max_iterations:
            improved = False
            iterations += 1

            for i in range(len(tour) - 2):
                for j in range(i + 2, len(tour)):
                    if self._two_opt_swap_improves(tour, blocks, i, j):
                        # Perform the swap by reversing segment [i+1, j]
                        tour[i + 1 : j + 1] = list(reversed(tour[i + 1 : j + 1]))
                        improved = True

        self._logger.debug(f"2-opt completed in {iterations} iterations")
        return tour

    def _two_opt_swap_improves(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
        i: int,
        j: int,
    ) -> bool:
        """Check if a 2-opt swap between edges (i, i+1) and (j, j+1) improves cost.

        Args:
            tour: Current traverse order.
            blocks: All macro blocks.
            i: First edge index.
            j: Second edge index (where j > i + 1).

        Returns:
            True if swapping would improve total distance.
        """
        # Get coordinates for the four points involved
        a = tour[i].exit
        b = tour[i + 1].entrance
        c = tour[j].exit
        d = tour[j + 1].entrance if j + 1 < len(tour) else None

        # Current distance: dist(a,b) + dist(c,d)
        current_dist = math.sqrt((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2)

        new_tour_end_cost = 0.0
        if d is not None:
            # Only count second edge if it exists in the tour segment we're keeping
            # For segments that will be reversed, we need different logic

            # After swap: dist(a,c) + dist(b,d)
            new_dist = math.sqrt((c[0] - a[0]) ** 2 + (c[1] - a[1]) ** 2)
            new_tour_end_cost = math.sqrt((d[0] - b[0]) ** 2 + (d[1] - b[1]) ** 2)
        else:
            # Edge case: j is last element, only one edge to consider after swap
            new_dist = math.sqrt((c[0] - a[0]) ** 2 + (c[1] - a[1]) ** 2)

        total_new_dist = new_dist + new_tour_end_cost

        return total_new_dist < current_dist


class InsertionHeuristicStrategy(OptimizationStrategy):
    """Cheapest Insertion Heuristic for TSP optimization.

    This strategy builds a tour by iteratively inserting unvisited blocks into
    the current tour at the position that results in minimal distance increase.
    The algorithm:

    1. Find the closest pair of endpoints from all blocks to form initial tour
    2. For each remaining unvisited block, find the best insertion position
    3. Consider both entrance and exit orientations for each insertion point
    4. Insert at the position that minimizes total tour distance
    5. Repeat until all blocks are visited

    This is a greedy constructive heuristic that provides good solutions
    relatively quickly, making it suitable for larger problem instances.
    """

    def __init__(self) -> None:
        """Initialize the insertion heuristic strategy."""
        super().__init__()

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "Cheapest Insertion Heuristic"

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[tuple[float, float]] = None,
        end_point: Optional[tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Optimize using cheapest insertion heuristic.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Starting position for optimization. If None,
                uses the closest endpoint to origin as starting point.
            end_point: Ignored by this strategy (accepted for interface parity).

        Returns:
            OptimizationResult with optimized traversal order.
        """
        self._logger.info(f"Running {self.name} on {len(blocks)} blocks")

        if not blocks:
            return OptimizationResult(
                traverse_order=(),
                connections=(),
                total_travel_distance=0.0,
                initial_position=None,
            )

        if len(blocks) == 1:
            block = blocks[0]
            start_pos: Tuple[float, float]
            cost_to_entrance = math.sqrt(block.entrance.x**2 + block.entrance.y**2)
            cost_to_exit = math.sqrt(block.exit.x**2 + block.exit.y**2)

            if initial_position is not None:
                cost_to_entrance = math.sqrt(
                    (block.entrance.x - initial_position[0]) ** 2
                    + (block.entrance.y - initial_position[1]) ** 2
                )
                cost_to_exit = math.sqrt(
                    (block.exit.x - initial_position[0]) ** 2
                    + (block.exit.y - initial_position[1]) ** 2
                )

            if cost_to_entrance <= cost_to_exit:
                start_pos = initial_position or (0.0, 0.0)
                tour_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )
            else:
                start_pos = initial_position or (0.0, 0.0)
                tour_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=True,
                    entrance=(block.exit.x, block.exit.y),
                    exit=(block.entrance.x, block.entrance.y),
                )

            connections = self._build_connections(blocks, [tour_state], start_pos)
            total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

            return OptimizationResult(
                traverse_order=(tour_state,),
                connections=connections,
                total_travel_distance=total_distance,
                initial_position=start_pos,
            )

        if initial_position is not None:
            start_pos = initial_position
            tour = self._build_initial_tour_from_start(blocks, start_pos)
        else:
            closest_pair_result = self._find_closest_pair(blocks)
            start_pos = closest_pair_result[0]
            tour = self._build_tour_with_seed(blocks, closest_pair_result)

        unvisited = set(range(len(blocks))) - {state.block_id for state in tour}

        # Incremental cheapest-insertion (exact, bit-identical to the naive
        # O(n^3) re-scan; see _calculate_insertion_cost for the cost model).
        #
        # The insertion cost of a block at tour position ``pos`` depends only
        # on the edge (tour[pos].exit -> tour[pos+1].entrance). Inserting the
        # winner after position ``p`` replaces exactly that one edge with two
        # new edges (positions ``p`` and ``p+1``); every other edge - and thus
        # every other cached cost - is unchanged. So we cache one cost row per
        # unvisited block (values produced by the very same
        # _calculate_insertion_cost calls, keeping floats bit-identical) plus
        # each block's best (position, cost, reversed) under the naive scan's
        # strict-< first-minimum rule, and after each insertion recompute only
        # the two invalidated positions for every remaining block. Work drops
        # from O(n^3) cost evaluations to O(n^2) with identical tours.
        insertion_costs: Dict[int, List[Tuple[float, bool]]] = {
            block_idx: [
                self._calculate_insertion_cost(blocks[block_idx], tour, pos, blocks)
                for pos in range(len(tour))
            ]
            for block_idx in unvisited
        }
        insertion_bests: Dict[int, Tuple[int, float, bool]] = {
            block_idx: _first_min_insertion(row) for block_idx, row in insertion_costs.items()
        }

        while unvisited:
            best_block_idx = -1
            best_cost = float("inf")

            for block_idx in unvisited:
                if insertion_bests[block_idx][1] < best_cost:
                    best_cost = insertion_bests[block_idx][1]
                    best_block_idx = block_idx

            if best_block_idx != -1:  # pragma: no branch
                insert_pos, _cost, best_reversed = insertion_bests[best_block_idx]
                block = blocks[best_block_idx]
                if best_reversed:
                    new_state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=True,
                        entrance=(block.exit.x, block.exit.y),
                        exit=(block.entrance.x, block.entrance.y),
                    )
                else:
                    new_state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=False,
                        entrance=(block.entrance.x, block.entrance.y),
                        exit=(block.exit.x, block.exit.y),
                    )

                p = insert_pos
                tour.insert(p + 1, new_state)
                unvisited.remove(best_block_idx)
                del insertion_costs[best_block_idx]
                del insertion_bests[best_block_idx]

                for block_idx in unvisited:
                    row = insertion_costs[block_idx]
                    cost_p = self._calculate_insertion_cost(blocks[block_idx], tour, p, blocks)
                    cost_p1 = self._calculate_insertion_cost(blocks[block_idx], tour, p + 1, blocks)
                    # Old position p (the replaced edge) becomes the two new
                    # edges p and p+1; every old position > p keeps its cost
                    # and shifts index by +1.
                    row[p : p + 1] = [cost_p, cost_p1]

                    # First minimum of the two new positions: position p wins
                    # ties (lower index), matching the naive scan's strict-<.
                    if cost_p1[0] < cost_p[0]:
                        new_pos, new_cost, new_reversed = p + 1, cost_p1[0], cost_p1[1]
                    else:
                        new_pos, new_cost, new_reversed = p, cost_p[0], cost_p[1]

                    best_pos, best_row_cost, best_rev = insertion_bests[block_idx]
                    if best_pos == p:
                        # The cached best sat on the replaced edge: rescan.
                        insertion_bests[block_idx] = _first_min_insertion(row)
                    elif best_pos < p:
                        # The cached best survives at index best_pos, below
                        # both new positions, so a tie keeps the earlier
                        # (cached) index: only a strict win replaces it.
                        if new_cost < best_row_cost:
                            insertion_bests[block_idx] = (new_pos, new_cost, new_reversed)
                    else:
                        # The cached best survives at the shifted index
                        # best_pos + 1, above both new positions, so a tie
                        # goes to the new (earlier) index: <= replaces.
                        if new_cost <= best_row_cost:
                            insertion_bests[block_idx] = (new_pos, new_cost, new_reversed)
                        else:
                            insertion_bests[block_idx] = (best_pos + 1, best_row_cost, best_rev)

        connections = self._build_connections(blocks, tour, start_pos)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=tuple(tour),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_pos,
        )

    def _find_closest_pair(
        self, blocks: List[MacroBlock]
    ) -> Tuple[tuple[float, float], int, bool, tuple[float, float], int, bool]:
        """Find the pair of endpoints with minimum distance between them.

        Args:
            blocks: All macro blocks.

        Returns:
            Tuple of (endpoint1, block1_idx, is1_exit, endpoint2, block2_idx, is2_exit).
        """
        min_dist = float("inf")
        result: Optional[Tuple[Tuple[float, float], int, bool, tuple[float, float], int, bool]] = (
            None
        )

        for i, block in enumerate(blocks):
            endpoints = [
                ((block.entrance.x, block.entrance.y), False),
                ((block.exit.x, block.exit.y), True),
            ]

            for j in range(i + 1, len(blocks)):
                other_block = blocks[j]
                other_endpoints = [
                    ((other_block.entrance.x, other_block.entrance.y), False),
                    ((other_block.exit.x, other_block.exit.y), True),
                ]

                for (x1, y1), is1_exit in endpoints:
                    for (x2, y2), is2_exit in other_endpoints:
                        dist = math.sqrt((x2 - x1) ** 2 + (y2 - y1) ** 2)

                        if dist < min_dist:
                            min_dist = dist
                            result = (
                                (x1, y1),
                                i,
                                is1_exit,
                                (x2, y2),
                                j,
                                is2_exit,
                            )

        if result is None:  # pragma: no cover
            raise OptimizationError("Failed to find closest pair of endpoints")

        return result

    def _build_tour_with_seed(
        self,
        blocks: List[MacroBlock],
        seed_pair: Tuple[Tuple[float, float], int, bool, tuple[float, float], int, bool],
    ) -> List[BlockTraverseState]:
        """Build initial tour from a seed pair of connected endpoints.

        Args:
            blocks: All macro blocks.
            seed_pair: Result from _find_closest_pair containing two endpoints
                that form the initial connection.

        Returns:
            Initial tour with two BlockTraverseStates.
        """
        (_pos1, block1_idx, is1_exit), (_pos2, block2_idx, is2_exit) = (
            (seed_pair[0], seed_pair[1], seed_pair[2]),
            (seed_pair[3], seed_pair[4], seed_pair[5]),
        )

        tour: List[BlockTraverseState] = []

        # state1.exit must equal endpoint1 so that the connection from state1 to
        # state2 is exactly the closest pair. Therefore state1 is reversed only
        # when endpoint1 is the block's *entrance* (we need to end at the entrance).
        if is1_exit:
            state1 = BlockTraverseState(
                block_id=blocks[block1_idx].block_id,
                reversed=False,
                entrance=(blocks[block1_idx].entrance.x, blocks[block1_idx].entrance.y),
                exit=(blocks[block1_idx].exit.x, blocks[block1_idx].exit.y),
            )
        else:
            state1 = BlockTraverseState(
                block_id=blocks[block1_idx].block_id,
                reversed=True,
                entrance=(blocks[block1_idx].exit.x, blocks[block1_idx].exit.y),
                exit=(blocks[block1_idx].entrance.x, blocks[block1_idx].entrance.y),
            )

        # state2.entrance must equal endpoint2 so that the connection from state1
        # to state2 is exactly the closest pair. Therefore state2 is reversed
        # when endpoint2 is the block's *exit* (we need to start at the exit).
        if is2_exit:
            state2 = BlockTraverseState(
                block_id=blocks[block2_idx].block_id,
                reversed=True,
                entrance=(blocks[block2_idx].exit.x, blocks[block2_idx].exit.y),
                exit=(blocks[block2_idx].entrance.x, blocks[block2_idx].entrance.y),
            )
        else:
            state2 = BlockTraverseState(
                block_id=blocks[block2_idx].block_id,
                reversed=False,
                entrance=(blocks[block2_idx].entrance.x, blocks[block2_idx].entrance.y),
                exit=(blocks[block2_idx].exit.x, blocks[block2_idx].exit.y),
            )

        tour.append(state1)
        tour.append(state2)

        return tour

    def _build_initial_tour_from_start(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Build initial tour starting from a specific position.

        Finds the closest endpoint to start_pos and uses it as first block.
        Then finds the closest unvisited endpoint to that first block's exit
        for the second block.

        Args:
            blocks: All macro blocks.
            start_pos: Starting position coordinates.

        Returns:
            Initial tour with two BlockTraverseStates.
        """
        min_first_dist = float("inf")
        first_block_idx = -1
        first_is_exit = False

        for i, block in enumerate(blocks):
            dist_entrance = math.sqrt(
                (block.entrance.x - start_pos[0]) ** 2 + (block.entrance.y - start_pos[1]) ** 2
            )
            dist_exit = math.sqrt(
                (block.exit.x - start_pos[0]) ** 2 + (block.exit.y - start_pos[1]) ** 2
            )

            if dist_entrance < min_first_dist:
                min_first_dist = dist_entrance
                first_block_idx = i
                first_is_exit = False

            if dist_exit < min_first_dist:
                min_first_dist = dist_exit
                first_block_idx = i
                first_is_exit = True

        first_block = blocks[first_block_idx]

        if first_is_exit:
            state1 = BlockTraverseState(
                block_id=first_block.block_id,
                reversed=True,
                entrance=(first_block.exit.x, first_block.exit.y),
                exit=(first_block.entrance.x, first_block.entrance.y),
            )
        else:
            state1 = BlockTraverseState(
                block_id=first_block.block_id,
                reversed=False,
                entrance=(first_block.entrance.x, first_block.entrance.y),
                exit=(first_block.exit.x, first_block.exit.y),
            )

        min_second_dist = float("inf")
        second_block_idx = -1
        second_is_exit = False

        for i, block in enumerate(blocks):
            if i == first_block_idx:
                continue

            dist_entrance = math.sqrt(
                (block.entrance.x - state1.exit[0]) ** 2 + (block.entrance.y - state1.exit[1]) ** 2
            )
            dist_exit = math.sqrt(
                (block.exit.x - state1.exit[0]) ** 2 + (block.exit.y - state1.exit[1]) ** 2
            )

            if dist_entrance < min_second_dist:
                min_second_dist = dist_entrance
                second_block_idx = i
                second_is_exit = False

            if dist_exit < min_second_dist:
                min_second_dist = dist_exit
                second_block_idx = i
                second_is_exit = True

        if second_block_idx == -1:  # pragma: no cover
            return [state1]

        second_block = blocks[second_block_idx]

        if second_is_exit:
            state2 = BlockTraverseState(
                block_id=second_block.block_id,
                reversed=True,
                entrance=(second_block.exit.x, second_block.exit.y),
                exit=(second_block.entrance.x, second_block.entrance.y),
            )
        else:
            state2 = BlockTraverseState(
                block_id=second_block.block_id,
                reversed=False,
                entrance=(second_block.entrance.x, second_block.entrance.y),
                exit=(second_block.exit.x, second_block.exit.y),
            )

        return [state1, state2]

    def _get_block_endpoints(
        self,
        block: MacroBlock,
        reversed: bool,
    ) -> Tuple[tuple[float, float], tuple[float, float]]:
        """Get entrance and exit coordinates for a block considering reversal.

        Args:
            block: The macro block.
            reversed: Whether the block should be traversed in reverse.

        Returns:
            Tuple of (entrance, exit) coordinates.
        """
        if reversed:
            return (
                (block.exit.x, block.exit.y),
                (block.entrance.x, block.entrance.y),
            )
        else:
            return (
                (block.entrance.x, block.entrance.y),
                (block.exit.x, block.exit.y),
            )

    def _calculate_insertion_cost(
        self,
        block: MacroBlock,
        tour: List[BlockTraverseState],
        insert_position: int,
        blocks: List[MacroBlock],
    ) -> Tuple[float, bool]:
        """Calculate cost of inserting a block at a specific position in the tour.

        Semantics: ``insert_position`` is the index in the tour after which the
        new block ``X`` is inserted (matches ``tour.insert(insert_pos + 1, X)``
        in :meth:`optimize`). Concretely:

        - ``insert_position == 0``        -> X goes after ``tour[0]``
        - ``insert_position == k``        -> X goes after ``tour[k]``
        - ``insert_position == len-1``    -> X goes at the very end of the tour

        For insertion after ``tour[k]`` (with ``k + 1 < len(tour)``), X sits
        between ``tour[k]`` and ``tour[k + 1]``. The incremental cost is:

        ``dist(tour[k].exit, X.entrance) + dist(X.exit, tour[k+1].entrance)``

        When X is appended at the end (``k == len(tour) - 1``), there is no
        successor edge, so the cost is just the jump to X's chosen entry.

        Args:
            block: Block to insert.
            tour: Current tour state list.
            insert_position: Index in ``tour`` after which to insert. Must be
                in ``[0, len(tour) - 1]``.
            blocks: All macro blocks for looking up block info.

        Returns:
            Tuple of ``(minimum_insertion_cost, should_reverse)`` for inserting
            at this position with optimal orientation.
        """
        if not tour:
            # Defensive guard: empty tour. Caller (optimize) ensures this never
            # happens because an initial tour is built before the main loop.
            x_entrance, x_exit = self._get_block_endpoints(block, False)
            cost = math.sqrt((x_exit[0] - x_entrance[0]) ** 2 + (x_exit[1] - x_entrance[1]) ** 2)
            return (cost, False)

        # X is inserted at index insert_position + 1, so it sits between
        # tour[insert_position] (predecessor) and tour[insert_position + 1]
        # (successor, if any).
        prev_exit = tour[insert_position].exit

        next_entrance: Optional[tuple[float, float]]
        if insert_position + 1 < len(tour):
            next_entrance = tour[insert_position + 1].entrance
        else:
            next_entrance = None  # X is appended at the very end

        best_cost = float("inf")
        best_reversed = False

        for reversed_flag in [False, True]:
            x_entrance, x_exit = self._get_block_endpoints(block, reversed_flag)

            cost_to_x = math.sqrt(
                (x_entrance[0] - prev_exit[0]) ** 2 + (x_entrance[1] - prev_exit[1]) ** 2
            )

            cost_from_x = 0.0
            if next_entrance is not None:
                cost_from_x = math.sqrt(
                    (next_entrance[0] - x_exit[0]) ** 2 + (next_entrance[1] - x_exit[1]) ** 2
                )

            total_insertion_cost = cost_to_x + cost_from_x

            if total_insertion_cost < best_cost:
                best_cost = total_insertion_cost
                best_reversed = reversed_flag

        return (best_cost, best_reversed)

    def _find_best_insertion_position(
        self,
        block: MacroBlock,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
    ) -> Tuple[int, BlockTraverseState, float]:
        """Find the best position to insert a block in the current tour.

        Evaluates all possible insertion positions and both orientations
        (entrance-first vs exit-first) for each position.

        ``insert_position`` here means "insert after ``tour[insert_position]``":
        ``0`` = after ``tour[0]``, ..., ``len(tour) - 1`` = appended at the end.

        Args:
            block: Block to potentially insert.
            tour: Current tour state list.
            blocks: All macro blocks.

        Returns:
            Tuple of (best_position, new_block_state, minimum_cost).
        """
        best_pos = -1
        best_state: Optional[BlockTraverseState] = None
        best_cost = float("inf")

        num_positions = len(tour)

        for pos in range(num_positions):
            cost, should_reverse = self._calculate_insertion_cost(block, tour, pos, blocks)

            if cost < best_cost:
                best_cost = cost
                best_pos = pos

                if should_reverse:
                    best_state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=True,
                        entrance=(block.exit.x, block.exit.y),
                        exit=(block.entrance.x, block.entrance.y),
                    )
                else:
                    best_state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=False,
                        entrance=(block.entrance.x, block.entrance.y),
                        exit=(block.exit.x, block.exit.y),
                    )

        if best_state is None:  # pragma: no cover
            raise OptimizationError(f"Failed to find insertion position for block {block.block_id}")

        return (best_pos, best_state, best_cost)


class ChristofidesStrategy(OptimizationStrategy):
    """Christofides-Serdyukov algorithm for S-T Path TSP with 5/3 approximation.

    This strategy implements Hoogeveen's modification of the Christofides-Serdyukov
    algorithm for the S-T Path TSP problem, where we need to find a minimum-weight
    path from a fixed start point S to a fixed end point T visiting all blocks.

    The algorithm:

    1. Build Minimum Spanning Tree (MST) of all vertices (block endpoints + S + T)
       using Prim's algorithm
    2. Find "wrong parity" vertices: block endpoints with odd MST degree, plus
       S and T with even MST degree
    3. Compute minimum-weight perfect matching on wrong-parity vertices
    4. Combine MST + matching edges to form Eulerian multigraph (exactly two
       odd-degree vertices: S and T)
    5. Find Eulerian path from S to T, then shortcut to Hamiltonian path

    The algorithm provides a theoretical guarantee that the resulting path length
    is at most 5/3 of the optimal S-T Path TSP tour.

    Each block has two endpoints (entrance and exit). For MST purposes, we treat
    each endpoint as a vertex but track which block they belong to. When building
    the final tour, we need to decide both sequence AND direction for each block.
    """

    # Special vertex IDs for start and end terminals
    START_VERTEX_ID: int = -1  # Reserved ID for S terminal
    END_VERTEX_ID: int = -2  # Reserved ID for T terminal

    DEFAULT_N_CANDIDATES: int = 2  # For finding closest to origin (start)
    DEFAULT_M_CANDIDATES: int = 2  # For finding farthest from origin (end)

    supports_end_point: bool = True

    def __init__(self) -> None:
        """Initialize the Christofides-Serdyukov strategy."""
        super().__init__()
        self._start_point: Optional[tuple[float, float]] = None
        self._end_point: Optional[tuple[float, float]] = None

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "Christofides-Serdyukov S-T Path (5/3 approx)"

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[Tuple[float, float]] = None,
        end_point: Optional[Tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Optimize using Christofides-Serdyukov algorithm for S-T Path.

        When both ``initial_position`` and ``end_point`` are provided (e.g. by
        the parallel ensemble, which enumerates candidate terminal combinations
        itself), they are used as the fixed S/T terminals for a single S-T path
        optimization. When omitted, candidate terminals are derived from the
        block endpoints (nearest-to-origin starts, farthest-from-origin ends)
        and every start/end combination is evaluated, keeping the best result.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Fixed starting point (S terminal) as (x, y) tuple.
                If None, start candidates are derived from block endpoints.
            end_point: Fixed ending point (T terminal) as (x, y) tuple.
                If None, end candidates are derived from block endpoints.

        Returns:
            OptimizationResult with optimized traversal order from start_point
            to end_point.
        """
        self._logger.info(f"Running {self.name} on {len(blocks)} blocks")

        if not blocks:
            start = initial_position if initial_position is not None else (0.0, 0.0)
            return OptimizationResult(
                traverse_order=(),
                connections=(),
                total_travel_distance=0.0,
                initial_position=start,
            )

        # Build candidate terminal lists. Explicit terminals (from callers such
        # as the parallel ensemble) are used as-is; otherwise derive candidates
        # from block endpoints as a standalone fallback.
        if initial_position is not None and end_point is not None:
            start_candidates: List[Tuple[Tuple[float, float], int, bool, float]] = [
                (initial_position, -1, False, 0.0)
            ]
            end_candidates: List[Tuple[Tuple[float, float], int, bool, float]] = [
                (end_point, -1, True, 0.0)
            ]
        else:
            start_candidates = list(
                self._find_nearest_origin_endpoints(
                    blocks, origin=(0.0, 0.0), n_candidates=self.DEFAULT_N_CANDIDATES
                )
            )
            end_candidates = list(
                self._find_farthest_origin_endpoints(
                    blocks, origin=(0.0, 0.0), n_candidates=self.DEFAULT_M_CANDIDATES
                )
            )
            if initial_position is not None:
                start_candidates = [(initial_position, -1, False, 0.0)]
            if end_point is not None:
                end_candidates = [(end_point, -1, True, 0.0)]

        if len(blocks) == 1:
            return self._optimize_single_block(blocks, start_candidates[0][0], end_candidates[0][0])

        if len(blocks) == 2:
            return self._optimize_two_blocks(blocks, start_candidates[0][0], end_candidates[0][0])

        best_result: Optional[OptimizationResult] = None

        # Try combinations of start and end endpoint candidates
        for start_entry, start_block_idx, start_is_exit, _ in start_candidates:
            for end_entry, end_block_idx, end_is_exit, _ in end_candidates:
                if start_block_idx == end_block_idx and start_block_idx != -1 and len(blocks) > 1:
                    # Can't use same block as both entry and exit unless it's the only one
                    continue

                result = self._optimize_with_terminals(
                    blocks,
                    actual_start_point=start_entry,
                    actual_end_point=end_entry,
                )

                if (
                    best_result is None
                    or result.total_travel_distance < best_result.total_travel_distance
                ):
                    best_result = result
                    self._logger.debug(
                        f"New best Christofides path: {result.total_travel_distance:.3f} "
                        f"from candidate ({start_block_idx}, {'exit' if start_is_exit else 'entrance'}) "
                        f"to ({end_block_idx}, {'exit' if end_is_exit else 'entrance'})"
                    )

        if best_result is None:  # pragma: no cover
            raise OptimizationError("Failed to find valid Christofides S-T path")

        return best_result

    def _optimize_with_terminals(
        self,
        blocks: List[MacroBlock],
        actual_start_point: Tuple[float, float],
        actual_end_point: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize with specific start and end terminal points.

        This is the core optimization that builds the MST + matching and finds
        the S-T path through all blocks.

        Args:
            blocks: List of MacroBlocks to optimize.
            actual_start_point: The actual starting coordinate for this candidate.
            actual_end_point: The actual ending coordinate for this candidate.

        Returns:
            OptimizationResult for this terminal configuration.
        """
        self._start_point = actual_start_point
        self._end_point = actual_end_point

        vertices = self._create_vertices(blocks, actual_start_point, actual_end_point)
        start_vertex = self.START_VERTEX_ID
        end_vertex = self.END_VERTEX_ID

        mst_edges = self._build_mst_prim(vertices, start_vertex)

        wrong_parity_vertices = self._find_wrong_parity_vertices(
            mst_edges, vertices, start_vertex, end_vertex
        )

        matching_edges = self._greedy_perfect_matching(wrong_parity_vertices, vertices)

        eulerian_edges = list(mst_edges) + matching_edges

        eulerian_path = self._build_eulerian_path(eulerian_edges, start_vertex, vertices)

        hamiltonian_sequence = self._euler_to_hamiltonian_shortcut_st_path(
            eulerian_path, blocks, actual_end_point
        )

        tour = self._create_traverse_order_st_path(
            hamiltonian_sequence, blocks, actual_start_point, actual_end_point
        )

        connections = self._build_connections(blocks, tour, actual_start_point)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=tuple(tour),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=actual_start_point,
        )

    def _optimize_single_block(
        self,
        blocks: List[MacroBlock],
        start_point: Tuple[float, float],
        end_point: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize case with single block for S-T path.

        Args:
            blocks: Single-block list.
            start_point: Fixed starting point as (x, y).
            end_point: Fixed ending point as (x, y).

        Returns:
            OptimizationResult for single block from start_point to end_point.
        """
        block = blocks[0]

        # Evaluate all four combinations: entry direction and exit direction
        # We need to go from start_point to some entry of the block,
        # traverse it, then go to end_point

        candidates: List[Tuple[float, bool]] = []  # (cost, reversed)

        for entrance_is_exit in [False, True]:
            if entrance_is_exit:
                entry_coord = (block.exit.x, block.exit.y)
                exit_coord = (block.entrance.x, block.entrance.y)
            else:
                entry_coord = (block.entrance.x, block.entrance.y)
                exit_coord = (block.exit.x, block.exit.y)

            cost_to_entry = math.sqrt(
                (entry_coord[0] - start_point[0]) ** 2 + (entry_coord[1] - start_point[1]) ** 2
            )
            cost_from_exit = math.sqrt(
                (end_point[0] - exit_coord[0]) ** 2 + (end_point[1] - exit_coord[1]) ** 2
            )
            total_cost = cost_to_entry + cost_from_exit
            candidates.append((total_cost, entrance_is_exit))

        candidates.sort(key=lambda x: x[0])
        best_cost, best_reversed = candidates[0]

        if best_reversed:
            tour_state = BlockTraverseState(
                block_id=block.block_id,
                reversed=True,
                entrance=(block.exit.x, block.exit.y),
                exit=(block.entrance.x, block.entrance.y),
            )
        else:
            tour_state = BlockTraverseState(
                block_id=block.block_id,
                reversed=False,
                entrance=(block.entrance.x, block.entrance.y),
                exit=(block.exit.x, block.exit.y),
            )

        connections = self._build_connections(blocks, [tour_state], start_point)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=(tour_state,),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_point,
        )

    def _optimize_two_blocks(
        self,
        blocks: List[MacroBlock],
        start_point: Tuple[float, float],
        end_point: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize case with two blocks for S-T path.

        Args:
            blocks: Two-block list.
            start_point: Fixed starting point as (x, y).
            end_point: Fixed ending point as (x, y).

        Returns:
            OptimizationResult for two blocks from start_point to end_point.
        """
        best_tour: Optional[list[BlockTraverseState]] = None
        best_distance = float("inf")

        # Try all orderings and orientations of the two blocks
        for first_idx, second_idx in [(0, 1), (1, 0)]:
            for first_rev in [False, True]:
                for second_rev in [False, True]:
                    tour = self._try_two_block_configuration(
                        blocks, first_idx, first_rev, second_idx, second_rev
                    )
                    distance = self._calculate_st_path_distance(
                        tour, blocks, start_point, end_point
                    )
                    if distance < best_distance:
                        best_distance = distance
                        best_tour = tour

        if best_tour is None:  # pragma: no cover
            raise OptimizationError("Failed to find valid two-block path")

        connections = self._build_connections(blocks, best_tour, start_point)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=tuple(best_tour),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_point,
        )

    def _try_two_block_configuration(
        self,
        blocks: List[MacroBlock],
        first_idx: int,
        first_rev: bool,
        second_idx: int,
        second_rev: bool,
    ) -> List[BlockTraverseState]:
        """Try a specific configuration for two blocks.

        Args:
            blocks: Two-block list.
            first_idx: Index of first block in sequence.
            first_rev: Whether to traverse first block in reverse.
            second_idx: Index of second block in sequence.
            second_rev: Whether to traverse second block in reverse.

        Returns:
            List of BlockTraverseState for this configuration.
        """
        tour: List[BlockTraverseState] = []

        first_block = blocks[first_idx]
        if first_rev:
            tour.append(
                BlockTraverseState(
                    block_id=first_block.block_id,
                    reversed=True,
                    entrance=(first_block.exit.x, first_block.exit.y),
                    exit=(first_block.entrance.x, first_block.entrance.y),
                )
            )
        else:
            tour.append(
                BlockTraverseState(
                    block_id=first_block.block_id,
                    reversed=False,
                    entrance=(first_block.entrance.x, first_block.entrance.y),
                    exit=(first_block.exit.x, first_block.exit.y),
                )
            )

        second_block = blocks[second_idx]
        if second_rev:
            tour.append(
                BlockTraverseState(
                    block_id=second_block.block_id,
                    reversed=True,
                    entrance=(second_block.exit.x, second_block.exit.y),
                    exit=(second_block.entrance.x, second_block.entrance.y),
                )
            )
        else:
            tour.append(
                BlockTraverseState(
                    block_id=second_block.block_id,
                    reversed=False,
                    entrance=(second_block.entrance.x, second_block.entrance.y),
                    exit=(second_block.exit.x, second_block.exit.y),
                )
            )

        return tour

    def _calculate_st_path_distance(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
        start_point: Tuple[float, float],
        end_point: Tuple[float, float],
    ) -> float:
        """Calculate total S-T path distance for a tour.

        Args:
            tour: Traverse order.
            blocks: All macro blocks.
            start_point: Fixed starting point.
            end_point: Fixed ending point.

        Returns:
            Total travel distance from start_point through all blocks to end_point.
        """
        if not tour:
            return math.sqrt(
                (end_point[0] - start_point[0]) ** 2 + (end_point[1] - start_point[1]) ** 2
            )

        # Distance from start to first block entrance
        first_state = tour[0]
        distance = math.sqrt(
            (first_state.entrance[0] - start_point[0]) ** 2
            + (first_state.entrance[1] - start_point[1]) ** 2
        )

        # Distance between blocks
        for i in range(len(tour) - 1):
            curr_exit = tour[i].exit
            next_entrance = tour[i + 1].entrance
            distance += math.sqrt(
                (next_entrance[0] - curr_exit[0]) ** 2 + (next_entrance[1] - curr_exit[1]) ** 2
            )

        # Distance from last block exit to end_point
        last_state = tour[-1]
        distance += math.sqrt(
            (end_point[0] - last_state.exit[0]) ** 2 + (end_point[1] - last_state.exit[1]) ** 2
        )

        return distance

    def _create_vertices(
        self,
        blocks: List[MacroBlock],
        start_point: Tuple[float, float],
        end_point: Tuple[float, float],
    ) -> Dict[int, tuple[float, float, int, bool]]:
        """Create vertex mapping from block endpoints plus S and T terminals.

        Args:
            blocks: All macro blocks.
            start_point: Fixed starting point as (x, y).
            end_point: Fixed ending point as (x, y).

        Returns:
            Dictionary mapping vertex_id to (x, y, block_index, is_exit).
            Special IDs: START_VERTEX_ID (-1) for S, END_VERTEX_ID (-2) for T.
        """
        vertices: Dict[int, tuple[float, float, int, bool]] = {}

        # Add start and end terminals with special IDs
        vertices[self.START_VERTEX_ID] = (start_point[0], start_point[1], -1, False)
        vertices[self.END_VERTEX_ID] = (end_point[0], end_point[1], -2, True)

        vid = 0

        for i, block in enumerate(blocks):
            vertices[vid] = (block.entrance.x, block.entrance.y, i, False)
            vid += 1
            vertices[vid] = (block.exit.x, block.exit.y, i, True)
            vid += 1

        return vertices

    def _build_mst_prim(
        self,
        vertices: Dict[int, tuple[float, float, int, bool]],
        start_vertex: int,
    ) -> List[tuple[int, int]]:
        """Build Minimum Spanning Tree using Prim's algorithm.

        Args:
            vertices: All vertices in the graph (including S and T terminals).
            start_vertex: Vertex ID to start from (should be START_VERTEX_ID).

        Returns:
            List of edges (u, v) forming the MST.
        """
        if not vertices:
            return []

        in_mst = {start_vertex}
        mst_edges: List[Tuple[int, int]] = []
        heap: List[Tuple[float, int, int]] = []

        for vid in vertices:
            if vid != start_vertex:
                dist = self._vertex_distance(vertices[start_vertex], vertices[vid])
                heap.append((dist, start_vertex, vid))

        import heapq

        heapq.heapify(heap)

        while heap and len(in_mst) < len(vertices):
            dist, u, v = heapq.heappop(heap)

            if v in in_mst:
                continue

            in_mst.add(v)
            mst_edges.append((u, v))

            for vid in vertices:
                if vid not in in_mst:
                    new_dist = self._vertex_distance(vertices[v], vertices[vid])
                    heapq.heappush(heap, (new_dist, v, vid))

        return mst_edges

    def _vertex_distance(
        self,
        v1: Tuple[float, float, int, bool],
        v2: Tuple[float, float, int, bool],
    ) -> float:
        """Calculate Euclidean distance between two vertices.

        Args:
            v1: First vertex (x, y, block_idx, is_exit).
            v2: Second vertex (x, y, block_idx, is_exit).

        Returns:
            Euclidean distance between the two vertices.
        """
        return math.sqrt((v2[0] - v1[0]) ** 2 + (v2[1] - v1[1]) ** 2)

    def _find_wrong_parity_vertices(
        self,
        mst_edges: List[Tuple[int, int]],
        vertices: Dict[int, tuple[float, float, int, bool]],
        start_vertex: int,
        end_vertex: int,
    ) -> List[int]:
        """Find vertices with "wrong" parity for S-T Path TSP.

        For standard block endpoints: add to set O if MST degree is odd.
        For start_point vertex: add to set O if MST degree is even.
        For end_point vertex: add to set O if MST degree is even.

        This ensures that after adding the matching edges, exactly S and T
        will have odd degree (all other vertices even), enabling an Eulerian
        path from S to T.

        Args:
            mst_edges: Edges of the MST.
            vertices: All vertices including S and T terminals.
            start_vertex: Vertex ID of start terminal (START_VERTEX_ID).
            end_vertex: Vertex ID of end terminal (END_VERTEX_ID).

        Returns:
            List of vertex IDs that need to be matched ("wrong parity" set O).
        """
        degree: Dict[int, int] = dict.fromkeys(vertices, 0)

        for u, v in mst_edges:
            degree[u] += 1
            degree[v] += 1

        wrong_parity: List[int] = []

        for vid, deg in degree.items():
            if vid == start_vertex or vid == end_vertex:
                # S and T terminals: add if degree is even (should be odd)
                if deg % 2 == 0:
                    wrong_parity.append(vid)
            else:
                # Block endpoints: add if degree is odd (should be even)
                if deg % 2 == 1:
                    wrong_parity.append(vid)

        return wrong_parity

    def _greedy_perfect_matching(
        self,
        odd_vertices: List[int],
        vertices: Dict[int, tuple[float, float, int, bool]],
    ) -> List[tuple[int, int]]:
        """Compute minimum-weight perfect matching on "wrong parity" vertices.

        Uses a simplified greedy approach: iteratively pair the closest
        unmatched vertices. This is not optimal but provides a valid
        perfect matching with reasonable quality.

        Args:
            odd_vertices: List of vertex IDs with wrong parity (set O).
            vertices: All vertices for distance calculations.

        Returns:
            List of edges (u, v) forming the matching.
        """
        if not odd_vertices:
            return []

        remaining = set(odd_vertices)
        matching_edges: List[Tuple[int, int]] = []

        while remaining:
            u = next(iter(remaining))
            remaining.remove(u)

            best_v = -1
            best_dist = float("inf")

            for v in remaining:
                dist = self._vertex_distance(vertices[u], vertices[v])
                if dist < best_dist:
                    best_dist = dist
                    best_v = v

            if best_v != -1:
                remaining.remove(best_v)
                matching_edges.append((u, best_v))

        return matching_edges

    def _build_eulerian_path(
        self,
        edges: List[Tuple[int, int]],
        start_vertex: int,
        vertices: Dict[int, tuple[float, float, int, bool]],
    ) -> List[int]:
        """Build Eulerian path from S to T using Hierholzer's algorithm.

        Because of the parity adjustment in Hoogeveen's method, the multigraph
        (MST + Matching) has exactly two odd-degree vertices: S and T.
        Starting from S, Hierholzer's algorithm will naturally terminate at T.

        Args:
            edges: Combined MST + matching edges forming Eulerian multigraph.
            start_vertex: Vertex ID to start the path from (should be START_VERTEX_ID).
            vertices: All vertices for adjacency lookup.

        Returns:
            List of vertex IDs in Eulerian path order from S to T.
        """
        if not edges:
            return [start_vertex]

        adjacency: Dict[int, list[int]] = {vid: [] for vid in vertices}
        edge_count: Dict[tuple[int, int], int] = {}

        for u, v in edges:
            adjacency[u].append(v)
            adjacency[v].append(u)
            edge_count[(u, v)] = edge_count.get((u, v), 0) + 1
            edge_count[(v, u)] = edge_count.get((v, u), 0) + 1

        stack: List[int] = [start_vertex]
        path: List[int] = []

        while stack:
            current = stack[-1]

            if adjacency[current]:
                next_v = adjacency[current].pop()
                adjacency[next_v].remove(current)

                edge_key = (current, next_v)
                edge_count[edge_key] -= 1

                stack.append(next_v)
            else:
                path.append(stack.pop())

        # Path is built in reverse order; since we start from S and end at T,
        # the reversal gives us the correct Eulerian path
        return list(reversed(path))

    def _euler_to_hamiltonian_shortcut_st_path(
        self,
        eulerian_path: List[int],
        blocks: List[MacroBlock],
        end_point: Tuple[float, float],
    ) -> List[tuple[int, bool]]:
        """Convert Eulerian path to Hamiltonian S-T path by skipping visited nodes.

        When traversing the Eulerian path from S to T, we skip vertices that belong
        to a block already visited. For each block, we determine whether to traverse
        it forward or in reverse based on entry direction. The last vertex in the
        sequence should be T (end_point), which is not a block endpoint.

        Args:
            eulerian_path: List of vertex IDs in Eulerian path order from S to T.
            blocks: All macro blocks for state lookups.
            end_point: Fixed ending point as (x, y).

        Returns:
            List of (block_idx, reversed) tuples representing the Hamiltonian S-T path.
        """
        visited_blocks = set()
        hamiltonian: List[Tuple[int, bool]] = []
        prev_vertex: Optional[int] = None

        # The Eulerian path starts with S and ends with T
        num_vertices = len(eulerian_path)

        for i in range(num_vertices):
            vid = eulerian_path[i]

            x, y, block_idx, is_exit = self._get_vertex_info_st(vid, blocks)

            # Skip the start vertex (S) - it's not a block
            if block_idx == -1:
                continue

            # Skip T (end terminal) and already visited blocks
            if block_idx == -2 or block_idx in visited_blocks:
                continue

            should_reverse = False

            if prev_vertex is None:
                # First real block after S: determine direction based on entry from S
                # If we enter at an exit point (is_exit=True), reverse the traversal
                should_reverse = self._determine_reversal_for_first_block(vid, blocks)
            else:
                _, _, prev_block_idx, _ = self._get_vertex_info_st(prev_vertex, blocks)

                entry_at_prev: Tuple[float, float]
                if prev_block_idx == block_idx:  # pragma: no cover
                    # Same block (shouldn't happen in shortcutting normally)
                    continue
                elif prev_block_idx == -1:  # pragma: no cover
                    # Previous was S terminal
                    entry_at_prev = self._get_start_coords()
                else:
                    entry_at_prev = self._get_vertex_coords(prev_vertex, blocks)

                dist_to_entrance = math.sqrt(
                    (blocks[block_idx].entrance.x - entry_at_prev[0]) ** 2
                    + (blocks[block_idx].entrance.y - entry_at_prev[1]) ** 2
                )
                dist_to_exit = math.sqrt(
                    (blocks[block_idx].exit.x - entry_at_prev[0]) ** 2
                    + (blocks[block_idx].exit.y - entry_at_prev[1]) ** 2
                )

                if is_exit:
                    should_reverse = False
                else:
                    should_reverse = dist_to_exit < dist_to_entrance

            visited_blocks.add(block_idx)
            hamiltonian.append((block_idx, should_reverse))
            prev_vertex = vid

        return hamiltonian

    def _determine_reversal_for_first_block(
        self,
        first_vid: int,
        blocks: List[MacroBlock],
    ) -> bool:
        """Determine whether to reverse the first block based on entry from S.

        When we enter a block from S at a particular endpoint, we need to decide
        if that entry point is an exit (meaning we'd be entering "backwards" and
        should reverse) or entrance (traverse forward).

        Args:
            first_vid: Vertex ID of first block endpoint.
            blocks: All macro blocks.

        Returns:
            True if block should be traversed in reverse.
        """
        _, _, block_idx, is_exit = self._get_vertex_info_st(first_vid, blocks)

        # If the Eulerian path hits an exit point as entry, we need to traverse
        # the block in reverse (enter at exit, go backwards to entrance)
        if is_exit:
            return True

        return False

    def _get_vertex_info_st(
        self,
        vid: int,
        blocks: List[MacroBlock],
    ) -> Tuple[float, float, int, bool]:
        """Get vertex information from a vertex ID including S and T terminals.

        Args:
            vid: Vertex ID. Special values: START_VERTEX_ID (-1) for S,
                END_VERTEX_ID (-2) for T.
            blocks: All macro blocks to find the corresponding endpoint.

        Returns:
            Tuple of (x, y, block_index, is_exit).
            - For S terminal: returns start_point coords with block_idx=-1
            - For T terminal: returns end_point coords with block_idx=-2
            - For block endpoints: standard behavior
        """
        if vid == self.START_VERTEX_ID:
            sp = self._get_start_coords()
            return (sp[0], sp[1], -1, False)
        elif vid == self.END_VERTEX_ID:
            ep = self._get_end_coords()
            return (ep[0], ep[1], -2, True)

        num_endpoints = len(blocks) * 2

        if vid < 0 or vid >= num_endpoints:
            return (0.0, 0.0, -1, False)

        block_idx = vid // 2
        is_exit = (vid % 2) == 1

        block = blocks[block_idx]
        if is_exit:
            return (block.exit.x, block.exit.y, block_idx, True)
        else:
            return (block.entrance.x, block.entrance.y, block_idx, False)

    def _get_start_coords(self) -> Tuple[float, float]:
        """Get the coordinates of the start terminal.

        Returns:
            Tuple of (x, y) coordinates for the S terminal.
        """
        if self._start_point is not None:
            return self._start_point
        return (0.0, 0.0)

    def _get_end_coords(self) -> Tuple[float, float]:
        """Get the coordinates of the end terminal.

        Returns:
            Tuple of (x, y) coordinates for the T terminal.
        """
        if self._end_point is not None:
            return self._end_point
        return (0.0, 0.0)

    def _get_vertex_coords(
        self,
        vid: int,
        blocks: List[MacroBlock],
    ) -> Tuple[float, float]:
        """Get coordinates of a vertex.

        Args:
            vid: Vertex ID.
            blocks: All macro blocks.

        Returns:
            Tuple of (x, y) coordinates.
        """
        x, y, _, _ = self._get_vertex_info_st(vid, blocks)
        return (x, y)

    def _create_traverse_order_st_path(
        self,
        hamiltonian_sequence: List[Tuple[int, bool]],
        blocks: List[MacroBlock],
        start_point: Tuple[float, float],
        end_point: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Create BlockTraverseState list from Hamiltonian S-T path sequence.

        Args:
            hamiltonian_sequence: List of (block_idx, reversed) tuples.
            blocks: All macro blocks for coordinate lookups.
            start_point: Fixed starting point as (x, y).
            end_point: Fixed ending point as (x, y).

        Returns:
            List of BlockTraverseState objects forming path from start to end.
        """
        if not hamiltonian_sequence:
            return []

        first_block_idx, _ = hamiltonian_sequence[0]
        first_block = blocks[first_block_idx]

        # Determine actual reversal for first block based on distance from start_point
        dist_to_entrance_first = math.sqrt(
            (first_block.entrance.x - start_point[0]) ** 2
            + (first_block.entrance.y - start_point[1]) ** 2
        )
        dist_to_exit_first = math.sqrt(
            (first_block.exit.x - start_point[0]) ** 2 + (first_block.exit.y - start_point[1]) ** 2
        )

        # Choose the entry point that is closer to start_point
        if dist_to_entrance_first <= dist_to_exit_first:
            actual_first_reversed = False
        else:
            actual_first_reversed = True

        tour: List[BlockTraverseState] = []

        for block_idx, _sequence_reversed in hamiltonian_sequence:
            block = blocks[block_idx]

            if block_idx == first_block_idx:
                # First block - use the actual reversal based on start_point distance
                if actual_first_reversed:
                    state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=True,
                        entrance=(block.exit.x, block.exit.y),
                        exit=(block.entrance.x, block.entrance.y),
                    )
                else:
                    state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=False,
                        entrance=(block.entrance.x, block.entrance.y),
                        exit=(block.exit.x, block.exit.y),
                    )
            else:
                prev_state = tour[-1]
                entry_point = prev_state.exit

                dist_to_entrance = math.sqrt(
                    (block.entrance.x - entry_point[0]) ** 2
                    + (block.entrance.y - entry_point[1]) ** 2
                )
                dist_to_exit = math.sqrt(
                    (block.exit.x - entry_point[0]) ** 2 + (block.exit.y - entry_point[1]) ** 2
                )

                if dist_to_entrance <= dist_to_exit:
                    state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=False,
                        entrance=(block.entrance.x, block.entrance.y),
                        exit=(block.exit.x, block.exit.y),
                    )
                else:
                    state = BlockTraverseState(
                        block_id=block.block_id,
                        reversed=True,
                        entrance=(block.exit.x, block.exit.y),
                        exit=(block.entrance.x, block.entrance.y),
                    )

            tour.append(state)

        return tour


class SimulatedAnnealingStrategy(OptimizationStrategy):
    """Simulated Annealing algorithm for TSP optimization.

    This strategy implements Simulated Annealing, a global search technique that
    can escape local minima by accepting worse solutions with probability that
    decreases over time. The algorithm:

    1. Start with an initial tour (nearest neighbor heuristic)
    2. Initialize temperature T
    3. For each temperature level:
       - Generate random neighbor of current solution (segment reversal or block swap)
       - Calculate delta = new_cost - current_cost
       - If delta < 0: accept new solution
       - If delta > 0: accept with probability exp(-delta/T)
    4. Reduce temperature according to cooling schedule
    5. Repeat until stopping criteria met

    Key parameters:
        Initial temperature: 10000
        Cooling rate: 0.9995
        Iterations per temperature: 50
        Minimum temperature (stopping): 1e-8

    Neighbor generation:
        - With 70% probability: random segment reversal (2-opt style)
        - With 30% probability: swap two random blocks in tour
    """

    DEFAULT_INITIAL_TEMPERATURE: float = 8000.0
    DEFAULT_COOLING_RATE: float = 0.6
    DEFAULT_ITERATIONS_PER_TEMP: int = 50
    DEFAULT_MIN_TEMPERATURE: float = 1e-4

    def __init__(
        self,
        initial_temperature: float = DEFAULT_INITIAL_TEMPERATURE,
        cooling_rate: float = DEFAULT_COOLING_RATE,
        iterations_per_temp: int = DEFAULT_ITERATIONS_PER_TEMP,
        min_temperature: float = DEFAULT_MIN_TEMPERATURE,
        seed: Optional[int] = None,
    ) -> None:
        """Initialize the Simulated Annealing strategy.

        Args:
            initial_temperature: Starting temperature for SA. Default 10000.
            cooling_rate: Temperature multiplier per level (0 < rate < 1). Default 0.9995.
            iterations_per_temp: Iterations at each temperature level. Default 50.
            min_temperature: Stopping criterion temperature. Default 1e-8.
            seed: Explicit random seed. ``None`` (the default) derives one from the
                layer itself via :func:`stable_strategy_seed`, which is what keeps
                shop output reproducible; pass a number to re-roll a tour by hand.
        """
        super().__init__()
        self._initial_temperature = initial_temperature
        self._cooling_rate = cooling_rate
        self._iterations_per_temp = iterations_per_temp
        self._min_temperature = min_temperature
        self._seed = seed

    DEFAULT_N_CANDIDATES: int = 2

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "Simulated Annealing"

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[tuple[float, float]] = None,
        end_point: Optional[tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Optimize using Simulated Annealing algorithm.

        When no initial_position is specified, this method evaluates multiple
        candidate starting points (the N closest endpoints to origin) and selects
        the one that yields minimum total travel distance.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Starting position for optimization. If None,
                uses the closest endpoint to origin as starting point.
            end_point: Ignored by this strategy (accepted for interface parity).

        Returns:
            OptimizationResult with optimized traversal order.
        """
        # Reseed from the work itself, every call: identical input -> identical
        # tour (and therefore identical PLT bytes). See stable_strategy_seed.
        self._reseed_for_run(blocks, initial_position, end_point)
        self._logger.info(f"Running {self.name} on {len(blocks)} blocks")

        if not blocks:
            return OptimizationResult(
                traverse_order=(),
                connections=(),
                total_travel_distance=0.0,
                initial_position=None,
            )

        if initial_position is not None:
            start_pos = initial_position
            candidates = [(start_pos, -1, False, 0.0)]
        else:
            # Find N closest endpoints to origin and evaluate each
            candidates = self._find_nearest_origin_endpoints(
                blocks, origin=(0.0, 0.0), n_candidates=self.DEFAULT_N_CANDIDATES
            )
            self._logger.debug(f"Evaluating {len(candidates)} starting candidates")

        best_result: Optional[OptimizationResult] = None

        for start_pos, _first_block_idx, _start_at_exit, _dist in candidates:
            candidate_result = self._optimize_from_start(blocks, start_pos)

            if (
                best_result is None
                or candidate_result.total_travel_distance < best_result.total_travel_distance
            ):
                best_result = candidate_result
                self._logger.debug(
                    f"New best: distance={candidate_result.total_travel_distance:.3f} from start at {start_pos}"
                )

        return best_result  # type: ignore[return-value]

    def _optimize_from_start(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize starting from a specific position.

        Args:
            blocks: List of MacroBlocks to optimize.
            start_pos: Starting position for optimization.

        Returns:
            OptimizationResult with optimized traversal order.
        """
        if len(blocks) == 1:
            return self._optimize_single_block(blocks, start_pos)

        tour = self._generate_initial_tour(blocks, start_pos)

        if len(tour) < 4:
            connections = self._build_connections(blocks, tour, start_pos)
            total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)
            return OptimizationResult(
                traverse_order=tuple(tour),
                connections=connections,
                total_travel_distance=total_distance,
                initial_position=start_pos,
            )

        current_tour = list(tour)
        current_cost = self._calculate_tour_distance(current_tour, blocks)

        best_tour = list(current_tour)
        best_cost = current_cost

        temperature = self._initial_temperature

        while temperature > self._min_temperature:
            for _ in range(self._iterations_per_temp):
                neighbor = self._generate_neighbor(list(current_tour))
                neighbor_cost = self._calculate_tour_distance(neighbor, blocks)

                delta = neighbor_cost - current_cost

                if delta < 0 or self._acceptance_probability(delta, temperature):
                    current_tour = neighbor
                    current_cost = neighbor_cost

                    if current_cost < best_cost:
                        best_tour = list(current_tour)
                        best_cost = current_cost

            temperature *= self._cooling_rate

        connections = self._build_connections(blocks, best_tour, start_pos)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=tuple(best_tour),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_pos,
        )

    def _generate_initial_tour(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Build initial tour using nearest neighbor heuristic.

        This provides a reasonable starting point for the SA algorithm.

        Args:
            blocks: All macro blocks.
            start_pos: Starting position.

        Returns:
            Initial traverse order from greedy construction.
        """
        unvisited = set(range(len(blocks)))
        tour: List[BlockTraverseState] = []
        current_pos = start_pos

        while unvisited:
            best_block_idx = -1
            best_cost = float("inf")
            best_reversed = False

            for block_idx in unvisited:
                block = blocks[block_idx]
                cost, reversed_flag = self._calculate_block_cost(
                    current_pos,
                    (block.entrance.x, block.entrance.y),
                    (block.exit.x, block.exit.y),
                )

                if cost < best_cost:
                    best_cost = cost
                    best_block_idx = block_idx
                    best_reversed = reversed_flag

            block = blocks[best_block_idx]
            if best_reversed:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=True,
                    entrance=(block.exit.x, block.exit.y),
                    exit=(block.entrance.x, block.entrance.y),
                )
                current_pos = (block.entrance.x, block.entrance.y)
            else:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )
                current_pos = (block.exit.x, block.exit.y)

            tour.append(traverse_state)
            unvisited.remove(best_block_idx)

        return tour

    def _calculate_tour_distance(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
    ) -> float:
        """Calculate total travel distance of a tour.

        Args:
            tour: Traverse order to evaluate.
            blocks: All macro blocks for coordinate lookups.

        Returns:
            Total Euclidean distance traveling through all blocks in the tour.
        """
        if not tour:
            return 0.0

        total_distance = 0.0

        for i in range(len(tour) - 1):
            current_exit = tour[i].exit
            next_entrance = tour[i + 1].entrance
            dist = math.sqrt(
                (next_entrance[0] - current_exit[0]) ** 2
                + (next_entrance[1] - current_exit[1]) ** 2
            )
            total_distance += dist

        return total_distance

    def _generate_neighbor(self, tour: List[BlockTraverseState]) -> List[BlockTraverseState]:
        """Generate a neighboring solution via segment reversal or block swap.

        With 70% probability: random segment reversal (2-opt style)
        With 30% probability: swap two random blocks in tour

        Args:
            tour: Current traverse order.

        Returns:
            New traverse order as a neighbor of the input.
        """
        new_tour = list(tour)

        if len(new_tour) < 2:
            return new_tour

        if self._rng.random() < 0.7:
            i = self._rng.randint(0, len(new_tour) - 1)
            j = self._rng.randint(i + 1, len(new_tour))
            new_tour[i:j] = reversed(new_tour[i:j])
        else:
            idx1 = self._rng.randint(0, len(new_tour) - 1)
            idx2 = self._rng.randint(0, len(new_tour) - 1)
            if idx1 != idx2:
                new_tour[idx1], new_tour[idx2] = new_tour[idx2], new_tour[idx1]

        return new_tour

    def _acceptance_probability(self, delta: float, temperature: float) -> bool:
        """Calculate Metropolis acceptance criterion.

        Determines whether to accept a worse solution based on the
        Metropolis criterion: P(accept) = exp(-delta/T)

        Args:
            delta: Cost difference (new_cost - current_cost). Positive means worse.
            temperature: Current temperature value.

        Returns:
            True if the worse solution should be accepted, False otherwise.
        """
        if temperature <= 0:
            return False
        probability = math.exp(-delta / temperature)
        return self._rng.random() < probability

    def _optimize_single_block(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize case with single block.

        Args:
            blocks: Single-block list.
            start_pos: Starting position for the optimization.

        Returns:
            OptimizationResult for single block.
        """
        block = blocks[0]

        cost_to_entrance = math.sqrt(
            (block.entrance.x - start_pos[0]) ** 2 + (block.entrance.y - start_pos[1]) ** 2
        )
        cost_to_exit = math.sqrt(
            (block.exit.x - start_pos[0]) ** 2 + (block.exit.y - start_pos[1]) ** 2
        )

        if cost_to_entrance <= cost_to_exit:
            tour_state = BlockTraverseState(
                block_id=block.block_id,
                reversed=False,
                entrance=(block.entrance.x, block.entrance.y),
                exit=(block.exit.x, block.exit.y),
            )
        else:
            tour_state = BlockTraverseState(
                block_id=block.block_id,
                reversed=True,
                entrance=(block.exit.x, block.exit.y),
                exit=(block.entrance.x, block.entrance.y),
            )

        connections = self._build_connections(blocks, [tour_state], start_pos)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=(tour_state,),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_pos,
        )


class GeneticAlgorithmStrategy(OptimizationStrategy):
    """Genetic Algorithm (GA) for TSP optimization.

    This strategy implements a genetic algorithm to find high-quality tours
    through MacroBlocks. The algorithm uses:

    - Chromosome encoding: permutation of block indices with direction bits
    - Fitness function: total travel distance (lower is better)
    - Selection: tournament selection (pick best of 3 random individuals)
    - Crossover: Order crossover (OX) preserving relative order from parents
    - Mutation: swap mutation and inversion mutation
    - Elitism: preserve top 2 solutions unchanged to next generation

    Default parameters:
        Population size: 20
        Generations: 30
        Mutation rate: 0.25
        Tournament size: 4
        Elitism count: 3
    """

    DEFAULT_POPULATION_SIZE: int = 20
    DEFAULT_GENERATIONS: int = 30
    DEFAULT_MUTATION_RATE: float = 0.25
    DEFAULT_TOURNAMENT_SIZE: int = 4
    DEFAULT_ELITISM_COUNT: int = 3

    def __init__(
        self,
        population_size: int = DEFAULT_POPULATION_SIZE,
        generations: int = DEFAULT_GENERATIONS,
        mutation_rate: float = DEFAULT_MUTATION_RATE,
        tournament_size: int = DEFAULT_TOURNAMENT_SIZE,
        elitism_count: int = DEFAULT_ELITISM_COUNT,
        seed: Optional[int] = None,
    ) -> None:
        """Initialize the Genetic Algorithm strategy.

        Args:
            population_size: Number of individuals in population. Default 50.
            generations: Number of generations to evolve. Default 100.
            mutation_rate: Probability of mutation per offspring. Default 0.15.
            tournament_size: Number of individuals in tournament selection. Default 3.
            elitism_count: Number of top individuals preserved each generation. Default 2.
            seed: Explicit random seed. ``None`` (the default) derives one from the
                layer itself via :func:`stable_strategy_seed`, which is what keeps
                shop output reproducible; pass a number to re-roll a tour by hand.
        """
        super().__init__()
        self._population_size = population_size
        self._generations = generations
        self._mutation_rate = mutation_rate
        self._tournament_size = tournament_size
        self._elitism_count = elitism_count
        self._seed = seed

    DEFAULT_N_CANDIDATES: int = 2

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "Genetic Algorithm"

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[tuple[float, float]] = None,
        end_point: Optional[tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Optimize using Genetic Algorithm.

        When no initial_position is specified, this method evaluates multiple
        candidate starting points (the N closest endpoints to origin) and selects
        the one that yields minimum total travel distance.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Starting position for optimization. If None,
                uses the closest endpoint to origin as starting point.
            end_point: Ignored by this strategy (accepted for interface parity).

        Returns:
            OptimizationResult with optimized traversal order.
        """
        # Reseed from the work itself, every call: identical input -> identical
        # tour (and therefore identical PLT bytes). See stable_strategy_seed.
        self._reseed_for_run(blocks, initial_position, end_point)
        self._logger.info(f"Running {self.name} on {len(blocks)} blocks")

        if not blocks:
            return OptimizationResult(
                traverse_order=(),
                connections=(),
                total_travel_distance=0.0,
                initial_position=None,
            )

        start_pos: Tuple[float, float]
        candidates: List[Tuple[tuple[float, float], int, bool, float]]

        if initial_position is not None:
            start_pos = initial_position
            candidates = [(start_pos, -1, False, 0.0)]
        else:
            # Find N closest endpoints to origin and evaluate each
            candidates = self._find_nearest_origin_endpoints(
                blocks, origin=(0.0, 0.0), n_candidates=self.DEFAULT_N_CANDIDATES
            )
            self._logger.debug(f"Evaluating {len(candidates)} starting candidates")

        best_result: Optional[OptimizationResult] = None

        for start_pos, _first_block_idx, _start_at_exit, _dist in candidates:
            candidate_result = self._optimize_from_start(blocks, start_pos)

            if (
                best_result is None
                or candidate_result.total_travel_distance < best_result.total_travel_distance
            ):
                best_result = candidate_result
                self._logger.debug(
                    f"New best: distance={candidate_result.total_travel_distance:.3f} from start at {start_pos}"
                )

        return best_result  # type: ignore[return-value]

    def _optimize_from_start(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize starting from a specific position.

        Args:
            blocks: List of MacroBlocks to optimize.
            start_pos: Starting position for optimization.

        Returns:
            OptimizationResult with optimized traversal order.
        """
        if len(blocks) == 1:
            return self._optimize_single_block(blocks, start_pos)

        tour = self._greedy_initial_tour(blocks, start_pos)
        if len(tour) < 4:
            connections = self._build_connections(blocks, tour, start_pos)
            total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)
            return OptimizationResult(
                traverse_order=tuple(tour),
                connections=connections,
                total_travel_distance=total_distance,
                initial_position=start_pos,
            )

        population = self._initialize_population(blocks, start_pos)

        best_chromosome: Optional[list[int]] = None
        best_fitness = float("inf")

        for _generation in range(self._generations):
            fitness_scores = [
                (chrom, self._calculate_fitness(chrom, blocks, start_pos)) for chrom in population
            ]

            fitness_scores.sort(key=lambda x: x[1])

            if fitness_scores[0][1] < best_fitness:
                best_fitness = fitness_scores[0][1]
                best_chromosome = list(fitness_scores[0][0])

            new_population: List[list[int]] = []

            for _ in range(self._elitism_count):
                if fitness_scores:
                    new_population.append(list(fitness_scores.pop(0)[0]))

            while len(new_population) < self._population_size:
                parent1 = self._tournament_selection(population, blocks, start_pos)
                parent2 = self._tournament_selection(population, blocks, start_pos)

                offspring = self._order_crossover(parent1, parent2)

                mutated_offspring = self._mutate(offspring)
                new_population.append(mutated_offspring)

            # Trim in case elitism + crossover produced more than population_size
            new_population = new_population[: self._population_size]

            population = new_population[: self._population_size]

        if best_chromosome is None and population:
            best_chromosome = min(
                population, key=lambda c: self._calculate_fitness(c, blocks, start_pos)
            )

        # At this point best_chromosome should be valid since we have blocks to optimize
        assert best_chromosome is not None, "Genetic algorithm failed to produce a valid chromosome"
        final_tour = self._create_tour_from_chromosome(best_chromosome, blocks, start_pos)

        # Apply 2-opt refinement to improve block ordering
        if len(final_tour) > 3:
            final_tour = self._two_opt_refinement(final_tour, blocks)

        connections = self._build_connections(blocks, final_tour, start_pos)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=tuple(final_tour),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_pos,
        )

    def _initialize_population(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[list[int]]:
        """Create random population of tours with direction assignments.

        Each chromosome is a list of integers where:
        - Positive values represent block indices traversed forward
        - Negative values represent block indices traversed in reverse

        Args:
            blocks: All macro blocks.
            start_pos: Starting position for the tour.

        Returns:
            List of chromosomes (tours with direction encoding).
        """
        population: List[list[int]] = []

        greedy_tour = self._greedy_initial_tour(blocks, start_pos)
        initial_chromosome = self._tour_to_chromosome(greedy_tour)
        population.append(initial_chromosome)

        for _ in range(self._population_size - 1):
            block_indices = list(range(len(blocks)))
            self._rng.shuffle(block_indices)

            chromosome: List[int] = []
            current_pos = start_pos

            for block_idx in block_indices:
                block = blocks[block_idx]

                dist_to_entrance = math.sqrt(
                    (block.entrance.x - current_pos[0]) ** 2
                    + (block.entrance.y - current_pos[1]) ** 2
                )
                dist_to_exit = math.sqrt(
                    (block.exit.x - current_pos[0]) ** 2 + (block.exit.y - current_pos[1]) ** 2
                )

                if dist_to_entrance <= dist_to_exit:
                    chromosome.append(block_idx)
                    current_pos = (block.exit.x, block.exit.y)
                else:
                    chromosome.append(-block_idx - 1)
                    current_pos = (block.entrance.x, block.entrance.y)

            population.append(chromosome)

        return population[: self._population_size]

    def _calculate_fitness(
        self,
        chromosome: List[int],
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> float:
        """Calculate total distance for a tour encoded in chromosome.

        Lower fitness (distance) is better for selection.

        Args:
            chromosome: Encoded tour with direction bits.
            blocks: All macro blocks for coordinate lookups.
            start_pos: Starting position for the tour.

        Returns:
            Total Euclidean distance through the tour including travel from start.
        """
        if not chromosome:
            return 0.0

        total_distance = 0.0
        current_pos: Tuple[float, float] = start_pos

        for _i, gene in enumerate(chromosome):
            block_idx, reversed_flag = self._decode_gene(gene)
            block = blocks[block_idx]

            entrance = (block.entrance.x, block.entrance.y)
            exit_coord = (block.exit.x, block.exit.y)

            entry_point = exit_coord if reversed_flag else entrance

            dist = math.sqrt(
                (entry_point[0] - current_pos[0]) ** 2 + (entry_point[1] - current_pos[1]) ** 2
            )
            total_distance += dist

            current_pos = entrance if reversed_flag else exit_coord

        return total_distance

    def _tournament_selection(
        self,
        population: List[list[int]],
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[int]:
        """Select parent using tournament selection.

        Randomly selects tournament_size individuals and returns the fittest.

        Args:
            population: Current population of chromosomes.
            blocks: All macro blocks for fitness evaluation.
            start_pos: Starting position for fitness calculation.

        Returns:
            Selected chromosome for crossover.
        """
        if not population:
            return []

        tournament_indices = self._rng.sample(
            range(len(population)), min(self._tournament_size, len(population))
        )

        best_idx = tournament_indices[0]
        best_fitness = self._calculate_fitness(population[best_idx], blocks, start_pos)

        for idx in tournament_indices[1:]:
            fitness = self._calculate_fitness(population[idx], blocks, start_pos)
            if fitness < best_fitness:
                best_fitness = fitness
                best_idx = idx

        return list(population[best_idx])

    def _order_crossover(self, parent1: List[int], parent2: List[int]) -> List[int]:
        """Order crossover (OX) between two parents.

        OX preserves relative order of genes from one parent in a segment,
        and fills the rest respecting the relative order from the other parent.

        Args:
            parent1: First parent chromosome.
            parent2: Second parent chromosome.

        Returns:
            Offspring chromosome with unique block indices.
        """
        n = len(parent1)
        if n < 2:
            return list(parent1)

        start = self._rng.randint(0, n - 1)
        end = self._rng.randint(start + 1, n)

        # Collect all block indices in the segment from parent1
        segment_set: Set[int] = set()
        for i in range(start, end):
            gene = parent1[i]
            block_idx, _ = self._decode_gene(gene)
            segment_set.add(block_idx)

        offspring: List[int] = []
        parent2_pos = 0

        for i in range(n):
            if start <= i < end:
                # Copy segment from parent1
                offspring.append(parent1[i])
            else:
                # Find next gene from parent2 not in segment_set
                #
                # Bound up front for the while-else fallback below. The loop body
                # reassigns the same value on its first iteration, so this changes
                # no reachable behaviour; it only removes a static-analysis path
                # where the fallback appends an unbound name.
                gene = parent2[parent2_pos]
                attempts = 0
                while attempts < n:
                    gene = parent2[parent2_pos]
                    block_idx, _ = self._decode_gene(gene)

                    if block_idx not in segment_set:
                        # Found a valid unused gene - append it and add to segment_set
                        offspring.append(gene)
                        segment_set.add(block_idx)
                        break

                    # Gene's block is already used, advance to next position with wrap-around
                    parent2_pos = (parent2_pos + 1) % n
                    attempts += 1
                else:  # pragma: no cover
                    # All genes checked but none unused - shouldn't happen with valid permutation,
                    # but fall back to current gene to avoid infinite loop
                    offspring.append(gene)

                parent2_pos = (parent2_pos + 1) % n

        return offspring[:n]

    def _mutate(self, chromosome: List[int]) -> List[int]:
        """Apply mutation operators to offspring.

        With probability mutation_rate:
        - Swap mutation: swap two random positions
        - Inversion mutation: reverse a segment

        Args:
            chromosome: Chromosome to potentially mutate.

        Returns:
            Mutated chromosome.
        """
        if not chromosome or len(chromosome) < 2:
            return list(chromosome)

        mutated = list(chromosome)

        if self._rng.random() < self._mutation_rate:
            mutation_type = self._rng.choice(["swap", "inversion"])

            if mutation_type == "swap":
                idx1 = self._rng.randint(0, len(mutated) - 1)
                idx2 = self._rng.randint(0, len(mutated) - 1)
                mutated[idx1], mutated[idx2] = mutated[idx2], mutated[idx1]
            else:
                start = self._rng.randint(0, len(mutated) - 2)
                end = self._rng.randint(start + 1, len(mutated))
                mutated[start:end] = list(reversed(mutated[start:end]))

        return mutated

    def _create_tour_from_chromosome(
        self,
        chromosome: List[int],
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Convert chromosome (block order + directions) to BlockTraverseState list.

        Args:
            chromosome: Encoded tour with direction bits.
            blocks: All macro blocks for coordinate lookups.
            start_pos: Starting position for the tour.

        Returns:
            List of BlockTraverseState objects representing the tour.
        """
        if not chromosome:
            return []

        tour: List[BlockTraverseState] = []
        seen_blocks = set()

        for gene in chromosome:
            block_idx, reversed_flag = self._decode_gene(gene)

            if block_idx in seen_blocks:
                continue

            block = blocks[block_idx]

            if reversed_flag:
                state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=True,
                    entrance=(block.exit.x, block.exit.y),
                    exit=(block.entrance.x, block.entrance.y),
                )
            else:
                state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )

            tour.append(state)
            seen_blocks.add(block_idx)

        return self._optimize_tour_directions(tour, blocks, start_pos)

    def _greedy_initial_tour(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Build initial tour using nearest neighbor heuristic.

        Args:
            blocks: All macro blocks.
            start_pos: Starting position.

        Returns:
            Initial traverse order from greedy construction.
        """
        unvisited = set(range(len(blocks)))
        tour: List[BlockTraverseState] = []
        current_pos = start_pos

        while unvisited:
            best_block_idx = -1
            best_cost = float("inf")
            best_reversed = False

            for block_idx in unvisited:
                block = blocks[block_idx]
                cost, reversed_flag = self._calculate_block_cost(
                    current_pos,
                    (block.entrance.x, block.entrance.y),
                    (block.exit.x, block.exit.y),
                )

                if cost < best_cost:
                    best_cost = cost
                    best_block_idx = block_idx
                    best_reversed = reversed_flag

            block = blocks[best_block_idx]
            if best_reversed:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=True,
                    entrance=(block.exit.x, block.exit.y),
                    exit=(block.entrance.x, block.entrance.y),
                )
                current_pos = (block.entrance.x, block.entrance.y)
            else:
                traverse_state = BlockTraverseState(
                    block_id=block.block_id,
                    reversed=False,
                    entrance=(block.entrance.x, block.entrance.y),
                    exit=(block.exit.x, block.exit.y),
                )
                current_pos = (block.exit.x, block.exit.y)

            tour.append(traverse_state)
            unvisited.remove(best_block_idx)

        return tour

    def _optimize_tour_directions(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> List[BlockTraverseState]:
        """Optimize entry/exit decisions for each block in the tour.

        After determining block order, optimize whether each block should be
        traversed forward or reverse based on actual travel distance.

        Args:
            tour: Tour with potentially sub-optimal directions.
            blocks: All macro blocks.
            start_pos: Starting position for calculating first block cost.

        Returns:
            Optimized traverse order.
        """
        if not tour:
            return []

        optimized: List[BlockTraverseState] = []

        for i, state in enumerate(tour):
            block_idx = state.block_id
            original_block_idx = -1
            for j, b in enumerate(blocks):
                if b.block_id == block_idx:
                    original_block_idx = j
                    break

            if original_block_idx == -1:
                optimized.append(state)
                continue

            block = blocks[original_block_idx]

            prev_exit: Tuple[float, float]
            if i == 0:
                prev_exit = start_pos
            else:
                prev_exit = optimized[-1].exit

            dist_to_entrance = math.sqrt(
                (block.entrance.x - prev_exit[0]) ** 2 + (block.entrance.y - prev_exit[1]) ** 2
            )
            dist_to_exit = math.sqrt(
                (block.exit.x - prev_exit[0]) ** 2 + (block.exit.y - prev_exit[1]) ** 2
            )

            if dist_to_entrance <= dist_to_exit:
                optimized.append(
                    BlockTraverseState(
                        block_id=block.block_id,
                        reversed=False,
                        entrance=(block.entrance.x, block.entrance.y),
                        exit=(block.exit.x, block.exit.y),
                    )
                )
            else:
                optimized.append(
                    BlockTraverseState(
                        block_id=block.block_id,
                        reversed=True,
                        entrance=(block.exit.x, block.exit.y),
                        exit=(block.entrance.x, block.entrance.y),
                    )
                )

        return optimized

    def _two_opt_refinement(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
    ) -> List[BlockTraverseState]:
        """Improve tour using 2-opt local search.

        The 2-opt algorithm considers every pair of edges and checks if swapping
        them (which effectively reverses the segment between them) reduces total
        distance. This continues until no improvement can be made.

        Args:
            tour: Current traverse order.
            blocks: All macro blocks for coordinate lookups.

        Returns:
            Improved traverse order.
        """
        improved = True
        iterations = 0
        max_iterations = len(tour) ** 2  # Safety limit

        while improved and iterations < max_iterations:
            improved = False
            iterations += 1

            for i in range(len(tour) - 2):
                for j in range(i + 2, len(tour)):
                    if self._two_opt_swap_improves(tour, blocks, i, j):
                        # Perform the swap by reversing segment [i+1, j]
                        tour[i + 1 : j + 1] = list(reversed(tour[i + 1 : j + 1]))
                        improved = True

        self._logger.debug(f"2-opt completed in {iterations} iterations")
        return tour

    def _two_opt_swap_improves(
        self,
        tour: List[BlockTraverseState],
        blocks: List[MacroBlock],
        i: int,
        j: int,
    ) -> bool:
        """Check if a 2-opt swap between edges (i, i+1) and (j, j+1) improves cost.

        Args:
            tour: Current traverse order.
            blocks: All macro blocks.
            i: First edge index.
            j: Second edge index (where j > i + 1).

        Returns:
            True if swapping would improve total distance.
        """
        # Get coordinates for the four points involved
        a = tour[i].exit
        b = tour[i + 1].entrance
        c = tour[j].exit
        d = tour[j + 1].entrance if j + 1 < len(tour) else None

        # Current distance: dist(a,b) + dist(c,d)
        current_dist = math.sqrt((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2)

        new_tour_end_cost = 0.0
        if d is not None:
            # After swap: dist(a,c) + dist(b,d)
            new_dist = math.sqrt((c[0] - a[0]) ** 2 + (c[1] - a[1]) ** 2)
            new_tour_end_cost = math.sqrt((d[0] - b[0]) ** 2 + (d[1] - b[1]) ** 2)
        else:
            # Edge case: j is last element, only one edge to consider after swap
            new_dist = math.sqrt((c[0] - a[0]) ** 2 + (c[1] - a[1]) ** 2)

        total_new_dist = new_dist + new_tour_end_cost

        return total_new_dist < current_dist

    def _tour_to_chromosome(self, tour: List[BlockTraverseState]) -> List[int]:
        """Convert BlockTraverseState list to chromosome encoding.

        Args:
            tour: Traverse order to convert.

        Returns:
            Chromosome with direction bits encoded.
        """
        chromosome: List[int] = []

        for state in tour:
            reversed_flag = state.reversed

            if reversed_flag:
                gene_value = -state.block_id - 1
            else:
                gene_value = state.block_id

            chromosome.append(gene_value)

        return chromosome

    def _decode_gene(self, gene: int) -> Tuple[int, bool]:
        """Decode a single gene to block index and reversal flag.

        Args:
            gene: Encoded gene value (positive = forward, negative = reversed).

        Returns:
            Tuple of (block_index, is_reversed).
        """
        if gene < 0:
            return (-gene - 1, True)
        else:
            return (gene, False)

    def _is_reversed_gene(self, gene: int) -> bool:
        """Check if a gene represents reversed traversal.

        Args:
            gene: Encoded gene value.

        Returns:
            True if gene represents reversed traversal.
        """
        return gene < 0

    def _optimize_single_block(
        self,
        blocks: List[MacroBlock],
        start_pos: Tuple[float, float],
    ) -> OptimizationResult:
        """Optimize case with single block.

        Args:
            blocks: Single-block list.
            start_pos: Starting position for the optimization.

        Returns:
            OptimizationResult for single block.
        """
        block = blocks[0]

        cost_to_entrance = math.sqrt(
            (block.entrance.x - start_pos[0]) ** 2 + (block.entrance.y - start_pos[1]) ** 2
        )
        cost_to_exit = math.sqrt(
            (block.exit.x - start_pos[0]) ** 2 + (block.exit.y - start_pos[1]) ** 2
        )

        if cost_to_entrance <= cost_to_exit:
            tour_state = BlockTraverseState(
                block_id=block.block_id,
                reversed=False,
                entrance=(block.entrance.x, block.entrance.y),
                exit=(block.exit.x, block.exit.y),
            )
        else:
            tour_state = BlockTraverseState(
                block_id=block.block_id,
                reversed=True,
                entrance=(block.exit.x, block.exit.y),
                exit=(block.entrance.x, block.entrance.y),
            )

        connections = self._build_connections(blocks, [tour_state], start_pos)
        total_distance = sum(c.travel_distance for c in connections if c.source_block_id >= 0)

        return OptimizationResult(
            traverse_order=(tour_state,),
            connections=connections,
            total_travel_distance=total_distance,
            initial_position=start_pos,
        )


class OptimizerEngine:
    def __init__(
        self,
        strategy: Optional[OptimizationStrategy] = None,
    ) -> None:
        """Initialize the optimizer engine.

        Args:
            strategy: The optimization strategy to use. Defaults to NoOpStrategy.
        """
        self._strategy = strategy or NoOpStrategy()
        self._logger = get_text_logger()

    @property
    def strategy(self) -> OptimizationStrategy:
        """Return the currently active optimization strategy."""
        return self._strategy

    def set_strategy(self, strategy: OptimizationStrategy) -> None:
        """Change the active optimization strategy.

        Args:
            strategy: New strategy to use for subsequent optimizations.
        """
        old_name = self._strategy.name
        new_name = strategy.name
        self._strategy = strategy
        self._logger.info(f"Switching optimization strategy: {old_name} -> {new_name}")

    def optimize(
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[tuple[float, float]] = None,
        end_point: Optional[tuple[float, float]] = None,
    ) -> OptimizationResult:
        """Run the active optimization strategy on a list of MacroBlocks.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Optional fixed starting position as (x, y) tuple.
                Strategies that derive their own start candidates ignore it.
            end_point: Optional fixed ending position as (x, y) tuple. Only
                strategies with ``supports_end_point = True`` (e.g.
                ChristofidesStrategy's S-T path) act on it; the rest ignore it.

        Returns:
            An OptimizationResult with optimized traversal order.

        Raises:
            OptimizationError: If optimization fails.
        """
        self._logger.info(
            f"Starting optimization with {self._strategy.name} on {len(blocks)} blocks"
        )

        try:
            # Every strategy accepts both terminals; strategies that do not use
            # the end point simply ignore it.
            result = self._strategy.optimize(blocks, initial_position, end_point)

            # Handle ParallelEnsembleOptimizationResult (unwrap for logging)
            if isinstance(result, ParallelEnsembleOptimizationResult):
                inner_result = result.result
                winner_info = f", winner={result.winner_name}"
            else:
                inner_result = result
                winner_info = ""

            self._logger.info(
                f"Optimization complete: total_travel_distance={inner_result.total_travel_distance:.3f}{winner_info}"
            )
            return result
        except Exception as e:
            raise OptimizationError(f"Optimization failed: {e}") from e


@dataclass(frozen=True)
class StrategyBenchmarkResult:
    """Results from benchmarking a single strategy.

    Attributes:
        strategy_name: Name of the strategy that produced this result.
        result: The optimization result from this strategy.
        execution_time_seconds: Time taken to execute this strategy.
        improvement_percent: Percent improvement over baseline (if baseline provided).
        start_position: The job's fixed start terminal (attached by the
            ensemble parent from the job payload). Part of the canonical
            benchmark ordering: two jobs of one strategy can tie on name and
            distance while routing through different terminals.
        end_position: The job's fixed end terminal, when the strategy
            supports a fixed end point.
    """

    strategy_name: str
    result: OptimizationResult
    execution_time_seconds: float
    improvement_percent: Optional[float] = None
    start_position: Optional[Tuple[float, float]] = None
    end_position: Optional[Tuple[float, float]] = None


def _terminal_sort_key(position: Optional[Tuple[float, float]]) -> Tuple[float, float, float]:
    """Return a sortable key for an optional terminal coordinate.

    Args:
        position: The ``(x, y)`` terminal, or ``None`` (terminal derived by
            the strategy).

    Returns:
        A tuple ordering ``None`` after every concrete position, then by
        ``x`` and ``y`` ascending.
    """
    if position is None:
        return (1.0, 0.0, 0.0)
    return (0.0, position[0], position[1])


def _benchmark_sort_key(
    benchmark: StrategyBenchmarkResult,
) -> Tuple[float, float, str, Tuple[float, float, float], Tuple[float, float, float]]:
    """Return the canonical ensemble ranking key for one benchmark.

    Best-first: improvement percent descending (when present), then total
    travel distance ascending, then strategy name ascending, then the job's
    start/end terminals. Worker results arrive in wall-clock order, and
    exact-distance ties are common (several strategies converge on the same
    optimal tour); breaking ties by arrival order made the winner
    timing-dependent, which changed the emitted toolpath ORDER between
    identical runs (violating the identical-input-identical-output
    invariant). Every component of this key is a pure function of the job
    and its result, and the job terminals make the order total (jobs are
    unique ``(strategy, start, end)`` tuples), so selecting the minimum is
    independent of completion order.

    Args:
        benchmark: The benchmark result to rank.

    Returns:
        The sort key; smaller sorts first (better).
    """
    improvement = (
        benchmark.improvement_percent if benchmark.improvement_percent is not None else 0.0
    )
    return (
        -improvement,
        benchmark.result.total_travel_distance,
        benchmark.strategy_name,
        _terminal_sort_key(benchmark.start_position),
        _terminal_sort_key(benchmark.end_position),
    )


@dataclass(frozen=True)
class ParallelEnsembleOptimizationResult:
    """Results from running the parallel ensemble optimization.

    This wraps the winning OptimizationResult along with metadata about
    which strategy won and benchmark results for all strategies evaluated.

    Attributes:
        result: The winning OptimizationResult.
        winner_name: Name of the strategy that produced the best result.
        all_benchmarks: Tuple of StrategyBenchmarkResult for all strategies run,
            sorted by improvement percent (best first).
    """

    result: OptimizationResult
    winner_name: str
    all_benchmarks: Tuple[StrategyBenchmarkResult, ...]

    @property
    def block_count(self) -> int:
        """Return number of blocks in the winning route."""
        return self.result.block_count

    @property
    def traverse_order(self) -> Tuple[BlockTraverseState, ...]:
        """Return the traversal order from the winning result."""
        return self.result.traverse_order

    @property
    def total_travel_distance(self) -> float:
        """Return the total travel distance of the winning result."""
        return self.result.total_travel_distance


@dataclass(frozen=True)
class TerminalCandidate:
    """A single candidate terminal (start or end) for an optimization run.

    Attributes:
        position: The (x, y) coordinate of the candidate terminal.
        block_index: Index of the block this endpoint belongs to, or -1 when
            the terminal is a free-standing point not tied to a block.
        is_exit: True when the candidate is the block's exit endpoint.
    """

    position: Tuple[float, float]
    block_index: int = -1
    is_exit: bool = False


@dataclass(frozen=True)
class TerminalCandidates:
    """Precomputed candidate start and end terminals for an optimization run.

    The choice of start (and end) terminal bounds the achievable optimization,
    and the optimal choice is unknown ahead of time. Rather than each strategy
    re-deriving candidates from the block list, callers (typically the parallel
    ensemble) compute them once and pass them down to every strategy, which then
    evaluates each candidate combination and keeps the best result.

    Attributes:
        start_candidates: Candidate starting terminals, ordered from most to
            least preferred (nearest to origin first).
        end_candidates: Candidate ending terminals, ordered from most to least
            preferred (farthest from origin first). Only strategies with
            ``supports_end_point = True`` iterate over these.
    """

    start_candidates: Tuple[TerminalCandidate, ...] = ()
    end_candidates: Tuple[TerminalCandidate, ...] = ()


def compute_terminal_candidates(
    blocks: List[MacroBlock],
    origin: Tuple[float, float] = (0.0, 0.0),
    n_start_candidates: int = 2,
    n_end_candidates: int = 2,
) -> TerminalCandidates:
    """Compute candidate start/end terminals for a set of MacroBlocks.

    Start candidates are the block endpoints nearest the origin (roughly the
    top-left-most stroke ends); end candidates are the endpoints farthest from
    the origin (roughly the bottom-right-most stroke ends). Computing these
    once and passing them to every strategy avoids each strategy redundantly
    re-deriving the same candidate lists.

    Args:
        blocks: All macro blocks to scan for endpoints.
        origin: Reference point for distance calculations (default machine home).
        n_start_candidates: Number of nearest endpoints to return as starts.
        n_end_candidates: Number of farthest endpoints to return as ends.

    Returns:
        A TerminalCandidates bundle of ordered start and end terminals.
    """
    if not blocks:
        return TerminalCandidates()

    starts = [
        TerminalCandidate(position=pos, block_index=idx, is_exit=is_exit)
        for pos, idx, is_exit, _dist in _endpoints_sorted_by_distance(
            blocks, origin, reverse=False
        )[:n_start_candidates]
    ]
    ends = [
        TerminalCandidate(position=pos, block_index=idx, is_exit=is_exit)
        for pos, idx, is_exit, _dist in _endpoints_sorted_by_distance(blocks, origin, reverse=True)[
            :n_end_candidates
        ]
    ]
    return TerminalCandidates(start_candidates=tuple(starts), end_candidates=tuple(ends))


def _endpoints_sorted_by_distance(
    blocks: List[MacroBlock],
    origin: Tuple[float, float],
    reverse: bool,
) -> List[Tuple[Tuple[float, float], int, bool, float]]:
    """Return all block endpoints sorted by distance from a reference point.

    Args:
        blocks: All macro blocks to scan.
        origin: Reference point for distance calculation.
        reverse: When True sort farthest-first; otherwise nearest-first.

    Returns:
        List of (position, block_index, is_exit, distance) tuples sorted by
        distance according to ``reverse``.
    """
    candidates: List[Tuple[float, Tuple[Tuple[float, float], int, bool]]] = []

    for i, block in enumerate(blocks):
        dist_entrance = math.sqrt(
            (block.entrance.x - origin[0]) ** 2 + (block.entrance.y - origin[1]) ** 2
        )
        candidates.append((dist_entrance, ((block.entrance.x, block.entrance.y), i, False)))

        dist_exit = math.sqrt((block.exit.x - origin[0]) ** 2 + (block.exit.y - origin[1]) ** 2)
        candidates.append((dist_exit, ((block.exit.x, block.exit.y), i, True)))

    candidates.sort(key=lambda x: x[0], reverse=reverse)
    return [(pos, idx, is_exit, dist) for dist, (pos, idx, is_exit) in candidates]


def _run_strategy_worker(
    strategy_name: str,
    blocks_serialized: Tuple[Tuple[int, tuple[float, float], tuple[float, float]], ...],
    initial_position: Optional[tuple[float, float]],
    end_point: Optional[tuple[float, float]] = None,
    same_row_preference: float = 1.0,
) -> StrategyBenchmarkResult:
    """Worker function to run a single strategy in a subprocess.

    This is a module-level function to allow pickling for ProcessPoolExecutor.

    Args:
        strategy_name: Name of the strategy class to instantiate and run.
        blocks_serialized: Serializable representation of MacroBlocks.
        initial_position: Starting position for optimization.
        end_point: Fixed ending position for strategies that support it
            (e.g. ChristofidesStrategy S-T path). Ignored by the rest.
        same_row_preference: Penalty multiplier for y-differences during greedy
            selection. Only consumed by NearestNeighbor2OptStrategy; ignored
            by the other strategies.

    Returns:
        StrategyBenchmarkResult with timing and result data.
    """
    # Import here to avoid issues with multiprocessing
    from plt_optimizer.core.chunker import MacroBlock
    from plt_optimizer.core.models import Coordinate, StrokePath, StrokeSegment

    # Reconstruct blocks from serialized form
    blocks: List[MacroBlock] = []
    for block_data in blocks_serialized:
        block_id, entrance, exit = block_data
        # We need to reconstruct with actual paths - use a minimal representation
        # The strategy only needs entrance/exit coordinates
        seg = StrokeSegment(
            start=Coordinate(x=entrance[0], y=entrance[1]),
            end=Coordinate(x=exit[0], y=exit[1]),
            is_cutting=True,
        )
        path = StrokePath(pen_up_position=None, segments=(seg,))
        block = MacroBlock(
            block_id=block_id,
            paths=(path,),
            entrance=seg.start,
            exit=seg.end,
        )
        blocks.append(block)

    # Import strategies
    from plt_optimizer.core.optimizer import (
        ChristofidesStrategy,
        GeneticAlgorithmStrategy,
        InsertionHeuristicStrategy,
        NearestNeighbor2OptStrategy,
        NoOpStrategy,
        SimulatedAnnealingStrategy,
    )

    strategy_map: Dict[str, OptimizationStrategy] = {
        "NoOp (Baseline)": NoOpStrategy(),
        "NearestNeighbor + 2-Opt": NearestNeighbor2OptStrategy(
            same_row_preference=same_row_preference
        ),
        "Insertion Heuristic": InsertionHeuristicStrategy(),
        "Simulated Annealing": SimulatedAnnealingStrategy(),
        "Genetic Algorithm": GeneticAlgorithmStrategy(),
        "Christofides-Serdyukov S-T Path (5/3 approx)": ChristofidesStrategy(),
    }

    if strategy_name not in strategy_map:
        raise ValueError(f"Unknown strategy: {strategy_name}")

    strategy = strategy_map[strategy_name]
    start_time = time.perf_counter()
    result = strategy.optimize(blocks, initial_position, end_point)
    execution_time = time.perf_counter() - start_time

    return StrategyBenchmarkResult(
        strategy_name=strategy_name,
        result=result,
        execution_time_seconds=execution_time,
    )


@dataclass(frozen=True)
class _EnsembleAttemptOutcome:
    """Results from one worker-pool attempt of the parallel ensemble.

    Attributes:
        all_benchmarks: Benchmark results for jobs that completed successfully
            during this attempt.
        failed_strategies: ``(strategy_name, error_message)`` pairs for jobs
            that permanently failed (strategy error, timeout, or pool breakage
            with no retries left).
        retry_jobs: Jobs lost with a broken pool that should be re-run in a
            fresh pool. Empty when no retry is needed or no retries remain.
        pool_broken: True when worker processes died abruptly during this
            attempt (broken process pool).
    """

    all_benchmarks: List[StrategyBenchmarkResult]
    failed_strategies: List[Tuple[str, str]]
    retry_jobs: List[_StrategyJob]
    pool_broken: bool


class ParallelEnsembleStrategy(OptimizationStrategy):
    """Parallel ensemble that runs all optimization strategies concurrently.

    This strategy uses a dynamic queue pattern via ProcessPoolExecutor to run
    all available optimization strategies in parallel. Results are collected
    as they complete (fast strategies return first), and the best result is
    selected based on improvement score.

    Candidate start/end terminals are computed once (via
    :func:`compute_terminal_candidates`) and passed down to every strategy.
    Strategies that ignore the end point are run once per start candidate;
    strategies with ``supports_end_point = True`` (e.g. ChristofidesStrategy)
    are run once per (start, end) combination, and the best result wins.

    The selection metric is:
    - If baseline_distance provided: maximize improvement percent
    - Otherwise: minimize absolute travel distance

    Each submitted job gets ``job_timeout`` seconds to complete (measured from
    submission, since every job is submitted up-front). Jobs still queued at
    the deadline are cancelled and jobs still running are terminated; both are
    recorded as failures. When every job fails (including by timeout), the
    serial NearestNeighbor + 2-Opt fallback runs without a timeout as the
    last-resort chain.

    Worker processes inside a frozen (PyInstaller) executable can die abruptly
    on Windows, which breaks the whole :class:`ProcessPoolExecutor` and fails
    every job still in flight at once with ``BrokenProcessPool``. Those jobs
    never got a fair chance, so they are re-run once in a fresh pool capped at
    :data:`ENSEMBLE_RETRY_MAX_WORKERS` workers. Jobs that raised a genuine
    strategy error are never retried.
    """

    def __init__(
        self,
        baseline_distance: Optional[float] = None,
        max_workers: Optional[int] = None,
        job_timeout: Optional[float] = 10.0,
        same_row_preference: float = 1.0,
        sequential_block_threshold: int = ENSEMBLE_SEQUENTIAL_BLOCK_THRESHOLD,
    ) -> None:
        """Initialize the parallel ensemble strategy.

        Args:
            baseline_distance: Original travel distance for computing improvement %.
                If None, selection is based on absolute travel distance.
            max_workers: Maximum number of parallel workers. Defaults to number
                of available strategies (typically 5-6).
            job_timeout: Seconds each submitted strategy job may take before it
                is cancelled/terminated and marked as failed. ``None`` disables
                the timeout (jobs may run indefinitely). Unused on the
                sequential path (layers at or below ``sequential_block_threshold``
                blocks, where every job finishes in milliseconds).
            same_row_preference: Penalty multiplier for y-differences during
                greedy selection, forwarded to NearestNeighbor2OptStrategy jobs.
            sequential_block_threshold: Layers with at most this many blocks run
                their strategy jobs in-process (no pool spawn). ``0`` always
                uses the worker pool.
        """
        super().__init__()
        self._baseline_distance = baseline_distance
        self._max_workers = max_workers
        self._job_timeout = job_timeout
        self._same_row_preference = same_row_preference
        self._sequential_block_threshold = int(sequential_block_threshold)

    @property
    def name(self) -> str:
        """Return the strategy name."""
        return "Parallel Ensemble"

    def _terminate_running_jobs(self, executor: ProcessPoolExecutor) -> None:
        """Forcefully terminate worker processes still executing jobs.

        Used when the per-job deadline expires: queued futures have already
        been cancelled, and the processes still running live jobs are killed
        so the ensemble can return within a bounded time.

        Relies on the ``_processes`` private attribute of
        :class:`ProcessPoolExecutor` (a ``pid -> _ProcessImage`` mapping,
        stable through Python 3.13). Guarded so exotic executor
        implementations (e.g. test mocks) degrade to a no-op.

        Args:
            executor: The executor whose worker processes should be terminated.
        """
        processes = getattr(executor, "_processes", None)
        if not isinstance(processes, dict):
            return
        for process in list(processes.values()):
            try:
                process.terminate()
            except Exception as terminate_err:  # noqa: BLE001 - best-effort kill
                self._logger.debug(f"Failed to terminate worker process: {terminate_err}")

    def _select_best_result(
        self, benchmarks: List[StrategyBenchmarkResult]
    ) -> Optional[StrategyBenchmarkResult]:
        """Pick the best benchmark result from a set of completed jobs.

        Prefers the highest improvement percent when a baseline distance was
        provided, otherwise the lowest absolute travel distance. Ties are
        broken by :func:`_benchmark_sort_key` (strategy name, then job
        terminals), never by completion order, so the winner is a pure
        function of the results themselves.

        Args:
            benchmarks: Completed benchmark results to choose from.

        Returns:
            The best result, or ``None`` when ``benchmarks`` is empty.
        """
        if not benchmarks:
            return None
        return min(benchmarks, key=_benchmark_sort_key)

    def _run_pool_attempt(
        self,
        blocks_serialized: Tuple[Tuple[int, tuple[float, float], tuple[float, float]], ...],
        jobs: List[_StrategyJob],
        mp_context: Optional[BaseContext],
        max_workers: Optional[int],
    ) -> _EnsembleAttemptOutcome:
        """Run a set of strategy jobs once in a fresh worker pool.

        Collects results dynamically as they complete, enforces the
        ``job_timeout`` deadline (cancelling queued jobs and terminating live
        workers at the deadline), and detects broken-process-pool failures so
        the caller can re-run the lost jobs in a fresh pool.

        A broken pool kills every job still in flight at once, so those jobs
        are reported in ``retry_jobs`` rather than as permanent failures: they
        never got a fair chance. Jobs that raised a genuine strategy error are
        permanent failures and are never retried.

        Args:
            blocks_serialized: Picklable representation of the MacroBlocks.
            jobs: Jobs to run in this attempt.
            mp_context: Multiprocessing context (``spawn`` on Windows/frozen),
                or ``None`` for the default.
            max_workers: Worker cap for this attempt's pool; ``None`` lets
                :class:`ProcessPoolExecutor` choose.

        Returns:
            An :class:`_EnsembleAttemptOutcome` describing completions,
            permanent failures, jobs to retry, and whether the pool broke.
        """
        all_benchmarks: List[StrategyBenchmarkResult] = []
        failed_strategies: List[Tuple[str, str]] = []  # (name, error_msg) pairs
        lost_jobs: List[_StrategyJob] = []  # Jobs killed by a broken pool
        pool_broken = False

        with ProcessPoolExecutor(max_workers=max_workers, mp_context=mp_context) as executor:
            try:
                futures = {
                    executor.submit(
                        _run_strategy_worker,
                        name,
                        blocks_serialized,
                        start_pos,
                        end_pos,
                        self._same_row_preference,
                    ): (name, start_pos, end_pos)
                    for (name, start_pos, end_pos) in jobs
                }
            except BrokenProcessPool as pool_err:
                # The pool died before/during submission (e.g. spawn workers
                # crashing on startup inside a frozen executable). Nothing ran,
                # so every job is retryable rather than permanently failed.
                self._logger.warning(
                    f"Worker process pool broke during submission ({pool_err}); "
                    "no strategy jobs executed"
                )
                return _EnsembleAttemptOutcome(
                    all_benchmarks=all_benchmarks,
                    failed_strategies=failed_strategies,
                    retry_jobs=list(jobs),
                    pool_broken=True,
                )

            completed_futures: Set[Future[StrategyBenchmarkResult]] = set()

            def _consume(future: Future[StrategyBenchmarkResult]) -> None:
                """Record one finished job's benchmark result."""
                nonlocal pool_broken
                strategy_name, job_start, job_end = futures[future]
                try:
                    benchmark_result = future.result()

                    self._logger.debug(
                        f"Strategy {strategy_name} completed in "
                        f"{benchmark_result.execution_time_seconds:.3f}s with "
                        f"distance={benchmark_result.result.total_travel_distance:.3f}"
                    )

                    # Attach the job terminals (canonical ordering payload)
                    # and the improvement percent when a baseline was given.
                    pct_improvement = benchmark_result.improvement_percent
                    if self._baseline_distance is not None and self._baseline_distance > 0:
                        pct_improvement = (
                            (
                                self._baseline_distance
                                - benchmark_result.result.total_travel_distance
                            )
                            / self._baseline_distance
                            * 100
                        )
                    benchmark_result = StrategyBenchmarkResult(
                        strategy_name=benchmark_result.strategy_name,
                        result=benchmark_result.result,
                        execution_time_seconds=benchmark_result.execution_time_seconds,
                        improvement_percent=pct_improvement,
                        start_position=job_start,
                        end_position=job_end,
                    )

                    all_benchmarks.append(benchmark_result)

                except Exception as e:
                    if _is_pool_broken_error(e):
                        # A dead worker poisons every pending future with the
                        # same error: log the pool break once, then mark each
                        # affected job as retryable instead of failed.
                        if not pool_broken:
                            self._logger.warning(
                                "Worker process pool terminated abruptly; strategy jobs "
                                "still in flight were lost with the pool"
                            )
                        pool_broken = True
                        self._logger.debug(f"Strategy {strategy_name} lost with pool: {e}")
                        lost_jobs.append((strategy_name, job_start, job_end))
                    else:
                        self._logger.warning(f"Strategy {strategy_name} failed: {e}")
                        failed_strategies.append((strategy_name, str(e)))

            timed_out = False
            try:
                for future in as_completed(futures, timeout=self._job_timeout):
                    completed_futures.add(future)
                    _consume(future)
            except FuturesTimeoutError:
                timed_out = True

            if timed_out:
                # Deadline reached: cancel queued jobs, then terminate the
                # worker processes still running live jobs.
                for future in futures:
                    if future not in completed_futures:
                        future.cancel()
                self._terminate_running_jobs(executor)
                for future, (strategy_name, _s, _e) in futures.items():
                    if future in completed_futures:
                        continue
                    if future.cancelled() or not future.done():
                        # Queued-and-cancelled, or running-and-terminated.
                        self._logger.warning(
                            f"Strategy {strategy_name} timed out after "
                            f"{self._job_timeout}s and was aborted"
                        )
                        failed_strategies.append(
                            (strategy_name, f"timed out after {self._job_timeout}s")
                        )
                    else:
                        # Finished (or failed) just after the deadline; still usable.
                        _consume(future)

        return _EnsembleAttemptOutcome(
            all_benchmarks=all_benchmarks,
            failed_strategies=failed_strategies,
            retry_jobs=lost_jobs,
            pool_broken=pool_broken,
        )

    def optimize(  # type: ignore[override]
        self,
        blocks: List[MacroBlock],
        initial_position: Optional[tuple[float, float]] = None,
        end_point: Optional[tuple[float, float]] = None,
    ) -> ParallelEnsembleOptimizationResult:
        """Run all strategies in parallel and select the best result.

        Args:
            blocks: List of MacroBlocks to optimize.
            initial_position: Fixed starting position for optimization. If None,
                start candidates are derived from block endpoints.
            end_point: Fixed ending position for strategies that support it.
                If None, end candidates are derived from block endpoints.

        Returns:
            A ParallelEnsembleOptimizationResult containing the winning
            OptimizationResult, the name of the winning strategy, and
            benchmark results for all strategies evaluated.
        """
        if len(blocks) == 0:
            return ParallelEnsembleOptimizationResult(
                result=OptimizationResult(
                    traverse_order=(),
                    connections=(),
                    total_travel_distance=0.0,
                    initial_position=initial_position,
                ),
                winner_name="NoOp (Baseline)",
                all_benchmarks=(),
            )

        self._logger.info(
            f"Running {self.name} on {len(blocks)} blocks with "
            f"{self._max_workers or 'auto'} workers"
        )

        # Serialize blocks for multiprocessing (MacroBlock isn't directly picklable)
        blocks_serialized: Tuple[Tuple[int, tuple[float, float], tuple[float, float]], ...] = tuple(
            (
                block.block_id,
                (block.entrance.x, block.entrance.y),
                (block.exit.x, block.exit.y),
            )
            for block in blocks
        )

        # Compute candidate start/end terminals once for every strategy.
        # Explicit terminals from the caller take precedence over derived ones.
        candidates = compute_terminal_candidates(blocks)
        if initial_position is not None:
            start_candidates: Tuple[TerminalCandidate, ...] = (
                TerminalCandidate(position=initial_position),
            )
        else:
            start_candidates = candidates.start_candidates
        if end_point is not None:
            end_candidates: Tuple[TerminalCandidate, ...] = (TerminalCandidate(position=end_point),)
        else:
            end_candidates = candidates.end_candidates

        strategy_classes: Dict[str, Type[OptimizationStrategy]] = {
            "NoOp (Baseline)": NoOpStrategy,
            "NearestNeighbor + 2-Opt": NearestNeighbor2OptStrategy,
            "Insertion Heuristic": InsertionHeuristicStrategy,
            "Simulated Annealing": SimulatedAnnealingStrategy,
            "Genetic Algorithm": GeneticAlgorithmStrategy,
            "Christofides-Serdyukov S-T Path (5/3 approx)": ChristofidesStrategy,
        }

        # Build the job list: one job per (strategy, start candidate); strategies
        # that support a fixed end point get one job per (start, end) combination.
        jobs: List[Tuple[str, Tuple[float, float], Optional[Tuple[float, float]]]] = []
        skip_same_block = len(blocks) > 1
        for strategy_name, strategy_cls in strategy_classes.items():
            if strategy_cls.supports_end_point:
                for start_cand in start_candidates:
                    for end_cand in end_candidates:
                        if (
                            skip_same_block
                            and start_cand.block_index == end_cand.block_index
                            and start_cand.block_index != -1
                        ):
                            # Can't use the same block as both entry and exit.
                            continue
                        jobs.append((strategy_name, start_cand.position, end_cand.position))
            else:
                for start_cand in start_candidates:
                    jobs.append((strategy_name, start_cand.position, None))

        # Small layers run every job in-process: the pool is a per-layer spawn
        # (each Windows worker re-imports the strategy graph), so a handful of
        # blocks pays seconds of fixed spawn cost for milliseconds of work. The
        # jobs and results are identical on both paths; selection is the same
        # canonical order. See ENSEMBLE_SEQUENTIAL_BLOCK_THRESHOLD.
        all_benchmarks: List[StrategyBenchmarkResult] = []
        failed_strategies: List[Tuple[str, str]] = []
        if len(blocks) <= self._sequential_block_threshold:
            self._logger.debug(
                f"Running {self.name} sequentially on {len(blocks)} blocks "
                f"(<= {self._sequential_block_threshold}-block threshold)"
            )
            all_benchmarks, failed_strategies = self._run_sequential_attempt(
                blocks_serialized, jobs
            )
            return self._finalize_result(
                blocks,
                all_benchmarks,
                failed_strategies,
                len(jobs),
                start_candidates,
                initial_position,
            )

        # Use 'spawn' context for Windows compatibility (PyInstaller frozen executables).
        # 'fork' is not safe on Windows, and PyInstaller needs explicit context setup.
        # For frozen executables (PyInstaller), spawn is more reliable than fork.
        mp_context: Optional[BaseContext] = None
        if sys.platform == "win32" or getattr(sys, "frozen", False):
            try:
                mp_context = multiprocessing.get_context("spawn")
            except ValueError:
                # Fallback if spawn is not available; use default
                mp_context = None

        # Run every strategy job in a fresh worker pool. When worker processes
        # die abruptly mid-run (a broken process pool: crashes, resource
        # pressure, or antivirus kills inside a frozen executable), the jobs
        # lost with the pool are re-run once in a fresh pool with a capped
        # worker count. Each attempt gets its own ``job_timeout`` budget.
        pending_jobs: List[_StrategyJob] = jobs
        for attempt_index in range(1 + ENSEMBLE_POOL_BREAK_RETRIES):
            max_workers = self._max_workers
            if attempt_index > 0:
                cap = min(len(pending_jobs), ENSEMBLE_RETRY_MAX_WORKERS)
                max_workers = cap if self._max_workers is None else min(self._max_workers, cap)
                self._logger.warning(
                    f"Parallel ensemble lost {len(pending_jobs)} job(s) to a broken worker "
                    f"pool; retrying them with at most {max_workers} workers"
                )
            attempt = self._run_pool_attempt(
                blocks_serialized, pending_jobs, mp_context, max_workers
            )
            all_benchmarks.extend(attempt.all_benchmarks)
            failed_strategies.extend(attempt.failed_strategies)
            if not attempt.pool_broken:
                pending_jobs = []
                break
            pending_jobs = attempt.retry_jobs

        if pending_jobs:
            # Retries exhausted and the pool kept breaking: report the jobs that
            # never completed so failure accounting stays accurate.
            lost_names = ", ".join(name for (name, _s, _e) in pending_jobs)
            self._logger.warning(
                f"Parallel ensemble: {len(pending_jobs)} job(s) lost to broken worker "
                f"pools after all retries: {lost_names}"
            )
            failed_strategies.extend(
                (name, "worker process pool terminated abruptly") for (name, _s, _e) in pending_jobs
            )

        return self._finalize_result(
            blocks,
            all_benchmarks,
            failed_strategies,
            len(jobs),
            start_candidates,
            initial_position,
        )

    def _run_sequential_attempt(
        self,
        blocks_serialized: Tuple[Tuple[int, tuple[float, float], tuple[float, float]], ...],
        jobs: List[_StrategyJob],
    ) -> Tuple[List[StrategyBenchmarkResult], List[Tuple[str, str]]]:
        """Run every strategy job in-process (no worker pool, no spawn cost).

        Uses the same module-level worker entry point as the pool path, so the
        benchmark results are identical; the canonical selection downstream is
        order-independent. There is deliberately no per-job kill timer: every
        strategy is polynomially bounded at sequential-path sizes (see
        :data:`ENSEMBLE_SEQUENTIAL_BLOCK_THRESHOLD`), so no job can approach
        the pool's ``job_timeout``.

        Args:
            blocks_serialized: Picklable representation of the MacroBlocks.
            jobs: Jobs to run, in submission order.

        Returns:
            ``(all_benchmarks, failed_strategies)`` with the same shapes the
            pool attempt produces (benchmarks carry their job terminals and
            improvement percent attached).
        """
        all_benchmarks: List[StrategyBenchmarkResult] = []
        failed_strategies: List[Tuple[str, str]] = []
        for name, start_pos, end_pos in jobs:
            try:
                benchmark_result = _run_strategy_worker(
                    name,
                    blocks_serialized,
                    start_pos,
                    end_pos,
                    self._same_row_preference,
                )
            except Exception as e:
                self._logger.warning(f"Strategy {name} failed: {e}")
                failed_strategies.append((name, str(e)))
                continue
            all_benchmarks.append(self._attach_job_metadata(benchmark_result, start_pos, end_pos))
        return all_benchmarks, failed_strategies

    def _attach_job_metadata(
        self,
        benchmark_result: StrategyBenchmarkResult,
        job_start: Tuple[float, float],
        job_end: Optional[Tuple[float, float]],
    ) -> StrategyBenchmarkResult:
        """Attach job terminals and the improvement percent to one benchmark.

        Args:
            benchmark_result: The worker's raw benchmark result.
            job_start: The job's fixed start terminal.
            job_end: The job's fixed end terminal (``None`` when the strategy
                derives its own end).

        Returns:
            The benchmark with ``start_position``/``end_position`` (canonical
            ordering payload) and ``improvement_percent`` (when a baseline
            was provided) attached.
        """
        improvement = benchmark_result.improvement_percent
        if self._baseline_distance is not None and self._baseline_distance > 0:
            improvement = (
                (self._baseline_distance - benchmark_result.result.total_travel_distance)
                / self._baseline_distance
                * 100
            )
        return StrategyBenchmarkResult(
            strategy_name=benchmark_result.strategy_name,
            result=benchmark_result.result,
            execution_time_seconds=benchmark_result.execution_time_seconds,
            improvement_percent=improvement,
            start_position=job_start,
            end_position=job_end,
        )

    def _finalize_result(
        self,
        blocks: List[MacroBlock],
        all_benchmarks: List[StrategyBenchmarkResult],
        failed_strategies: List[Tuple[str, str]],
        job_count: int,
        start_candidates: Tuple[TerminalCandidate, ...],
        initial_position: Optional[tuple[float, float]],
    ) -> ParallelEnsembleOptimizationResult:
        """Select the winner, apply the all-fail fallback, and build the result.

        Shared by the sequential and pool paths so both produce identical
        result shapes, logging, and fallback chains.

        Args:
            blocks: The MacroBlocks that were optimized.
            all_benchmarks: Every completed benchmark result.
            failed_strategies: ``(strategy_name, error_message)`` pairs.
            job_count: Total jobs submitted (for the completion log line).
            start_candidates: The start terminals used (fallback seeds from
                the first one).
            initial_position: The caller's fixed start (NoOp last resort).

        Returns:
            The ensemble result with the canonical best-first benchmark table.
        """
        best_result = self._select_best_result(all_benchmarks)
        completed_count = len(all_benchmarks)

        if best_result is None:
            # All strategies failed - try NearestNeighbor2OptStrategy serially as fallback.
            # This handles the case where multiprocessing failed (e.g., PyInstaller frozen
            # executables on Windows) but a single-threaded strategy can still work.
            self._logger.warning(
                "All parallel strategies failed; attempting NearestNeighbor + 2-Opt "
                "as single-threaded fallback"
            )
            fallback_start = start_candidates[0].position if start_candidates else None
            try:
                fallback_strategy = NearestNeighbor2OptStrategy(
                    same_row_preference=self._same_row_preference
                )
                fallback_result = fallback_strategy.optimize(blocks, fallback_start)
                self._logger.info(
                    f"Fallback strategy succeeded with distance={fallback_result.total_travel_distance:.3f}"
                )
                return ParallelEnsembleOptimizationResult(
                    result=fallback_result,
                    winner_name="NearestNeighbor + 2-Opt (Fallback)",
                    all_benchmarks=(),
                )
            except Exception as fallback_error:
                # Even the fallback failed; resort to NoOp
                self._logger.error(f"Fallback strategy also failed: {fallback_error}")
                self._logger.warning("Using NoOp (Baseline) as last resort")
                noop = NoOpStrategy()
                noop_result = noop.optimize(blocks, initial_position)
                return ParallelEnsembleOptimizationResult(
                    result=noop_result,
                    winner_name="NoOp (Baseline)",
                    all_benchmarks=(),
                )

        # Canonical best-first order (improvement desc, distance asc, then
        # strategy name / terminals as a timing-independent tie-break).
        sorted_benchmarks = sorted(all_benchmarks, key=_benchmark_sort_key)

        failed_count = len(failed_strategies)
        if failed_count > 0:
            failed_names = ", ".join(name for name, _ in failed_strategies)
            self._logger.warning(
                f"Parallel ensemble: {failed_count}/{job_count} strategy jobs "
                f"failed: {failed_names}"
            )

        imp_str = (
            f", improvement={best_result.improvement_percent:.2f}%"
            if best_result.improvement_percent is not None
            else ""
        )
        self._logger.info(
            f"Parallel ensemble complete: {completed_count}/{job_count} "
            f"strategy jobs succeeded. Best: {best_result.strategy_name} "
            f"(distance={best_result.result.total_travel_distance:.3f}{imp_str})"
        )

        return ParallelEnsembleOptimizationResult(
            result=best_result.result,
            winner_name=best_result.strategy_name,
            all_benchmarks=tuple(sorted_benchmarks),
        )
