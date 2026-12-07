import { SESSION_LANGUAGE_LABELS, type SessionLanguage } from "../api";
import ConfirmModal from "../components/ConfirmModal";
import { PageHeader } from "../components/app/PageHeader";
import SessionBackupPanel from "../components/sessions/SessionBackupPanel";
import SessionDateRangePicker from "../components/sessions/SessionDateRangePicker";
import { isVendorUser } from "../utils/accountPermissions";
import { useAuth } from "../context/AuthContext";
import { useProject } from "../context/ProjectContext";
import Select from "../components/Select";
import { buildAdminPath } from "../components/app/navigation";
import { formatRelativeTime } from "../components/chat/helpers";
import {
  ALL_PERSONAS,
  useSessionBrowser,
  type SessionSortKey,
} from "../hooks/useSessionBrowser";

const SORT_OPTIONS: { value: SessionSortKey; label: string }[] = [
  { value: "updated_at", label: "最近更新" },
  { value: "created_at", label: "建立時間" },
  { value: "message_count", label: "訊息數" },
];

const LANGUAGE_OPTIONS = [
  { value: "", label: "全部語言" },
  ...Object.entries(SESSION_LANGUAGE_LABELS).map(([value, label]) => ({
    value,
    label,
  })),
];

function getExportButtonLabel(
  exporting: boolean,
  selectedCount: number,
): string {
  if (exporting) {
    return "匯出中…";
  }
  if (selectedCount > 0) {
    return `匯出已選 (${selectedCount})`;
  }
  return "匯出篩選結果";
}

function sessionTitle(session: { session_id: string; last_message_preview: string }): string {
  return session.last_message_preview || `對話 ${session.session_id.slice(0, 8)}`;
}

function formatAbsolute(iso: string | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("zh-TW", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export default function Sessions() {
  const {
    personas,
    selectedPersonaId,
    setSelectedPersonaId,
    loadingPersonas,
    sessions,
    pagedSessions,
    page,
    pageCount,
    setPage,
    bulkDeleteOpen,
    setBulkDeleteOpen,
    deletingSessions,
    confirmBulkDelete,
    simpleExport,
    setSimpleExport,
    loadingSessions,
    exportingSessions,
    selectedSessionIds,
    deleteTarget,
    setDeleteTarget,
    error,
    loadError,
    searchQuery,
    setSearchQuery,
    dateFrom,
    setDateFrom,
    dateTo,
    setDateTo,
    sortKey,
    setSortKey,
    language,
    setLanguage,
    hasActiveFilters,
    canResetFilters,
    filtersDirty,
    dateRangeError,
    applyFilters,
    loadSessions,
    resetFilters,
    toggleSessionSelection,
    toggleAllSessions,
    exportSessionHistory,
    confirmDelete,
  } = useSessionBrowser();

  const { account } = useAuth();
  const vendor = Boolean(account && isVendorUser(account));
  const { projectId } = useProject();
  const selectedCount = selectedSessionIds.size;
  const allSelected = sessions.length > 0 && selectedCount === sessions.length;
  const totalMessages = sessions.reduce(
    (sum, session) => sum + (session.message_count ?? 0),
    0,
  );

  return (
    <div className="page-scroll">
      <PageHeader
        title="對話紀錄"
        subtitle="瀏覽、篩選並匯出歷史對話。時間區間可精確到分鐘。"
        actions={(
          <>
            <label className="flex cursor-pointer items-center gap-2 text-sm text-content-muted">
              <input
                type="checkbox"
                checked={simpleExport}
                onChange={(event) => setSimpleExport(event.target.checked)}
                className="h-4 w-4 accent-primary"
              />
              匯出時只留誰說的、內容與時間
            </label>
            <button
              type="button"
              onClick={loadSessions}
              disabled={loadingSessions}
              className="btn btn-ghost"
            >
              <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem]">
                refresh
              </span>
              {loadingSessions ? "載入中…" : "重新整理"}
            </button>
            <button
              type="button"
              onClick={() => {
                const ids = [...selectedSessionIds];
                void exportSessionHistory(ids.length ? ids : undefined);
              }}
              disabled={exportingSessions || sessions.length === 0}
              className="btn btn-primary"
            >
              <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem]">
                download
              </span>
              {getExportButtonLabel(exportingSessions, selectedCount)}
            </button>
          </>
        )}
      />

      <div className="page-body space-y-6">
        {account?.role === "root" && <SessionBackupPanel />}
        <section className="card p-5">
          {/* 一個格線排兩列：寬畫面四欄、搜尋占兩欄，起訖時間落在搜尋底下，
              語言對齊角色、篩選按鈕對齊排序，上下兩列的欄線才會一致。
              改欄位只改草稿，按「套用篩選」（或在欄位裡按 Enter 送出表單）才查詢。 */}
          <form
            role="search"
            aria-label="篩選對話紀錄"
            onSubmit={(event) => {
              event.preventDefault();
              applyFilters();
            }}
            className="grid gap-4 sm:grid-cols-2 sm:items-end xl:grid-cols-4"
          >
            <label className="flex flex-col gap-1.5 sm:col-span-2">
              <span className="text-xs font-semibold uppercase tracking-[0.08em] text-content-subtle">
                搜尋內容
              </span>
              <div className="relative flex items-center">
                <span aria-hidden="true" className="material-symbols-outlined pointer-events-none absolute left-3 text-[1.125rem] text-content-subtle">
                  search
                </span>
                <input
                  type="text"
                  value={searchQuery}
                  onChange={(event) => setSearchQuery(event.target.value)}
                  placeholder="多個關鍵字用空白分開"
                  className="input pl-10"
                />
              </div>
              <span className="text-xs text-content-subtle">同一段對話要包含全部關鍵字，順序不拘，繁簡都找得到。</span>
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="text-xs font-semibold uppercase tracking-[0.08em] text-content-subtle">
                角色
              </span>
              <Select
                value={selectedPersonaId}
                onChange={setSelectedPersonaId}
                disabled={loadingPersonas}
                options={[
                  { value: ALL_PERSONAS, label: "全部角色" },
                  ...personas.map((persona) => ({
                    value: persona.persona_id,
                    label:
                      persona.label && persona.label !== persona.persona_id
                        ? `${persona.label} (${persona.persona_id})`
                        : persona.persona_id,
                  })),
                ]}
                className="w-full"
              />
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="text-xs font-semibold uppercase tracking-[0.08em] text-content-subtle">
                排序
              </span>
              <Select
                value={sortKey}
                onChange={(value) => setSortKey(value as SessionSortKey)}
                options={SORT_OPTIONS}
                className="w-full"
              />
            </label>

            <div className="flex flex-col gap-1.5 sm:col-span-2">
              <span id="session-range-label" className="text-xs font-semibold uppercase tracking-[0.08em] text-content-subtle">
                起迄時間
              </span>
              <div role="group" aria-labelledby="session-range-label">
                <SessionDateRangePicker
                  from={dateFrom}
                  to={dateTo}
                  onChange={(nextFrom, nextTo) => {
                    setDateFrom(nextFrom);
                    setDateTo(nextTo);
                  }}
                  invalid={Boolean(dateRangeError)}
                  describedBy="session-range-hint"
                />
              </div>
              <span
                id="session-range-hint"
                className={`text-xs ${dateRangeError ? "text-danger" : "text-content-subtle"}`}
                role={dateRangeError ? "alert" : undefined}
              >
                {dateRangeError ?? "只能查近 6 個月內，起迄最長 3 個月；沒選日期時顯示近 3 個月。"}
              </span>
            </div>
            <label className="flex flex-col gap-1.5">
              <span className="text-xs font-semibold uppercase tracking-[0.08em] text-content-subtle">
                語言
              </span>
              <Select
                value={language}
                onChange={(value) => setLanguage(value as SessionLanguage | "")}
                options={LANGUAGE_OPTIONS}
                className="w-full"
              />
              <span className="text-xs text-content-subtle">看使用者最後一句話是哪種語言。</span>
            </label>
            <div className="flex flex-col gap-1.5">
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="submit"
                  disabled={loadingSessions || Boolean(dateRangeError)}
                  className="btn btn-primary"
                >
                  <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem]">
                    filter_alt
                  </span>
                  套用篩選
                </button>
                {canResetFilters && (
                  <button type="button" onClick={resetFilters} className="btn btn-ghost">
                    <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem]">
                      filter_alt_off
                    </span>
                    清除篩選
                  </button>
                )}
              </div>
              {filtersDirty && (
                <span className="text-xs text-content-subtle" role="status">
                  條件已變更，按「套用篩選」更新列表。
                </span>
              )}
            </div>
          </form>
        </section>

        {error && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-4 py-3 text-sm text-danger">
            {error}
          </div>
        )}

        {loadError && sessions.length > 0 && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-4 py-3 text-sm text-danger" role="alert">
            {loadError}；下方是上次載入的資料。
          </div>
        )}

        <section className="card overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-5 py-3">
            <div className="flex items-center gap-3">
              <label className="flex cursor-pointer items-center gap-2 text-sm text-content-muted">
                <input
                  type="checkbox"
                  checked={allSelected}
                  onChange={toggleAllSessions}
                  disabled={sessions.length === 0}
                  className="h-4 w-4 accent-primary"
                  aria-label="全選對話"
                />
                全選
              </label>
              {selectedCount > 0 && (
                <>
                  <span className="chip">已選 {selectedCount} 筆</span>
                  {!vendor && <button
                    onClick={() => setBulkDeleteOpen(true)}
                    disabled={deletingSessions}
                    className="btn btn-ghost px-2.5 py-1 text-xs text-danger hover:bg-danger/10"
                  >
                    <span className="material-symbols-outlined text-[1rem]">
                      delete
                    </span>
                    刪除已選
                  </button>}
                </>
              )}
            </div>
            <span className="text-sm text-content-subtle">
              {loadError && sessions.length === 0
                ? "筆數未知"
                : `共 ${sessions.length} 筆對話 · ${totalMessages} 則訊息`}
            </span>
          </div>

          {loadingSessions && sessions.length === 0 && (
            <p className="px-5 py-10 text-center text-sm text-content-subtle">
              載入中…
            </p>
          )}

          {!loadingSessions && loadError && sessions.length === 0 && (
            <div className="flex flex-col items-center gap-3 px-5 py-14 text-center" role="alert">
              <p className="text-sm text-danger">{loadError}</p>
              <button onClick={loadSessions} className="btn btn-ghost">
                重新載入
              </button>
            </div>
          )}

          {!loadingSessions && !loadError && sessions.length === 0 && (
            <div className="flex flex-col items-center gap-2 px-5 py-14 text-center">
              <span className="material-symbols-outlined text-[2rem] text-content-subtle">
                forum
              </span>
              <p className="text-sm text-content-muted">
                {hasActiveFilters
                  ? "沒有符合篩選條件的對話"
                  : "還沒有任何對話紀錄"}
              </p>
              {hasActiveFilters && (
                <button onClick={resetFilters} className="btn btn-ghost mt-2">
                  清除篩選
                </button>
              )}
            </div>
          )}

          {sessions.length > 0 && (
            <ul>
              {pagedSessions.map((session) => {
                const isSelected = selectedSessionIds.has(session.session_id);
                return (
                  <li
                    key={session.session_id}
                    className={`grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-4 gap-y-2 border-b sm:grid-cols-[auto_minmax(0,1fr)_auto] border-border px-5 py-4 transition-colors last:border-b-0 ${
                      isSelected ? "bg-primary/5" : "hover:bg-surface-sunken"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={isSelected}
                      onChange={() => toggleSessionSelection(session.session_id)}
                      className="mt-1 h-4 w-4 accent-primary"
                      aria-label={`選取對話：${sessionTitle(session)}`}
                    />

                    <div className="flex min-w-0 flex-col gap-1.5">
                      {/* 用最後一句話當標題：工作人員認得內容，認不得編號。 */}
                      <p className="line-clamp-2 text-sm font-medium text-content">
                        {sessionTitle(session)}
                      </p>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="chip">{session.persona_id}</span>
                        <span className="chip">
                          {session.message_count} 則
                        </span>
                        {session.language && (
                          <span className="chip">
                            {SESSION_LANGUAGE_LABELS[session.language]}
                          </span>
                        )}
                      </div>
                      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-content-subtle">
                        <span title={formatAbsolute(session.updated_at)}>
                          更新於 {session.updated_at
                            ? formatRelativeTime(session.updated_at)
                            : "—"}
                        </span>
                        <span>建立於 {formatAbsolute(session.created_at)}</span>
                        <span>編號 <span className="font-mono">{session.session_id.slice(0, 8)}</span></span>
                      </div>
                    </div>

                    <div className="col-start-2 flex flex-wrap items-center gap-1 sm:col-start-auto sm:flex-nowrap">
                      <a
                        href={buildAdminPath("Chat", projectId, undefined, {
                          sessionId: session.session_id,
                          personaId: session.persona_id,
                        })}
                        className="btn btn-ghost px-2.5 py-1.5 text-xs"
                        title="在對話頁開啟"
                      >
                        <span className="material-symbols-outlined text-[1rem]">
                          open_in_new
                        </span>
                        開啟
                      </a>
                      <button
                        onClick={() =>
                          void exportSessionHistory([session.session_id])
                        }
                        disabled={exportingSessions}
                        className="btn btn-ghost px-2.5 py-1.5 text-xs"
                        aria-label="匯出這筆對話"
                      >
                        <span aria-hidden="true" className="material-symbols-outlined text-[1rem]">
                          download
                        </span>
                        匯出
                      </button>
                      {!vendor && <button
                        onClick={() => setDeleteTarget(session)}
                        className="btn btn-ghost px-2.5 py-1.5 text-xs hover:text-danger"
                        aria-label="刪除對話"
                      >
                        <span aria-hidden="true" className="material-symbols-outlined text-[1rem]">
                          delete
                        </span>
                        刪除
                      </button>}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}

          {pageCount > 1 && (
            <nav
              className="flex items-center justify-between gap-3 border-t border-border px-5 py-3 text-sm text-content-muted"
              aria-label="對話列表分頁"
            >
              <button
                onClick={() => setPage(page - 1)}
                disabled={page <= 1}
                className="btn btn-ghost px-2.5 py-1 text-xs"
              >
                <span className="material-symbols-outlined text-[1rem]">
                  chevron_left
                </span>
                上一頁
              </button>
              <span>
                第 {page} / {pageCount} 頁
              </span>
              <button
                onClick={() => setPage(page + 1)}
                disabled={page >= pageCount}
                className="btn btn-ghost px-2.5 py-1 text-xs"
              >
                下一頁
                <span className="material-symbols-outlined text-[1rem]">
                  chevron_right
                </span>
              </button>
            </nav>
          )}
        </section>
      </div>

      <ConfirmModal
        open={Boolean(deleteTarget)}
        title="刪除對話"
        message={
          deleteTarget
            ? `確定要刪除「${sessionTitle(deleteTarget)}」這段對話？共 ${deleteTarget.message_count} 則訊息，此操作無法復原。`
            : ""
        }
        confirmLabel="刪除"
        danger
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
      <ConfirmModal
        open={bulkDeleteOpen}
        title="刪除已選對話"
        message={`確定要刪除已選的 ${selectedCount} 筆對話？此操作無法復原。`}
        confirmLabel={deletingSessions ? "刪除中…" : "刪除"}
        danger
        onConfirm={confirmBulkDelete}
        onCancel={() => setBulkDeleteOpen(false)}
      />
    </div>
  );
}
