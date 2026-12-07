import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { shiftDays, shiftMonths, taipeiToday } from "../components/sessions/dateRange";
import { ALL_PERSONAS, useSessionBrowser } from "./useSessionBrowser";

const api = vi.hoisted(() => ({
  fetchSessions: vi.fn(),
  fetchPersonas: vi.fn(),
  fetchSessionExport: vi.fn(),
}));

vi.mock("../api", () => ({
  fetchSessions: api.fetchSessions,
  fetchPersonas: api.fetchPersonas,
  fetchSessionExport: api.fetchSessionExport,
  batchDeleteSessions: vi.fn(),
  deleteSession: vi.fn(),
}));

vi.mock("../context/BackendHealthContext", () => ({
  useRefetchOnRecovery: () => undefined,
}));

vi.mock("../components/chat/sessionExport", () => ({
  downloadSessionExport: vi.fn(),
}));

vi.mock("../components/chat/helpers", () => ({
  defaultPersona: { persona_id: "default" },
  getPersonaStorageKey: () => "brain-chat-persona-id:test",
}));

vi.mock("../utils/scopedStorage", () => ({
  readScoped: () => null,
}));

const SESSIONS = [
  {
    session_id: "old",
    persona_id: "default",
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-02T00:00:00Z",
    message_count: 9,
    last_message_preview: "舊的",
  },
  {
    session_id: "new",
    persona_id: "default",
    created_at: "2026-11-03T00:00:00Z",
    updated_at: "2026-11-04T00:00:00Z",
    message_count: 2,
    last_message_preview: "新的",
  },
];

async function renderBrowser() {
  const hook = renderHook(() => useSessionBrowser());
  await waitFor(() => expect(api.fetchSessions).toHaveBeenCalledTimes(1));
  return hook;
}

describe("useSessionBrowser filters (VH-452)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.fetchPersonas.mockResolvedValue({ personas: [{ persona_id: "default" }] });
    api.fetchSessions.mockResolvedValue({ sessions: SESSIONS });
    api.fetchSessionExport.mockResolvedValue({});
  });

  it("does not query while the fields change, only when they are applied", async () => {
    const { result } = await renderBrowser();

    act(() => {
      result.current.setSearchQuery("  退貨 ");
      result.current.setLanguage("en");
      result.current.setSelectedPersonaId("default");
      result.current.setDateFrom("2026-11-01T00:00:00");
    });
    // 以前搜尋框打字 400ms 後就自己查詢；現在要等套用。
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(api.fetchSessions).toHaveBeenCalledTimes(1);
    expect(result.current.filtersDirty).toBe(true);
    expect(result.current.hasActiveFilters).toBe(false);
    expect(result.current.canResetFilters).toBe(true);

    act(() => result.current.applyFilters());

    await waitFor(() => expect(api.fetchSessions).toHaveBeenCalledTimes(2));
    expect(api.fetchSessions).toHaveBeenLastCalledWith("default", {
      dateFrom: "2026-11-01T00:00:00",
      dateTo: "",
      search: "退貨",
      language: "en",
    });
    expect(result.current.filtersDirty).toBe(false);
    expect(result.current.hasActiveFilters).toBe(true);
  });

  it("keeps the sort order until it is applied", async () => {
    const { result } = await renderBrowser();
    await waitFor(() => expect(result.current.sessions).toHaveLength(2));
    expect(result.current.sessions.map((s) => s.session_id)).toEqual(["new", "old"]);

    act(() => result.current.setSortKey("message_count"));
    expect(result.current.sessions.map((s) => s.session_id)).toEqual(["new", "old"]);
    expect(result.current.filtersDirty).toBe(true);

    act(() => result.current.applyFilters());
    expect(result.current.sessions.map((s) => s.session_id)).toEqual(["old", "new"]);
  });

  it("reloads when applied without changes", async () => {
    const { result } = await renderBrowser();
    act(() => result.current.applyFilters());
    await waitFor(() => expect(api.fetchSessions).toHaveBeenCalledTimes(2));
  });

  it("exports with the applied filters, not the unapplied fields", async () => {
    const { result } = await renderBrowser();
    act(() => result.current.setSearchQuery("還沒套用"));
    await act(() => result.current.exportSessionHistory());
    expect(api.fetchSessionExport).toHaveBeenCalledWith(
      undefined,
      { dateFrom: "", dateTo: "", search: "", language: undefined },
      undefined,
      { simple: false },
    );
  });

  it("clears the fields and the query at once", async () => {
    const { result } = await renderBrowser();
    act(() => {
      result.current.setSearchQuery("退貨");
      result.current.setSelectedPersonaId("default");
    });
    act(() => result.current.applyFilters());
    await waitFor(() => expect(api.fetchSessions).toHaveBeenCalledTimes(2));

    act(() => result.current.resetFilters());

    await waitFor(() => expect(api.fetchSessions).toHaveBeenCalledTimes(3));
    expect(api.fetchSessions).toHaveBeenLastCalledWith(undefined, {
      dateFrom: "",
      dateTo: "",
      search: "",
      language: undefined,
    });
    expect(result.current.searchQuery).toBe("");
    expect(result.current.selectedPersonaId).toBe(ALL_PERSONAS);
    expect(result.current.canResetFilters).toBe(false);
    expect(result.current.filtersDirty).toBe(false);
  });

  it("will not apply a range longer than 3 months (VH-451)", async () => {
    const { result } = await renderBrowser();
    const today = taipeiToday();
    act(() => {
      result.current.setDateFrom(`${shiftDays(shiftMonths(today, -3), -1)}T00:00`);
      result.current.setDateTo(`${today}T23:59`);
    });
    expect(result.current.dateRangeError).toBe("起迄區間最長 3 個月，請縮短範圍");

    act(() => result.current.applyFilters());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(api.fetchSessions).toHaveBeenCalledTimes(1);

    act(() => result.current.setDateFrom(`${shiftMonths(today, -3)}T00:00`));
    expect(result.current.dateRangeError).toBeNull();
    act(() => result.current.applyFilters());
    await waitFor(() => expect(api.fetchSessions).toHaveBeenCalledTimes(2));
  });
});
