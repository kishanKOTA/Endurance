import json
import sqlite3
import threading

import pytest

from endurance.core.contracts import (
    Evidence,
    EvidenceStatus,
    Finding,
    FindingCategory,
    LaunchDecision,
    LaunchStatus,
    Location,
    PolicyOutcome,
    PolicyResult,
    Severity,
)
from endurance.missions.state import Mission, MissionState as S
from endurance.persistence.store import MissionNotFound, MissionStore


@pytest.fixture
def store(tmp_path):
    with MissionStore(tmp_path) as s:
        yield s


@pytest.fixture
def mission(store):
    m = Mission(project="demo", revision="abc123")
    m.transition(S.DISCOVERING, "start")
    m.log("atlas", "found services", count=2)
    store.save_mission(m)
    return m


def _finding(mission_id: str, line: int = 10) -> Finding:
    return Finding(
        mission_id=mission_id,
        agent="sentinel",
        rule_id="SEC-SECRET-001",
        category=FindingCategory.SECURITY,
        severity=Severity.CRITICAL,
        title="Hard-coded API key",
        component_id="app.settings",
        location=Location(path="app/settings.py", line=line, snippet='API_KEY = "sk-abcdefghijklmnopqrstu"'),
        evidence={"matched": "provider key pattern", "entropy": 4.2},
        confidence=0.95,
        limitations=["static match only"],
        remediation="Load from environment",
    )


def test_db_lives_under_repo_dot_endurance(tmp_path):
    with MissionStore(tmp_path) as s:
        assert s.path == tmp_path / ".endurance" / "endurance.db"
        assert s.path.is_file()


def test_mission_round_trip(store, mission):
    loaded = store.get_mission(mission.id)
    assert loaded == mission
    assert loaded.events[-1].data == {"count": 2}


def test_mission_update_overwrites_and_reopens(tmp_path):
    with MissionStore(tmp_path) as s:
        m = Mission(project="demo")
        s.save_mission(m)
        m.transition(S.DISCOVERING)
        m.transition(S.ANALYZING, "no workload configured")
        s.save_mission(m)
    with MissionStore(tmp_path) as s:  # survives reopening
        loaded = s.get_mission(m.id)
        assert loaded == m
        assert loaded.state is S.ANALYZING
        assert [x.id for x in s.list_missions()] == [m.id]


def test_missing_mission(store):
    with pytest.raises(MissionNotFound):
        store.get_mission("msn_nope")


def test_finding_round_trip_and_upsert(store, mission):
    f = _finding(mission.id)
    store.save_finding(f)
    assert store.get_findings(mission.id) == [f]
    assert "sk-abc" not in store.get_findings(mission.id)[0].location.snippet
    # Same issue on a different line keeps its id, so it replaces the old row.
    moved = _finding(mission.id, line=99)
    store.save_finding(moved)
    assert store.get_findings(mission.id) == [moved]


def test_finding_requires_existing_mission(store):
    with pytest.raises(MissionNotFound):
        store.save_finding(_finding("msn_missing"))


def test_evidence_round_trip_unknown_stays_null(store, mission):
    measured = Evidence(
        mission_id=mission.id,
        metric="input_tokens",
        value=0,
        unit="tokens",
        source_type="runtime_telemetry",
        evidence_status=EvidenceStatus.MEASURED,
        sample_count=100,
    )
    estimated = Evidence(
        mission_id=mission.id,
        metric="cost_per_1k",
        value=4.0,
        unit="usd",
        source_type="pricing_model",
        evidence_status=EvidenceStatus.ESTIMATED,
        assumptions=("list price from config",),
    )
    unknown = Evidence.unknown(
        mission_id=mission.id, metric="latency_p95", unit="ms", reason="no workload configured"
    )
    for ev in (measured, estimated, unknown):
        store.add_evidence(ev)

    assert store.get_evidence(mission.id) == [measured, estimated, unknown]
    back = store.get_evidence(mission.id, metric="latency_p95")
    assert back == [unknown]
    assert back[0].value is None and back[0].evidence_status is EvidenceStatus.UNKNOWN
    assert store.get_evidence(mission.id, metric="input_tokens")[0].value == 0

    # On disk the unknown value is JSON null, not 0.
    raw = sqlite3.connect(store.path).execute(
        "SELECT data FROM evidence WHERE metric = 'latency_p95'"
    ).fetchone()[0]
    assert json.loads(raw)["value"] is None


def test_evidence_is_append_only(store, mission):
    ev = Evidence.unknown(mission_id=mission.id, metric="m", unit="u", reason="r")
    a = store.add_evidence(ev)
    b = store.add_evidence(ev)
    assert b > a
    assert len(store.get_evidence(mission.id)) == 2


def test_model_artifact_round_trip(store, mission):
    decision = LaunchDecision(
        mission_id=mission.id,
        status=LaunchStatus.HOLD,
        policy_results=[PolicyResult(policy_id="regression_tests", outcome=PolicyOutcome.INSUFFICIENT_EVIDENCE)],
    )
    store.save_artifact(mission.id, "launch_decision", decision)
    assert store.get_artifact(mission.id, "launch_decision", LaunchDecision) == decision


def test_plain_json_artifacts(store, mission):
    discovery = {"languages": ["python"], "frameworks": {"fastapi": "0.115"}, "unknown_cost": None}
    store.save_artifact(mission.id, "discovery", discovery)
    store.save_artifact(mission.id, "baseline", [1, 2.5, True])
    assert store.get_artifact(mission.id, "discovery") == discovery
    assert store.list_artifacts(mission.id) == ["baseline", "discovery"]
    store.save_artifact(mission.id, "discovery", {"languages": []})  # replace
    assert store.get_artifact(mission.id, "discovery") == {"languages": []}


@pytest.mark.parametrize("bad", [{"x": float("nan")}, {"x": object()}, {1, 2}])
def test_non_json_artifacts_rejected(store, mission, bad):
    with pytest.raises(TypeError):
        store.save_artifact(mission.id, "baseline", bad)
    assert store.list_artifacts(mission.id) == []


@pytest.mark.parametrize("name", ["", "Discovery", "../etc", "a b", "x" * 65])
def test_bad_artifact_names_rejected(store, mission, name):
    with pytest.raises(ValueError):
        store.save_artifact(mission.id, name, {})


def test_missing_artifact(store, mission):
    with pytest.raises(KeyError):
        store.get_artifact(mission.id, "baseline")


def test_concurrent_writes_are_safe(store, mission):
    threads_n, per_thread = 8, 25
    errors: list[BaseException] = []

    def worker(t: int) -> None:
        try:
            for i in range(per_thread):
                store.add_evidence(
                    Evidence(
                        mission_id=mission.id,
                        metric=f"t{t}",
                        value=i,
                        unit="n",
                        source_type="test",
                        evidence_status=EvidenceStatus.MEASURED,
                    )
                )
                store.save_artifact(mission.id, f"thread-{t}", {"i": i})
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(threads_n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert errors == []
    assert len(store.get_evidence(mission.id)) == threads_n * per_thread
    for t in range(threads_n):
        assert [e.value for e in store.get_evidence(mission.id, f"t{t}")] == list(range(per_thread))
        assert store.get_artifact(mission.id, f"thread-{t}") == {"i": per_thread - 1}
