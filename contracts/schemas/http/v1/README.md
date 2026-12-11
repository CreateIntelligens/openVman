# 對外 HTTP 格式契約 v1

端點、請求、回應與 SSE 事件對照見 [manifest.json](manifest.json)。Chat 與 Chat SSE 共用請求 schema，`done` 共用 Chat 的成功回應 schema。客戶端必須忽略不認識的欄位。授權及串接流程見 [整合指南](../../../../docs/guides/integration-quickstart.md#格式契約)。

`error_response` 涵蓋兩種錯誤格式：FastAPI 驗證與路由拒絕用 `detail`；部分代理、TTS 與 ASR 失敗用 `error`（ASR 另帶 `error_code` 與 `message`），至少會有其中一個。`tts_stream` 與 `audio_speech` 回傳音訊位元組，格式只寫在說明裡，沒有可驗證的 schema。

客戶端必須忽略不認識的欄位、SSE 事件與列舉值；TypeScript 型別是封閉的聯集，窮舉判斷時要留預設分支。

1. 以實際路由或模型為準更新 schema 與 manifest。填寫 `$id`、`x-contract-version` 及欄位說明。用 `title` 指定可產生的 TypeScript 型別名稱。音訊回應以 `description` 記錄位元組格式與 Content-Type。
2. 從 repo 根目錄執行 `python3 contracts/scripts/generate_http_contracts.py`，更新 [TypeScript 宣告](../../../generated/typescript/http-contracts.d.ts)。
3. 執行 `python3 contracts/scripts/check_http_compat.py --base origin/main`，以及 Brain API 與 Backend 各自的 `python -m pytest tests/contracts -q`。CI 使用 PR 的 base 分支或 push 前的 commit 比對。
4. v1 可新增選填的請求欄位、回應欄位、端點與事件，可放寬列舉、放寬請求欄位的型別與長度／數值上下限，也可收窄回應欄位的型別。若必須刪減、變更或放寬回應型別、縮小列舉、增加必填請求欄位、減少必填回應欄位、收緊請求的長度或數值上下限，或讓請求不再接受額外欄位，升高 manifest 的主版號，並更新整合與遷移文件。升主版號時目錄、`$id` 與每份 schema 的 `x-contract-version` 要一起改，產生器會檢查三者一致。
5. `check_http_compat.py` 找不到比對基準（例如 force push 蓋掉了舊 commit）時會失敗，不會略過。
