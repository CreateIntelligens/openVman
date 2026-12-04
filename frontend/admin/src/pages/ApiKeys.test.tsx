import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { AccountApiKey } from "../api/apiKeys";
import type { AccountProfile } from "../api/auth";
import ApiKeys from "./ApiKeys";

const mocks = vi.hoisted(() => ({
  listAccountApiKeys: vi.fn(), createAccountApiKey: vi.fn(),
  updateAccountApiKeyExpiry: vi.fn(),
  revokeAccountApiKey: vi.fn(), listAccounts: vi.fn(), navigateTo: vi.fn(),
  account: { id: "root-1", username: "root", role: "root", disabled: false, created_at: "2026-01-01T00:00:00Z" } as AccountProfile,
}));
vi.mock("../api/apiKeys", () => mocks);
vi.mock("../api/auth", () => ({ listAccounts: mocks.listAccounts }));
vi.mock("../context/AuthContext", () => ({ useAuth: () => ({ account: mocks.account }) }));
vi.mock("../context/NavigationContext", () => ({ useNavigation: () => ({ navigateTo: mocks.navigateTo }) }));

const row: AccountApiKey = {
  key_id: "ak_1", user_id: "root-1", label: "串接服務", created_at: "2026-01-01T00:00:00Z",
  expires_at: null, revoked_at: null, last_used_at: null, request_count: 17, token_prefix: "ovak_prefix",
};
const secret = "test-only-one-time-secret";

async function createKey() {
  await screen.findByText("串接服務");
  fireEvent.change(screen.getByLabelText("名稱"), { target: { value: "  測試串接  " } });
  fireEvent.click(screen.getByRole("button", { name: "建立 API 金鑰" }));
  await screen.findByText(secret);
}

describe("account API keys", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
    mocks.account = { id: "root-1", username: "root", role: "root", disabled: false, created_at: "2026-01-01T00:00:00Z" };
    mocks.listAccountApiKeys.mockResolvedValue([row]);
    mocks.listAccounts.mockResolvedValue([]);
    mocks.createAccountApiKey.mockResolvedValue({ ...row, key: secret });
    mocks.updateAccountApiKeyExpiry.mockResolvedValue(row);
    mocks.revokeAccountApiKey.mockResolvedValue(undefined);
  });

  it("shows metadata, owner, usage and masked prefix only", async () => {
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    expect(screen.getByText(/ovak_prefix…/)).toBeTruthy();
    expect(screen.getByText(/請求次數：17/)).toBeTruthy();
    expect(screen.queryByText(secret)).toBeNull();
    expect(mocks.listAccountApiKeys).toHaveBeenCalledWith("root-1");
    expect(screen.getByLabelText(/^到期時間/)).toHaveProperty("value", expect.stringMatching(/^\d{4}-/));
  });

  it("creates for the selected owner with a future ISO expiry and trimmed name", async () => {
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    fireEvent.click(screen.getByLabelText("不設到期時間"));
    await createKey();
    const payload = mocks.createAccountApiKey.mock.calls[0][0];
    expect(payload).toEqual({ user_id: "root-1", label: "測試串接", expires_at: expect.stringMatching(/Z$/) });
    expect(new Date(payload.expires_at).getTime()).toBeGreaterThan(Date.now());
    expect(screen.getByRole("button", { name: "我已保存，關閉" })).toBeTruthy();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    expect(window.location.href).not.toContain(secret);
    fireEvent.click(screen.getByRole("button", { name: "我已保存，關閉" }));
    expect(screen.queryByText(secret)).toBeNull();
    expect(screen.getByRole("button", { name: "建立 API 金鑰" })).toBeTruthy();
  });

  it("clears the secret on unmount and does not reload it from metadata", async () => {
    const view = render(<ApiKeys />);
    await createKey();
    view.unmount();
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    expect(screen.queryByText(secret)).toBeNull();
  });

  it("keeps the one-time secret visible if metadata reload fails", async () => {
    mocks.listAccountApiKeys.mockResolvedValueOnce([row]).mockRejectedValueOnce(new Error("列表暫時無法取得"));
    render(<ApiKeys />);
    await createKey();
    expect(await screen.findByText("列表暫時無法取得")).toBeTruthy();
    expect(screen.getByText(secret)).toBeTruthy();
  });

  it("copies only after an explicit click", async () => {
    const copy = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: copy } });
    render(<ApiKeys />);
    await createKey();
    expect(copy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "複製完整金鑰" }));
    await screen.findByRole("button", { name: "已複製" });
    expect(copy).toHaveBeenCalledWith(secret);
  });

  it("creates keys without an expiry by default", async () => {
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    expect(screen.getByLabelText("不設到期時間")).toHaveProperty("checked", true);
    fireEvent.change(screen.getByLabelText("名稱"), { target: { value: "長期串接" } });
    fireEvent.click(screen.getByRole("button", { name: "建立 API 金鑰" }));
    await screen.findByText(secret);
    expect(mocks.createAccountApiKey).toHaveBeenCalledWith({ label: "長期串接", user_id: "root-1", expires_at: null });
  });

  it("rejects empty or past expiry before sending a request", async () => {
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    fireEvent.change(screen.getByLabelText("名稱"), { target: { value: "測試" } });
    fireEvent.click(screen.getByLabelText("不設到期時間"));
    for (const value of ["", "2000-01-01T00:00"]) {
      fireEvent.change(screen.getByLabelText(/^到期時間/), { target: { value } });
      fireEvent.click(screen.getByRole("button", { name: "建立 API 金鑰" }));
      expect(await screen.findByText("到期時間必須是有效的未來時間。")).toBeTruthy();
    }
    expect(mocks.createAccountApiKey).not.toHaveBeenCalled();
  });

  it("prevents duplicate create submits while the request is pending", async () => {
    mocks.createAccountApiKey.mockReturnValue(new Promise(() => {}));
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    fireEvent.change(screen.getByLabelText("名稱"), { target: { value: "測試" } });
    fireEvent.submit(screen.getByRole("form", { name: "建立帳號 API 金鑰" }));
    fireEvent.submit(screen.getByRole("form", { name: "建立帳號 API 金鑰" }));
    expect(mocks.createAccountApiKey).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "建立中…" })).toHaveProperty("disabled", true);
  });

  it("requires confirmation to revoke and preserves the audit row", async () => {
    mocks.listAccountApiKeys.mockResolvedValueOnce([row]).mockResolvedValueOnce([{ ...row, revoked_at: "2026-10-12T00:00:00Z" }]);
    render(<ApiKeys />);
    fireEvent.click(await screen.findByRole("button", { name: "撤銷 串接服務" }));
    expect(mocks.revokeAccountApiKey).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "確認撤銷" }));
    await waitFor(() => expect(mocks.revokeAccountApiKey).toHaveBeenCalledWith("ak_1"));
    fireEvent.click(await screen.findByRole("button", { name: "顯示已撤銷（1）" }));
    expect(screen.queryByRole("button", { name: "改到期日" })).toBeNull();
    expect(await screen.findByText("已撤銷")).toBeTruthy();
    expect(screen.getByText("串接服務")).toBeTruthy();
    expect(screen.getByRole("button", { name: "撤銷 串接服務" })).toHaveProperty("disabled", true);
  });

  it("removes the expiry of an expired key by default, then reloads the list", async () => {
    mocks.listAccountApiKeys
      .mockResolvedValueOnce([{ ...row, expires_at: "2000-01-01T00:00:00Z" }])
      .mockResolvedValueOnce([row]);
    render(<ApiKeys />);
    expect(await screen.findByText("已到期")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "改到期日" }));
    const editor = within(screen.getByRole("form", { name: "修改 串接服務 的到期日" }));
    expect(editor.getByLabelText("不設到期時間")).toHaveProperty("checked", true);
    expect(editor.getByLabelText(/^到期時間/)).toHaveProperty("disabled", true);
    fireEvent.click(editor.getByRole("button", { name: "儲存" }));
    expect(await screen.findByText("到期時間已更新")).toBeTruthy();
    expect(mocks.updateAccountApiKeyExpiry).toHaveBeenCalledWith(row.key_id, null);
    expect(mocks.listAccountApiKeys).toHaveBeenCalledTimes(2);
    expect(await screen.findByText(/到期：無期限/)).toBeTruthy();
    expect(screen.queryByRole("form", { name: "修改 串接服務 的到期日" })).toBeNull();
  });

  it("prefills the current local time and sends the newly selected future time as ISO", async () => {
    const current = "2099-01-01T13:45";
    const selected = "2099-03-01T17:30";
    mocks.listAccountApiKeys.mockResolvedValue([{ ...row, expires_at: new Date(current).toISOString() }]);
    render(<ApiKeys />);
    fireEvent.click(await screen.findByRole("button", { name: "改到期日" }));
    const editor = within(screen.getByRole("form", { name: "修改 串接服務 的到期日" }));
    const date = editor.getByLabelText(/^到期時間/);
    expect(date).toHaveProperty("value", current);
    fireEvent.click(editor.getByLabelText("不設到期時間"));
    expect(date).toHaveProperty("disabled", false);
    fireEvent.change(date, { target: { value: selected } });
    fireEvent.click(editor.getByRole("button", { name: "儲存" }));
    expect(await screen.findByText("到期時間已更新")).toBeTruthy();
    expect(mocks.updateAccountApiKeyExpiry).toHaveBeenCalledWith(row.key_id, new Date(selected).toISOString());
  });

  it("prefills about 90 days for a key with no expiry and rejects empty or past dates", async () => {
    render(<ApiKeys />);
    fireEvent.click(await screen.findByRole("button", { name: "改到期日" }));
    const editor = within(screen.getByRole("form", { name: "修改 串接服務 的到期日" }));
    fireEvent.click(editor.getByLabelText("不設到期時間"));
    const date = editor.getByLabelText<HTMLInputElement>(/^到期時間/);
    const ninetyDays = 90 * 24 * 60 * 60 * 1000;
    expect(Math.abs(new Date(date.value).getTime() - Date.now() - ninetyDays)).toBeLessThan(60_000);
    for (const value of ["", "2000-01-01T00:00"]) {
      fireEvent.change(date, { target: { value } });
      fireEvent.click(editor.getByRole("button", { name: "儲存" }));
      expect(editor.getByRole("alert").textContent).toBe("到期時間必須是有效的未來時間。");
    }
    expect(mocks.updateAccountApiKeyExpiry).not.toHaveBeenCalled();
  });

  it("only opens one editor at a time and cancels without sending a request", async () => {
    mocks.listAccountApiKeys.mockResolvedValue([row, { ...row, key_id: "ak_2", label: "第二把金鑰" }]);
    render(<ApiKeys />);
    const [first, second] = await screen.findAllByRole("button", { name: "改到期日" });
    fireEvent.click(first);
    expect(screen.getByRole("form", { name: "修改 串接服務 的到期日" })).toBeTruthy();
    fireEvent.click(second);
    expect(screen.queryByRole("form", { name: "修改 串接服務 的到期日" })).toBeNull();
    const editor = within(screen.getByRole("form", { name: "修改 第二把金鑰 的到期日" }));
    fireEvent.click(editor.getByRole("button", { name: "取消" }));
    expect(screen.queryByRole("form", { name: "修改 第二把金鑰 的到期日" })).toBeNull();
    expect(mocks.updateAccountApiKeyExpiry).not.toHaveBeenCalled();
  });

  it("disables the editor actions and prevents duplicate submits while saving", async () => {
    mocks.updateAccountApiKeyExpiry.mockReturnValueOnce(new Promise(() => {}));
    render(<ApiKeys />);
    fireEvent.click(await screen.findByRole("button", { name: "改到期日" }));
    const form = screen.getByRole("form", { name: "修改 串接服務 的到期日" });
    fireEvent.submit(form);
    fireEvent.submit(form);
    expect(mocks.updateAccountApiKeyExpiry).toHaveBeenCalledTimes(1);
    expect(within(form).getByRole("button", { name: "儲存中…" })).toHaveProperty("disabled", true);
    expect(within(form).getByRole("button", { name: "取消" })).toHaveProperty("disabled", true);
  });

  it("hides revoked keys until asked, and says so when none are left", async () => {
    const revoked = { ...row, key_id: "ak_2", label: "舊金鑰", revoked_at: "2026-10-12T00:00:00Z" };
    mocks.listAccountApiKeys.mockResolvedValue([row, revoked]);
    const { unmount } = render(<ApiKeys />);
    await screen.findByText("串接服務");
    expect(screen.queryByText("舊金鑰")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "顯示已撤銷（1）" }));
    expect(screen.getByText("舊金鑰")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "隱藏已撤銷" }));
    expect(screen.queryByText("舊金鑰")).toBeNull();
    unmount();

    mocks.listAccountApiKeys.mockResolvedValue([revoked]);
    render(<ApiKeys />);
    expect(await screen.findByText("此帳號沒有未撤銷的 API 金鑰。")).toBeTruthy();
  });

  it("ordinary formal users only manage themselves without requesting account lists", async () => {
    mocks.account = { ...mocks.account, role: "user" };
    render(<ApiKeys />);
    await screen.findByText("串接服務");
    expect(mocks.listAccounts).not.toHaveBeenCalled();
    expect(screen.getAllByRole("option")).toHaveLength(1);
    expect(screen.queryByRole("form", { name: "建立帳號 API 金鑰" })).toBeNull();
    expect(screen.getByRole("button", { name: "撤銷 串接服務" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "返回帳號管理" })).toBeNull();
  });

  it("filters admin owner choices to self and directly created formal accounts", async () => {
    mocks.account = { ...mocks.account, role: "admin" };
    mocks.listAccounts.mockResolvedValue([
      { ...mocks.account, id: "direct", username: "直屬", role: "user", created_by: "root-1" },
      { ...mocks.account, id: "other", username: "其他", role: "user", created_by: "elsewhere" },
      { ...mocks.account, id: "temporary", username: "臨時", kind: "temporary", created_by: "root-1" },
    ]);
    render(<ApiKeys />);
    await screen.findByRole("option", { name: "直屬（user）" });
    expect(screen.getAllByRole("option")).toHaveLength(2);
    fireEvent.change(screen.getByLabelText("所屬帳號"), { target: { value: "direct" } });
    await waitFor(() => expect(mocks.listAccountApiKeys).toHaveBeenCalledWith("direct"));
  });

  it("does not request keys or accounts for temporary accounts", () => {
    mocks.account = { ...mocks.account, kind: "temporary" };
    render(<ApiKeys />);
    expect(screen.getByText("臨時帳號不能建立 API 金鑰。")).toBeTruthy();
    expect(mocks.listAccountApiKeys).not.toHaveBeenCalled();
    expect(mocks.listAccounts).not.toHaveBeenCalled();
  });

  it("lets a delegated administrator issue keys for another creator's vendor account", async () => {
    mocks.account = { ...mocks.account, role: "admin", account_management_access: true };
    mocks.listAccounts.mockResolvedValue([
      { ...mocks.account, id: "vendor", username: "廠商", role: "user", created_by: "other", vendor_name: "合作廠商" },
      { ...mocks.account, id: "internal", username: "內部", role: "user", created_by: "other" },
    ]);
    render(<ApiKeys />);
    await screen.findByRole("option", { name: "廠商（user）" });
    expect(screen.queryByRole("option", { name: "內部（user）" })).toBeNull();
    fireEvent.change(screen.getByLabelText("所屬帳號"), { target: { value: "vendor" } });
    await createKey();
    expect(mocks.createAccountApiKey).toHaveBeenCalledWith(expect.objectContaining({ user_id: "vendor" }));
  });

  it("does not fetch a vendor account's keys from the self-service page", () => {
    mocks.account = { ...mocks.account, role: "user", vendor_name: "合作廠商" };
    render(<ApiKeys />);
    expect(screen.queryByRole("button", { name: "建立 API 金鑰" })).toBeNull();
    expect(mocks.listAccountApiKeys).not.toHaveBeenCalled();
  });
});
