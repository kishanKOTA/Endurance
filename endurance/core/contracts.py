"""Core data contracts shared by every Endurance subsystem.

Implements the README's "Proposed Evidence Contract" and "Shared Architecture
and Evidence Graph" sections, plus the launch-readiness result types.

Ground rules enforced here rather than left to callers:

* An unknown measurement is ``value=None``, never ``0``.
* Estimated figures must state the assumptions they rest on.
* A finding's identity does not depend on the line it was found on.
* Snippets are redacted before they are stored.
* A GO decision cannot coexist with a failed or inconclusive mandatory policy.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = [
    "ArchitectureEdge",
    "ArchitectureNode",
    "EdgeKind",
    "Evidence",
    "EvidenceStatus",
    "Finding",
    "FindingCategory",
    "LaunchDecision",
    "LaunchStatus",
    "Location",
    "NodeKind",
    "PolicyOutcome",
    "PolicyResult",
    "Provenance",
    "Severity",
    "VerificationStatus",
    "redact",
]


class _Contract(BaseModel):
    """Base for all contracts: unknown fields are errors, not silently dropped."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------- #
# Evidence
# --------------------------------------------------------------------------- #


class EvidenceStatus(str, Enum):
    """How a value was obtained (README: "Measured vs. Estimated Results")."""

    MEASURED = "measured"
    """Directly observed resource consumption or execution behaviour."""
    MEASURED_EXPENDITURE = "measured_expenditure"
    """Authorized billing or provider expenditure records."""
    ESTIMATED = "estimated"
    """Measured or modelled usage multiplied by documented pricing assumptions."""
    UNKNOWN = "unknown"
    """Insufficient evidence to establish a reliable measurement."""


class Evidence(_Contract):
    """A single piece of quantitative evidence about a mission."""

    model_config = ConfigDict(frozen=True)

    mission_id: str
    revision: str | None = None
    workload_id: str | None = None
    component_id: str | None = None
    metric: str = Field(min_length=1)
    value: float | None = Field(default=None, allow_inf_nan=False)
    unit: str = Field(min_length=1)
    source_type: str = Field(min_length=1)
    evidence_status: EvidenceStatus
    artifact_id: str | None = None
    sample_count: int | None = Field(default=None, ge=0)
    assumptions: tuple[str, ...] = ()
    reason: str | None = None
    """Why the value is unknown. Required when ``evidence_status`` is UNKNOWN."""

    @model_validator(mode="after")
    def _check_status_consistency(self) -> Evidence:
        status = self.evidence_status
        if status is EvidenceStatus.UNKNOWN:
            if self.value is not None:
                raise ValueError(
                    "UNKNOWN evidence must have value=None; unknown is never zero "
                    f"(got value={self.value!r})"
                )
            if not self.reason:
                raise ValueError("UNKNOWN evidence must state a reason")
        elif self.value is None:
            raise ValueError(
                f"{status.value} evidence requires a value; use Evidence.unknown(...) "
                "when the value cannot be established"
            )
        if status is EvidenceStatus.ESTIMATED and not any(a.strip() for a in self.assumptions):
            raise ValueError("ESTIMATED evidence must list the assumptions it rests on")
        return self

    @property
    def is_known(self) -> bool:
        return self.evidence_status is not EvidenceStatus.UNKNOWN

    @classmethod
    def unknown(
        cls,
        *,
        mission_id: str,
        metric: str,
        unit: str,
        reason: str,
        source_type: str = "none",
        **fields: Any,
    ) -> Evidence:
        """Record that a metric could not be established, and why."""
        return cls(
            mission_id=mission_id,
            metric=metric,
            unit=unit,
            source_type=source_type,
            evidence_status=EvidenceStatus.UNKNOWN,
            value=None,
            reason=reason,
            **fields,
        )


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class FindingCategory(str, Enum):
    SECURITY = "security"
    COST = "cost"
    PERFORMANCE = "performance"
    RELIABILITY = "reliability"
    QUALITY = "quality"
    ARCHITECTURE = "architecture"


class VerificationStatus(str, Enum):
    UNVERIFIED = "unverified"
    CONFIRMED = "confirmed"
    FALSE_POSITIVE = "false_positive"
    REMEDIATED = "remediated"
    REMEDIATION_FAILED = "remediation_failed"


_MAX_SNIPPET_CHARS = 500
_REDACTED = "[REDACTED]"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private key blocks.
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    # AWS access key ids.
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Common provider-style API keys (sk-..., ghp_..., xoxb-..., etc.).
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"),
    # Bearer tokens.
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._\-+/=]{8,}"),
)

# key = "value" / key: value  for secret-looking keys; only the value is replaced.
# Strong secret keys: the value is a secret whatever it looks like, including
# an all-digit password or PIN. `pin` must be a standalone key component
# (pin, user_pin, pin_code) so that words like "shipping" or "spinner" don't match.
_STRONG_SECRET_KEY = r"""
    passw(?:or)?d | pwd | secret | private[_\-]?key | (?<![a-z0-9])pin(?![a-z])
"""
# Weak secret keys: usually a secret, but also common in harmless settings
# such as max_tokens=500 or token_limit=4096.
_WEAK_SECRET_KEY = r"""
    api[_\-]?key | token | credential
"""

_STRONG_SECRET_KEY_RE = re.compile(f"(?ix){_STRONG_SECRET_KEY}")

_SECRET_ASSIGNMENT = re.compile(
    rf"""(?ix)
    (?P<prefix>
      (?P<key>\b[\w.\-]*(?:{_STRONG_SECRET_KEY}|{_WEAK_SECRET_KEY})[\w.\-]*)
      ["']?\s*[:=]\s*
    )
    (?:"(?P<dq>[^"\n]*)"|'(?P<sq>[^'\n]*)'|(?P<bare>[^\s"',;)}}\]]+))
    """
)

# Bare (unquoted) literals that cannot be secrets.
_NUMERIC_LITERAL = re.compile(r"(?i)^[+-]?(?:\d[\d_]*)?\.?\d[\d_]*(?:e[+-]?\d+)?$")
_BOOL_OR_NULL_LITERAL = re.compile(r"(?i)^(?:true|false|none|null)$")


def _mask_assignment(m: re.Match[str]) -> str:
    prefix, dq, sq, bare = m.group("prefix", "dq", "sq", "bare")
    if dq is not None:
        return f'{prefix}"{_REDACTED}"'
    if sq is not None:
        return f"{prefix}'{_REDACTED}'"
    if bare.startswith("[REDACTED"):  # already masked by an earlier pattern
        return m.group(0)
    # Booleans and null are never secrets, whatever the key.
    if _BOOL_OR_NULL_LITERAL.match(bare):
        return m.group(0)
    # Numbers are kept only under weak keys (max_tokens=500); under a strong
    # key (password: 123456, pin=4321) they are masked.
    if _NUMERIC_LITERAL.match(bare) and not _STRONG_SECRET_KEY_RE.search(m.group("key")):
        return m.group(0)
    return f"{prefix}{_REDACTED}"


def redact(text: str) -> str:
    """Mask likely secrets in a source snippet before it is stored or reported."""
    out = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            out = pattern.sub(lambda m: m.group(1) + _REDACTED, out)
        else:
            out = pattern.sub(_REDACTED, out)
    out = _SECRET_ASSIGNMENT.sub(_mask_assignment, out)
    if len(out) > _MAX_SNIPPET_CHARS:
        out = out[:_MAX_SNIPPET_CHARS] + "…"
    return out


class Location(_Contract):
    """Where a finding was observed. ``snippet`` is redacted on construction."""

    path: str = Field(min_length=1)
    line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    snippet: str | None = None

    @field_validator("path")
    @classmethod
    def _normalise_path(cls, v: str) -> str:
        return v.replace("\\", "/")

    @field_validator("snippet")
    @classmethod
    def _redact_snippet(cls, v: str | None) -> str | None:
        return None if v is None else redact(v)

    @model_validator(mode="after")
    def _check_range(self) -> Location:
        if self.end_line is not None and (self.line is None or self.end_line < self.line):
            raise ValueError("end_line requires line and must be >= line")
        return self


def _normalise_snippet(snippet: str | None) -> str:
    return " ".join(snippet.split()) if snippet else ""


class Finding(_Contract):
    """A structured engineering finding produced by a crew member."""

    id: str = ""
    """Defaults to ``"fnd_" + fingerprint``."""
    mission_id: str
    agent: str = Field(min_length=1)
    rule_id: str = Field(min_length=1)
    category: FindingCategory
    severity: Severity
    title: str = Field(min_length=1)
    description: str = ""
    component_id: str | None = None
    location: Location | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(ge=0.0, le=1.0)
    limitations: list[str] = Field(default_factory=list)
    remediation: str | None = None
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    related_findings: list[str] = Field(default_factory=list)

    @field_validator("agent")
    @classmethod
    def _lower_agent(cls, v: str) -> str:
        return v.lower()

    @property
    def fingerprint(self) -> str:
        """Stable identity across line shifts and missions.

        Built from rule, category, component, file path and the whitespace-
        normalised (redacted) snippet. Line numbers, mission id, severity and
        wording are deliberately excluded so the same issue keeps its identity
        when code moves or a description is reworded.
        """
        loc = self.location
        parts = (
            self.rule_id,
            self.category.value,
            self.component_id or "",
            loc.path if loc else "",
            _normalise_snippet(loc.snippet if loc else None),
        )
        digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
        return digest[:16]

    @model_validator(mode="after")
    def _default_id(self) -> Finding:
        if not self.id:
            self.id = f"fnd_{self.fingerprint}"
        return self


# --------------------------------------------------------------------------- #
# Architecture graph
# --------------------------------------------------------------------------- #


class Provenance(str, Enum):
    OBSERVED = "observed"
    """Seen directly in source, configuration or runtime telemetry."""
    INFERRED = "inferred"
    """Deduced from indirect signals; not yet confirmed."""


class NodeKind(str, Enum):
    # Application components
    SERVICE = "service"
    MODULE = "module"
    FUNCTION = "function"
    API_ENDPOINT = "api_endpoint"
    # Infrastructure
    CONTAINER = "container"
    VIRTUAL_MACHINE = "virtual_machine"
    CLOUD_SERVICE = "cloud_service"
    # Data systems
    DATABASE = "database"
    QUEUE = "queue"
    STORAGE = "storage"
    # AI components
    LANGUAGE_MODEL = "language_model"
    EMBEDDING_MODEL = "embedding_model"
    VECTOR_STORE = "vector_store"
    # Dependencies and the outside world
    PACKAGE = "package"
    EXTERNAL_API = "external_api"
    # Security context
    TRUST_BOUNDARY = "trust_boundary"
    UNKNOWN = "unknown"


class EdgeKind(str, Enum):
    IMPORTS = "imports"
    INVOKES = "invokes"
    QUERIES = "queries"
    READS_FROM = "reads_from"
    WRITES_TO = "writes_to"
    DEPLOYS_TO = "deploys_to"
    DEPENDS_ON = "depends_on"
    CONTAINS = "contains"
    CROSSES_BOUNDARY = "crosses_boundary"


class ArchitectureNode(_Contract):
    id: str = Field(min_length=1)
    kind: NodeKind
    name: str = Field(min_length=1)
    provenance: Provenance
    location: Location | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    """Artifact ids supporting this node's existence."""


class ArchitectureEdge(_Contract):
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    kind: EdgeKind
    provenance: Provenance
    attributes: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)

    @property
    def id(self) -> str:
        return f"{self.source}-[{self.kind.value}]->{self.target}"


# --------------------------------------------------------------------------- #
# Launch readiness
# --------------------------------------------------------------------------- #


class LaunchStatus(str, Enum):
    GO = "GO"
    HOLD = "HOLD"
    NO_GO = "NO-GO"


class PolicyOutcome(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class PolicyResult(_Contract):
    policy_id: str = Field(min_length=1)
    description: str = ""
    mandatory: bool = True
    outcome: PolicyOutcome
    message: str = ""
    evidence_refs: list[str] = Field(default_factory=list)


DEFAULT_SCOPE_NOTE = (
    "This decision reflects compliance with the evaluated policies for the stated "
    "revision, workload and verification scope only. It does not guarantee complete "
    "software security or globally optimal operational costs. Deployment remains "
    "under developer control."
)


class LaunchDecision(_Contract):
    mission_id: str
    revision: str | None = None
    workload_id: str | None = None
    status: LaunchStatus
    policy_results: list[PolicyResult] = Field(default_factory=list)
    scope_note: str = Field(default=DEFAULT_SCOPE_NOTE, min_length=1)
    decided_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def _go_requires_passing_mandatory_policies(self) -> LaunchDecision:
        if self.status is LaunchStatus.GO:
            blocking = [
                p.policy_id
                for p in self.policy_results
                if p.mandatory and p.outcome is not PolicyOutcome.PASS
            ]
            if blocking:
                raise ValueError(
                    f"GO is not allowed while mandatory policies have not passed: {blocking}"
                )
        return self
