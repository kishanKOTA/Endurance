"""Dynamic crew assembly (README: "Meet the Endurance Crew").

Each crew member is selected only when the discovered architecture gives a
reason for it, and every selection says what that reason is.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict

from endurance.architecture import catalog
from endurance.architecture.graph import ArchitectureGraph
from endurance.core.contracts import NodeKind

__all__ = ["CREW_ROLES", "IMPLEMENTED", "CrewSelection", "select_crew"]

CREW_ROLES: dict[str, str] = {
    "atlas": "Architecture Intelligence",
    "sentinel": "Cybersecurity",
    "kepler": "Cost Intelligence",
    "nova": "AI & Machine Learning",
    "helios": "Compute & Performance Engineering",
    "pixel": "Web Engineering",
    "orbit": "Data Engineering",
    "vector": "Backend Engineering",
    "nimbus": "Cloud & DevOps",
    "luna": "Mobile Engineering",
    "chain": "Blockchain",
    "patch": "Remediation Engineering",
    "apollo": "Mission Commander",
}

IMPLEMENTED: frozenset[str] = frozenset({"atlas", "sentinel", "kepler", "apollo"})


class CrewSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    role: str
    reason: str
    implemented: bool


def _names(nodes: list) -> str:
    shown = sorted({n.name for n in nodes})
    return ", ".join(shown[:4]) + (f" (+{len(shown) - 4} more)" if len(shown) > 4 else "")


def select_crew(graph: ArchitectureGraph, languages: Mapping[str, int]) -> list[CrewSelection]:
    """Pick crew members for a project, in README table order, each with a reason."""
    langs = {lang for lang, count in languages.items() if count > 0}
    packages = graph.nodes(NodeKind.PACKAGE)

    def category(*cats: str) -> list:
        return [p for p in packages if p.attributes.get("category") in cats]

    llm = graph.nodes(NodeKind.LANGUAGE_MODEL, NodeKind.EMBEDDING_MODEL, NodeKind.VECTOR_STORE)
    llm_pkgs = category(catalog.LLM_PROVIDER, catalog.LLM_FRAMEWORK, catalog.VECTOR_STORE)
    ml_pkgs = category(catalog.ML_FRAMEWORK)
    endpoints = graph.nodes(NodeKind.API_ENDPOINT)
    web_pkgs = category(catalog.WEB_FRAMEWORK)
    databases = graph.nodes(NodeKind.DATABASE)
    containers = graph.nodes(NodeKind.CONTAINER)
    cloud = graph.nodes(NodeKind.CLOUD_SERVICE, NodeKind.STORAGE, NodeKind.QUEUE, NodeKind.VIRTUAL_MACHINE)
    cloud_sdks = category(catalog.CLOUD_SDK)
    frontend_pkgs = category(catalog.FRONTEND_FRAMEWORK)
    data_pkgs = category(catalog.DATA_ENGINEERING)
    mobile_pkgs = category(catalog.MOBILE_FRAMEWORK)
    chain_pkgs = category(catalog.BLOCKCHAIN)

    reasons: dict[str, str] = {
        "atlas": "always: architecture discovery and crew assembly",
        "sentinel": "always: every mission has a security scope",
    }

    cost_drivers = []
    if llm:
        cost_drivers.append(f"model/vector services ({_names(llm)})")
    if databases:
        cost_drivers.append(f"databases ({_names(databases)})")
    if cloud or containers:
        cost_drivers.append(f"cloud/container resources ({_names([*cloud, *containers])})")
    if cost_drivers:
        reasons["kepler"] = "cost-bearing components: " + "; ".join(cost_drivers)

    if llm or llm_pkgs:
        reasons["nova"] = f"AI components: {_names([*llm, *llm_pkgs])}"
    if ml_pkgs:
        reasons["helios"] = f"ML/compute frameworks: {_names(ml_pkgs)}"
    front_langs = langs & {"typescript", "javascript", "html", "css", "vue", "svelte"}
    if frontend_pkgs or (front_langs and "html" in langs):
        reasons["pixel"] = (
            f"frontend frameworks: {_names(frontend_pkgs)}" if frontend_pkgs
            else f"web client files: {', '.join(sorted(front_langs))}"
        )
    if data_pkgs:
        reasons["orbit"] = f"data engineering frameworks: {_names(data_pkgs)}"
    if endpoints or web_pkgs or databases:
        bits = []
        if endpoints:
            bits.append(f"{len(endpoints)} API endpoint(s)")
        if web_pkgs:
            bits.append(f"web frameworks ({_names(web_pkgs)})")
        if databases:
            bits.append(f"databases ({_names(databases)})")
        reasons["vector"] = "backend: " + ", ".join(bits)
    if containers or cloud or cloud_sdks or "terraform" in langs:
        reasons["nimbus"] = f"infrastructure: {_names([*containers, *cloud, *cloud_sdks]) or 'Terraform files'}"
    mobile_langs = langs & {"swift", "kotlin", "dart", "objective-c"}
    if mobile_pkgs or mobile_langs:
        reasons["luna"] = f"mobile: {_names(mobile_pkgs) or ', '.join(sorted(mobile_langs))}"
    chain_langs = langs & {"solidity", "vyper"}
    if chain_pkgs or chain_langs:
        reasons["chain"] = f"blockchain: {_names(chain_pkgs) or ', '.join(sorted(chain_langs))}"

    reasons["patch"] = "always: remediation and verification of approved candidates"
    reasons["apollo"] = "always: mission coordination and launch decision"

    return [
        CrewSelection(name=name, role=role, reason=reasons[name], implemented=name in IMPLEMENTED)
        for name, role in CREW_ROLES.items()
        if name in reasons
    ]
