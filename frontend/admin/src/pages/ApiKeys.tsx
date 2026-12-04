import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import {
  createAccountApiKey,
  listAccountApiKeys,
  revokeAccountApiKey,
  updateAccountApiKeyExpiry,
  type AccountApiKey,
} from "../api/apiKeys";
import { listAccounts, type Account } from "../api/auth";
import ConfirmModal from "../components/ConfirmModal";
import StatusAlert from "../components/StatusAlert";
import { useAuth } from "../context/AuthContext";
import {
  canManageVendorAccounts,
  canOpenAccountKeys,
  isVendorUser,
} from "../utils/accountPermissions";

const inputClass = "w-full rounded-lg border border-border bg-surface-raised px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 disabled:opacity-50";
const invalidExpiryMessage = "到期時間必須是有效的未來時間。";

function localExpiry(expiresAt: string | null = null): string {
  const date = expiresAt ? new Date(expiresAt) : new Date(Date.now() + 90 * 24 * 60 * 60 * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

function expiryPayload(value: string, noExpiry: boolean): string | null | undefined {
  if (noExpiry) return null;
  const date = new Date(value);
  if (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now()) return undefined;
  return date.toISOString();
}

type ExpiryEdit = {
  keyId: string;
  value: string;
  noExpiry: boolean;
  invalid: boolean;
};

function message(error: unknown): string {
  return error instanceof Error ? error.message : "操作失敗，請稍後再試。";
}

function dateLabel(value: string | null): string {
  return value ? new Date(value).toLocaleString("zh-TW") : "—";
}

export default function ApiKeys() {
  const { account } = useAuth();
  const [owners, setOwners] = useState<Account[]>([]);
  const [ownerId, setOwnerId] = useState(account?.id ?? "");
  const [keys, setKeys] = useState<AccountApiKey[]>([]);
  const [label, setLabel] = useState("");
  const [expiry, setExpiry] = useState(localExpiry);
  // 預設不設到期（使用者 2026-12-04 決定）：串接金鑰到期會讓對方服務突然斷掉，要換就手動撤銷重發。
  const [noExpiry, setNoExpiry] = useState(true);
  const [secret, setSecret] = useState<{ value: string; owner: string } | null>(null);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [revokeTarget, setRevokeTarget] = useState<AccountApiKey | null>(null);
  const [expiryEdit, setExpiryEdit] = useState<ExpiryEdit | null>(null);
  const [showRevoked, setShowRevoked] = useState(false);
  const busyRef = useRef(false);
  const requestRef = useRef(0);
  const isFormal = account && (account.kind ?? account.account_type ?? "formal") === "formal";
  const canOpenKeys = canOpenAccountKeys(account);
  const isAdmin = account?.role === "root" || account?.role === "admin";
  const owner = owners.find((item) => item.id === ownerId) ?? account;
  const canCreate = isAdmin && (account.role === "root" || owner?.id === account.id || owner?.role === "user");

  const reload = useCallback(async () => {
    const request = ++requestRef.current;
    setLoading(true);
    try {
      const next = await listAccountApiKeys(ownerId);
      if (request === requestRef.current) setKeys(next);
    } catch (reason) {
      if (request === requestRef.current) setError(message(reason));
    } finally {
      if (request === requestRef.current) setLoading(false);
    }
  }, [ownerId]);

  useEffect(() => {
    if (!canOpenKeys) { setLoading(false); return; }
    setKeys([]);
    setError(null);
    void reload();
    return () => { requestRef.current += 1; };
  }, [canOpenKeys, reload]);

  useEffect(() => {
    if (!canOpenKeys || !isAdmin || !account) return;
    let active = true;
    void listAccounts().then((items) => {
      if (!active) return;
      setOwners(items.filter((item) => (
        (item.kind ?? item.account_type ?? "formal") === "formal"
        && (item.id === account.id || (
          account.role === "root" ? item.role !== "root" : (
            isVendorUser(item)
              ? canManageVendorAccounts(account)
              : item.created_by === account.id
          )
        ))
      )));
    }).catch(() => {
      if (active) setError("無法取得其他帳號；仍可管理自己的 API 金鑰。");
    });
    return () => { active = false; };
  }, [account, isAdmin, canOpenKeys]);

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canCreate || busyRef.current || secret) return;
    if (!label.trim()) { setError("請輸入金鑰名稱。"); return; }
    const expiresAt = expiryPayload(expiry, noExpiry);
    if (expiresAt === undefined) { setError(invalidExpiryMessage); return; }
    busyRef.current = true;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await createAccountApiKey({
        label: label.trim(),
        user_id: ownerId,
        expires_at: expiresAt,
      });
      // Keep the one-time value even when refreshing metadata fails.
      setSecret({ value: result.key, owner: owner?.username ?? ownerId });
      setCopied(false);
      setLabel("");
      await reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }

  async function saveExpiry(event: FormEvent<HTMLFormElement>, edit: ExpiryEdit) {
    event.preventDefault();
    if (busyRef.current) return;
    const expiresAt = expiryPayload(edit.value, edit.noExpiry);
    if (expiresAt === undefined) {
      setExpiryEdit({ ...edit, invalid: true });
      return;
    }
    busyRef.current = true;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await updateAccountApiKeyExpiry(edit.keyId, expiresAt);
      setKeys((items) => items.map((item) => item.key_id === edit.keyId ? updated : item));
      setExpiryEdit(null);
      setNotice("到期時間已更新");
      await reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }

  async function revoke() {
    if (!revokeTarget || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      await revokeAccountApiKey(revokeTarget.key_id);
      setRevokeTarget(null);
      setNotice("已撤銷金鑰。既有紀錄保留供查核。");
      await reload();
    } catch (reason) { setError(message(reason)); }
    finally { busyRef.current = false; setBusy(false); }
  }

  async function copySecret() {
    if (!secret) return;
    try {
      if (!navigator.clipboard) throw new Error("請手動選取並複製金鑰。");
      await navigator.clipboard.writeText(secret.value);
      setCopied(true);
    } catch (reason) { setError(message(reason)); }
  }

  if (!isFormal) {
    return <p className="p-6 text-content-muted">臨時帳號不能建立 API 金鑰。</p>;
  }
  if (!canOpenKeys) {
    return <p className="p-6 text-content-muted">如需 API 金鑰，請聯絡帳號管理人員。</p>;
  }

  // 撤銷過的金鑰不能再用，只留作稽核紀錄，平常收起來才看得出哪幾把還有效。
  const revokedCount = keys.filter((key) => key.revoked_at).length;
  const visibleKeys = showRevoked ? keys : keys.filter((key) => !key.revoked_at);

  return (
    <div className="page-scroll">
      <header className="section-header">
        <div className="page-heading">
          <h2 className="page-section-title">帳號 API 金鑰</h2>
          <p className="page-subtitle">給程式串接用，不要放在網頁上。能做的事跟著所屬帳號的權限走。</p>
        </div>
      </header>
      <div className="page-body space-y-6">
        {error && <StatusAlert type="error" message={error} onDismiss={() => setError(null)} />}
        {notice && <StatusAlert type="success" message={notice} onDismiss={() => setNotice(null)} />}
        <section className="space-y-3" aria-label="金鑰所屬帳號">
          <label htmlFor="api-key-owner" className="block text-sm font-medium">所屬帳號</label>
          <select
            id="api-key-owner"
            value={ownerId}
            disabled={busy || Boolean(secret)}
            className={inputClass}
            onChange={(event) => {
              setOwnerId(event.target.value);
              setExpiryEdit(null);
              setNotice(null);
            }}
          >
            <option value={account!.id}>
              {account!.username}（自己 · {account!.role}）
            </option>
            {owners.filter((item) => item.id !== account!.id).map((item) => (
              <option key={item.id} value={item.id}>
                {item.username}（{item.role}{item.disabled ? " · 已停用" : ""}）
              </option>
            ))}
          </select>
          <p className="text-sm text-content-muted">目前管理：{owner?.username}（{owner?.role}）。帳號停用、刪除或收回資源授權後，金鑰也會受限制。</p>
        </section>
        {secret ? (
          <section aria-label="新金鑰只顯示一次" className="space-y-3 rounded-xl border border-primary/40 bg-surface-raised p-5">
            <h2 className="card-title">請保存金鑰：只顯示這一次</h2>
            <p className="text-sm text-content-muted">所屬帳號：{secret.owner}。關閉或離開本頁後無法再次取得完整金鑰。</p>
            <code className="block break-all rounded-lg bg-surface-sunken p-3 text-sm select-all">{secret.value}</code>
            <div className="flex flex-wrap gap-3">
              <button type="button" className="btn btn-primary" onClick={() => void copySecret()}>{copied ? "已複製" : "複製完整金鑰"}</button>
              <button type="button" className="btn btn-ghost" onClick={() => { setSecret(null); setCopied(false); }}>我已保存，關閉</button>
            </div>
          </section>
        ) : canCreate ? (
          <form aria-label="建立帳號 API 金鑰" onSubmit={(event) => void create(event)} className="space-y-4 rounded-xl border border-border bg-surface p-5">
            <h2 className="card-title">建立金鑰</h2>
            <div>
              <label className="mb-1 block text-sm" htmlFor="api-key-label">名稱</label>
              <input
                id="api-key-label"
                value={label}
                onChange={(event) => setLabel(event.target.value)}
                required
                maxLength={120}
                disabled={busy}
                placeholder="例：合作夥伴 ASR"
                className={inputClass}
              />
            </div>
            <div>
              <label className="mb-1 block text-sm" htmlFor="api-key-expiry">
                到期時間（本地時間）
              </label>
              <input
                id="api-key-expiry"
                type="datetime-local"
                value={expiry}
                onChange={(event) => setExpiry(event.target.value)}
                disabled={noExpiry || busy}
                className={inputClass}
              />
            </div>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={noExpiry}
                disabled={busy}
                onChange={(event) => setNoExpiry(event.target.checked)}
              />
              不設到期時間
            </label>
            <button type="submit" className="btn btn-primary" disabled={busy || !label.trim()}>
              {busy ? "建立中…" : "建立 API 金鑰"}
            </button>
          </form>
        ) : (
          <p className="text-sm text-content-muted">如需新增 API 金鑰，請聯絡帳號管理人員。</p>
        )}
        <section aria-label="API 金鑰列表">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
            <h2 className="card-title">金鑰紀錄</h2>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={loading || busy}
              onClick={() => { setError(null); void reload(); }}
            >
              重新整理金鑰
            </button>
          </div>
          {loading ? (
            <p role="status" className="text-sm text-content-muted">載入金鑰中…</p>
          ) : keys.length === 0 ? (
            <p className="text-sm text-content-muted">此帳號尚未建立 API 金鑰。</p>
          ) : (
            <>
            {visibleKeys.length === 0 ? (
              <p className="text-sm text-content-muted">此帳號沒有未撤銷的 API 金鑰。</p>
            ) : (
            <div className="divide-y divide-border rounded-xl border border-border bg-surface">
              {visibleKeys.map((key) => {
                const expired = key.expires_at
                  && new Date(key.expires_at).getTime() <= Date.now();
                const state = key.revoked_at ? "已撤銷" : expired ? "已到期" : "有效";
                const edit = expiryEdit?.keyId === key.key_id ? expiryEdit : null;
                const formId = `api-key-expiry-form-${key.key_id}`;
                return (
                  <article key={key.key_id} className="space-y-3 p-5">
                    <div className="flex flex-col gap-3 sm:flex-row sm:items-start">
                      <div className="min-w-0 flex-1 space-y-1">
                        <h3 className="break-words font-medium">
                          {key.label} <span className="chip">{state}</span>
                        </h3>
                        <p className="break-all font-mono text-xs text-content-muted">
                          {key.token_prefix}… · ID：{key.key_id}
                        </p>
                        <p className="text-xs text-content-muted">
                          建立：{dateLabel(key.created_at)} · 到期：{key.expires_at ? dateLabel(key.expires_at) : "無期限"}
                        </p>
                        <p className="text-xs text-content-muted">
                          最後使用：{dateLabel(key.last_used_at)} · 請求次數：{key.request_count}
                        </p>
                      </div>
                      <div className="flex flex-wrap gap-3">
                        {!key.revoked_at && (
                          <button
                            type="button"
                            className="btn btn-ghost"
                            disabled={busy}
                            aria-expanded={Boolean(edit)}
                            aria-controls={edit ? formId : undefined}
                            onClick={() => setExpiryEdit(edit ? null : {
                              keyId: key.key_id, value: localExpiry(key.expires_at),
                              noExpiry: true, invalid: false,
                            })}
                          >
                            改到期日
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn btn-danger"
                          disabled={busy || Boolean(key.revoked_at)}
                          aria-label={`撤銷 ${key.label}`}
                          onClick={() => setRevokeTarget(key)}
                        >
                          撤銷
                        </button>
                      </div>
                    </div>
                    {edit && !key.revoked_at && (
                      <form
                        id={formId}
                        aria-label={`修改 ${key.label} 的到期日`}
                        className="space-y-3 border-t border-border pt-3"
                        noValidate
                        onSubmit={(event) => void saveExpiry(event, edit)}
                      >
                        <label className="flex items-center gap-2 text-sm">
                          <input
                            type="checkbox"
                            checked={edit.noExpiry}
                            disabled={busy}
                            onChange={(event) => setExpiryEdit({
                              ...edit, noExpiry: event.target.checked, invalid: false,
                            })}
                          />
                          不設到期時間
                        </label>
                        <div>
                          <label className="mb-1 block text-sm" htmlFor={`${formId}-input`}>
                            到期時間（本地時間）
                          </label>
                          <input
                            id={`${formId}-input`}
                            type="datetime-local"
                            className={inputClass}
                            value={edit.value}
                            disabled={edit.noExpiry || busy}
                            aria-invalid={edit.invalid}
                            aria-describedby={edit.invalid ? `${formId}-error` : undefined}
                            onChange={(event) => setExpiryEdit({
                              ...edit, value: event.target.value, invalid: false,
                            })}
                          />
                          {edit.invalid && (
                            <p id={`${formId}-error`} role="alert" className="mt-1 text-sm text-danger">
                              {invalidExpiryMessage}
                            </p>
                          )}
                        </div>
                        <div className="flex flex-wrap gap-3">
                          <button type="submit" className="btn btn-primary" disabled={busy}>
                            {busy ? "儲存中…" : "儲存"}
                          </button>
                          <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => setExpiryEdit(null)}>
                            取消
                          </button>
                        </div>
                      </form>
                    )}
                  </article>
                );
              })}
            </div>
            )}
            {revokedCount > 0 && (
              <button
                type="button"
                className="btn btn-ghost mt-3 self-start text-xs"
                aria-expanded={showRevoked}
                onClick={() => setShowRevoked((value) => !value)}
              >
                {showRevoked ? "隱藏已撤銷" : `顯示已撤銷（${revokedCount}）`}
              </button>
            )}
            </>
          )}
        </section>
      </div>
      <ConfirmModal
        open={Boolean(revokeTarget)}
        title="撤銷 API 金鑰"
        message={`確定撤銷「${revokeTarget?.label ?? ""}」？使用它的服務將無法繼續存取。`}
        confirmLabel={busy ? "撤銷中…" : "確認撤銷"}
        danger
        onConfirm={() => void revoke()}
        onCancel={() => { if (!busy) setRevokeTarget(null); }}
      />
    </div>
  );
}
