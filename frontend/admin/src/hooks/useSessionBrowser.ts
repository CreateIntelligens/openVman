import { useCallback, useEffect, useMemo, useState } from "react";

import {
  batchDeleteSessions,
  deleteSession,
  fetchPersonas,
  fetchSessionExport,
  fetchSessions,
  type PersonaSummary,
  type SessionLanguage,
  type SessionSummary,
} from "../api";
import { defaultPersona, getPersonaStorageKey } from "../components/chat/helpers";
import { rangeError, taipeiToday } from "../components/sessions/dateRange";
import {
  downloadSessionExport,
  type SessionExportScope,
} from "../components/chat/sessionExport";
import { useRefetchOnRecovery } from "../context/BackendHealthContext";
import { errorMessage } from "../utils/errorMessage";
import { readScoped } from "../utils/scopedStorage";

export type SessionSortKey = "updated_at" | "created_at" | "message_count";

export const ALL_PERSONAS = "__all__";

// 摘要一次全抓（排序、篩選都在前端），只把畫面切頁；幾百列一次渲染才是慢的地方。
export const SESSIONS_PAGE_SIZE = 50;

/** 已套用、真的拿去查詢的條件；畫面上的欄位是草稿，按「套用篩選」才寫進這裡（VH-452）。 */
export interface AppliedSessionFilters {
  search: string;
  personaId: string;
  dateFrom: string;
  dateTo: string;
  sortKey: SessionSortKey;
  language: SessionLanguage | "";
}

const DEFAULT_FILTERS: AppliedSessionFilters = {
  search: "",
  personaId: ALL_PERSONAS,
  dateFrom: "",
  dateTo: "",
  sortKey: "updated_at",
  language: "",
};

function getSessionExportScope(sessionIds?: string[]): SessionExportScope {
  if (!sessionIds) {
    return "all";
  }
  if (sessionIds.length === 1) {
    return "single";
  }
  return "selected";
}

function compareSessions(
  left: SessionSummary,
  right: SessionSummary,
  key: SessionSortKey,
): number {
  if (key === "message_count") {
    return (right.message_count ?? 0) - (left.message_count ?? 0);
  }
  return String(right[key] ?? "").localeCompare(String(left[key] ?? ""));
}

/**
 * 對話紀錄管理頁專用。刻意與 useChatHistory 分開：這裡不碰目前對話、
 * 不做 TTS prefetch，只負責瀏覽、篩選、批次選取與匯出。
 */
export function useSessionBrowser() {
  const [personas, setPersonas] = useState<PersonaSummary[]>([defaultPersona]);
  const [selectedPersonaId, setSelectedPersonaId] = useState(ALL_PERSONAS);
  const [loadingPersonas, setLoadingPersonas] = useState(true);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [loadingSessions, setLoadingSessions] = useState(false);
  const [exportingSessions, setExportingSessions] = useState(false);
  const [selectedSessionIds, setSelectedSessionIds] = useState<Set<string>>(
    () => new Set(),
  );
  const [deleteTarget, setDeleteTarget] = useState<SessionSummary | null>(null);
  const [error, setError] = useState("");
  // 列表讀取失敗另外記：和刪除、匯出的錯誤分開，畫面才能把「讀不到」和「真的沒有」分清楚。
  const [loadError, setLoadError] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [sortKey, setSortKey] = useState<SessionSortKey>("updated_at");
  const [language, setLanguage] = useState<SessionLanguage | "">("");
  const [page, setPage] = useState(1);
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false);
  const [deletingSessions, setDeletingSessions] = useState(false);
  const [simpleExport, setSimpleExport] = useState(false);
  const [applied, setApplied] = useState<AppliedSessionFilters>(DEFAULT_FILTERS);

  const draft: AppliedSessionFilters = {
    search: searchQuery.trim(),
    personaId: selectedPersonaId,
    dateFrom,
    dateTo,
    sortKey,
    language,
  };
  const filtersDirty = (Object.keys(draft) as (keyof AppliedSessionFilters)[])
    .some((key) => draft[key] !== applied[key]);
  // 起迄超過 3 個月、超出近 6 個月或前後顛倒時不能套用（VH-451）；後端也會再擋。
  const dateRangeError = rangeError(dateFrom, dateTo, taipeiToday());

  const personaFilter = applied.personaId === ALL_PERSONAS
    ? undefined
    : applied.personaId;
  const queryFilters = useMemo(() => ({
    dateFrom: applied.dateFrom,
    dateTo: applied.dateTo,
    search: applied.search,
    language: applied.language || undefined,
  }), [applied.dateFrom, applied.dateTo, applied.language, applied.search]);

  const loadSessions = useCallback(() => {
    setLoadingSessions(true);
    setLoadError("");
    fetchSessions(personaFilter, queryFilters)
      .then((response) => setSessions(response.sessions ?? []))
      .catch((reason) => setLoadError(errorMessage(reason, "無法載入對話紀錄")))
      .finally(() => setLoadingSessions(false));
  }, [personaFilter, queryFilters]);

  const sortedSessions = useMemo(
    () => [...sessions].sort((a, b) => compareSessions(a, b, applied.sortKey)),
    [sessions, applied.sortKey],
  );
  const pageCount = Math.max(1, Math.ceil(sortedSessions.length / SESSIONS_PAGE_SIZE));
  const currentPage = Math.min(page, pageCount);
  const pagedSessions = useMemo(
    () => sortedSessions.slice(
      (currentPage - 1) * SESSIONS_PAGE_SIZE,
      currentPage * SESSIONS_PAGE_SIZE,
    ),
    [currentPage, sortedSessions],
  );

  // 套用了新的篩選或排序就回第一頁，免得停在一個已經不存在的頁碼。
  useEffect(() => {
    setPage(1);
  }, [applied]);

  /** 「套用篩選」或搜尋框按 Enter：把畫面上的條件拿去查詢；條件沒變就重新載入一次。 */
  const applyFilters = useCallback(() => {
    if (dateRangeError) return;
    if (filtersDirty) {
      setApplied(draft);
    } else {
      loadSessions();
    }
  }, [dateRangeError, draft, filtersDirty, loadSessions]);

  /** 清除篩選：欄位、排序與查詢一起回到預設（排序回「最近更新」），立刻生效（VH-478）。 */
  const resetFilters = useCallback(() => {
    setSearchQuery("");
    setDateFrom("");
    setDateTo("");
    setLanguage("");
    setSelectedPersonaId(ALL_PERSONAS);
    setSortKey(DEFAULT_FILTERS.sortKey);
    setApplied(DEFAULT_FILTERS);
  }, []);

  const hasFilter = (filters: AppliedSessionFilters) => Boolean(
    filters.search || filters.dateFrom || filters.dateTo || filters.language
      || filters.personaId !== ALL_PERSONAS || filters.sortKey !== DEFAULT_FILTERS.sortKey,
  );
  // 列表是照已套用的條件查的；「清除篩選」只要畫面或查詢任一邊有條件就該出現。
  const hasActiveFilters = hasFilter(applied);
  const canResetFilters = hasActiveFilters || hasFilter(draft);

  const toggleSessionSelection = useCallback((targetSessionId: string) => {
    setSelectedSessionIds((current) => {
      const next = new Set(current);
      if (next.has(targetSessionId)) {
        next.delete(targetSessionId);
      } else {
        next.add(targetSessionId);
      }
      return next;
    });
  }, []);

  const toggleAllSessions = useCallback(() => {
    setSelectedSessionIds((current) => {
      if (sessions.length > 0 && current.size === sessions.length) {
        return new Set();
      }
      return new Set(sessions.map((session) => session.session_id));
    });
  }, [sessions]);

  const exportSessionHistory = useCallback(
    async (sessionIds?: string[]) => {
      setExportingSessions(true);
      setError("");
      try {
        const payload = await fetchSessionExport(
          personaFilter,
          queryFilters,
          sessionIds,
          { simple: simpleExport },
        );
        downloadSessionExport(payload, getSessionExportScope(sessionIds));
      } catch (reason) {
        setError(String(reason));
      } finally {
        setExportingSessions(false);
      }
    },
    [personaFilter, queryFilters, simpleExport],
  );

  const confirmBulkDelete = useCallback(() => {
    const ids = [...selectedSessionIds];
    if (ids.length === 0) return;
    setDeletingSessions(true);
    setError("");
    batchDeleteSessions(ids)
      .then(() => {
        setBulkDeleteOpen(false);
        setSelectedSessionIds(new Set());
        loadSessions();
      })
      .catch((reason) => setError(String(reason)))
      .finally(() => setDeletingSessions(false));
  }, [loadSessions, selectedSessionIds]);

  const confirmDelete = useCallback(() => {
    if (!deleteTarget) return;
    deleteSession(deleteTarget.session_id)
      .then(() => {
        setDeleteTarget(null);
        loadSessions();
      })
      .catch((reason) => setError(String(reason)));
  }, [deleteTarget, loadSessions]);

  useRefetchOnRecovery(loadSessions);

  useEffect(() => {
    const storedPersonaId = readScoped(getPersonaStorageKey());
    setLoadingPersonas(true);
    fetchPersonas()
      .then((response) => {
        const available = response.personas.length
          ? response.personas
          : [defaultPersona];
        setPersonas(available);
        // 管理頁預設看全部角色；只有使用者明確選過才聚焦單一角色。
        if (storedPersonaId
          && available.some((persona) => persona.persona_id === storedPersonaId)) {
          setSelectedPersonaId(storedPersonaId);
          setApplied((current) => ({ ...current, personaId: storedPersonaId }));
        }
      })
      .catch((reason) => {
        setPersonas([defaultPersona]);
        setError(String(reason));
      })
      .finally(() => setLoadingPersonas(false));
  }, []);

  useEffect(() => {
    if (loadingPersonas) return;
    loadSessions();
  }, [loadSessions, loadingPersonas]);

  useEffect(() => {
    const visibleIds = new Set(sessions.map((session) => session.session_id));
    setSelectedSessionIds((current) => {
      const next = new Set(
        [...current].filter((sessionId) => visibleIds.has(sessionId)),
      );
      if (next.size === current.size) return current;
      return next;
    });
  }, [sessions]);

  return {
    personas,
    selectedPersonaId,
    setSelectedPersonaId,
    loadingPersonas,
    sessions: sortedSessions,
    pagedSessions,
    page: currentPage,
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
  };
}
