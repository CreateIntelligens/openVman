# openVman Agent Guide

## Architecture

Three-tier decoupled system: Frontend (senses) → Backend (nervous) → Brain (cognitive). Plus a Gateway layer for async media processing.

| Service | Location | Framework | Port |
|---------|----------|-----------|------|
| Backend | `backend/` | FastAPI (Python) | 8200 |
| Brain API | `brain/api/` | FastAPI (Python) | - |
| Frontend (avatar) | `frontend/app/` | Vue 3 + Vite | - |
| Admin UI | `frontend/admin/` | React + Vite + Tailwind | 8786 |
| Avatar pipeline | `avatar-pipeline/` | arq worker (Python, MediaPipe, ffmpeg) | - |

Infrastructure: Redis, Prometheus, Grafana, optional VLM (GPU profile). IndexTTS runs on an external node reached through `TTS_INDEXTTS_URL`; the repo no longer ships its server.

## Environment

Single `.env` at repo root. All Docker services read from it. Copy `.env.example` → `.env`. Key variables: `LLM_PROVIDER`, `LLM_MODEL`, `GEMINI_API_KEY` (or provider equivalent).

## Commands

### Backend
```bash
cd backend
pip install -r requirements.txt
python -m pytest tests/ -v                    # all backend tests
python -m pytest tests/ -n auto               # same, in parallel (pytest-xdist); the suite is CPU-bound
python -m pytest tests/tts/ -v                # single directory
python -m pytest tests/tts/test_foo.py::test_bar -v  # single test
```

### Brain API
```bash
cd brain/api
pip install -r requirements.txt
python -m pytest tests/ -v                    # unit tests only
python -m pytest tests/ -m "not integration" -v  # skip integration (ML models, external services)
python -m pytest tests/ -m integration -v     # integration tests (needs GPU, external services)
```

Root `pytest.ini` excludes `frontend`, `data`, `logs`, `.venv`, `node_modules`. Brain-specific `brain/api/pytest.ini` defines the `integration` marker.

### Frontend (admin)
```bash
cd frontend/admin
pnpm install
pnpm dev          # dev server
pnpm build        # tsc + vite build
pnpm test         # vitest run
```

### Frontend (avatar/app)
```bash
cd frontend/app
pnpm install
pnpm dev
pnpm build          # motion check + vue-tsc --noEmit + vite build
pnpm type-check     # vue-tsc --noEmit only
pnpm test           # node --test
```

### Full Python suites in a throwaway container
```bash
scripts/run_python_tests.sh backend                       # whole backend suite
scripts/run_python_tests.sh brain                         # whole Brain suite, integration tests left out
scripts/run_python_tests.sh backend tests/tts -k voice    # any pytest arguments
```
Runs in parallel in the image production uses, with temp files in memory. The suites spend much of their time waiting on SQLite, and the host's disk is mechanical, so this is noticeably faster than running them in a service container.

## Contract Generation

Protocol contracts (TypeScript + Python) are generated from JSON schemas. **CI will fail if generated files are stale.**

```bash
python contracts/scripts/generate_protocol_contracts.py       # regenerate
python contracts/scripts/generate_protocol_contracts.py --check  # CI check
```

Schemas live in `contracts/schemas/v1/`. Generated output goes to `contracts/generated/`. When modifying protocol events, update schemas first, then regenerate.

HTTP schemas live in `contracts/schemas/http/v1/`. Run `python3 contracts/scripts/generate_http_contracts.py` (use `--check` in CI) and `python3 contracts/scripts/check_http_compat.py --base origin/main`. Route tests that check the real responses against those schemas run with `python -m pytest tests/contracts -q` in `backend/` and in `brain/api/` (CI: `.github/workflows/http-contracts.yml`).

## Type Checking

Pyright configured for `backend/` and `brain/api/` (see `pyrightconfig.json`). Both have separate `pythonPath` roots — do not cross-import between them.

## Testing Quirks

- `brain/api/tests/contracts/` — protocol contract validation tests (run in CI)
- `backend/tests/` — 12 subdirectories covering adapters, API, avatar, config, embed, gateway, ingestion, live, plugins, TTS
- Brain integration tests require ML models (bge-m3) and external services — deselect with `-m "not integration"`
- Backend tests are pure unit tests; no special markers
- Known unstable tests (as of 2026-11-20). Rerun them alone before treating a failure as a regression; none of these touch the code paths changed in that period:
  - **Real order dependence (bug, not yet fixed):** `brain/api/tests/test_project_features.py::test_daily_summary_and_maintenance_skip_disabled_projects` passes alone but fails when the whole Brain suite runs serially, on `main` too. Some earlier test leaves state behind.
  - **Timing-sensitive under `-n auto` or high host load:** Brain `tests/session/test_gemini_live_session.py` (setup timeout), `tests/core/test_answer_path_timeouts.py`, `tests/services/test_usage_ledger_writer.py`; Backend `tests/test_upstream_timeouts.py`, `tests/test_asr_r2t2_stream.py`, `tests/api/test_metrics_observability.py`; admin `pnpm test` timeouts in `KnowledgeBase.import` and `Personas.form` when the host load is high.
  - Inside a network-restricted sandbox, socket/DNS tests (A2A transport, web tools, upstream timeouts) fail with `EPERM`; that is the sandbox, not the code.

## Key Gotchas

- 限流以 client 為單位（API key 或帳號，匿名入口用真實來源 IP），多 worker 時計數放 Redis，超量回 429 與 `Retry-After`。前端節流不算防護。沒有驗證依賴的對外路由要寫進 `backend/tests/contracts/test_unauthenticated_routes.py` 的 `PUBLIC_ROUTES` 附理由；匿名可打又會花資源的要掛依 client 的限流。
- **Two Python runtimes**: `backend/` and `brain/api/` have separate `requirements.txt`, configs, and venvs. Never assume shared dependencies.
- **GPU services**: `vlm` and `embedding` require NVIDIA GPU. `vlm` is opt-in via `docker compose --profile vlm up`.
- **Brain skills**: Modular tools in `brain/skills/`. Each skill has its own directory. Skills are loaded dynamically at runtime.
- **LanceDB data**: Runtime vector DB data in `brain/data/` and `.openclaw/` — both gitignored.
- **Avatar assets**: User uploads in `data/avatar/` and `data/backgrounds/` — gitignored.
- **TTS voice references**: Large audio files in `backend/app/assets/tts_references/` — gitignored.

## Documentation & Delivery Policy

- Every code, configuration, architecture, public API, or external integration change MUST update `CHANGELOG.md` in the same change. Pushing to `main` deploys, so there is no `[Unreleased]` section: add the entry under the `## [YYYY-MM-DD]` section for the day it ships (create it at the top if missing), start it with `**[YYYY-MM-DD]**` of that day, and put it under the one `### Added`, `### Changed`, `### Security`, `### Fixed` or `### Removed` heading of that section, in that order. One topic gets one entry per day: when a change continues something already listed under that day, rewrite that entry to describe the final result instead of adding another; examples and rule details belong in the linked document. CI runs `python3 scripts/check_changelog.py`; `python3 scripts/check_changelog.py --fix` regroups entries that landed in the wrong place (for example after a merge).
- Every user-visible or operational change MUST update the relevant `README.md` or detailed document in the same change. Brain changes normally update `brain/README.md`; cross-service changes also update the root `README.md`.
- New tools and external services MUST document their tool names, request/response contract, provider or fallback order, authentication requirements, and important safety rules.
- Before reporting completion, inspect `git diff --name-only` and `git status --short` and verify that the required changelog and README/documentation updates are included, including untracked files. A code-only change is incomplete.
- Run `git diff --check` before handoff. If the appropriate project environment is available, run the focused tests and the relevant full test suite.
- `main` is what production runs: CI builds the images for every `main` commit, and `./scripts/deploy-prod.sh` on the production host deploys them by digest (watchtower is off since 2026-12-07). `main` and `dev` accept changes only through pull requests (organization owners can bypass), so every change goes through the `dev` branch first:
  1. Finish the work in its own worktree, then squash-merge it into the local `dev` branch (`git merge --squash <branch>` in `.worktree/dev`, then one commit with a message describing the whole change). Do not merge feature branches into `main` directly.
  2. `.worktree/dev` always has the `dev` branch checked out and drives the dev stack (`docker restart openvman-dev-api-1` after Brain code changes). Run every changed flow end to end on the dev stack, over HTTP or in the admin UI, against a test project. Back up any project you write to and restore it afterwards. Unit tests alone do not count.
  3. Only after the dev run passes, bring `main` up to `dev`: `git merge --ff-only dev` in the main checkout and push when `main` has nothing `dev` lacks; once a dev → main pull request has been merged (it adds a merge commit), use `git merge --no-edit dev` or another dev → main pull request instead, then fast-forward `dev` to `main` so the two stay in step. When CI for that `main` commit is green, run `./scripts/deploy-prod.sh` in the main checkout to put it in production. A fix made after the dev run goes into `dev` and needs another dev run before it is pushed.
  4. If something on `dev` fails and must not ship, take it out of `dev` (revert, or rebuild `dev` from `main` plus the passing branches) before fast-forwarding `main`. Never leave `.worktree/dev` on a detached commit; the `dev` branch is how everyone sees what is under test.

## Documentation

Documentation index: `docs/README.md`. Architecture and protocol specs are in `docs/specs/`; runbooks in `docs/operations/`; integration guides in `docs/guides/`; plans in `docs/plans/`; retained historical research in `docs/archive/`. Archive status is historical, not proof of current completion. Feed specific spec pairs depending on the task:

| Task | Read |
|------|------|
| Backend networking | `00` + `01` |
| Brain RAG logic | `01` + `03` |
| Frontend rendering | `00` + `02` |
| Full-stack integration | `00` + `01` + `02` + `03` |

## Planning workflow

- No planning ceremony is required for routine changes: implement, test, and update relevant existing documentation. Write a plan only when it helps resolve scope, decisions, or coordination.
- Keep one planning record per change. When needed, use ordinary Markdown in `docs/plans/` or the collaborator's chosen OpenSpec artifacts; do not duplicate the same proposal and tasks into both. Reading an existing OpenSpec task does not require creating a separate Markdown plan.
- OpenSpec is optional. Use its skills, CLI, proposal, delta-spec, sync, or archive workflow only when the current user explicitly requests that workflow. A feature request or “continue” alone does not opt in.
- Keep existing `openspec/` artifacts and project commands available for collaborators who choose them. Do not remove or convert another contributor's workflow merely because this session uses Markdown.
- Update existing `docs/specs/` contracts or README when shared behavior changes, regardless of the planning tool. Do not create another document just to satisfy a workflow.
