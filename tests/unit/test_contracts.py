import json

import pytest
from pydantic import ValidationError

from endurance.core.contracts import (
    ArchitectureEdge,
    ArchitectureNode,
    EdgeKind,
    Evidence,
    EvidenceStatus,
    Finding,
    FindingCategory,
    LaunchDecision,
    LaunchStatus,
    Location,
    NodeKind,
    PolicyOutcome,
    PolicyResult,
    Provenance,
    Severity,
)

# --------------------------------------------------------------------------- #
# Evidence: unknown is never zero
# --------------------------------------------------------------------------- #


def _unknown_tokens() -> Evidence:
    return Evidence.unknown(
        mission_id="mission_demo",
        metric="input_tokens",
        unit="tokens_per_successful_request",
        reason="no runtime telemetry collected",
    )


def test_readme_evidence_example_parses():
    payload = {
        "mission_id": "mission_demo",
        "revision": "baseline_commit",
        "workload_id": "rag_eval_v1",
        "component_id": "llm_generation",
        "metric": "input_tokens",
        "value": 8000,
        "unit": "tokens_per_successful_request",
        "source_type": "runtime_telemetry",
        "evidence_status": "measured",
        "artifact_id": "trace_demo",
        "sample_count": 100,
    }
    ev = Evidence.model_validate(payload)
    assert ev.evidence_status is EvidenceStatus.MEASURED
    assert ev.value == 8000


def test_unknown_helper_has_no_value_and_keeps_reason():
    ev = _unknown_tokens()
    assert ev.evidence_status is EvidenceStatus.UNKNOWN
    assert ev.value is None
    assert ev.reason == "no runtime telemetry collected"
    assert not ev.is_known


@pytest.mark.parametrize("bad_value", [0, 0.0, -0.0, 1])
def test_unknown_with_any_value_is_rejected(bad_value):
    with pytest.raises(ValidationError, match="unknown is never zero"):
        Evidence(
            mission_id="m",
            metric="input_tokens",
            unit="tokens",
            source_type="none",
            evidence_status=EvidenceStatus.UNKNOWN,
            value=bad_value,
            reason="no data",
        )


def test_unknown_serialises_as_null_not_zero():
    data = json.loads(_unknown_tokens().model_dump_json())
    assert data["value"] is None
    assert data["value"] != 0
    # And it round-trips without becoming zero.
    assert Evidence.model_validate(data).value is None


def test_unknown_requires_reason():
    with pytest.raises(ValidationError, match="reason"):
        Evidence(
            mission_id="m",
            metric="latency_p95",
            unit="ms",
            source_type="none",
            evidence_status=EvidenceStatus.UNKNOWN,
        )


def test_unknown_evidence_is_immutable():
    ev = _unknown_tokens()
    with pytest.raises(ValidationError):
        ev.value = 0  # type: ignore[misc]


@pytest.mark.parametrize(
    "status", [EvidenceStatus.MEASURED, EvidenceStatus.MEASURED_EXPENDITURE, EvidenceStatus.ESTIMATED]
)
def test_known_statuses_require_a_value(status):
    with pytest.raises(ValidationError, match="requires a value"):
        Evidence(
            mission_id="m",
            metric="cost",
            unit="usd",
            source_type="billing",
            evidence_status=status,
            assumptions=("list price",),
        )


def test_measured_zero_is_a_legitimate_measurement():
    ev = Evidence(
        mission_id="m",
        metric="llm_calls",
        unit="calls_per_request",
        source_type="runtime_telemetry",
        evidence_status=EvidenceStatus.MEASURED,
        value=0,
    )
    assert ev.value == 0 and ev.is_known


def test_estimated_requires_assumptions():
    kwargs = dict(
        mission_id="m",
        metric="cost_per_1k_requests",
        value=4.0,
        unit="usd",
        source_type="pricing_model",
        evidence_status=EvidenceStatus.ESTIMATED,
    )
    with pytest.raises(ValidationError, match="assumptions"):
        Evidence(**kwargs)
    with pytest.raises(ValidationError, match="assumptions"):
        Evidence(**kwargs, assumptions=("  ",))
    ev = Evidence(**kwargs, assumptions=("provider list price 2026-12",))
    assert ev.assumptions == ("provider list price 2026-12",)


def test_non_finite_values_rejected():
    with pytest.raises(ValidationError):
        Evidence(
            mission_id="m",
            metric="latency",
            value=float("nan"),
            unit="ms",
            source_type="runtime_telemetry",
            evidence_status=EvidenceStatus.MEASURED,
        )


# --------------------------------------------------------------------------- #
# Finding: fingerprint survives line changes
# --------------------------------------------------------------------------- #


def _finding(line: int, **overrides) -> Finding:
    fields = dict(
        mission_id="mission_demo",
        agent="Sentinel",
        rule_id="SEC-SQLI-001",
        category=FindingCategory.SECURITY,
        severity=Severity.HIGH,
        title="SQL built with string formatting",
        component_id="api.search",
        location=Location(
            path="app/search.py",
            line=line,
            snippet='cursor.execute(f"SELECT * FROM docs WHERE q = {q}")',
        ),
        confidence=0.8,
    )
    fields.update(overrides)
    return Finding(**fields)


def test_fingerprint_survives_line_changes():
    a = _finding(line=42)
    b = _finding(line=97)
    assert a.location.line != b.location.line
    assert a.fingerprint == b.fingerprint
    assert a.id == b.id


def test_fingerprint_survives_line_range_and_whitespace_changes():
    a = _finding(line=10)
    b = _finding(
        line=200,
        location=Location(
            path="app/search.py",
            line=200,
            end_line=202,
            snippet='cursor.execute(f"SELECT * FROM docs WHERE q = {q}")   ',
        ),
    )
    assert a.fingerprint == b.fingerprint


def test_fingerprint_ignores_mission_severity_and_wording():
    a = _finding(line=1)
    b = _finding(
        line=2,
        mission_id="other_mission",
        severity=Severity.CRITICAL,
        title="Reworded title",
        description="new text",
        confidence=0.3,
    )
    assert a.fingerprint == b.fingerprint


def test_windows_and_posix_paths_share_a_fingerprint():
    a = _finding(line=1)
    b = _finding(line=1, location=Location(path="app\\search.py", line=1, snippet=a.location.snippet))
    assert a.fingerprint == b.fingerprint


@pytest.mark.parametrize(
    "overrides",
    [
        {"rule_id": "SEC-XSS-001"},
        {"component_id": "api.ingest"},
        {"category": FindingCategory.PERFORMANCE},
        {"location": Location(path="app/other.py", line=42)},
    ],
)
def test_fingerprint_changes_when_identity_changes(overrides):
    assert _finding(line=42).fingerprint != _finding(line=42, **overrides).fingerprint


def test_default_id_is_prefixed_fingerprint():
    f = _finding(line=5)
    assert f.id == f"fnd_{f.fingerprint}"
    assert len(f.fingerprint) == 16


def test_explicit_id_is_kept():
    assert _finding(line=5, id="fnd_custom").id == "fnd_custom"


def test_confidence_bounds():
    with pytest.raises(ValidationError):
        _finding(line=1, confidence=1.5)
    with pytest.raises(ValidationError):
        _finding(line=1, confidence=-0.1)


# --------------------------------------------------------------------------- #
# Snippet redaction
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "snippet, secret",
    [
        ('OPENAI_API_KEY = "sk-abcdefghijklmnop1234567890"', "sk-abcdefghijklmnop1234567890"),
        ("aws_access_key_id=AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
        ('password: "hunter2 with spaces"', "hunter2 with spaces"),
        ("headers = {'Authorization': 'Bearer eyJhbGciOiJIUzI1NiJ9.abc'}", "eyJhbGciOiJIUzI1NiJ9"),
        ("db_password=s3cr3t", "s3cr3t"),
    ],
)
def test_snippet_is_redacted(snippet, secret):
    loc = Location(path="cfg.py", line=1, snippet=snippet)
    assert secret not in loc.snippet
    assert "[REDACTED]" in loc.snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "max_tokens=500",
        "token_limit=4096",
        "max_tokens = 4_096",
        "token_budget: 0.75",
        "token_ttl=1e-3",
        "refresh_token_enabled=True",
        "verify_token: false",
        "api_key=None",
        "secret: null",
        "client(max_tokens=500, timeout=30)",
    ],
)
def test_numeric_boolean_and_null_values_are_not_masked(snippet):
    assert Location(path="cfg.py", snippet=snippet).snippet == snippet


@pytest.mark.parametrize(
    "snippet, expected",
    [
        ('token="abc123secretvalue"', 'token="[REDACTED]"'),
        ("token=abc123secretvalue", "token=[REDACTED]"),
        ("token='abc123secretvalue'", "token='[REDACTED]'"),
        # Only bare literals are exempt: a quoted string is treated as a secret.
        ('token="500"', 'token="[REDACTED]"'),
    ],
)
def test_string_token_values_are_still_masked(snippet, expected):
    loc = Location(path="cfg.py", snippet=snippet)
    assert loc.snippet == expected
    assert "abc123secretvalue" not in loc.snippet


@pytest.mark.parametrize(
    "snippet, expected",
    [
        ("password: 123456", "password: [REDACTED]"),
        ("pin=4321", "pin=[REDACTED]"),
        ("PIN = 4321", "PIN = [REDACTED]"),
        ("user_pin=0000", "user_pin=[REDACTED]"),
        ("pin_code: 1234", "pin_code: [REDACTED]"),
        ("db_passwd=2024", "db_passwd=[REDACTED]"),
        ("pwd=987654", "pwd=[REDACTED]"),
        ("client_secret=31415926", "client_secret=[REDACTED]"),
        ("private_key=12345678", "private_key=[REDACTED]"),
    ],
)
def test_numeric_values_under_strong_secret_keys_are_masked(snippet, expected):
    assert Location(path="cfg.py", snippet=snippet).snippet == expected


@pytest.mark.parametrize(
    "snippet",
    [
        "max_tokens=500",
        "token_limit=4096",
        "api_key_version=2",
        # "pin" only counts as a whole key component, not inside other words.
        "shipping=5",
        "spinner_count=3",
        "pinned=1",
        # Booleans and null are never masked, even under strong keys.
        "pin_memory=True",
        "password: null",
    ],
)
def test_numbers_under_weak_or_non_secret_keys_stay_visible(snippet):
    assert Location(path="cfg.py", snippet=snippet).snippet == snippet


def test_redacted_secret_does_not_leak_through_fingerprint_inputs():
    a = _finding(line=1, location=Location(path="cfg.py", line=1, snippet='token = "aaaaaaaa"'))
    b = _finding(line=9, location=Location(path="cfg.py", line=9, snippet='token = "bbbbbbbb"'))
    assert a.location.snippet == b.location.snippet == 'token = "[REDACTED]"'


def test_long_snippet_is_truncated():
    loc = Location(path="x.py", snippet="a" * 5000)
    assert len(loc.snippet) <= 501


# --------------------------------------------------------------------------- #
# Architecture graph
# --------------------------------------------------------------------------- #


def test_architecture_node_and_edge_provenance():
    api = ArchitectureNode(id="api.search", kind=NodeKind.API_ENDPOINT, name="/search", provenance=Provenance.OBSERVED)
    llm = ArchitectureNode(id="llm.gen", kind=NodeKind.LANGUAGE_MODEL, name="provider-llm", provenance=Provenance.INFERRED)
    edge = ArchitectureEdge(source=api.id, target=llm.id, kind=EdgeKind.INVOKES, provenance=Provenance.INFERRED)
    assert edge.id == "api.search-[invokes]->llm.gen"
    assert json.loads(edge.model_dump_json())["provenance"] == "inferred"


def test_architecture_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        ArchitectureNode(id="x", kind="service", name="x", provenance="observed", verified=True)


# --------------------------------------------------------------------------- #
# Launch decision
# --------------------------------------------------------------------------- #


def test_no_go_serialises_with_hyphen():
    d = LaunchDecision(mission_id="m", status=LaunchStatus.NO_GO)
    assert json.loads(d.model_dump_json())["status"] == "NO-GO"
    assert "does not guarantee" in d.scope_note


@pytest.mark.parametrize("outcome", [PolicyOutcome.FAIL, PolicyOutcome.INSUFFICIENT_EVIDENCE])
def test_go_blocked_by_non_passing_mandatory_policy(outcome):
    with pytest.raises(ValidationError, match="GO is not allowed"):
        LaunchDecision(
            mission_id="m",
            status=LaunchStatus.GO,
            policy_results=[PolicyResult(policy_id="no_critical_findings", outcome=outcome)],
        )


def test_go_allowed_when_only_optional_policy_fails():
    d = LaunchDecision(
        mission_id="m",
        status=LaunchStatus.GO,
        policy_results=[
            PolicyResult(policy_id="regression_tests", outcome=PolicyOutcome.PASS),
            PolicyResult(policy_id="nice_to_have", mandatory=False, outcome=PolicyOutcome.FAIL),
        ],
    )
    assert d.status is LaunchStatus.GO


def test_scope_note_cannot_be_blank():
    with pytest.raises(ValidationError):
        LaunchDecision(mission_id="m", status=LaunchStatus.HOLD, scope_note="   ")
