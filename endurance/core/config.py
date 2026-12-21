"""Mission configuration (`endurance.yaml`).

Mirrors the README's "Proposed Mission Configuration", plus:

* ``pricing.models``: per-model token prices, each with a required ``source``.
  Endurance ships no built-in prices: every price used in a cost estimate comes
  from the user's config, with a stated source.
* ``tests.command``: the regression test command.
* ``execution.authorized`` defaults to ``false`` and ``execution.mode`` is
  ``local`` or ``isolated``.

Unknown keys are errors everywhere, so a typo cannot silently disable a policy.
"""

from __future__ import annotations

from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "CREW",
    "DEFAULT_TEMPLATE",
    "Budgets",
    "ConfigError",
    "EnduranceConfig",
    "Execution",
    "MissionSettings",
    "ModelPrice",
    "Objectives",
    "Policies",
    "PrimaryObjective",
    "Pricing",
    "TestSettings",
    "Workload",
]

CREW: frozenset[str] = frozenset(
    {
        "atlas", "sentinel", "kepler", "nova", "helios", "pixel", "orbit",
        "vector", "nimbus", "luna", "chain", "patch", "apollo",
    }
)


class ConfigError(ValueError):
    """The config file could not be read as a YAML mapping."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


class MissionSettings(_Section):
    crew: Literal["auto"] | list[str] = "auto"
    """``auto`` lets Atlas assemble the crew; otherwise an explicit list of names."""

    @field_validator("crew")
    @classmethod
    def _known_crew(cls, v: str | list[str]) -> str | list[str]:
        if v == "auto":
            return v
        names = [n.strip().lower() for n in v]
        if not names:
            raise ValueError("crew list must not be empty; use 'auto' instead")
        unknown = sorted(set(names) - CREW)
        if unknown:
            raise ValueError(f"unknown crew member(s): {unknown}; known: {sorted(CREW)}")
        if len(set(names)) != len(names):
            raise ValueError("crew list contains duplicates")
        return names


class Workload(_Section):
    command: list[str] = Field(min_length=1)
    evaluation_dataset: str | None = None
    requests: int = Field(default=100, ge=1)
    concurrency: int = Field(default=1, ge=1)
    warmup_requests: int = Field(default=0, ge=0)
    repeats: int = Field(default=3, ge=1)

    @field_validator("command")
    @classmethod
    def _no_empty_args(cls, v: list[str]) -> list[str]:
        if not v[0].strip():
            raise ValueError("command must start with a program name")
        return v


class TestSettings(_Section):
    __test__ = False  # not a pytest test class

    command: list[str] = Field(min_length=1)

    @field_validator("command")
    @classmethod
    def _no_empty_program(cls, v: list[str]) -> list[str]:
        if not v[0].strip():
            raise ValueError("command must start with a program name")
        return v


class PrimaryObjective(str, Enum):
    COST_PER_SUCCESSFUL_REQUEST = "cost_per_successful_request"
    P95_LATENCY = "p95_latency"
    THROUGHPUT = "throughput"


class Objectives(_Section):
    primary: PrimaryObjective = PrimaryObjective.COST_PER_SUCCESSFUL_REQUEST
    max_p95_latency_ms: float | None = Field(default=None, gt=0)
    min_task_quality: float | None = Field(default=None, ge=0, le=1)
    min_relative_improvement: float = Field(default=0.05, ge=0, le=1)


class Policies(_Section):
    """Mandatory policies. All default to the strict setting."""

    require_regression_tests: bool = True
    prohibit_new_high_severity_findings: bool = True
    require_no_unresolved_critical_findings: bool = True
    require_human_approval: bool = True


class Budgets(_Section):
    max_analysis_cost_usd: float = Field(default=5.0, ge=0)
    max_runtime_minutes: float = Field(default=30.0, gt=0)
    max_candidates: int = Field(default=8, ge=1)


class Execution(_Section):
    mode: Literal["local", "isolated"] = "isolated"
    authorized: bool = False
    """Must be set to true explicitly before Endurance runs any workload."""
    network: Literal["none", "restricted", "open"] = "restricted"


class ModelPrice(_Section):
    input_usd_per_million_tokens: float = Field(ge=0, allow_inf_nan=False)
    output_usd_per_million_tokens: float = Field(ge=0, allow_inf_nan=False)
    source: str = Field(min_length=1)
    """Where the price came from (pricing page URL, contract, invoice...)."""
    as_of: date | None = None


class Pricing(_Section):
    models: dict[str, ModelPrice] = Field(default_factory=dict)
    """Empty by default: Endurance never ships built-in prices."""

    @field_validator("models")
    @classmethod
    def _non_blank_names(cls, v: dict[str, ModelPrice]) -> dict[str, ModelPrice]:
        if any(not name.strip() for name in v):
            raise ValueError("model names must not be blank")
        return v


# --------------------------------------------------------------------------- #
# Root
# --------------------------------------------------------------------------- #


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of keeping the last."""


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise ConfigError(f"duplicate key {key!r} at line {key_node.start_mark.line + 1}")
        seen.add(key)
    return loader.construct_mapping(node, deep=True)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


class EnduranceConfig(_Section):
    project: str = Field(min_length=1)
    repository: str = "."
    mission: MissionSettings = Field(default_factory=MissionSettings)
    workload: Workload | None = None
    tests: TestSettings | None = None
    objectives: Objectives = Field(default_factory=Objectives)
    policies: Policies = Field(default_factory=Policies)
    budgets: Budgets = Field(default_factory=Budgets)
    execution: Execution = Field(default_factory=Execution)
    pricing: Pricing = Field(default_factory=Pricing)

    @classmethod
    def loads(cls, text: str) -> EnduranceConfig:
        """Parse YAML text (safe loader only; duplicate keys rejected)."""
        try:
            data = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("config must be a YAML mapping at the top level")
        return cls.model_validate(data)

    @classmethod
    def load(cls, path: str | Path) -> EnduranceConfig:
        return cls.loads(Path(path).read_text(encoding="utf-8"))

    def dumps(self) -> str:
        return yaml.safe_dump(
            self.model_dump(mode="json"), sort_keys=False, allow_unicode=True
        )

    def dump(self, path: str | Path) -> None:
        Path(path).write_text(self.dumps(), encoding="utf-8")


DEFAULT_TEMPLATE = """\
# endurance.yaml: mission configuration for Endurance.
# Every key is validated: unknown or misspelled keys are rejected.
# Do not put credentials in this file. Provide them through your secret manager
# or environment at run time.

# Name of the project, used in reports.
project: my-project

# Path to the repository to analyze, relative to this file.
repository: .

mission:
  # "auto" lets Atlas pick the crew from the discovered architecture.
  # Or list members explicitly, e.g. [sentinel, kepler, nova].
  crew: auto

# Representative workload used for baseline and candidate benchmarks.
# Uncomment and point it at a command that exercises your application.
# workload:
#   command: [python, -m, benchmarks.run]
#   evaluation_dataset: benchmarks/eval.jsonl
#   requests: 1000          # requests per benchmark run
#   concurrency: 4
#   warmup_requests: 20     # excluded from measurements
#   repeats: 3              # repeated runs, used to estimate variability

# Regression test command. A candidate is rejected if this fails.
# tests:
#   command: [python, -m, pytest, -q]

objectives:
  # What to minimize: cost_per_successful_request, p95_latency or throughput
  # (throughput is maximized).
  primary: cost_per_successful_request
  # Hard limits a candidate must respect (leave null for no limit).
  max_p95_latency_ms: null
  min_task_quality: null         # 0.0 to 1.0
  # Smallest relative improvement worth accepting (0.05 = 5%).
  min_relative_improvement: 0.05

# Mandatory launch policies. Relaxing them weakens GO decisions.
policies:
  require_regression_tests: true
  prohibit_new_high_severity_findings: true
  require_no_unresolved_critical_findings: true
  require_human_approval: true

# Limits on what Endurance itself may spend on a mission.
budgets:
  max_analysis_cost_usd: 5
  max_runtime_minutes: 30
  max_candidates: 8

execution:
  # isolated: run workloads in a sandbox; local: run directly on this machine.
  mode: isolated
  # Endurance refuses to execute anything until you confirm you are authorized
  # to run and test this system.
  authorized: false
  # Network access for executed workloads: none, restricted or open.
  network: restricted

# Token prices for cost estimates. Endurance ships no built-in prices: add the
# models you use, with the source you took each price from. Costs for models
# not listed here are reported as unknown.
pricing:
  models: {}
  # models:
  #   example-model:
  #     input_usd_per_million_tokens: 1.00
  #     output_usd_per_million_tokens: 4.00
  #     source: https://example.com/pricing
  #     as_of: 2026-01-01
"""
