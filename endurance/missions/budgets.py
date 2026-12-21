"""Mission budget tracking against ``EnduranceConfig.budgets``.

Tracks what Endurance itself spends on a mission (analysis cost in USD,
candidates evaluated, wall-clock runtime) and raises ``BudgetExhausted`` with a
clear reason once a limit is crossed.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from enum import Enum

from endurance.core.config import Budgets

__all__ = ["BudgetExhausted", "BudgetLimit", "MissionBudget"]


class BudgetLimit(str, Enum):
    ANALYSIS_COST = "analysis_cost"
    CANDIDATES = "candidates"
    RUNTIME = "runtime"


class BudgetExhausted(Exception):
    def __init__(self, limit: BudgetLimit, used: float, maximum: float, reason: str) -> None:
        self.limit = limit
        self.used = used
        self.maximum = maximum
        self.reason = reason
        super().__init__(reason)


class MissionBudget:
    """Mutable budget tracker for one mission.

    ``clock`` returns seconds and defaults to ``time.monotonic``. Inject a fake
    clock in tests.
    """

    def __init__(self, budgets: Budgets, clock: Callable[[], float] = time.monotonic) -> None:
        self.budgets = budgets
        self._clock = clock
        self._started = clock()
        self.spent_usd = 0.0
        self.candidates_evaluated = 0

    # ----------------------------------------------------------------- usage

    @property
    def elapsed_seconds(self) -> float:
        return self._clock() - self._started

    @property
    def max_runtime_seconds(self) -> float:
        return self.budgets.max_runtime_minutes * 60

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.budgets.max_analysis_cost_usd - self.spent_usd)

    @property
    def remaining_candidates(self) -> int:
        return max(0, self.budgets.max_candidates - self.candidates_evaluated)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_runtime_seconds - self.elapsed_seconds)

    def usage(self) -> dict[str, float | int]:
        return {
            "spent_usd": self.spent_usd,
            "max_analysis_cost_usd": self.budgets.max_analysis_cost_usd,
            "candidates_evaluated": self.candidates_evaluated,
            "max_candidates": self.budgets.max_candidates,
            "elapsed_seconds": self.elapsed_seconds,
            "max_runtime_seconds": self.max_runtime_seconds,
        }

    # -------------------------------------------------------------- checking

    def check(self) -> None:
        """Raise ``BudgetExhausted`` if any limit has been crossed."""
        if self.spent_usd > self.budgets.max_analysis_cost_usd:
            raise BudgetExhausted(
                BudgetLimit.ANALYSIS_COST,
                self.spent_usd,
                self.budgets.max_analysis_cost_usd,
                f"analysis cost budget exhausted: spent ${self.spent_usd:.4f} "
                f"of ${self.budgets.max_analysis_cost_usd:.2f} allowed",
            )
        elapsed = self.elapsed_seconds
        if elapsed > self.max_runtime_seconds:
            raise BudgetExhausted(
                BudgetLimit.RUNTIME,
                elapsed,
                self.max_runtime_seconds,
                f"runtime budget exhausted: {elapsed / 60:.1f} min elapsed "
                f"of {self.budgets.max_runtime_minutes:g} min allowed",
            )

    def ensure_can_spend(self, usd: float) -> None:
        """Raise before an operation expected to cost ``usd`` would overrun the budget."""
        usd = _validate_usd(usd)
        self.check()
        if self.spent_usd + usd > self.budgets.max_analysis_cost_usd:
            raise BudgetExhausted(
                BudgetLimit.ANALYSIS_COST,
                self.spent_usd + usd,
                self.budgets.max_analysis_cost_usd,
                f"analysis cost budget would be exceeded: ${self.spent_usd:.4f} spent + "
                f"${usd:.4f} requested > ${self.budgets.max_analysis_cost_usd:.2f} allowed",
            )

    # ------------------------------------------------------------- recording

    def record_cost(self, usd: float) -> None:
        """Record money already spent, then check every limit.

        The cost is recorded even if it pushes the mission over budget, because
        it was really spent.
        """
        self.spent_usd += _validate_usd(usd)
        self.check()

    def record_candidate(self) -> None:
        """Count one more candidate evaluation. Raises instead of counting past the limit."""
        self.check()
        if self.candidates_evaluated >= self.budgets.max_candidates:
            raise BudgetExhausted(
                BudgetLimit.CANDIDATES,
                self.candidates_evaluated + 1,
                self.budgets.max_candidates,
                f"candidate budget exhausted: {self.candidates_evaluated} of "
                f"{self.budgets.max_candidates} candidates already evaluated",
            )
        self.candidates_evaluated += 1


def _validate_usd(usd: float) -> float:
    usd = float(usd)
    if not math.isfinite(usd) or usd < 0:
        raise ValueError(f"cost must be a finite, non-negative amount (got {usd!r})")
    return usd
