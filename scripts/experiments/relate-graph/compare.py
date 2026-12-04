"""Compare the current Brain graph tools with the offline Relate implementation."""

import argparse
import json
import os
import platform
import random
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from importlib.metadata import version
from math import ceil
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import relate

from relate_store import build_store, explain_node, query_graph, query_graph_varlen

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "brain" / "api"))
from knowledge import graph as brain_graph


DEPTHS = (1, 2)
FULL_LIMIT = 10000
REPEATS = 20
PROJECT = "offline"
EDGE_FIELDS = ("source", "target", "relation", "confidence")
CONNECTION_FIELDS = ("target", "relation", "confidence", "source_file")
CHINESE_QUESTIONS = (
    "沉水泵浦有哪些型號",
    "公司營業時間是幾點",
    "抽水設備如何安裝",
    "可以用公車到展示中心嗎",
    "屋頂太陽能板保固多久",
)
CASE_GROUPS = ("完整標籤", "多詞", "中文整句", "固定種子亂數")


@dataclass(frozen=True)
class Case:
    number: int
    group: str
    question: str
    node_ids: tuple


def read_graph(path):
    return json.loads(path.read_text(encoding="utf-8"))


def make_cases(graph):
    ordered_ids = sorted(graph)
    stride = len(ordered_ids) // 20
    if not stride:
        raise ValueError("The workload requires at least 20 nodes.")
    sample = ordered_ids[::stride][:20]
    cases = []

    def add(group, question, *node_ids):
        cases.append(Case(len(cases) + 1, group, question, node_ids))

    def first_term(node_id):
        words = graph.nodes[node_id]["label"].split()
        return next((word for word in words if len(word) > 1), words[0])

    for node_id in sample:
        add(CASE_GROUPS[0], graph.nodes[node_id]["label"], node_id)
    for left, right in zip(sample[:10], sample[10:]):
        add(CASE_GROUPS[1], f"{first_term(left)} {first_term(right)}", left, right)
    for question in CHINESE_QUESTIONS:
        add(CASE_GROUPS[2], question)
    rng = random.Random(150)
    for _ in range(5):
        add(CASE_GROUPS[3], f"{rng.getrandbits(128):032x}")
    return cases


def node_ids(result):
    return {node["id"] for node in result["nodes"]}


def records(rows, fields):
    return Counter(tuple(row[field] for field in fields) for row in rows)


def compare_results(conn, graph, data, cases):
    passed = defaultdict(Counter)
    misses = Counter()
    issues = []
    ids_by_label = defaultdict(set)
    for node_id, node in graph.nodes(data=True):
        ids_by_label[node.get("label", node_id)].add(node_id)

    def start_ids(result):
        return {
            nid for label in result.get("start_labels", [])
            for nid in ids_by_label[label]
        }

    def record_ids(rows, *positions):
        return {
            nid for row in rows for pos in positions for nid in ids_by_label[row[pos]]
        }

    def check(mode, case, differences):
        passed[mode]["失敗" if differences else "通過"] += 1
        for field, left, right in differences:
            issues.append((mode, case, field, left, right))

    with (
        patch.object(brain_graph, "load_project_graph", lambda _: data),
        patch.object(brain_graph, "_graph_from_json", lambda _: graph),
    ):
        for case in cases:
            question = case.question
            for depth in DEPTHS:
                expected = brain_graph.query_project_graph(
                    PROJECT, question, depth, FULL_LIMIT,
                )
                actual = query_graph(conn, question, depth, FULL_LIMIT)
                if depth == DEPTHS[0] and not expected["matches"]:
                    misses[case.group] += 1

                differences = []
                for field in ("matches", "start_labels"):
                    if expected.get(field) != actual.get(field):
                        differences.append((field, start_ids(expected), start_ids(actual)))
                expected_ids, actual_ids = node_ids(expected), node_ids(actual)
                if expected_ids != actual_ids:
                    differences.append((
                        "nodes", expected_ids - actual_ids, actual_ids - expected_ids,
                    ))
                expected_edges = records(expected["edges"], EDGE_FIELDS)
                actual_edges = records(actual["edges"], EDGE_FIELDS)
                if expected_edges != actual_edges:
                    differences.append((
                        "edges",
                        record_ids(expected_edges - actual_edges, 0, 1),
                        record_ids(actual_edges - expected_edges, 0, 1),
                    ))
                check(f"逐跳、limit=10000、depth={depth}", case, differences)

                expected = brain_graph.query_project_graph(PROJECT, question, depth)
                actual = query_graph(conn, question, depth)
                differences = []
                for field in ("matches", "start_labels"):
                    if expected.get(field) != actual.get(field):
                        differences.append((field, start_ids(expected), start_ids(actual)))
                for field in ("nodes", "edges"):
                    if len(expected[field]) != len(actual[field]):
                        differences.append((
                            f"len({field})", node_ids(expected), node_ids(actual),
                        ))
                check(f"逐跳、limit=40、depth={depth}", case, differences)

                varlen_ids = query_graph_varlen(conn, question, depth)
                differences = []
                if actual_ids != varlen_ids:
                    differences.append((
                        "nodes", actual_ids - varlen_ids, varlen_ids - actual_ids,
                    ))
                check(f"可變長度、depth={depth}", case, differences)

            if case.group == CASE_GROUPS[0]:
                expected = brain_graph.explain_project_node(PROJECT, question)
                actual = explain_node(conn, question)
                differences = []
                for field in ("found", "label", "degree", "source_file"):
                    if expected.get(field) != actual.get(field):
                        differences.append((
                            field,
                            ids_by_label[expected.get("label")],
                            ids_by_label[actual.get("label")],
                        ))
                expected_links = records(expected.get("connections", []), CONNECTION_FIELDS)
                actual_links = records(actual.get("connections", []), CONNECTION_FIELDS)
                if expected_links != actual_links:
                    differences.append((
                        "connections",
                        record_ids(expected_links - actual_links, 0),
                        record_ids(actual_links - expected_links, 0),
                    ))
                check("explain_node", case, differences)

    return passed, misses, issues


def time_queries(run_query, cases):
    samples = []
    for case in cases:
        run_query(case.question)
        for _ in range(REPEATS):
            started = perf_counter()
            run_query(case.question)
            samples.append((perf_counter() - started) * 1000)
    samples.sort()
    return (
        statistics.median(samples),
        samples[ceil(0.95 * len(samples)) - 1],
        statistics.mean(samples),
    )


def benchmark(conn, db_path, graph_path, graph, cases):
    def cold_query(question):
        with relate.connect(str(db_path), read_only=True) as cold_conn:
            return query_graph(cold_conn, question, depth)

    timings = []
    for depth in DEPTHS:
        with patch.object(
            brain_graph, "load_project_graph", lambda _: read_graph(graph_path),
        ):
            reload_times = time_queries(
                lambda question: brain_graph.query_project_graph(PROJECT, question, depth),
                cases,
            )
        with (
            patch.object(brain_graph, "load_project_graph", lambda _: None),
            patch.object(brain_graph, "_graph_from_json", lambda _: graph),
        ):
            cached_times = time_queries(
                lambda question: brain_graph.query_project_graph(PROJECT, question, depth),
                cases,
            )
        timings.extend([
            (depth, "現況、重讀 JSON＋建圖", reload_times),
            (depth, "NetworkX 預載", cached_times),
            (depth, "Relate 逐跳、預開連線", time_queries(
                lambda question: query_graph(conn, question, depth), cases,
            )),
            (depth, "Relate 可變長度、預開連線", time_queries(
                lambda question: query_graph_varlen(conn, question, depth), cases,
            )),
            (depth, "Relate 冷啟、逐跳", time_queries(cold_query, cases)),
            (depth, "Relate 逐跳、預開連線、limit=10000", time_queries(
                lambda question: query_graph(conn, question, depth, FULL_LIMIT), cases,
            )),
        ])
    return timings


def probe_cypher_errors():
    # Synthetic statements keep customer input out of the reported errors.
    probes = (
        (
            "路徑長度上限使用整數常值。合成探針帶入 `$depth` 時收到以下原始錯誤。",
            "MATCH (s:N)-[*1..$depth]-(n:N) RETURN DISTINCT n.id",
            {"depth": 2},
        ),
        (
            "同一屬性先建一般範圍索引、再建唯一約束時收到以下原始錯誤。"
            "匯入只建立唯一約束。",
            "CREATE CONSTRAINT FOR (n:N) REQUIRE n.id IS UNIQUE",
            {},
        ),
    )
    errors = []
    with relate.connect(":memory:") as conn:
        cur = conn.cursor()
        cur.execute("CREATE INDEX FOR (n:N) ON (n.id)")
        for description, query, parameters in probes:
            try:
                cur.execute(query, parameters)
            except relate.Error as exc:
                errors.append((description, f"{type(exc).__name__}: {exc}"))
    return errors


def render_report(stats, graph_size, db_sizes, cases, comparison, timings, errors):
    passed, misses, issues = comparison
    hash_seed = "固定為 0" if os.environ.get("PYTHONHASHSEED") == "0" else "使用執行環境預設"
    lines = [
        "# Relate 圖譜儲存離線實驗結果",
        "",
        "## 環境與資料",
        "",
        f"- Python {platform.python_version()}、`relate-db` {version('relate-db')}、"
        f"NetworkX {version('networkx')}，{platform.system()} {platform.release()} "
        f"{platform.machine()}（{os.cpu_count()} 個邏輯 CPU）。",
        f"- {stats['nodes']} 個節點、{stats['edges']} 條無向邊。"
        f"JSON {graph_size:,} B，Relate 資料檔合計 {db_sizes[0]:,} B"
        f"（檔案邏輯大小），目錄共佔 {db_sizes[1]:,} B（含目錄配置）。"
        f"轉檔及關閉連線共 {stats['seconds'] * 1000:.3f} ms。",
        "- 基準呼叫 Brain 原函式，將讀檔來源指向實驗複本。"
        f"「NetworkX 預載」與一致性比對另代入同一份預建圖。Python 雜湊種子{hash_seed}。",
        "",
        "## 一致性",
        "",
        "| 問題類型 | 題數 | NetworkX 無起點題數 |",
        "|---|---:|---:|",
    ]
    for group in CASE_GROUPS:
        count = sum(case.group == group for case in cases)
        lines.append(f"| {group} | {count} | {misses[group]} |")
    lines.extend([
        "",
        "| 檢查 | 通過 | 失敗 |",
        "|---|---:|---:|",
    ])
    for mode, counts in passed.items():
        lines.append(f"| {mode} | {counts['通過']} | {counts['失敗']} |")
    lines.extend([
        "",
        "逐跳兩種上限都比對命中數與起點順序。`limit=10000` 另比對節點 ID 集合與邊多重集合，"
        "`limit=40` 另比對節點與邊的筆數。可變長度版與 `limit=10000` 逐跳版比對節點 ID 集合。",
        "`explain_node` 比對 `found`、`label`、`degree`、`source_file` 與 connections 多重集合。",
    ])
    if issues:
        lines.extend(["", "差異依固定題號列出。標籤對應多個節點時列出所有對應 ID。", ""])
        for mode, case, field, left, right in issues:
            lines.append(
                f"- 第 {case.number} 題，{mode}，`{field}`，"
                f"題源 ID `{sorted(case.node_ids)!r}`，"
                f"基準端 ID `{sorted(left)!r}`，受測端 ID `{sorted(right)!r}`。"
            )
    lines.extend([
        "",
        "## 計時",
        "",
        f"每種模式、每個深度各跑 {len(cases)} 題，每題暖機 1 次、量測 {REPEATS} 次，"
        f"合併 {len(cases) * REPEATS} 筆計算 p50、nearest-rank p95 與平均，單位 ms。",
        "現況含 JSON 讀取與建圖。冷啟含每次唯讀開啟和關閉連線，測量時沿用作業系統檔案快取。",
        "逐跳預設上限為 40。另列上限 10000 的逐跳結果供對照。可變長度版只回傳節點 ID。",
        "",
        "| Depth | 模式 | p50 | p95 | 平均 |",
        "|---:|---|---:|---:|---:|",
    ])
    for depth, mode, (p50, p95, mean) in timings:
        lines.append(f"| {depth} | {mode} | {p50:.3f} | {p95:.3f} | {mean:.3f} |")
    lines.extend([
        "",
        "## Relate 行為與限制",
        "",
        "- `CREATE CONSTRAINT FOR (n:N) REQUIRE n.id IS UNIQUE` 可用，並建立範圍索引。",
        "- 逐跳使用無向比對，依關係 ID 排序以重現匯入時的鄰邊順序。"
        "每一跳保留指回已拜訪節點的邊。",
        "- `[*1..depth]` 從一跳起算。答案在 Python 聯集起點，以涵蓋零跳與孤立節點。",
        "- Relate 將 null 屬性讀成缺值。匯入時用衍生的 `null_label` 標記顯式 null，"
        "以重現 NetworkX 的計分與輸出。缺標籤欄位的節點輸出 ID。",
    ])
    for description, error in errors:
        lines.extend([
            f"- {description}",
            "",
            "```text",
            error,
            "```",
        ])

    total = sum(sum(counts.values()) for counts in passed.values())
    failures = sum(counts["失敗"] for counts in passed.values())
    lines.extend([
        "", "## 結論", "",
        f"- {total} 次一致性檢查中，{total - failures} 次通過、{failures} 次失敗。",
    ])
    for depth in DEPTHS:
        medians = [values[0] for hops, _, values in timings if hops == depth]
        reload, cached, hop, varlen, cold, full_hop = medians
        lines.append(
            f"- Depth {depth} 預開 Relate 逐跳的 p50 為 {hop:.3f} ms，"
            f"相當於重讀建圖的 {hop / reload:.0%}。預載 NetworkX 為 {cached:.3f} ms，"
            f"Relate 冷啟為 {cold:.3f} ms。只回傳 ID 的可變長度版為 {varlen:.3f} ms，"
            f"完整逐跳版為 {full_hop:.3f} ms。"
        )
    lines.append("- 本次量測涵蓋單一圖譜、單程序與一至兩跳查詢。")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graph", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path, help="Scratch database rebuilt on each run")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    graph_path = args.graph.resolve()
    out_path = args.out.resolve()
    protected = (graph_path, out_path, Path(__file__).resolve())
    if graph_path == out_path or any(
        path.is_relative_to(args.db.resolve()) for path in protected
    ):
        parser.error("--graph and --out must be separate, and --db must be a scratch path.")

    data = read_graph(graph_path)
    graph = brain_graph._graph_from_json(data)
    cases = make_cases(graph)
    stats = build_store(data, args.db)
    errors = probe_cypher_errors()
    with relate.connect(str(args.db), read_only=True) as conn:
        comparison = compare_results(conn, graph, data, cases)
        timings = benchmark(conn, args.db, graph_path, graph, cases)
    db_paths = [args.db, *args.db.rglob("*")]
    db_sizes = (
        sum(path.stat().st_size for path in db_paths if path.is_file()),
        sum(path.stat().st_blocks * 512 for path in db_paths),
    )
    out_path.write_text(
        render_report(
            stats, graph_path.stat().st_size, db_sizes, cases, comparison, timings, errors,
        ),
        encoding="utf-8",
    )
    return int(bool(comparison[2]))


if __name__ == "__main__":
    raise SystemExit(main())
