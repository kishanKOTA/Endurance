import pytest

from endurance.core.config import Budgets
from endurance.missions.budgets import BudgetExhausted, BudgetLimit, MissionBudget


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def budget(clock):
    return MissionBudget(Budgets(max_analysis_cost_usd=5, max_runtime_minutes=30, max_candidates=3), clock=clock)


def test_within_budget_is_fine(budget, clock):
    budget.record_cost(2.5)
    budget.record_cost(2.5)  # exactly at the limit is allowed
    budget.record_candidate()
    clock.now += 30 * 60  # exactly at the limit is allowed
    budget.check()
    assert budget.remaining_usd == 0
    assert budget.remaining_candidates == 2
    assert budget.usage()["spent_usd"] == 5.0


def test_analysis_cost_exhaustion(budget):
    budget.record_cost(4.0)
    with pytest.raises(BudgetExhausted) as exc:
        budget.record_cost(1.5)
    e = exc.value
    assert e.limit is BudgetLimit.ANALYSIS_COST
    assert (e.used, e.maximum) == (5.5, 5.0)
    assert "analysis cost budget exhausted" in str(e)
    assert "$5.5000 of $5.00" in str(e)
    assert budget.spent_usd == 5.5  # real spend is still recorded


def test_ensure_can_spend_blocks_before_overrun(budget):
    budget.record_cost(4.0)
    budget.ensure_can_spend(1.0)
    with pytest.raises(BudgetExhausted, match="would be exceeded") as exc:
        budget.ensure_can_spend(1.01)
    assert exc.value.limit is BudgetLimit.ANALYSIS_COST
    assert budget.spent_usd == 4.0  # nothing recorded


def test_candidate_exhaustion(budget):
    for _ in range(3):
        budget.record_candidate()
    with pytest.raises(BudgetExhausted) as exc:
        budget.record_candidate()
    e = exc.value
    assert e.limit is BudgetLimit.CANDIDATES
    assert e.maximum == 3
    assert "candidate budget exhausted: 3 of 3" in str(e)
    assert budget.candidates_evaluated == 3  # not counted past the limit


def test_runtime_exhaustion(budget, clock):
    clock.now += 30 * 60 + 1
    with pytest.raises(BudgetExhausted) as exc:
        budget.check()
    e = exc.value
    assert e.limit is BudgetLimit.RUNTIME
    assert e.maximum == 1800
    assert "runtime budget exhausted" in str(e) and "of 30 min allowed" in str(e)
    # Every recording path also enforces runtime.
    with pytest.raises(BudgetExhausted, match="runtime"):
        budget.record_candidate()
    with pytest.raises(BudgetExhausted, match="runtime"):
        budget.record_cost(0)


def test_zero_cost_budget_allows_free_work_only(clock):
    b = MissionBudget(Budgets(max_analysis_cost_usd=0), clock=clock)
    b.record_cost(0)
    with pytest.raises(BudgetExhausted):
        b.record_cost(0.0001)


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf")])
def test_invalid_costs_rejected(budget, bad):
    with pytest.raises(ValueError):
        budget.record_cost(bad)
    assert budget.spent_usd == 0
