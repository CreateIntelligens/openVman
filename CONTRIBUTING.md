# 參與開發

給一起改 openVman 的人看的流程。AI 代理（Claude、Codex）的規則在 [AGENTS.md](AGENTS.md)，內容一致，那份比較細。

## 最重要的一條：不要直接推 `main`

推上 `main` 就會上線：CI 建 image，正式站的 watchtower 幾分鐘內換掉容器。所以：

- 不要推 `main`，也不要推 `dev`。
- 每件事開自己的分支，推分支、開 PR 到 `main`，由維護者審查、合進 `dev` 在 dev 環境實際跑過，才進 `main`。
- 要 push 權限請找維護者開（CreateIntelligens 的成員預設只有讀取）。

## 開始

```bash
git clone https://github.com/CreateIntelligens/openVman.git
cd openVman
git switch -c feat/<簡短說明>        # 修 bug 用 fix/，文件用 docs/
```

前端一律用 `pnpm`，不用 `npm` 或 `yarn`。

| 目錄 | 是什麼 | 常用指令 |
|---|---|---|
| `frontend/app/` | 官方前台（Vue 3 + Vite，虛擬人畫面） | `pnpm install`、`pnpm dev`、`pnpm test`、`pnpm type-check` |
| `frontend/admin/` | 管理後台（React + Vite + Tailwind） | `pnpm install`、`pnpm dev`、`pnpm test`、`pnpm build` |
| `frontend/shared/` | 兩邊共用的語音、虛擬人程式 | 跟著上面兩個一起測 |

`pnpm dev` 的 API 會轉到本機 `http://localhost:8200`（Backend），要先有後端在跑；沒有的話請維護者給你 dev 環境的連線方式。

先讀這幾份：[前端規格](docs/specs/02_FRONTEND_SPEC.md)、[後台路由表](docs/guides/admin-canonical-routes.md)、[系統架構](docs/specs/00_SYSTEM_ARCHITECTURE.md)。

## 開 PR 之前

- 跑過你改到的那一邊的 `pnpm test` 與型別檢查（前台 `pnpm type-check`，後台 `pnpm build`）。
- `CHANGELOG.md` 加一筆：放在當天的 `## [YYYY-MM-DD]` 段（沒有就在最上面新增），開頭寫 `**[YYYY-MM-DD]**`，歸到 `### Added`／`Changed`／`Security`／`Fixed`／`Removed` 其中一個。`python3 scripts/check_changelog.py` 會檢查格式。
- 使用者看得到的改動要同步更新文件（README 或 `docs/` 裡對應的那份）。
- 介面用 `rem`／`%`／`flex`，不要寫死 `px`（1px 細框線例外）。
- 不要 commit `.env`、金鑰、客戶資料或真名；文件裡的帳號、專案 ID、網址用示例值。

## 合併之後

維護者會把 PR 合進 `dev`，在 dev 環境用測試帳號實際操作一輪；通過才快轉到 `main` 上線。如果在 dev 出問題，會退回 PR 請你修。
