import { useCallback, useEffect, useState } from "react";

import { deleteTrials, fetchTrials, setTrialsOpen, type Trial, type TrialList } from "../../api/trials";
import { useStatusState } from "../../hooks/useStatusState";
import ConfirmModal from "../ConfirmModal";
import StatusAlert from "../StatusAlert";

const STATE_LABELS: Record<Trial["state"], string> = {
  creating: "建立中斷",
  default: "尚未上傳",
  processing: "文件處理中",
  ready: "已上傳文件",
  failed: "處理失敗",
  cleanup: "待清理",
};

const dateFormat = new Intl.DateTimeFormat("zh-TW", {
  timeZone: "Asia/Taipei",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function trialName(trial: Trial) {
  return trial.project_name ?? trial.trial_id;
}

interface Props {
  /** 刪掉的專案要從頂端的專案選單與專案列表消失。 */
  onDeleted: () => void;
  onOpenProject: (projectId: string) => void;
}

export default function TrialProjectsPanel({ onDeleted, onOpenProject }: Props) {
  const [data, setData] = useState<TrialList | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState<"delete" | "close" | null>(null);
  const { status, setStatus, setErrorStatus } = useStatusState();

  const load = useCallback(async () => {
    try {
      setData(await fetchTrials());
    } catch (error) {
      setErrorStatus(error);
    }
  }, [setErrorStatus]);

  useEffect(() => {
    void load();
  }, [load]);

  if (!data) {
    return status
      ? <StatusAlert type={status.type} message={status.message} />
      : <p className="text-sm text-content-muted">載入中…</p>;
  }

  // 處理中的不能刪；重新整理後已經不在的也不算勾選。
  const deletable = data.trials.filter((trial) => trial.state !== "processing");
  const expired = deletable.filter((trial) => trial.expired);
  const chosen = deletable.filter((trial) => selected.has(trial.trial_id));

  function select(trials: Trial[]) {
    setSelected(new Set(trials.map((trial) => trial.trial_id)));
  }

  function toggle(trialId: string) {
    const next = new Set(selected);
    if (!next.delete(trialId)) next.add(trialId);
    setSelected(next);
  }

  async function run(action: () => Promise<void>) {
    setConfirming(null);
    setBusy(true);
    setStatus(null);
    try {
      await action();
    } catch (error) {
      setErrorStatus(error);
    } finally {
      await load();
      setBusy(false);
    }
  }

  const changeOpen = (open: boolean) => run(async () => {
    await setTrialsOpen(open);
    setStatus({ type: "success", message: open ? "已開放官網試用。" : "已關閉官網試用。" });
  });

  const removeChosen = () => run(async () => {
    try {
      const results = await deleteTrials(chosen.map((trial) => trial.trial_id));
      const left = results.filter((item) => item.result === "busy" || item.result === "failed");
      setSelected(new Set(left.map((item) => item.trial_id)));
      setStatus(left.length
        ? { type: "error", message: `已刪除 ${results.length - left.length} 個，${left.length} 個沒有刪成，請稍後再試一次。` }
        : { type: "success", message: `已刪除 ${results.length} 個試用專案。` });
    } finally {
      onDeleted();
    }
  });

  return (
    <div className="space-y-4">
      {status && <StatusAlert type={status.type} message={status.message} />}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-content-muted">
          {!data.configured
            ? "這台主機還沒有設定官網試用。"
            : data.open
              ? `目前開放中，今天已建立 ${data.created_today} 個，每日上限 ${data.daily_limit} 個。`
              : "目前關閉中，訪客不能建立試用，已經發出的試用也暫停使用。"}
        </p>
        {data.configured && (
          <button
            type="button"
            className="btn btn-ghost border border-border"
            disabled={busy}
            onClick={() => (data.open ? setConfirming("close") : void changeOpen(true))}
          >
            {data.open ? "關閉試用" : "開放試用"}
          </button>
        )}
      </div>

      {data.trials.length === 0 ? (
        <p className="text-sm text-content-subtle">目前沒有試用專案。</p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              className="btn btn-ghost border border-border"
              disabled={busy || expired.length === 0}
              onClick={() => select(expired)}
            >
              勾選已到期（{expired.length}）
            </button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy || chosen.length === 0}
              onClick={() => setConfirming("delete")}
            >
              {busy ? "處理中…" : `刪除勾選（${chosen.length}）`}
            </button>
          </div>
          <div className="overflow-x-auto rounded-2xl border border-border">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-border text-xs text-content-subtle">
                <tr>
                  <th className="px-4 py-3">
                    <input
                      type="checkbox"
                      aria-label="全選"
                      disabled={busy || deletable.length === 0}
                      checked={deletable.length > 0 && chosen.length === deletable.length}
                      onChange={(event) => select(event.target.checked ? deletable : [])}
                    />
                  </th>
                  <th className="px-4 py-3">專案</th>
                  <th className="px-4 py-3">狀態</th>
                  <th className="px-4 py-3">建立</th>
                  <th className="px-4 py-3">到期</th>
                </tr>
              </thead>
              <tbody>
                {data.trials.map((trial) => (
                  <tr key={trial.trial_id} className="border-b border-border/60 last:border-0">
                    <td className="px-4 py-3">
                      <input
                        type="checkbox"
                        aria-label={`勾選 ${trialName(trial)}`}
                        disabled={busy || trial.state === "processing"}
                        checked={selected.has(trial.trial_id)}
                        onChange={() => toggle(trial.trial_id)}
                      />
                    </td>
                    <td className="px-4 py-3">
                      {trial.project_id && trial.state !== "cleanup" ? (
                        <button
                          type="button"
                          className="text-left font-medium text-primary hover:underline"
                          title="切換到這個專案"
                          onClick={() => onOpenProject(trial.project_id!)}
                        >
                          {trialName(trial)}
                        </button>
                      ) : trialName(trial)}
                      {trial.upload_filename && (
                        <p className="mt-1 break-all text-xs text-content-subtle">{trial.upload_filename}</p>
                      )}
                    </td>
                    <td className="whitespace-nowrap px-4 py-3 text-content-muted">
                      {STATE_LABELS[trial.state] ?? trial.state}
                    </td>
                    <td className="whitespace-nowrap px-4 py-3 text-content-muted">
                      {dateFormat.format(new Date(trial.created_at))}
                    </td>
                    <td className="whitespace-nowrap px-4 py-3 text-content-muted">
                      {trial.expired ? "已到期" : dateFormat.format(new Date(trial.expires_at))}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      <ConfirmModal
        open={confirming === "delete"}
        title="刪除試用專案"
        message={[
          `確定要刪除 ${chosen.length} 個試用專案嗎？`,
          "訪客上傳的文件與對話會一起刪除，無法復原，他們的試用也會馬上停止。",
          ...(chosen.some((trial) => !trial.expired)
            ? [`其中 ${chosen.filter((trial) => !trial.expired).length} 個還沒到期。`]
            : []),
        ].join("\n\n")}
        confirmLabel="刪除"
        danger
        onConfirm={() => void removeChosen()}
        onCancel={() => setConfirming(null)}
      />
      <ConfirmModal
        open={confirming === "close"}
        title="關閉官網試用"
        message="關閉後訪客不能建立試用，正在試用的人也會馬上停止。重新開放後，還沒到期的可以繼續使用。"
        confirmLabel="關閉試用"
        danger
        onConfirm={() => void changeOpen(false)}
        onCancel={() => setConfirming(null)}
      />
    </div>
  );
}
