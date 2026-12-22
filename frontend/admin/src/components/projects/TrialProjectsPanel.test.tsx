import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Trial } from "../../api/trials";
import TrialProjectsPanel from "./TrialProjectsPanel";

const api = vi.hoisted(() => ({
  fetchTrials: vi.fn(),
  setTrialsOpen: vi.fn(),
  deleteTrials: vi.fn(),
}));
vi.mock("../../api/trials", () => api);

function trial(id: string, overrides: Partial<Trial> = {}): Trial {
  return {
    trial_id: id, company: "範例", project_id: `proj-${id}`, project_name: `範例test_${id}`,
    state: "ready", expired: false, upload_filename: null,
    created_at: "2026-12-22T01:00:00+00:00", expires_at: "2026-12-25T01:00:00+00:00",
    ...overrides,
  };
}

function list(trials: Trial[], overrides = {}) {
  return { configured: true, open: true, created_today: 3, daily_limit: 100, trials, ...overrides };
}

const props = { onDeleted: vi.fn(), onOpenProject: vi.fn() };

describe("TrialProjectsPanel", () => {
  beforeEach(() => vi.clearAllMocks());

  it("deletes only the expired trials that were picked", async () => {
    api.fetchTrials.mockResolvedValue(list([
      trial("a", { expired: true }), trial("b"),
      trial("c", { expired: true, state: "processing" }),
    ]));
    api.deleteTrials.mockResolvedValue([{ trial_id: "a", result: "deleted" }]);
    render(<TrialProjectsPanel {...props} />);

    fireEvent.click(await screen.findByRole("button", { name: "勾選已到期（1）" }));
    fireEvent.click(screen.getByRole("button", { name: "刪除勾選（1）" }));
    const dialog = within(screen.getByRole("dialog", { name: "刪除試用專案" }));
    expect(dialog.queryByText(/還沒到期/)).toBeNull();
    fireEvent.click(dialog.getByRole("button", { name: "刪除" }));

    await waitFor(() => expect(api.deleteTrials).toHaveBeenCalledWith(["a"]));
    expect(await screen.findByText("已刪除 1 個試用專案。")).toBeTruthy();
    expect(props.onDeleted).toHaveBeenCalled();
  });

  it("warns about live trials and keeps the ones that failed selected", async () => {
    api.fetchTrials.mockResolvedValue(list([trial("a"), trial("b", { expired: true })]));
    api.deleteTrials.mockResolvedValue([
      { trial_id: "a", result: "failed" }, { trial_id: "b", result: "deleted" },
    ]);
    render(<TrialProjectsPanel {...props} />);

    fireEvent.click(await screen.findByRole("checkbox", { name: "全選" }));
    fireEvent.click(screen.getByRole("button", { name: "刪除勾選（2）" }));
    const dialog = within(screen.getByRole("dialog", { name: "刪除試用專案" }));
    expect(dialog.getByText(/其中 1 個還沒到期/)).toBeTruthy();
    fireEvent.click(dialog.getByRole("button", { name: "刪除" }));

    expect(await screen.findByText(/已刪除 1 個，1 個沒有刪成/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "刪除勾選（1）" })).toBeTruthy();
  });

  it("cannot pick a trial whose document is still being processed", async () => {
    api.fetchTrials.mockResolvedValue(list([trial("a", { state: "processing" })]));
    render(<TrialProjectsPanel {...props} />);
    expect(await screen.findByRole("checkbox", { name: "勾選 範例test_a" }))
      .toHaveProperty("disabled", true);
  });

  it("asks before closing and opens without asking", async () => {
    api.fetchTrials.mockResolvedValueOnce(list([])).mockResolvedValue(list([], { open: false }));
    api.setTrialsOpen.mockResolvedValue({ open: false });
    render(<TrialProjectsPanel {...props} />);

    fireEvent.click(await screen.findByRole("button", { name: "關閉試用" }));
    expect(api.setTrialsOpen).not.toHaveBeenCalled();
    fireEvent.click(within(screen.getByRole("dialog", { name: "關閉官網試用" }))
      .getByRole("button", { name: "關閉試用" }));
    await waitFor(() => expect(api.setTrialsOpen).toHaveBeenCalledWith(false));

    const reopen = await screen.findByRole("button", { name: "開放試用" });
    await waitFor(() => expect(reopen).toHaveProperty("disabled", false));
    fireEvent.click(reopen);
    await waitFor(() => expect(api.setTrialsOpen).toHaveBeenLastCalledWith(true));
  });

  it("hides the switch when the deployment has no trial settings", async () => {
    api.fetchTrials.mockResolvedValue(list([], { configured: false }));
    render(<TrialProjectsPanel {...props} />);
    expect(await screen.findByText("這台主機還沒有設定官網試用。")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "關閉試用" })).toBeNull();
  });
});
