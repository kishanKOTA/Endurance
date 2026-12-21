import pytest

from endurance.architecture.graph import ArchitectureGraph
from endurance.core.contracts import ArchitectureEdge, ArchitectureNode, EdgeKind, NodeKind, Provenance

OBS, INF = Provenance.OBSERVED, Provenance.INFERRED


def node(id_, kind=NodeKind.FUNCTION, prov=OBS, **attrs):
    return ArchitectureNode(id=id_, kind=kind, name=id_, provenance=prov, attributes=attrs)


def edge(a, b, kind=EdgeKind.INVOKES, prov=OBS, **attrs):
    return ArchitectureEdge(source=a, target=b, kind=kind, provenance=prov, attributes=attrs)


def test_observed_node_upgrades_inferred():
    g = ArchitectureGraph()
    g.add_node(ArchitectureNode(id="db", kind=NodeKind.UNKNOWN, name="guess", provenance=INF, attributes={"a": 1, "b": 1}))
    merged = g.add_node(ArchitectureNode(id="db", kind=NodeKind.DATABASE, name="PostgreSQL", provenance=OBS, attributes={"b": 2}))
    assert merged.provenance is OBS
    assert (merged.kind, merged.name) == (NodeKind.DATABASE, "PostgreSQL")
    assert merged.attributes == {"a": 1, "b": 2}
    assert g.node("db") == merged


def test_inferred_node_never_downgrades_observed():
    g = ArchitectureGraph()
    g.add_node(ArchitectureNode(id="db", kind=NodeKind.DATABASE, name="PostgreSQL", provenance=OBS, attributes={"b": 2}))
    merged = g.add_node(ArchitectureNode(id="db", kind=NodeKind.QUEUE, name="guess", provenance=INF, attributes={"b": 9, "c": 3}))
    assert merged.provenance is OBS
    assert (merged.kind, merged.name) == (NodeKind.DATABASE, "PostgreSQL")
    assert merged.attributes == {"b": 2, "c": 3}  # inferred only fills gaps


def test_edge_upgrade_and_no_downgrade():
    g = ArchitectureGraph.from_records([node("a"), node("b")])
    g.add_edge(edge("a", "b", prov=INF))
    assert g.add_edge(edge("a", "b", prov=OBS)).provenance is OBS
    assert g.add_edge(edge("a", "b", prov=INF)).provenance is OBS
    assert len(g.edges()) == 1
    # A different kind between the same nodes is a separate edge.
    g.add_edge(edge("a", "b", kind=EdgeKind.IMPORTS))
    assert len(g.edges()) == 2


def test_edge_requires_known_nodes():
    g = ArchitectureGraph.from_records([node("a")])
    with pytest.raises(KeyError, match="unknown node 'b'"):
        g.add_edge(edge("a", "b"))


def _chain_graph(middle_edge_prov):
    g = ArchitectureGraph.from_records(
        [node("ep", NodeKind.API_ENDPOINT), node("handler"), node("helper"),
         node("llm", NodeKind.LANGUAGE_MODEL), node("island", NodeKind.DATABASE)],
        [edge("ep", "handler"), edge("handler", "helper", prov=middle_edge_prov), edge("helper", "llm")],
    )
    return g


def test_reachable_filters_by_kind():
    g = _chain_graph(INF)
    assert [n.id for n in g.reachable("ep")] == ["handler", "helper", "llm"]
    assert [n.id for n in g.reachable("ep", NodeKind.LANGUAGE_MODEL)] == ["llm"]
    assert g.reachable("ep", NodeKind.DATABASE) == []
    assert g.reachable("llm") == []


def test_path_provenance():
    assert _chain_graph(OBS).path_provenance("ep", "llm") is OBS
    assert _chain_graph(INF).path_provenance("ep", "llm") is INF
    assert _chain_graph(OBS).path_provenance("ep", "island") is None
    assert _chain_graph(OBS).path_provenance("llm", "ep") is None  # direction matters


def test_path_provenance_prefers_any_fully_observed_route():
    g = _chain_graph(INF)
    g.add_edge(edge("ep", "llm", prov=OBS))  # a direct observed route also exists
    assert g.path_provenance("ep", "llm") is OBS


def test_path_through_inferred_node_is_inferred():
    g = ArchitectureGraph.from_records(
        [node("a"), node("b", prov=INF), node("c")], [edge("a", "b"), edge("b", "c")]
    )
    assert g.path_provenance("a", "c") is INF


def test_summary_and_round_trip():
    g = _chain_graph(INF)
    s = g.summary()
    assert s["nodes"] == 5 and s["edges"] == 3
    assert s["edges_by_provenance"] == {"inferred": 1, "observed": 2}
    assert s["nodes_by_kind"]["function"] == 2
    again = ArchitectureGraph.from_dict(g.to_dict())
    assert again == g
    assert again.to_dict() == g.to_dict()


def test_from_dict_rejects_bad_data():
    with pytest.raises(ValueError):
        ArchitectureGraph.from_dict({"nodes": [], "edges": [], "extra": 1})
