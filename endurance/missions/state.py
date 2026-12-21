"""Mission lifecycle state machine.

States follow the README's "Mission State Management" diagram, plus the
terminal states FAILED, CANCELLED and BUDGET_EXHAUSTED. Every allowed move is
listed in ``TRANSITIONS``. Anything else raises ``InvalidTransition``, and each
successful move is recorded as a ``MissionEvent`` in the mission's audit log.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "ABORT_STATES",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "InvalidTransition",
    "Mission",
    "MissionEvent",
    "MissionState",
]


class MissionState(str, Enum):
    CREATED = "created"
    DISCOVERING = "discovering"
    BASELINING = "baselining"
    ANALYZING = "analyzing"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTING = "executing"
    BENCHMARKING = "benchmarking"
    VERIFYING = "verifying"
    # Launch outcomes
    GO = "go"
    HOLD = "hold"
    NO_GO = "no_go"
    # Abnormal endings
    FAILED = "failed"
    CANCELLED = "cancelled"
    BUDGET_EXHAUSTED = "budget_exhausted"


S = MissionState

ABORT_STATES: frozenset[MissionState] = frozenset({S.FAILED, S.CANCELLED, S.BUDGET_EXHAUSTED})
TERMINAL_STATES: frozenset[MissionState] = frozenset({S.GO, S.HOLD, S.NO_GO}) | ABORT_STATES

# Normal forward moves, one line per state. Abort moves are added below.
_FORWARD: dict[MissionState, frozenset[MissionState]] = {
    S.CREATED: frozenset({S.DISCOVERING}),
    # -> ANALYZING when no workload is configured, so there is nothing to baseline.
    S.DISCOVERING: frozenset({S.BASELINING, S.ANALYZING}),
    S.BASELINING: frozenset({S.ANALYZING}),
    # -> VERIFYING for an analysis-only mission (no candidates to plan).
    S.ANALYZING: frozenset({S.PLANNING, S.VERIFYING}),
    S.PLANNING: frozenset({S.AWAITING_APPROVAL}),
    S.AWAITING_APPROVAL: frozenset({S.EXECUTING}),
    S.EXECUTING: frozenset({S.BENCHMARKING}),
    S.BENCHMARKING: frozenset({S.VERIFYING}),
    # -> PLANNING when a candidate was rejected and budget remains.
    S.VERIFYING: frozenset({S.GO, S.HOLD, S.NO_GO, S.PLANNING}),
}

TRANSITIONS: dict[MissionState, frozenset[MissionState]] = {
    state: (_FORWARD[state] | ABORT_STATES) if state not in TERMINAL_STATES else frozenset()
    for state in MissionState
}


class InvalidTransition(Exception):
    def __init__(self, from_state: MissionState, to_state: MissionState, reason: str = "") -> None:
        self.from_state = from_state
        self.to_state = to_state
        if not reason:
            if from_state in TERMINAL_STATES:
                reason = f"{from_state.value} is a terminal state"
            else:
                allowed = ", ".join(sorted(s.value for s in TRANSITIONS[from_state]))
                reason = f"allowed from {from_state.value}: {allowed}"
        super().__init__(f"cannot move mission from {from_state.value} to {to_state.value} ({reason})")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MissionEvent(BaseModel):
    """One audit record: a state transition or an agent event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp: datetime = Field(default_factory=_now)
    kind: Literal["transition", "agent"]
    from_state: MissionState | None = None
    to_state: MissionState | None = None
    agent: str | None = None
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _shape(self) -> MissionEvent:
        if self.kind == "transition":
            if self.from_state is None or self.to_state is None or self.agent is not None:
                raise ValueError("transition events need from_state and to_state and no agent")
        elif not self.agent or self.from_state is not None or self.to_state is not None:
            raise ValueError("agent events need an agent and no states")
        return self


class Mission(BaseModel):
    """A mission and its audit trail.

    ``state`` can only be changed through ``transition()``: assigning to it
    raises ``AttributeError``, and loading a mission whose event log does not
    explain its current state is rejected.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: f"msn_{uuid.uuid4().hex[:12]}", min_length=1)
    project: str = Field(min_length=1)
    revision: str | None = None
    state: MissionState = MissionState.CREATED
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    events: list[MissionEvent] = Field(default_factory=list)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "state":
            raise AttributeError(
                "Mission.state is read-only; change it with Mission.transition(), "
                "which checks the move and records an audit event"
            )
        super().__setattr__(name, value)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def can_transition(self, to: MissionState) -> bool:
        return MissionState(to) in TRANSITIONS[self.state]

    def transition(self, to: MissionState, message: str = "") -> MissionEvent:
        to = MissionState(to)
        if not self.can_transition(to):
            raise InvalidTransition(self.state, to)
        event = MissionEvent(kind="transition", from_state=self.state, to_state=to, message=message)
        self.events.append(event)
        # The only write path for `state`: bypass the read-only guard above.
        super().__setattr__("state", to)
        self.updated_at = event.timestamp
        return event

    def log(self, agent: str, message: str, **data: Any) -> MissionEvent:
        """Record an agent event. ``data`` must be JSON-serialisable."""
        try:
            json.dumps(data, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"event data must be JSON-serialisable: {exc}") from exc
        event = MissionEvent(kind="agent", agent=agent.lower(), message=message, data=data)
        self.events.append(event)
        self.updated_at = event.timestamp
        return event

    @property
    def transitions(self) -> list[MissionEvent]:
        return [e for e in self.events if e.kind == "transition"]

    @model_validator(mode="after")
    def _events_explain_state(self) -> Mission:
        """The transition log must be a legal chain from CREATED to ``state``."""
        current = MissionState.CREATED
        for event in self.transitions:
            if event.from_state is not current or event.to_state not in TRANSITIONS[current]:
                raise ValueError(
                    f"event log is inconsistent: {event.from_state.value} -> "
                    f"{event.to_state.value} recorded while mission was {current.value}"
                )
            current = event.to_state
        if current is not self.state:
            raise ValueError(
                f"state {self.state.value} is not explained by the event log (ends at {current.value})"
            )
        return self
