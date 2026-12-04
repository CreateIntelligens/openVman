"""Relate storage and traversal for an undirected Graphify node-link graph."""

from collections import defaultdict
from pathlib import Path
from shutil import rmtree
from time import perf_counter

import relate


_EDGE_FIELDS = ("relation", "confidence")
_BATCH_SIZE = 1000


def build_store(graph_data: dict, db_path: str | Path) -> dict:
    started = perf_counter()
    db_path = Path(db_path)
    if db_path.is_symlink() or db_path.is_file():
        db_path.unlink()
    elif db_path.exists():
        rmtree(db_path)

    nodes = [
        {
            "id": node["id"],
            "label": node.get("label"),
            "source_file": node.get("source_file"),
            # Relate drops null properties. NetworkX distinguishes an explicit
            # null label from an absent label in scoring and output.
            "null_label": True if node.get("label", "") is None else None,
        }
        for node in graph_data["nodes"]
    ]
    edges = {}
    for link in graph_data["links"]:
        source, target = link["source"], link["target"]
        # NetworkX keeps the first adjacency position and updates its properties.
        edge = edges.setdefault(
            frozenset((source, target)), {"source": source, "target": target}
        )
        edge.update({field: link[field] for field in _EDGE_FIELDS if field in link})
    edge_rows = [
        {"relation": None, "confidence": None, **edge} for edge in edges.values()
    ]

    with relate.connect(str(db_path)) as conn:
        cur = conn.cursor()
        cur.execute("CREATE CONSTRAINT FOR (n:N) REQUIRE n.id IS UNIQUE")
        for offset in range(0, len(nodes), _BATCH_SIZE):
            cur.execute(
                "UNWIND $rows AS n "
                "CREATE (:N {id: n.id, label: n.label, "
                "source_file: n.source_file, null_label: n.null_label})",
                {"rows": nodes[offset : offset + _BATCH_SIZE]},
            )
        for offset in range(0, len(edge_rows), _BATCH_SIZE):
            cur.execute(
                "UNWIND $rows AS e "
                "MATCH (a:N {id: e.source}), (b:N {id: e.target}) "
                "CREATE (a)-[:REL {relation: e.relation, confidence: e.confidence}]->(b)",
                {"rows": edge_rows[offset : offset + _BATCH_SIZE]},
            )

    return {"nodes": len(nodes), "edges": len(edges), "seconds": perf_counter() - started}


def _node(row: dict, alias: str) -> dict:
    node_id = row[f"{alias}.id"]
    label = row[f"{alias}.label"]
    if label is None and not row[f"{alias}.null_label"]:
        label = node_id
    return {
        "id": node_id,
        "label": label,
        "source_file": row[f"{alias}.source_file"],
    }


def _matching_nodes(cur, query: str, limit: int = 3) -> list[dict]:
    terms = [word.lower() for word in query.split() if len(word) > 1]
    phrase = query.lower()
    cur.execute(
        "MATCH (n:N) "
        "WITH n, CASE WHEN n.null_label THEN 'none' ELSE toLower(n.label) END AS normalized "
        "WHERE any(t IN $terms WHERE normalized CONTAINS t) "
        "RETURN n.id, n.label, n.source_file, n.null_label",
        {"terms": [*terms, phrase]},
    )
    scored = []
    for row in cur.fetchall():
        label = str(row["n.label"]).lower()
        score = sum(term in label for term in terms)
        if label and phrase in label:
            score += 5
        if score:
            scored.append((score, row["n.id"], row))
    scored.sort(key=lambda entry: entry[:2], reverse=True)
    return [_node(row, "n") for _, _, row in scored[:limit]]


def _neighbor_rows(cur, frontier: set) -> list[dict]:
    # Relationship IDs follow insertion order in the rebuilt store, which
    # restores NetworkX's neighbor order before the edge list is truncated.
    cur.execute(
        "MATCH (a:N)-[r:REL]-(b:N) WHERE a.id IN $frontier "
        "RETURN a.id, b.id, b.label, b.source_file, b.null_label, r.relation, r.confidence "
        "ORDER BY id(r)",
        {"frontier": list(frontier)},
    )
    return cur.fetchall()


def query_graph(conn, question: str, depth: int = 2, limit: int = 40) -> dict:
    cur = conn.cursor()
    starts = _matching_nodes(cur, question)
    if not starts:
        return {"question": question, "matches": 0, "nodes": [], "edges": []}

    nodes = {node["id"]: node for node in starts}
    visited = set(nodes)
    frontier = set(nodes)
    edge_records = []
    for _ in range(depth):
        if not frontier:
            break
        by_source = defaultdict(list)
        for row in _neighbor_rows(cur, frontier):
            by_source[row["a.id"]].append(row)

        next_frontier = set()
        for node_id in frontier:
            for row in by_source[node_id]:
                neighbor = _node(row, "b")
                edge_records.append(
                    {
                        "source": nodes[node_id]["label"],
                        "target": neighbor["label"],
                        "relation": row["r.relation"],
                        "confidence": row["r.confidence"],
                    }
                )
                neighbor_id = neighbor["id"]
                if neighbor_id not in visited:
                    next_frontier.add(neighbor_id)
                    nodes[neighbor_id] = neighbor
        visited.update(next_frontier)
        frontier = next_frontier
        if len(visited) >= limit:
            break

    return {
        "question": question,
        "matches": len(starts),
        "start_labels": [node["label"] for node in starts],
        "nodes": [nodes[node_id] for node_id in list(visited)[:limit]],
        "edges": edge_records[:limit],
    }


def explain_node(conn, node_label: str) -> dict:
    cur = conn.cursor()
    starts = _matching_nodes(cur, node_label, limit=1)
    if not starts:
        return {"label": node_label, "found": False}

    node = starts[0]
    node_id = node["id"]
    rows = _neighbor_rows(cur, {node_id})
    connections = []
    for row in rows:
        neighbor = _node(row, "b")
        connections.append(
            {
                "target": neighbor["label"],
                "relation": row["r.relation"],
                "confidence": row["r.confidence"],
                "source_file": neighbor["source_file"],
            }
        )
    # A self-loop supplies one neighbor and contributes two to degree.
    return {
        "found": True,
        "label": node["label"],
        "source_file": node["source_file"],
        "degree": len(rows) + sum(row["b.id"] == node_id for row in rows),
        "connections": connections,
    }


def query_graph_varlen(conn, question: str, depth: int) -> set:
    cur = conn.cursor()
    starts = {node["id"] for node in _matching_nodes(cur, question)}
    if not starts or depth <= 0:
        return starts

    # Relate requires a literal bound. BFS includes seeds at distance zero.
    cur.execute(
        f"MATCH (s:N)-[*1..{int(depth)}]-(n:N) "
        "WHERE s.id IN $starts RETURN DISTINCT n.id",
        {"starts": list(starts)},
    )
    return starts | {row["n.id"] for row in cur.fetchall()}
