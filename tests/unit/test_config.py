import pytest
import yaml
from pydantic import ValidationError

from endurance.core.config import (
    DEFAULT_TEMPLATE,
    ConfigError,
    EnduranceConfig,
    PrimaryObjective,
)

# Verbatim from the README's "Proposed Mission Configuration".
README_EXAMPLE = """\
project: rag-inference-service

repository: .

mission:
  crew: auto

workload:
  command:
    - python
    - -m
    - benchmarks.run

  evaluation_dataset: benchmarks/eval.jsonl
  requests: 1000
  concurrency: 4
  warmup_requests: 20
  repeats: 3

objectives:
  primary: cost_per_successful_request
  max_p95_latency_ms: 2000
  min_task_quality: 0.90
  min_relative_improvement: 0.05

policies:
  require_regression_tests: true
  prohibit_new_high_severity_findings: true
  require_no_unresolved_critical_findings: true
  require_human_approval: true

budgets:
  max_analysis_cost_usd: 5
  max_runtime_minutes: 30
  max_candidates: 8

execution:
  mode: isolated
  authorized: true
  network: restricted
"""

FULL_EXAMPLE = README_EXAMPLE + """
tests:
  command: [python, -m, pytest, -q]

pricing:
  models:
    model-a:
      input_usd_per_million_tokens: 3.0
      output_usd_per_million_tokens: 15.0
      source: https://example.com/pricing
      as_of: 2026-12-01
    model-b:
      input_usd_per_million_tokens: 0.25
      output_usd_per_million_tokens: 1.25
      source: internal contract 2026-Q4
"""


def _write(tmp_path, text, name="endurance.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def test_readme_example_loads(tmp_path):
    cfg = EnduranceConfig.load(_write(tmp_path, README_EXAMPLE))
    assert cfg.project == "rag-inference-service"
    assert cfg.mission.crew == "auto"
    assert cfg.workload.command == ["python", "-m", "benchmarks.run"]
    assert cfg.workload.requests == 1000
    assert cfg.workload.warmup_requests == 20
    assert cfg.objectives.primary is PrimaryObjective.COST_PER_SUCCESSFUL_REQUEST
    assert cfg.objectives.max_p95_latency_ms == 2000
    assert cfg.objectives.min_task_quality == 0.90
    assert cfg.policies.require_human_approval is True
    assert cfg.budgets.max_candidates == 8
    assert cfg.execution.mode == "isolated"
    assert cfg.execution.authorized is True
    assert cfg.execution.network == "restricted"
    # Sections the README example omits.
    assert cfg.tests is None
    assert cfg.pricing.models == {}


def test_full_example_loads(tmp_path):
    cfg = EnduranceConfig.load(_write(tmp_path, FULL_EXAMPLE))
    assert cfg.tests.command == ["python", "-m", "pytest", "-q"]
    a = cfg.pricing.models["model-a"]
    assert (a.input_usd_per_million_tokens, a.output_usd_per_million_tokens) == (3.0, 15.0)
    assert a.source == "https://example.com/pricing"
    assert str(a.as_of) == "2026-12-01"


def test_default_template_loads_and_is_safe():
    cfg = EnduranceConfig.loads(DEFAULT_TEMPLATE)
    assert cfg.execution.authorized is False
    assert cfg.execution.mode == "isolated"
    assert cfg.pricing.models == {}


def test_defaults_are_strict_and_price_free():
    cfg = EnduranceConfig(project="p")
    assert cfg.execution.authorized is False
    assert cfg.execution.mode == "isolated"
    assert cfg.pricing.models == {}
    assert all(cfg.policies.model_dump().values())


# --------------------------------------------------------------------------- #
# Rejection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path, key",
    [
        ((), "api_key"),
        (("execution",), "authorised"),  # British spelling typo
        (("policies",), "require_regresion_tests"),
        (("budgets",), "max_cost"),
        (("workload",), "timeout"),
    ],
)
def test_unknown_keys_are_rejected(path, key):
    data = yaml.safe_load(README_EXAMPLE)
    target = data
    for part in path:
        target = target[part]
    target[key] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        EnduranceConfig.model_validate(data)


def test_unknown_key_in_price_is_rejected():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        EnduranceConfig.loads(FULL_EXAMPLE.replace("source: internal contract", "cached_usd: 1\n      source: internal contract"))


def test_missing_price_source_is_rejected():
    text = FULL_EXAMPLE.replace("      source: internal contract 2026-Q4\n", "")
    with pytest.raises(ValidationError) as exc:
        EnduranceConfig.loads(text)
    errors = exc.value.errors()
    assert len(errors) == 1
    assert errors[0]["loc"] == ("pricing", "models", "model-b", "source")
    assert errors[0]["type"] == "missing"


@pytest.mark.parametrize("blank", ['""', "'   '"])
def test_blank_price_source_is_rejected(blank):
    text = FULL_EXAMPLE.replace("source: internal contract 2026-Q4", f"source: {blank}")
    with pytest.raises(ValidationError, match="source"):
        EnduranceConfig.loads(text)


def test_negative_price_is_rejected():
    with pytest.raises(ValidationError):
        EnduranceConfig.loads(FULL_EXAMPLE.replace("input_usd_per_million_tokens: 0.25", "input_usd_per_million_tokens: -1"))


@pytest.mark.parametrize("mode", ["docker", "remote", ""])
def test_execution_mode_must_be_local_or_isolated(mode):
    with pytest.raises(ValidationError):
        EnduranceConfig.loads(README_EXAMPLE.replace("mode: isolated", f"mode: {mode!r}"))


def test_crew_names_are_validated():
    ok = EnduranceConfig.loads(README_EXAMPLE.replace("crew: auto", "crew: [Nova, helios, kepler]"))
    assert ok.mission.crew == ["nova", "helios", "kepler"]
    with pytest.raises(ValidationError, match="unknown crew"):
        EnduranceConfig.loads(README_EXAMPLE.replace("crew: auto", "crew: [nova, hal9000]"))


def test_duplicate_yaml_keys_are_rejected():
    with pytest.raises(ConfigError, match="duplicate key 'authorized'"):
        EnduranceConfig.loads(README_EXAMPLE + "  authorized: false\n")


@pytest.mark.parametrize("text", ["", "- just\n- a list\n", "project: [unclosed"])
def test_non_mapping_or_invalid_yaml_is_rejected(text):
    with pytest.raises(ConfigError):
        EnduranceConfig.loads(text)


def test_unsafe_yaml_tags_are_rejected():
    with pytest.raises(ConfigError):
        EnduranceConfig.loads("project: !!python/object/apply:os.system ['echo hi']\n")


# --------------------------------------------------------------------------- #
# Round trip
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", [README_EXAMPLE, FULL_EXAMPLE, DEFAULT_TEMPLATE])
def test_load_dump_round_trip(tmp_path, text):
    cfg = EnduranceConfig.loads(text)
    out = tmp_path / "roundtrip.yaml"
    cfg.dump(out)
    assert EnduranceConfig.load(out) == cfg


def test_round_trip_with_explicit_crew(tmp_path):
    cfg = EnduranceConfig.loads(FULL_EXAMPLE.replace("crew: auto", "crew: [sentinel, kepler]"))
    out = tmp_path / "c.yaml"
    cfg.dump(out)
    assert EnduranceConfig.load(out) == cfg
