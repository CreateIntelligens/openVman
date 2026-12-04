# Relate 圖譜儲存離線實驗

把 Graphify 的無向圖匯入 Relate 1.5.0，再用與 Brain 相同的標籤計分和逐跳 BFS，核對 `graph_query` 與 `graph_explain` 的結果並量測查詢延遲。可變長度 Cypher 版只回傳節點 ID，供比較完整展開的成本。

## 和 llm-wiki 的關係

兩個實驗都在找向量檢索以外的知識結構，所以放在同一條分支保存，問的問題不同：

- `llm-wiki/` 問的是：讓 LLM 先整理成 wiki 頁，回答會不會更準（2026-11-03 結案，NO_GO）。
- `relate-graph/` 問的是：圖譜已經有了（graphify 產生 `graph.json`），把它的儲存與查詢從 networkx 換成嵌入式圖形 DB（Relate，Neo4j 團隊出的、用 Cypher），結果是否一致、速度如何。不涉及回答品質。

**結論（2026-12-04，main `6920a004`，鶴記dev 421 節點／564 邊）**：260 次比對全部一致；但 networkx 預先載入記憶體時 p50 約 0.5 ms，Relate 預開連線約 3 ms，冷開約 10 ms，現況每次重讀 JSON 約 9 ms。這個規模不值得導入 Relate；要改善只需把 networkx 圖快取在記憶體。圖譜大到上萬節點、或需要多跳 Cypher 查詢時再重評。

本分支落後 main；`compare.py` 比對的 `query_project_graph`、`explain_project_node`、`_find_matching_nodes` 在兩邊相同，所以在這裡重跑結果一致。

## 重跑

從 worktree 根目錄執行。`PY` 指向備妥的 Python 3.12 虛擬環境，內含 `relate-db==1.5.0`、`networkx==3.5` 和 Brain API 的依賴。將圖譜 JSON 和 Relate 資料庫放在 repo 外的暫存區。每次執行會重建指定的資料庫目錄。

```bash
PY=/path/to/scratch/venv/bin/python
GRAPH=/path/to/scratch/graph.json
DB=/path/to/scratch/graph.relate
EXP=scripts/experiments/relate-graph

PYTHONDONTWRITEBYTECODE=1 "$PY" -m pytest "$EXP" -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0 "$PY" "$EXP/compare.py" \
  --graph "$GRAPH" --db "$DB" --out "$EXP/RESULTS.md"
```

`compare.py` 用固定順序組成 40 題，以 monkeypatch 讓原函式讀取指定複本。預載模式保留同一份 NetworkX 圖。比對失敗時會先寫報告，再以狀態碼 1 結束。測試使用程式內的合成圖。

報告見 [RESULTS.md](RESULTS.md)。報告記錄規模、比對統計、計時與合成探針的錯誤訊息。差異以題號及節點 ID 標示，圖譜原文留在暫存區。
