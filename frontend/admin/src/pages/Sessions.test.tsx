import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import Sessions from "./Sessions";

const browserState = vi.hoisted(() => ({
  exportSessionHistory: vi.fn(),
  toggleSessionSelection: vi.fn(),
  toggleAllSessions: vi.fn(),
  setDeleteTarget: vi.fn(),
  resetFilters: vi.fn(),
  applyFilters: vi.fn(),
  setPage: vi.fn(),
  setBulkDeleteOpen: vi.fn(),
  confirmBulkDelete: vi.fn(),
  setSimpleExport: vi.fn(),
  bulkDeleteOpen: false,
  loadError: "",
  loadSessions: vi.fn(),
  page: 1,
  pageCount: 1,
  selectedSessionIds: new Set<string>(),
  sessions: [
    {
      session_id: "aaaaaaaa-1111-2222-3333-444444444444",
      persona_id: "default",
      created_at: "2026-08-30T02:00:00+00:00",
      updated_at: "2026-09-01T02:00:00+00:00",
      message_count: 12,
      last_message_preview: "第一則對話預覽",
      language: "es" as const,
    },
    {
      session_id: "bbbbbbbb-1111-2222-3333-444444444444",
      persona_id: "support",
      created_at: "2026-08-28T02:00:00+00:00",
      updated_at: "2026-08-29T02:00:00+00:00",
      message_count: 4,
      last_message_preview: "第二則對話預覽",
    },
  ],
  hasActiveFilters: false,
  canResetFilters: false,
  filtersDirty: false,
  dateRangeError: null as string | null,
}));

const authState = vi.hoisted(() => ({ role: "admin" }));
const projectState = vi.hoisted(() => ({ projectId: "default" }));

vi.mock("../context/AuthContext", () => ({
  useAuth: () => ({ account: { id: "a", username: "a", role: authState.role } }),
}));

vi.mock("../context/ProjectContext", () => ({
  useProject: () => ({ projectId: projectState.projectId }),
}));

vi.mock("../components/sessions/SessionBackupPanel", () => ({
  default: () => <div>對話備份區塊</div>,
}));

vi.mock("../hooks/useSessionBrowser", async () => {
  const actual = await vi.importActual<
    typeof import("../hooks/useSessionBrowser")
  >("../hooks/useSessionBrowser");
  return {
    ...actual,
    useSessionBrowser: () => ({
      personas: [{ persona_id: "default", label: "預設" }],
      selectedPersonaId: actual.ALL_PERSONAS,
      setSelectedPersonaId: vi.fn(),
      loadingPersonas: false,
      sessions: browserState.sessions,
      pagedSessions: browserState.sessions,
      page: browserState.page,
      pageCount: browserState.pageCount,
      setPage: browserState.setPage,
      bulkDeleteOpen: browserState.bulkDeleteOpen,
      setBulkDeleteOpen: browserState.setBulkDeleteOpen,
      deletingSessions: false,
      confirmBulkDelete: browserState.confirmBulkDelete,
      simpleExport: false,
      setSimpleExport: browserState.setSimpleExport,
      loadingSessions: false,
      exportingSessions: false,
      selectedSessionIds: browserState.selectedSessionIds,
      deleteTarget: null,
      setDeleteTarget: browserState.setDeleteTarget,
      error: "",
      loadError: browserState.loadError,
      searchQuery: "",
      setSearchQuery: vi.fn(),
      dateFrom: "",
      setDateFrom: vi.fn(),
      dateTo: "",
      setDateTo: vi.fn(),
      sortKey: "updated_at" as const,
      setSortKey: vi.fn(),
      language: "" as const,
      setLanguage: vi.fn(),
      hasActiveFilters: browserState.hasActiveFilters,
      canResetFilters: browserState.canResetFilters,
      filtersDirty: browserState.filtersDirty,
      dateRangeError: browserState.dateRangeError,
      applyFilters: browserState.applyFilters,
      loadSessions: browserState.loadSessions,
      resetFilters: browserState.resetFilters,
      toggleSessionSelection: browserState.toggleSessionSelection,
      toggleAllSessions: browserState.toggleAllSessions,
      exportSessionHistory: browserState.exportSessionHistory,
      confirmDelete: vi.fn(),
    }),
  };
});

describe("Sessions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    projectState.projectId = "default";
    browserState.selectedSessionIds = new Set();
    browserState.hasActiveFilters = false;
    browserState.canResetFilters = false;
    browserState.filtersDirty = false;
    browserState.dateRangeError = null;
    browserState.bulkDeleteOpen = false;
    browserState.page = 1;
    browserState.pageCount = 1;
    browserState.loadError = "";
  });

  it("shows a load failure with retry instead of the empty state", () => {
    // 2026-10-21 複查：讀取失敗時同時出現錯誤與「還沒有任何對話紀錄」，看起來像資料不見。
    const saved = browserState.sessions;
    browserState.sessions = [];
    browserState.loadError = "無法載入對話紀錄";
    try {
      render(<Sessions />);
      expect(screen.getByRole("alert").textContent).toContain("無法載入對話紀錄");
      expect(screen.queryByText("還沒有任何對話紀錄")).toBeNull();
      expect(screen.getByText("筆數未知")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "重新載入" }));
      expect(browserState.loadSessions).toHaveBeenCalled();
    } finally {
      browserState.sessions = saved;
    }
  });

  it("offers bulk delete only once sessions are selected", () => {
    const { unmount } = render(<Sessions />);
    expect(screen.queryByRole("button", { name: /刪除已選/ })).toBeNull();
    unmount();

    browserState.selectedSessionIds = new Set([browserState.sessions[0].session_id]);
    render(<Sessions />);
    fireEvent.click(screen.getByRole("button", { name: /刪除已選/ }));
    expect(browserState.setBulkDeleteOpen).toHaveBeenCalledWith(true);
  });

  it("confirms bulk delete through the modal", () => {
    browserState.selectedSessionIds = new Set(browserState.sessions.map((s) => s.session_id));
    browserState.bulkDeleteOpen = true;
    render(<Sessions />);
    expect(screen.getByText(/確定要刪除已選的 2 筆對話/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "刪除" }));
    expect(browserState.confirmBulkDelete).toHaveBeenCalled();
  });

  it("shows paging controls only when there is more than one page", () => {
    const { unmount } = render(<Sessions />);
    expect(screen.queryByRole("navigation", { name: "對話列表分頁" })).toBeNull();
    unmount();

    browserState.page = 2;
    browserState.pageCount = 3;
    render(<Sessions />);
    expect(screen.getByText("第 2 / 3 頁")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /下一頁/ }));
    expect(browserState.setPage).toHaveBeenCalledWith(3);
    fireEvent.click(screen.getByRole("button", { name: /上一頁/ }));
    expect(browserState.setPage).toHaveBeenCalledWith(1);
  });

  it("toggles the simple export format", () => {
    render(<Sessions />);
    fireEvent.click(screen.getByRole("checkbox", { name: /只留誰說的/ }));
    expect(browserState.setSimpleExport).toHaveBeenCalledWith(true);
  });

  it("lists every session with its persona and message count", () => {
    render(<Sessions />);

    expect(screen.getByText("第一則對話預覽")).toBeTruthy();
    expect(screen.getByText("第二則對話預覽")).toBeTruthy();
    expect(screen.getByText("共 2 筆對話 · 16 則訊息")).toBeTruthy();
    expect(screen.getByText("support")).toBeTruthy();
  });

  it("keeps the current project when opening a session", () => {
    projectState.projectId = "demo";
    render(<Sessions />);

    const rows = screen.getAllByRole("listitem");
    expect(within(rows[0]).getByRole("link", { name: /開啟/ }).getAttribute("href"))
      .toBe("/admin/chat?project=demo&session=aaaaaaaa-1111-2222-3333-444444444444&persona=default");
  });

  it("shows the backup panel only to root", () => {
    authState.role = "admin";
    const { unmount } = render(<Sessions />);
    expect(screen.queryByText("對話備份區塊")).toBeNull();
    unmount();

    authState.role = "root";
    render(<Sessions />);
    expect(screen.getByText("對話備份區塊")).toBeTruthy();
    authState.role = "admin";
  });

  it("labels each session with its detected language", () => {
    render(<Sessions />);

    expect(screen.getByText("Español")).toBeTruthy();
    expect(screen.getByText("全部語言")).toBeTruthy();
  });

  it("exports the filtered set when nothing is selected", () => {
    render(<Sessions />);

    fireEvent.click(screen.getByRole("button", { name: /匯出篩選結果/ }));

    expect(browserState.exportSessionHistory).toHaveBeenCalledWith(undefined);
  });

  it("exports only the chosen sessions once some are selected", () => {
    browserState.selectedSessionIds = new Set([
      "aaaaaaaa-1111-2222-3333-444444444444",
    ]);
    render(<Sessions />);

    fireEvent.click(screen.getByRole("button", { name: /匯出已選 \(1\)/ }));

    expect(browserState.exportSessionHistory).toHaveBeenCalledWith([
      "aaaaaaaa-1111-2222-3333-444444444444",
    ]);
  });

  it("exports a single session from its row action", () => {
    render(<Sessions />);

    const rows = screen.getAllByRole("listitem");
    fireEvent.click(
      within(rows[0]).getByRole("button", { name: "匯出這筆對話" }),
    );

    expect(browserState.exportSessionHistory).toHaveBeenCalledWith([
      "aaaaaaaa-1111-2222-3333-444444444444",
    ]);
  });

  it("asks for confirmation before deleting", () => {
    render(<Sessions />);

    const rows = screen.getAllByRole("listitem");
    fireEvent.click(within(rows[1]).getByRole("button", { name: "刪除對話" }));

    expect(browserState.setDeleteTarget).toHaveBeenCalledWith(
      browserState.sessions[1],
    );
  });

  it("offers a filter reset only while filters are active", () => {
    const { unmount } = render(<Sessions />);
    expect(screen.queryByRole("button", { name: /清除篩選/ })).toBeNull();
    unmount();

    browserState.canResetFilters = true;
    render(<Sessions />);
    fireEvent.click(screen.getByRole("button", { name: /清除篩選/ }));
    expect(browserState.resetFilters).toHaveBeenCalledTimes(1);
    expect(browserState.applyFilters).not.toHaveBeenCalled();
  });

  it("applies the filters from the button", () => {
    render(<Sessions />);
    fireEvent.click(screen.getByRole("button", { name: /套用篩選/ }));
    expect(browserState.applyFilters).toHaveBeenCalledTimes(1);
  });

  it("applies the filters when Enter is pressed in the search box", () => {
    render(<Sessions />);
    const search = screen.getByPlaceholderText("多個關鍵字用空白分開");
    fireEvent.submit(search.closest("form")!);
    expect(browserState.applyFilters).toHaveBeenCalledTimes(1);
  });

  it("says when the fields differ from the listed results", () => {
    const { unmount } = render(<Sessions />);
    expect(screen.queryByText(/條件已變更/)).toBeNull();
    unmount();

    browserState.filtersDirty = true;
    render(<Sessions />);
    expect(screen.getByText(/條件已變更/)).toBeTruthy();
  });

  it("blocks applying and explains why when the date range is invalid", () => {
    browserState.dateRangeError = "起迄區間最長 3 個月，請縮短範圍";
    render(<Sessions />);
    expect(screen.getByRole("alert").textContent).toBe("起迄區間最長 3 個月，請縮短範圍");
    expect((screen.getByRole("button", { name: /套用篩選/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});
