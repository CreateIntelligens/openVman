import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { fetchAccountAccessOptions, updateAccountAccess, type Account } from "../../api/auth";
import FormalAccountAccessPanel from "./FormalAccountAccessPanel";

// 網路搜尋目前關閉；這裡測的是開啟時的權限欄位行為。
vi.mock("../../features", () => ({ WEB_SEARCH_AVAILABLE: true }));


vi.mock("../../api/auth", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/auth")>(),
  fetchAccountAccessOptions: vi.fn(),
  updateAccountAccess: vi.fn(),
}));

vi.mock("../../context/NavigationGuardContext", () => ({
  useUnsavedChanges: vi.fn(),
}));

it("edits and reopens network search access without overwriting preset project grants", async () => {
  const account: Account = {
    id: "vendor-1",
    username: "vendor",
    role: "user",
    disabled: false,
    created_at: "2026-11-20T00:00:00Z",
    preset: "vendor_editor",
    vendor_name: "合作廠商",
    admin_portal_access: true,
    grants: { projects: ["project-a"], avatar_characters: [], custom_voices: [] },
    defaults: null,
    web_search_access: false,
  };
  vi.mocked(fetchAccountAccessOptions).mockResolvedValue({
    projects: [{ id: "project-a", label: "廠商專案 A", vendor_name: "合作廠商" }],
    avatar_characters: [],
    custom_voices: [],
  });
  const saved = { ...account, web_search_access: true };
  vi.mocked(updateAccountAccess).mockResolvedValueOnce(saved).mockResolvedValueOnce(account);
  const onSaved = vi.fn();
  const onCancel = vi.fn();
  const view = render(<FormalAccountAccessPanel account={account} onSaved={onSaved} onCancel={onCancel} />);
  const checkbox = screen.getByRole("checkbox", { name: "可用網路搜尋" }) as HTMLInputElement;
  await waitFor(() => expect(checkbox.disabled).toBe(false));
  expect(checkbox.checked).toBe(false);
  expect(screen.getByText("沒勾的帳號，AI 只查知識庫，不上網搜尋。")).toBeTruthy();
  fireEvent.click(checkbox);
  fireEvent.click(screen.getByRole("button", { name: "儲存權限" }));

  await waitFor(() => expect(onSaved).toHaveBeenCalledWith(saved));
  expect(updateAccountAccess).toHaveBeenNthCalledWith(1, account.id, { web_search_access: true });
  view.unmount();

  render(<FormalAccountAccessPanel account={saved} onSaved={onSaved} onCancel={onCancel} />);
  const reopened = screen.getByRole("checkbox", { name: "可用網路搜尋" }) as HTMLInputElement;
  await waitFor(() => expect(reopened.checked).toBe(true));
  fireEvent.click(reopened);
  fireEvent.click(screen.getByRole("button", { name: "儲存權限" }));
  await waitFor(() => expect(updateAccountAccess).toHaveBeenNthCalledWith(2, account.id, { web_search_access: false }));
});

it("舞台背景不指定仍可儲存，重開、勾選和全選也不補預設值", async () => {
  const account: Account = {
    id: "user-1", username: "viewer", role: "user", disabled: false,
    created_at: "2026-12-15T00:00:00Z",
    grants: {
      projects: ["p"], avatar_characters: ["c"], custom_voices: ["v"],
      avatar_backgrounds: ["dark"],
    },
    defaults: {
      project_id: "p", character_id: "c", voice_provider: "indextts",
      voice_id: "v", background_id: "dark",
    },
  };
  vi.mocked(fetchAccountAccessOptions).mockResolvedValue({
    projects: [{ id: "p", label: "專案" }],
    avatar_characters: [{ id: "c", label: "人物" }],
    custom_voices: [{ id: "v", label: "聲音", provider: "indextts" }],
    avatar_backgrounds: [
      { id: "dark", label: "深色" }, { id: "sky", label: "天空" }, { id: "sea", label: "海洋" },
    ],
  });
  const saved = { ...account, defaults: { ...account.defaults!, background_id: "" } };
  vi.mocked(updateAccountAccess).mockResolvedValueOnce(saved);
  const onSaved = vi.fn();
  const open = (value: Account) =>
    render(<FormalAccountAccessPanel account={value} onSaved={onSaved} onCancel={vi.fn()} />);
  const background = async () => within(await screen.findByRole("group", { name: "舞台背景" }));
  const view = open(account);
  const select = (await background()).getByRole("combobox") as HTMLSelectElement;
  expect(select.value).toBe("dark");
  fireEvent.change(select, { target: { value: "" } });
  const save = screen.getByRole("button", { name: "儲存權限" }) as HTMLButtonElement;
  expect(save.disabled).toBe(false);
  fireEvent.click(save);
  await waitFor(() => expect(onSaved).toHaveBeenCalledWith(saved));
  expect(updateAccountAccess).toHaveBeenLastCalledWith(account.id, expect.objectContaining({
    defaults: expect.objectContaining({ background_id: "" }),
  }));
  view.unmount();
  open(saved);
  const group = await background();
  const reopened = group.getByRole("combobox") as HTMLSelectElement;
  expect(reopened.value).toBe("");
  fireEvent.click(group.getByText("天空"));
  expect(reopened.value).toBe("");
  fireEvent.click(group.getByRole("button", { name: "全選" }));
  expect(reopened.options).toHaveLength(4);
  expect(reopened.value).toBe("");
});
