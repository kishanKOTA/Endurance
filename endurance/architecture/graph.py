"""Shared architecture graph built from the ArchitectureNode/ArchitectureEdge contracts."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterable
from typing import Any

import networkx as nx

from endurance.core.contracts import (
    ArchitectureEdge,
    ArchitectureNode,
    EdgeKind,
    NodeKind,
    Provenance,
)

__all__ = ["ArchitectureGraph"]

_NODE = "node"
_EDGE = "edge"


def _merge_refs(a: list[str], b: list[str]) -> list[str]:
    return list(dict.fromkeys([*a, *b]))


def _pick(old: Any, new: Any) -> tuple[Any, Any]:
    """Return (winner, loser): observed beats inferred, otherwise the existing record wins."""
    if new.provenance is Provenance.OBSERVED and old.provenance is Provenance.INFERRED:
        return new, old
    return old, new


class ArchitectureGraph:
    """A directed multigraph of architecture contracts.

    Nodes are keyed by id; edges by ``(source, target, kind)``. Adding a record
    that already exists merges the two: an OBSERVED record upgrades an INFERRED
    one (its kind, name and location win), and an INFERRED record never
    downgrades an OBSERVED one (it can only fill in missing attributes).
    """

    def __init__(self) -> None:
        self._g: nx.MultiDiGraph = nx.MultiDiGraph()

    # ---------------------------------------------------------------- nodes

    def add_node(self, node: ArchitectureNode) -> ArchitectureNode:
        old: ArchitectureNode | None = self._g.nodes[node.id][_NODE] if node.id in self._g else None
        if old is not None:
            winner, loser = _pick(old, node)
            kind = winner.kind
            if kind is NodeKind.UNKNOWN and loser.kind is not NodeKind.UNKNOWN:
                kind = loser.kind
            node = winner.model_copy(
                update={
                    "kind": kind,
                    "location": winner.location or loser.location,
                    "attributes": {**loser.attributes, **winner.attributes},
                    "evidence_refs": _merge_refs(winner.evidence_refs, loser.evidence_refs),
                }
            )
        self._g.add_node(node.id, **{_NODE: node})
        return node

    def has_node(self, node_id: str) -> bool:
        return node_id in self._g

    def node(self, node_id: str) -> ArchitectureNode:
        try:
            return self._g.nodes[node_id][_NODE]
        except KeyError:
            raise KeyError(f"no node {node_id!r}") from None

    def nodes(self, *kinds: NodeKind) -> list[ArchitectureNode]:
        found = (data[_NODE] for _, data in self._g.nodes(data=True))
        return sorted((n for n in found if not kinds or n.kind in kinds), key=lambda n: n.id)

    # ---------------------------------------------------------------- edges

    def add_edge(self, edge: ArchitectureEdge) -> ArchitectureEdge:
        for end in (edge.source, edge.target):
            if end not in self._g:
                raise KeyError(f"edge {edge.id} refers to unknown node {end!r}")
        key = edge.kind.value
        if self._g.has_edge(edge.source, edge.target, key):
            old: ArchitectureEdge = self._g.edges[edge.source, edge.target, key][_EDGE]
            winner, loser = _pick(old, edge)
            edge = winner.model_copy(
                update={
                    "attributes": {**loser.attributes, **winner.attributes},
                    "evidence_refs": _merge_refs(winner.evidence_refs, loser.evidence_refs),
                }
            )
        self._g.add_edge(edge.source, edge.target, key=key, **{_EDGE: edge})
        return edge

    def edge(self, source: str, target: str, kind: EdgeKind) -> ArchitectureEdge:
        try:
            return self._g.edges[source, target, kind.value][_EDGE]
        except KeyError:
            raise KeyError(f"no edge {source}-[{kind.value}]->{target}") from None

    def has_edge(self, source: str, target: str, kind: EdgeKind | None = None) -> bool:
        if kind is None:
            return self._g.has_edge(source, target)
        return self._g.has_edge(source, target, kind.value)

    def edges(self, *kinds: EdgeKind) -> list[ArchitectureEdge]:
        found = (data[_EDGE] for _, _, data in self._g.edges(data=True))
        return sorted((e for e in found if not kinds or e.kind in kinds), key=lambda e: e.id)

    def out_edges(self, node_id: str) -> list[ArchitectureEdge]:
        return [data[_EDGE] for _, _, data in self._g.out_edges(node_id, data=True)]

    def in_edges(self, node_id: str) -> list[ArchitectureEdge]:
        return [data[_EDGE] for _, _, data in self._g.in_edges(node_id, data=True)]

    # ---------------------------------------------------------------- queries

    def reachable(self, source: str, *kinds: NodeKind) -> list[ArchitectureNode]:
        """Nodes reachable from ``source`` along edges (excluding ``source``).

        With ``kinds``, only nodes of those kinds are returned, though the
        search still passes through nodes of any kind.
        """
        if source not in self._g:
            raise KeyError(f"no node {source!r}")
        seen = {source}
        queue = deque([source])
        while queue:
            for nxt in self._g.successors(queue.popleft()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        seen.discard(source)
        return [n for n in self.nodes(*kinds) if n.id in seen]

    def path_provenance(self, a: str, b: str) -> Provenance | None:
        """How well-supported a path from ``a`` to ``b`` is.

        OBSERVED if a path exists using only observed nodes and edges, INFERRED
        if a path exists only through inferred nodes or edges, None if there is
        no path.
        """
        for end in (a, b):
            if end not in self._g:
                raise KeyError(f"no node {end!r}")
        if a == b:
            return self.node(a).provenance
        if not nx.has_path(self._g, a, b):
            return None
        observed = nx.subgraph_view(
            self._g,
            filter_node=lambda n: self._g.nodes[n][_NODE].provenance is Provenance.OBSERVED,
            filter_edge=lambda u, v, k: self._g.edges[u, v, k][_EDGE].provenance is Provenance.OBSERVED,
        )
        if a in observed and b in observed and nx.has_path(observed, a, b):
            return Provenance.OBSERVED
        return Provenance.INFERRED

    def summary(self) -> dict[str, Any]:
        nodes = self.nodes()
        edges = self.edges()
        return {
            "nodes": len(nodes),
            "edges": len(edges),
            "nodes_by_kind": dict(sorted(Counter(n.kind.value for n in nodes).items())),
            "edges_by_kind": dict(sorted(Counter(e.kind.value for e in edges).items())),
            "nodes_by_provenance": dict(sorted(Counter(n.provenance.value for n in nodes).items())),
            "edges_by_provenance": dict(sorted(Counter(e.provenance.value for e in edges).items())),
        }

    def __len__(self) -> int:
        return self._g.number_of_nodes()

    def __contains__(self, node_id: object) -> bool:
        return node_id in self._g

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ArchitectureGraph):
            return NotImplemented
        return self.nodes() == other.nodes() and self.edges() == other.edges()

    # ---------------------------------------------------------------- serialisation

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [n.model_dump(mode="json") for n in self.nodes()],
            "edges": [e.model_dump(mode="json") for e in self.edges()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArchitectureGraph:
        if not isinstance(data, dict) or set(data) - {"nodes", "edges"}:
            raise ValueError("graph data must be a mapping with only 'nodes' and 'edges'")
        g = cls()
        for raw in data.get("nodes", []):
            g.add_node(ArchitectureNode.model_validate(raw))
        for raw in data.get("edges", []):
            g.add_edge(ArchitectureEdge.model_validate(raw))
        return g

    @classmethod
    def from_records(
        cls, nodes: Iterable[ArchitectureNode], edges: Iterable[ArchitectureEdge] = ()
    ) -> ArchitectureGraph:
        g = cls()
        for n in nodes:
            g.add_node(n)
        for e in edges:
            g.add_edge(e)
        return g
