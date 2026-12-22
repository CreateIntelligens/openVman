import { useState } from "react";

import { isAtLeastAdmin } from "../api/auth";
import type { ProjectSummary } from "../api/projects";
import ConfirmModal from "../components/ConfirmModal";
import ProjectFeaturesDialog, { PROJECT_FEATURE_OPTIONS } from "../components/projects/ProjectFeaturesDialog";
import ProjectGeminiCredentialDialog from "../components/projects/ProjectGeminiCredentialDialog";
import ProjectPolicyDialog from "../components/projects/ProjectPolicyDialog";
import TrialProjectsPanel from "../components/projects/TrialProjectsPanel";
import SegmentedControl from "../components/SegmentedControl";
import StatusAlert from "../components/StatusAlert";
import VendorNameDialog from "../components/VendorNameDialog";
import { useAuth } from "../context/AuthContext";
import { useProjectsAdmin } from "../hooks/useProjectsAdmin";
import { isVendorUser } from "../utils/accountPermissions";

export default function Projects() {
  const { account } = useAuth();
  const canManageProjects = account ? isAtLeastAdmin(account.role) : false;
  const canManageGeminiCredentials = account?.role === "root";
  const canAccessFeatures = Boolean(account && !isVendorUser(account));
  const {
    canCreateProject,
    creating,
    deleteTargetId,
    deletingId,
    handleCreate,
    handleDelete,
    handleSetVendor,
    lastCreatedId,
    loadProjects,
    loading,
    newProjectFeatures,
    newProjectLabel,
    newProjectVendor,
    projects: allProjects,
    refreshProjectList,
    setDeleteTargetId,
    setNewProjectFeatures,
    setNewProjectLabel,
    setNewProjectVendor,
    setProjectId,
    setStatus,
    status,
  } = useProjectsAdmin();
  const [view, setView] = useState<"projects" | "trials">("projects");
  const projects = allProjects.filter((project) => !project.trial);
  const [policyTarget, setPolicyTarget] = useState<ProjectSummary | null>(null);
  const [geminiTarget, setGeminiTarget] = useState<ProjectSummary | null>(null);
  const [vendorTarget, setVendorTarget] = useState<ProjectSummary | null>(null);
  const [featureTargetId, setFeatureTargetId] = useState<string | null>(null);
  const featureTarget = projects.find((project) => project.project_id === featureTargetId);

  return (
    <div className="page-scroll">
      <header className="section-header">
        <div className="page-heading">
          <h2 className="page-section-title">專案管理</h2>
          <p className="page-subtitle">
            每個專案有各自的知識庫、角色和記憶，互不影響。
          </p>
        </div>
        <div className="whitespace-nowrap text-xs text-content-subtle">
          {projects.length} 個專案
        </div>
      </header>

      <div className="page-body space-y-8">
        {status && <StatusAlert type={status.type} message={status.message} />}

        {canManageProjects ? (
          <section className="rounded-3xl border border-border bg-surface p-6 shadow-sm transition-all dark:bg-surface-sunken/40 dark:shadow-none">
            <p className="text-xs font-bold uppercase tracking-[0.3em] text-content-subtle">
              新增專案
            </p>
            <h3 className="card-title mt-2">建立新專案</h3>
            <form
              className="mt-5 flex flex-col gap-4 sm:flex-row sm:items-end"
              onSubmit={(event) => {
                event.preventDefault();
                void handleCreate();
              }}
            >
              <div className="flex-1">
                <label htmlFor="new-project-name" className="mb-1 block text-xs text-content-muted">專案名稱</label>
                <input
                  id="new-project-name"
                  type="text"
                  value={newProjectLabel}
                  onChange={(e) => setNewProjectLabel(e.target.value)}
                  placeholder="例：門市客服"
                  className="w-full rounded-xl border border-border bg-surface-raised px-4 py-3 text-sm text-content placeholder:text-content-placeholder focus:border-primary/40 focus:outline-none shadow-sm dark:shadow-none transition-all"
                  disabled={creating}
                />
              </div>
              <label className="flex-1 text-xs text-content-muted">
                所屬廠商
                <input
                  className="input mt-1"
                  value={newProjectVendor}
                  onChange={(event) => setNewProjectVendor(event.target.value)}
                  placeholder="留白代表內部專案"
                  maxLength={120}
                  disabled={creating}
                />
              </label>
              {canAccessFeatures && (
                <fieldset className="flex-1 text-xs text-content-muted" disabled={creating}>
                  <legend className="mb-1">回答功能（建好後也能在「回答功能」改）</legend>
                  {PROJECT_FEATURE_OPTIONS.map(({ field, label, description }) => (
                    <label key={field} className="flex items-start gap-2 py-0.5">
                      <input
                        type="checkbox"
                        className="mt-0.5"
                        checked={newProjectFeatures[field]}
                        onChange={(event) => setNewProjectFeatures((current) => ({
                          ...current,
                          [field]: event.target.checked,
                        }))}
                      />
                      <span>
                        <span className="font-medium text-content">{label}</span>
                        {"："}
                        {description}
                      </span>
                    </label>
                  ))}
                </fieldset>
              )}
              <button
                type="submit"
                disabled={!canCreateProject}
                className="rounded-xl bg-primary px-6 py-3 font-bold text-white hover:bg-primary/90 transition-colors disabled:opacity-50"
              >
                {creating ? "建立中…" : "建立專案"}
              </button>
            </form>
            {lastCreatedId && (
              <p className="mt-3 text-xs text-content-muted">
                自動產生的 ID：<code className="rounded bg-border dark:bg-surface-overlay px-1.5 py-0.5 font-mono text-primary">{lastCreatedId}</code>
              </p>
            )}
          </section>
        ) : (
          <p className="rounded-2xl border border-border bg-surface-sunken px-5 py-4 text-sm text-content-muted">
            你可以查看下方已授權的專案。專案建立與刪除由管理員處理。
          </p>
        )}

        {/* Project list */}
        <section className="rounded-3xl border border-border bg-surface dark:bg-surface-sunken/40 p-6 shadow-sm dark:shadow-none transition-all">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0">
              <p className="text-xs font-bold uppercase tracking-[0.3em] text-content-subtle">
                全部專案
              </p>
              <h3 className="card-title mt-2">專案列表</h3>
            </div>
            {canManageProjects && (
              <SegmentedControl
                label="專案類型"
                options={[
                  { id: "projects", label: "一般專案" },
                  { id: "trials", label: "官網試用" },
                ]}
                value={view}
                onChange={setView}
              />
            )}
            {view === "projects" && <button
              onClick={() => void loadProjects()}
              disabled={loading}
              className="shrink-0 whitespace-nowrap rounded-lg border border-border px-4 py-2 text-xs text-content-muted hover:bg-surface-raised dark:hover:bg-surface-overlay hover:border-border-strong hover:text-content transition-all shadow-sm dark:shadow-none disabled:opacity-50"
            >
              {loading ? "載入中…" : "重新整理"}
            </button>}
          </div>

          {view === "trials" ? (
            <div className="mt-6">
              <TrialProjectsPanel
                onDeleted={() => void refreshProjectList()}
                onOpenProject={setProjectId}
              />
            </div>
          ) : <div className="mt-6 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {projects.map((project) => (
              <div
                key={project.project_id}
                className="rounded-2xl border border-border bg-surface-raised dark:bg-surface/50 p-5 flex flex-col gap-4 shadow-sm hover:shadow-md dark:hover:shadow-none transition-all"
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h4 className="card-title truncate">
                      {project.label}
                    </h4>
                    <p className="mt-1 text-xs text-content-subtle font-mono">
                      {project.project_id}
                    </p>
                    <p className="mt-1 text-xs text-content-muted">所屬廠商：{project.vendor_name || "內部"}</p>
                  </div>
                  {project.project_id === "default" && (
                    <span className="shrink-0 rounded-full bg-primary/10 border border-primary/20 px-2 py-0.5 text-xs font-bold text-primary">
                      預設
                    </span>
                  )}
                </div>

                <div className="grid grid-cols-2 gap-3">
                  <div className="rounded-xl border border-border bg-surface dark:bg-surface-sunken/60 px-3 py-2">
                    <p className="text-xs text-content-subtle">文件</p>
                    <p className="mt-1 text-lg font-bold text-content ">{project.document_count}</p>
                  </div>
                  <div className="rounded-xl border border-border bg-surface dark:bg-surface-sunken/60 px-3 py-2">
                    <p className="text-xs text-content-subtle">角色</p>
                    <p className="mt-1 text-lg font-bold text-content ">{project.persona_count}</p>
                  </div>
                </div>

                {canAccessFeatures && project.can_edit_features && (
                  <button
                    type="button"
                    onClick={() => setFeatureTargetId(project.project_id)}
                    className="rounded-xl border border-border px-4 py-2 text-xs font-medium text-content-muted hover:bg-surface-sunken hover:text-content transition-colors"
                  >
                    回答功能
                  </button>
                )}
                {canManageProjects && (
                  <div className="mt-auto flex flex-col gap-2">
                    <button
                      type="button"
                      onClick={() => setVendorTarget(project)}
                      className="rounded-xl border border-border px-4 py-2 text-xs font-medium text-content-muted hover:bg-surface-sunken hover:text-content transition-colors"
                    >
                      設定所屬廠商
                    </button>
                    <button
                      type="button"
                      onClick={() => setPolicyTarget(project)}
                      className="rounded-xl border border-border px-4 py-2 text-xs font-medium text-content-muted hover:bg-surface-sunken hover:text-content transition-colors"
                    >
                      語音設定
                    </button>
                    {canManageGeminiCredentials && (
                      <button
                        type="button"
                        onClick={() => setGeminiTarget(project)}
                        className="rounded-xl border border-border px-4 py-2 text-xs font-medium text-content-muted hover:bg-surface-sunken hover:text-content transition-colors"
                      >
                        Gemini 金鑰
                      </button>
                    )}
                    {project.project_id !== "default" && (
                      <button
                        onClick={() => setDeleteTargetId(project.project_id)}
                        disabled={!!deletingId}
                        className="rounded-xl border border-danger/20 bg-danger/5 px-4 py-2 text-xs font-medium text-danger hover:bg-danger/10 hover:border-danger/30 transition-colors disabled:opacity-50"
                      >
                        {deletingId === project.project_id ? "刪除中…" : "刪除專案"}
                      </button>
                    )}
                  </div>
                )}
              </div>
            ))}

            {!projects.length && !loading && (
              <p className="col-span-full text-sm text-content-subtle">
                {canManageProjects
                  ? "沒有專案。建立第一個專案開始使用。"
                  : "目前沒有已授權的專案。"}
              </p>
            )}
          </div>}
        </section>
      </div>

      {canAccessFeatures && featureTarget?.can_edit_features && (
        <ProjectFeaturesDialog
          key={featureTarget.project_id}
          projectId={featureTarget.project_id}
          projectLabel={featureTarget.label || featureTarget.project_id}
          onClose={() => setFeatureTargetId(null)}
          onSaved={() => {
            setFeatureTargetId(null);
            setStatus({ type: "success", message: "已儲存回答功能設定。" });
          }}
        />
      )}

      {canManageProjects && policyTarget && (
        <ProjectPolicyDialog
          projectId={policyTarget.project_id}
          projectLabel={policyTarget.label || policyTarget.project_id}
          onClose={() => setPolicyTarget(null)}
          onSaved={(message) => {
            setPolicyTarget(null);
            setStatus({ type: "success", message });
          }}
        />
      )}

      {canManageGeminiCredentials && geminiTarget && (
        <ProjectGeminiCredentialDialog
          projectId={geminiTarget.project_id}
          projectLabel={geminiTarget.label || geminiTarget.project_id}
          onClose={() => setGeminiTarget(null)}
        />
      )}

      {canManageProjects && vendorTarget && (
        <VendorNameDialog
          targetLabel={vendorTarget.label || vendorTarget.project_id}
          vendorName={vendorTarget.vendor_name}
          onClose={() => setVendorTarget(null)}
          onSave={(name) => handleSetVendor(vendorTarget.project_id, name)}
        />
      )}

      <ConfirmModal
        open={canManageProjects && deleteTargetId !== ""}
        title="刪除專案"
        message={`確定要刪除專案「${deleteTargetId}」嗎？\n\n此操作會刪除該專案的所有 knowledge、persona 和 memory 資料，且無法復原。`}
        confirmLabel="刪除"
        danger
        onConfirm={() => handleDelete(deleteTargetId)}
        onCancel={() => setDeleteTargetId("")}
      />
    </div>
  );
}
