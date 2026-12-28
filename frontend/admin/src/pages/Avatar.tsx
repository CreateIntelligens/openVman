import { useEffect, useRef, useState } from "react";
import { writeAdminHandoff } from "@shared/avatar/adminHandoff";
import {
  AvatarBackground,
  AvatarCharacter,
  MouthEngine,
  MouthEngineInfo,
  deleteAvatarBackground,
  deleteAvatarCharacter,
  fetchAvatarBackgrounds,
  fetchAvatarCharacters,
  fetchAvatarMouthEngines,
  updateAvatarBackgroundLabel,
  updateAvatarCharacterLabel,
  submitAvatarGnmJob,
  updateAvatarCharacterMouthEngine,
  uploadAvatarBackground,
  uploadAvatarCharacter,
} from "../api";
import { isAtLeastAdmin } from "../api/auth";
import { fetchProjects, type ProjectSummary } from "../api/projects";
import PromptModal from "../components/PromptModal";
import StatusAlert from "../components/StatusAlert";
import { useAuth } from "../context/AuthContext";
import { useProject } from "../context/ProjectContext";
import { useAdminSubView } from "../hooks/useAdminSubView";
import { PageHeader, PageTabs } from "../components/app/PageHeader";
import BackgroundsPanel from "../components/avatar/BackgroundsPanel";
import CharacterJobsPanel from "../components/avatar/CharacterJobsPanel";
import CharactersPanel from "../components/avatar/CharactersPanel";
import { publicAdminPath } from "../components/app/navigation";
import {
  BACKGROUND_IMAGE,
  BUNDLE_DATA,
  BUNDLE_VIDEO,
  SOURCE_IMAGE,
  checkBundleTotal,
  checkFile,
} from "../components/avatar/uploadRules";
import { generateAssetId } from "../utils/generateAssetId";

type Status = { type: "success" | "error"; message: string } | null;
type RenameTarget =
  | { kind: "character"; character: AvatarCharacter }
  | { kind: "background"; background: AvatarBackground };
const ASSET_TABS = ["characters", "backgrounds"] as const;
const ASSET_TAB_LABELS: Record<(typeof ASSET_TABS)[number], string> = {
  characters: "人物",
  backgrounds: "背景",
};
type AssetTab = (typeof ASSET_TABS)[number];

function firstProblem(...problems: Array<string | null>): string | null {
  return problems.find((problem) => problem !== null) ?? null;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function renameTargetLabel(target: RenameTarget | null): string {
  if (!target) return "";

  switch (target.kind) {
    case "character":
      return target.character.label;
    case "background":
      return target.background.label;
  }
}

export default function Avatar() {
  const { account } = useAuth();
  // 上傳、轉檔、改名、刪除的 API 都限管理員；一般帳號只看清單、試用。
  const canManage = account ? isAtLeastAdmin(account.role) : false;
  const { projectId } = useProject();
  // 一般帳號只看得到所屬專案的素材，不帶專案時後端回空清單；管理員要管所有專案，不帶。
  const listProjectId = canManage ? undefined : projectId;
  const [activeTab, setActiveTab] = useAdminSubView<AssetTab>(
    "Avatar",
    "characters",
    ASSET_TABS,
  );
  const [characters, setCharacters] = useState<AvatarCharacter[]>([]);
  const [backgrounds, setBackgrounds] = useState<AvatarBackground[]>([]);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [renameTarget, setRenameTarget] = useState<RenameTarget | null>(null);
  const [loading, setLoading] = useState(false);
  const [backgroundsLoading, setBackgroundsLoading] = useState(false);
  const [status, setStatus] = useState<Status>(null);
  const [jobsVersion, setJobsVersion] = useState(0);
  const [gnmAvailable, setGnmAvailable] = useState(false);
  // 一般帳號切換專案時，前一個專案的清單可能比新專案晚回來；回應只在
  // 仍是目前專案時套用，「載入中」也記是哪個專案，才不會擋掉新專案的載入。
  const currentListProject = useRef(listProjectId);
  currentListProject.current = listProjectId;
  const backgroundsLoaded = useRef(false);
  const backgroundsLoadingFor = useRef<string | undefined | null>(null);

  const [uploadCharId, setUploadCharId] = useState("");
  const [uploadLabel, setUploadLabel] = useState("");
  const [uploadCharProjectId, setUploadCharProjectId] = useState("");
  const [uploading, setUploading] = useState(false);
  const [uploadVideoFile, setUploadVideoFile] = useState<File | null>(null);
  const [uploadDataFile, setUploadDataFile] = useState<File | null>(null);
  const [uploadBackgroundId, setUploadBackgroundId] = useState("");
  const [uploadBackgroundLabel, setUploadBackgroundLabel] = useState("");
  const [uploadBgProjectId, setUploadBgProjectId] = useState("");
  const [backgroundUploading, setBackgroundUploading] = useState(false);
  const [uploadImageFile, setUploadImageFile] = useState<File | null>(null);

  useEffect(() => {
    void fetchProjects()
      .then((res) => setProjects(res.projects ?? []))
      .catch(() => {});
  }, []);

  function resetUploadForm(): void {
    setUploadCharId("");
    setUploadLabel("");
    setUploadCharProjectId("");
    setUploadVideoFile(null);
    setUploadDataFile(null);
  }

  function resetBackgroundUploadForm(): void {
    setUploadBackgroundId("");
    setUploadBackgroundLabel("");
    setUploadBgProjectId("");
    setUploadImageFile(null);
  }

  async function load(): Promise<void> {
    const project = listProjectId;
    setLoading(true);
    setStatus(null);
    try {
      const [res, engines] = await Promise.all([
        fetchAvatarCharacters(project),
        // 嘴型設定走獨立端點；它失敗不該擋住人物清單，只是少了切換選單的狀態。
        fetchAvatarMouthEngines(project).catch((): Record<string, MouthEngineInfo> => ({})),
      ]);
      if (currentListProject.current !== project) return;
      setCharacters(
        res.characters.map((item) => ({ ...item, ...(engines[item.char_id] ?? {}) })),
      );
    } catch (err) {
      if (currentListProject.current !== project) return;
      setStatus({ type: "error", message: errorMessage(err) });
    } finally {
      if (currentListProject.current === project) setLoading(false);
    }
  }

  async function loadBackgrounds(): Promise<void> {
    const project = listProjectId;
    if (backgroundsLoadingFor.current === project) return;
    backgroundsLoadingFor.current = project;
    setBackgroundsLoading(true);
    setStatus(null);
    try {
      const res = await fetchAvatarBackgrounds(project);
      if (currentListProject.current !== project) return;
      setBackgrounds(res.backgrounds);
      backgroundsLoaded.current = true;
    } catch (err) {
      if (currentListProject.current !== project) return;
      setStatus({ type: "error", message: errorMessage(err) });
    } finally {
      if (backgroundsLoadingFor.current === project) {
        backgroundsLoadingFor.current = null;
        setBackgroundsLoading(false);
      }
    }
  }

  useEffect(() => {
    // 一般帳號換專案時清單跟著換；背景切到該分頁時重新載入。
    backgroundsLoaded.current = false;
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [listProjectId]);

  useEffect(() => {
    if (activeTab === "backgrounds" && !backgroundsLoaded.current) {
      void loadBackgrounds();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, listProjectId]);

  function handleTabChange(tab: AssetTab): void {
    setActiveTab(tab);
  }

  async function handleUpload(): Promise<void> {
    const charId = uploadCharId.trim() || generateAssetId("char");
    const label = uploadLabel.trim();
    const videoFile = uploadVideoFile;
    const dataFile = uploadDataFile;
    if (!charId || !label || !videoFile || !dataFile) {
      setStatus({
        type: "error",
        message: "請填寫顯示名稱，並選好兩個檔案",
      });
      return;
    }
    const problem = firstProblem(
      checkFile(videoFile, [BUNDLE_VIDEO]),
      checkFile(dataFile, [BUNDLE_DATA]),
      checkBundleTotal(videoFile, dataFile),
    );
    if (problem) {
      setStatus({ type: "error", message: problem });
      return;
    }
    setUploading(true);
    setStatus(null);
    try {
      await uploadAvatarCharacter({
        charId,
        label,
        video: videoFile,
        data: dataFile,
        projectId: uploadCharProjectId || undefined,
      });
      resetUploadForm();
      setStatus({ type: "success", message: "上傳完成" });
      await load();
    } catch (err) {
      setStatus({ type: "error", message: errorMessage(err) });
    } finally {
      setUploading(false);
    }
  }

  async function handleDelete(charId: string): Promise<void> {
    setStatus(null);
    try {
      await deleteAvatarCharacter(charId);
      setCharacters((prev) => prev.filter((c) => c.char_id !== charId));
      const removed = characters.find((c) => c.char_id === charId)?.label || charId;
      setStatus({ type: "success", message: `已刪除 ${removed}` });
    } catch (err) {
      setStatus({ type: "error", message: errorMessage(err) });
    }
  }

  async function handleBackgroundUpload(): Promise<void> {
    const backgroundId = uploadBackgroundId.trim() || generateAssetId("bg");
    const label = uploadBackgroundLabel.trim();
    const image = uploadImageFile;
    if (!backgroundId || !label || !image) {
      setStatus({
        type: "error",
        message: "請填寫顯示名稱，並選好圖片",
      });
      return;
    }
    const imageProblem = checkFile(image, [BACKGROUND_IMAGE]);
    if (imageProblem) {
      setStatus({ type: "error", message: imageProblem });
      return;
    }
    setBackgroundUploading(true);
    setStatus(null);
    try {
      await uploadAvatarBackground({
        backgroundId,
        label,
        image,
        projectId: uploadBgProjectId || undefined,
      });
      resetBackgroundUploadForm();
      setStatus({ type: "success", message: "背景上傳完成" });
      await loadBackgrounds();
    } catch (err) {
      setStatus({ type: "error", message: errorMessage(err) });
    } finally {
      setBackgroundUploading(false);
    }
  }

  async function handleBackgroundDelete(backgroundId: string): Promise<void> {
    setStatus(null);
    try {
      await deleteAvatarBackground(backgroundId);
      setBackgrounds((prev) => prev.filter((bg) => bg.background_id !== backgroundId));
      const removed = backgrounds.find((bg) => bg.background_id === backgroundId)?.label || backgroundId;
      setStatus({ type: "success", message: `已刪除 ${removed}` });
    } catch (err) {
      setStatus({ type: "error", message: errorMessage(err) });
    }
  }

  async function handleMouthEngineChange(
    character: AvatarCharacter,
    engine: MouthEngine,
  ): Promise<void> {
    setStatus(null);
    try {
      const res = await updateAvatarCharacterMouthEngine(character.char_id, engine);
      setCharacters((prev) =>
        prev.map((item) =>
          item.char_id === character.char_id
            ? {
                ...item,
                has_render_data: res.has_render_data,
                has_gnm_data: res.has_gnm_data,
                mouth_engine: res.mouth_engine,
              }
            : item),
      );
      setStatus({
        type: "success",
        message: `${character.label} 改用${engine === "original" ? "原版" : ` ${engine} `}嘴型`,
      });
    } catch (err) {
      setStatus({ type: "error", message: errorMessage(err) });
    }
  }

  async function handleMakeGnm(character: AvatarCharacter, photo: File): Promise<void> {
    const problem = checkFile(photo, [SOURCE_IMAGE]);
    if (problem) {
      setStatus({ type: "error", message: problem });
      return;
    }
    setStatus(null);
    try {
      await submitAvatarGnmJob(character.char_id, photo);
      setJobsVersion((version) => version + 1);
      setStatus({
        type: "success",
        message: `${character.label} 的 gnm 已排入產製，約 7～12 分鐘；進度在「轉檔工作」。做好後要用，再到「嘴型」選 gnm。`,
      });
    } catch (err) {
      setStatus({ type: "error", message: errorMessage(err) });
    }
  }

  async function handleRenameSubmit(values: Record<string, string>): Promise<void> {
    const target = renameTarget;
    setRenameTarget(null);
    if (!target) return;
    const newLabel = values.label;

    switch (target.kind) {
      case "character": {
        if (!newLabel || newLabel === target.character.label) return;
        setStatus(null);
        try {
          const res = await updateAvatarCharacterLabel(target.character.char_id, newLabel);
          setCharacters((prev) =>
            prev.map((character) =>
              character.char_id === target.character.char_id ? res.character : character,
            ),
          );
          setStatus({ type: "success", message: `已改名為 ${newLabel}` });
        } catch (err) {
          setStatus({ type: "error", message: errorMessage(err) });
        }
        return;
      }
      case "background": {
        if (!newLabel || newLabel === target.background.label) return;
        setStatus(null);
        try {
          const res = await updateAvatarBackgroundLabel(
            target.background.background_id,
            newLabel,
          );
          setBackgrounds((prev) =>
            prev.map((background) =>
              background.background_id === target.background.background_id
                ? res.background
                : background,
            ),
          );
          setStatus({ type: "success", message: `已改名為 ${newLabel}` });
        } catch (err) {
          setStatus({ type: "error", message: errorMessage(err) });
        }
        return;
      }
    }
  }

  // 前台登入後會用伺服器上的偏好與專案別的偏好蓋掉直接寫進去的鍵，所以改留
  // 一筆一次性指令，讓前台載完清單後自己走「選好按套用」的路徑。
  function openAppWith(
    selection: { characterId?: string; backgroundId?: string; backgroundUrl?: string },
    ownerProjectId?: string | null,
  ): void {
    if (!account) return;
    writeAdminHandoff({
      v: 1,
      accountId: account.id,
      ...(ownerProjectId ? { projectId: ownerProjectId } : {}),
      ...selection,
      createdAt: Date.now(),
    });
    window.open(publicAdminPath("/"), "_blank", "noopener,noreferrer");
  }

  function handleTry(character: AvatarCharacter): void {
    openAppWith({ characterId: character.char_id }, character.owner_project_id);
  }

  function handleUseBackground(background: AvatarBackground): void {
    openAppWith(
      {
        backgroundId: `uploaded:${background.background_id}`,
        backgroundUrl: background.url,
      },
      background.owner_project_id,
    );
  }

  return (
    <div
      data-testid="avatar-page"
      className="flex h-full min-h-0 min-w-0 flex-col bg-surface dark:bg-background-dark"
    >
      <PageHeader
        title="虛擬人"
        sticky={false}
        tabs={(
          <PageTabs
            idPrefix="avatar"
            label="素材類別"
            tabs={ASSET_TABS.map((tab) => ({ id: tab, label: ASSET_TAB_LABELS[tab] }))}
            active={activeTab}
            onSelect={handleTabChange}
          />
        )}
      />
      <div
        id="avatar-panel"
        role="tabpanel"
        aria-labelledby={`avatar-${activeTab}-tab`}
        className="page-body flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto [overflow-wrap:anywhere]"
      >
      {/* 按鈕在下方的人物卡片上；訊息跟著捲就看不到，會以為按了沒反應。 */}
      {status && (
        <div className="sticky top-0 z-20 shrink-0 rounded-xl bg-surface dark:bg-background-dark">
          <StatusAlert type={status.type} message={status.message} onDismiss={() => setStatus(null)} />
        </div>
      )}

      {activeTab === "characters" && canManage && (
        <CharacterJobsPanel
          projects={projects}
          onCharacterCreated={load}
          onGnmAvailable={setGnmAvailable}
          version={jobsVersion}
        />
      )}

      {activeTab === "characters" && (
        <CharactersPanel
          canManage={canManage}
          characters={characters}
          loading={loading}
          uploading={uploading}
          uploadId={uploadCharId}
          uploadLabel={uploadLabel}
          videoFile={uploadVideoFile}
          dataFile={uploadDataFile}
          projects={projects}
          selectedProjectId={uploadCharProjectId}
          onProjectIdChange={setUploadCharProjectId}
          onUploadIdChange={setUploadCharId}
          onUploadLabelChange={setUploadLabel}
          onVideoChange={setUploadVideoFile}
          onDataChange={setUploadDataFile}
          onUpload={handleUpload}
          onTry={handleTry}
          onRename={(character) => setRenameTarget({ kind: "character", character })}
          onDelete={handleDelete}
          onMouthEngineChange={handleMouthEngineChange}
          onMakeGnm={gnmAvailable ? handleMakeGnm : undefined}
        />
      )}

      {activeTab === "backgrounds" && (
        <BackgroundsPanel
          canManage={canManage}
          backgrounds={backgrounds}
          loading={backgroundsLoading}
          uploading={backgroundUploading}
          uploadId={uploadBackgroundId}
          uploadLabel={uploadBackgroundLabel}
          imageFile={uploadImageFile}
          projects={projects}
          selectedProjectId={uploadBgProjectId}
          onProjectIdChange={setUploadBgProjectId}
          onUploadIdChange={setUploadBackgroundId}
          onUploadLabelChange={setUploadBackgroundLabel}
          onImageChange={setUploadImageFile}
          onUpload={handleBackgroundUpload}
          onUse={handleUseBackground}
          onRename={(background) => setRenameTarget({ kind: "background", background })}
          onDelete={handleBackgroundDelete}
        />
      )}

      <PromptModal
        open={renameTarget !== null}
        title="修改顯示名稱"
        fields={[
          {
            key: "label",
            label: "顯示名稱",
            initialValue: renameTargetLabel(renameTarget),
            required: true,
          },
        ]}
        submitLabel="儲存"
        onSubmit={handleRenameSubmit}
        onCancel={() => setRenameTarget(null)}
      />
      </div>
    </div>
  );
}
