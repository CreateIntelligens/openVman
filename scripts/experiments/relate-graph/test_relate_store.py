import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import relate

from relate_store import build_store, explain_node, query_graph, query_graph_varlen

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "brain" / "api"))
from knowledge import graph as brain_graph


@pytest.fixture
def graph_data():
    return {
        "directed": False,
        "multigraph": False,
        "nodes": [
            {"id": "a", "label": "Anchor", "source_file": "a.md"},
            {"id": "b", "label": "Shared low"},
            {"id": "c", "label": "Shared high"},
            {"id": "d", "label": "沉水泵浦"},
            {"id": "e", "label": "Isolated"},
            {"id": "f"},
            {"id": "g", "label": "Loop"},
            {"id": "h", "label": None},
        ],
        "links": [
            {"source": "a", "target": "b", "relation": "contains", "confidence": "high"},
            {"source": "b", "target": "c", "relation": "related_to"},
            {"source": "c", "target": "a", "relation": "related_to"},
            {"source": "d", "target": "b", "confidence": 0.5},
            {"source": "b", "target": "f"},
            {"source": "g", "target": "g", "relation": "self"},
            {"source": "a", "target": "h"},
        ],
    }


@pytest.fixture
def conn(tmp_path, graph_data):
    db_path = tmp_path / "store"
    build_store(graph_data, db_path)
    with relate.connect(str(db_path), read_only=True) as conn:
        yield conn


def test_build_replaces_store(tmp_path, graph_data):
    db_path = tmp_path / "store"
    for _ in range(2):
        result = build_store(graph_data, db_path)
        assert result["nodes"] == 8
        assert result["edges"] == 7
        assert result["seconds"] >= 0
        with relate.connect(str(db_path), read_only=True) as conn:
            cur = conn.cursor()
            cur.execute("MATCH (n:N) RETURN count(n)")
            assert cur.fetchall() == [{"count(n)": 8}]
            cur.execute("MATCH (:N)-[r:REL]->(:N) RETURN count(r)")
            assert cur.fetchall() == [{"count(r)": 7}]
            cur.execute("MATCH (n:N {id: 'f'}) RETURN n.label, n.source_file")
            assert cur.fetchall() == [{"n.label": None, "n.source_file": None}]


@pytest.mark.parametrize(
    "question", ["Anchor", "Shared", "沉水泵浦", "Isolated", "Loop", "None"],
)
@pytest.mark.parametrize("depth", [1, 2])
def test_traversal_matches_networkx(conn, graph_data, question, depth):
    with patch.object(brain_graph, "load_project_graph", lambda _: graph_data):
        expected = brain_graph.query_project_graph("offline", question, depth, limit=10000)
    actual = query_graph(conn, question, depth, limit=10000)
    assert actual == expected
    assert query_graph_varlen(conn, question, depth) == {
        node["id"] for node in expected["nodes"]
    }


def test_truncates_results_after_processing_an_entire_hop(conn, graph_data):
    with patch.object(brain_graph, "load_project_graph", lambda _: graph_data):
        expected = brain_graph.query_project_graph("offline", "Shared", depth=2, limit=2)
    assert query_graph(conn, "Shared", depth=2, limit=2) == expected


def test_missing_start(conn):
    assert query_graph(conn, "absent") == {
        "question": "absent",
        "matches": 0,
        "nodes": [],
        "edges": [],
    }
    assert explain_node(conn, "absent") == {"label": "absent", "found": False}
    assert query_graph_varlen(conn, "absent", 2) == set()


@pytest.mark.parametrize(
    "label", ["Anchor", "沉水泵浦", "Isolated", "Loop", "Shared", "None"],
)
def test_explain_matches_networkx(conn, graph_data, label):
    with patch.object(brain_graph, "load_project_graph", lambda _: graph_data):
        expected = brain_graph.explain_project_node("offline", label)
    assert explain_node(conn, label) == expected


def test_tied_scores_use_descending_id(conn):
    assert query_graph(conn, "Shared")["start_labels"] == ["Shared high", "Shared low"]


def test_zero_depth_keeps_start_nodes(conn):
    result = query_graph(conn, "Isolated", depth=0)
    assert result["edges"] == []
    assert query_graph_varlen(conn, "Isolated", 0) == {"e"}
