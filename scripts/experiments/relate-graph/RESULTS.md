# Relate 圖譜儲存離線實驗結果

## 環境與資料

- Python 3.12.0、`relate-db` 1.5.0、NetworkX 3.5，Linux 6.8.0-151-generic x86_64（30 個邏輯 CPU）。
- 421 個節點、564 條無向邊。JSON 255,771 B，Relate 資料檔合計 26,647 B（檔案邏輯大小），目錄共佔 73,728 B（含目錄配置）。轉檔及關閉連線共 114.259 ms。
- 基準呼叫 Brain 原函式，將讀檔來源指向實驗複本。「NetworkX 預載」與一致性比對另代入同一份預建圖。Python 雜湊種子固定為 0。

## 一致性

| 問題類型 | 題數 | NetworkX 無起點題數 |
|---|---:|---:|
| 完整標籤 | 20 | 0 |
| 多詞 | 10 | 0 |
| 中文整句 | 5 | 5 |
| 固定種子亂數 | 5 | 5 |

| 檢查 | 通過 | 失敗 |
|---|---:|---:|
| 逐跳、limit=10000、depth=1 | 40 | 0 |
| 逐跳、limit=40、depth=1 | 40 | 0 |
| 可變長度、depth=1 | 40 | 0 |
| 逐跳、limit=10000、depth=2 | 40 | 0 |
| 逐跳、limit=40、depth=2 | 40 | 0 |
| 可變長度、depth=2 | 40 | 0 |
| explain_node | 20 | 0 |

逐跳兩種上限都比對命中數與起點順序。`limit=10000` 另比對節點 ID 集合與邊多重集合，`limit=40` 另比對節點與邊的筆數。可變長度版與 `limit=10000` 逐跳版比對節點 ID 集合。
`explain_node` 比對 `found`、`label`、`degree`、`source_file` 與 connections 多重集合。

## 計時

每種模式、每個深度各跑 40 題，每題暖機 1 次、量測 20 次，合併 800 筆計算 p50、nearest-rank p95 與平均，單位 ms。
現況含 JSON 讀取與建圖。冷啟含每次唯讀開啟和關閉連線，測量時沿用作業系統檔案快取。
逐跳預設上限為 40。另列上限 10000 的逐跳結果供對照。可變長度版只回傳節點 ID。

| Depth | 模式 | p50 | p95 | 平均 |
|---:|---|---:|---:|---:|
| 1 | 現況、重讀 JSON＋建圖 | 9.091 | 13.389 | 10.232 |
| 1 | NetworkX 預載 | 0.494 | 1.118 | 0.584 |
| 1 | Relate 逐跳、預開連線 | 2.625 | 5.039 | 2.911 |
| 1 | Relate 可變長度、預開連線 | 2.580 | 4.752 | 2.814 |
| 1 | Relate 冷啟、逐跳 | 9.448 | 13.104 | 9.775 |
| 1 | Relate 逐跳、預開連線、limit=10000 | 2.731 | 5.924 | 3.020 |
| 2 | 現況、重讀 JSON＋建圖 | 8.947 | 13.089 | 9.827 |
| 2 | NetworkX 預載 | 0.562 | 1.734 | 0.716 |
| 2 | Relate 逐跳、預開連線 | 3.329 | 6.458 | 3.541 |
| 2 | Relate 可變長度、預開連線 | 2.936 | 6.079 | 3.283 |
| 2 | Relate 冷啟、逐跳 | 10.259 | 14.456 | 10.551 |
| 2 | Relate 逐跳、預開連線、limit=10000 | 3.314 | 6.036 | 3.432 |

## Relate 行為與限制

- `CREATE CONSTRAINT FOR (n:N) REQUIRE n.id IS UNIQUE` 可用，並建立範圍索引。
- 逐跳使用無向比對，依關係 ID 排序以重現匯入時的鄰邊順序。每一跳保留指回已拜訪節點的邊。
- `[*1..depth]` 從一跳起算。答案在 Python 聯集起點，以涵蓋零跳與孤立節點。
- Relate 將 null 屬性讀成缺值。匯入時用衍生的 `null_label` 標記顯式 null，以重現 NetworkX 的計分與輸出。缺標籤欄位的節點輸出 ID。
- 路徑長度上限使用整數常值。合成探針帶入 `$depth` 時收到以下原始錯誤。

```text
ProgrammingError: syntax error: InvalidParameterUse: a parameter may not be used as a relationship predicate outside of CREATE
```
- 同一屬性先建一般範圍索引、再建唯一約束時收到以下原始錯誤。匯入只建立唯一約束。

```text
OperationalError: semantic error: AlreadyExists: there already exists an index (:N {id}). A constraint cannot be created until the index has been dropped.
```

## 結論

- 260 次一致性檢查中，260 次通過、0 次失敗。
- Depth 1 預開 Relate 逐跳的 p50 為 2.625 ms，相當於重讀建圖的 29%。預載 NetworkX 為 0.494 ms，Relate 冷啟為 9.448 ms。只回傳 ID 的可變長度版為 2.580 ms，完整逐跳版為 2.731 ms。
- Depth 2 預開 Relate 逐跳的 p50 為 3.329 ms，相當於重讀建圖的 37%。預載 NetworkX 為 0.562 ms，Relate 冷啟為 10.259 ms。只回傳 ID 的可變長度版為 2.936 ms，完整逐跳版為 3.314 ms。
- 本次量測涵蓋單一圖譜、單程序與一至兩跳查詢。
