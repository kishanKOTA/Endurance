import pytest
from pydantic import ValidationError

from endurance.missions.state import (
    ABORT_STATES,
    TERMINAL_STATES,
    TRANSITIONS,
    InvalidTransition,
    Mission,
    MissionState as S,
)

HAPPY_PATH = [
    S.DISCOVERING,
    S.BASELINING,
    S.ANALYZING,
    S.PLANNING,
    S.AWAITING_APPROVAL,
    S.EXECUTING,
    S.BENCHMARKING,
    S.VERIFYING,
    S.GO,
]


def _walk(mission: Mission, path: list[S]) -> Mission:
    for state in path:
        mission.transition(state, f"enter {state.value}")
    return mission


def test_happy_path_records_auditable_events():
    m = _walk(Mission(project="demo"), HAPPY_PATH)
    assert m.state is S.GO
    assert m.is_terminal
    chain = [(e.from_state, e.to_state) for e in m.transitions]
    assert chain == list(zip([S.CREATED, *HAPPY_PATH[:-1]], HAPPY_PATH))
    assert all(e.message.startswith("enter ") for e in m.transitions)
    stamps = [e.timestamp for e in m.events]
    assert stamps == sorted(stamps)
    assert m.updated_at == m.events[-1].timestamp


@pytest.mark.parametrize("outcome", [S.GO, S.HOLD, S.NO_GO])
def test_verifying_reaches_each_launch_outcome(outcome):
    m = _walk(Mission(project="demo"), HAPPY_PATH[:-1])
    m.transition(outcome)
    assert m.state is outcome


def test_no_workload_skips_baselining():
    m = _walk(Mission(project="demo"), [S.DISCOVERING, S.ANALYZING])
    assert m.state is S.ANALYZING


def test_analysis_only_mission_goes_straight_to_verifying():
    m = _walk(Mission(project="demo"), [S.DISCOVERING, S.ANALYZING, S.VERIFYING, S.HOLD])
    assert m.state is S.HOLD


def test_rejected_candidate_returns_to_planning():
    m = _walk(Mission(project="demo"), HAPPY_PATH[:-1])
    m.transition(S.PLANNING, "candidate rejected: p95 latency regression; budget remains")
    assert m.state is S.PLANNING
    # And the loop can run again to a decision.
    _walk(m, [S.AWAITING_APPROVAL, S.EXECUTING, S.BENCHMARKING, S.VERIFYING, S.GO])
    assert m.state is S.GO
    assert sum(e.to_state is S.PLANNING for e in m.transitions) == 2


@pytest.mark.parametrize(
    "path, illegal",
    [
        ([], S.ANALYZING),  # cannot skip discovery
        ([], S.GO),  # cannot launch from nothing
        ([S.DISCOVERING], S.PLANNING),
        ([S.DISCOVERING, S.ANALYZING], S.EXECUTING),  # no execution without plan + approval
        ([S.DISCOVERING, S.ANALYZING, S.PLANNING], S.EXECUTING),  # approval is not skippable
        ([S.DISCOVERING, S.ANALYZING, S.PLANNING, S.AWAITING_APPROVAL, S.EXECUTING], S.VERIFYING),
        ([S.DISCOVERING], S.DISCOVERING),  # no self-loops
        ([S.DISCOVERING], S.CREATED),  # no going back
    ],
)
def test_illegal_transitions_raise_and_change_nothing(path, illegal):
    m = _walk(Mission(project="demo"), path)
    before_state, before_events = m.state, list(m.events)
    with pytest.raises(InvalidTransition) as exc:
        m.transition(illegal)
    assert exc.value.from_state is before_state
    assert exc.value.to_state is illegal
    assert "allowed from" in str(exc.value)
    assert m.state is before_state
    assert m.events == before_events


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATES, key=lambda s: s.value))
def test_terminal_states_are_final(terminal):
    assert TRANSITIONS[terminal] == frozenset()
    m = _walk(Mission(project="demo"), HAPPY_PATH[:-1])
    m.transition(terminal)
    for target in S:
        with pytest.raises(InvalidTransition, match="terminal state"):
            m.transition(target)
    assert m.state is terminal


@pytest.mark.parametrize("state", [s for s in S if s not in TERMINAL_STATES])
@pytest.mark.parametrize("abort", sorted(ABORT_STATES, key=lambda s: s.value))
def test_any_non_terminal_state_can_abort(state, abort):
    assert abort in TRANSITIONS[state]


def test_abort_from_middle_of_mission():
    m = _walk(Mission(project="demo"), [S.DISCOVERING, S.BASELINING])
    m.transition(S.BUDGET_EXHAUSTED, "runtime budget exhausted")
    assert m.is_terminal
    assert m.events[-1].message == "runtime budget exhausted"


def test_every_state_has_a_transitions_entry():
    assert set(TRANSITIONS) == set(S)


def test_agent_log_events():
    m = Mission(project="demo")
    m.transition(S.DISCOVERING)
    ev = m.log("Atlas", "found FastAPI app", endpoints=3, frameworks=["fastapi"])
    assert ev.kind == "agent" and ev.agent == "atlas"
    assert ev.data == {"endpoints": 3, "frameworks": ["fastapi"]}
    assert m.events[-1] is ev
    assert m.state is S.DISCOVERING  # logging never changes state
    with pytest.raises(TypeError, match="JSON"):
        m.log("atlas", "bad", obj=object())


def test_direct_state_assignment_raises():
    m = _walk(Mission(project="demo"), [S.DISCOVERING])
    before_events = list(m.events)
    with pytest.raises(AttributeError, match=r"read-only; change it with Mission\.transition\(\)"):
        m.state = S.GO
    with pytest.raises(AttributeError):
        setattr(m, "state", S.ANALYZING)
    assert m.state is S.DISCOVERING
    assert m.events == before_events
    # Other fields stay assignable, and transition() still works.
    m.revision = "def456"
    m.transition(S.ANALYZING)
    assert m.state is S.ANALYZING


def test_copies_keep_state_and_guard():
    import copy

    m = _walk(Mission(project="demo"), [S.DISCOVERING, S.ANALYZING])
    for clone in (copy.deepcopy(m), m.model_copy(deep=True), Mission.model_validate_json(m.model_dump_json())):
        assert clone == m and clone.state is S.ANALYZING
        with pytest.raises(AttributeError):
            clone.state = S.GO


def test_tampered_event_log_is_rejected_on_load():
    m = _walk(Mission(project="demo"), [S.DISCOVERING, S.ANALYZING])
    data = m.model_dump(mode="json")
    data["state"] = "go"  # state not explained by the log
    with pytest.raises(ValidationError, match="not explained"):
        Mission.model_validate(data)
    data = m.model_dump(mode="json")
    data["events"][1]["to_state"] = "executing"  # illegal recorded move
    data["state"] = "executing"
    with pytest.raises(ValidationError, match="inconsistent"):
        Mission.model_validate(data)
