import {
  downloadAsset,
  forgetAssetGroup,
  hasStoredGroup,
  isAssetDeniedError,
  isTransientAssetError,
  loadAssetGroup,
  type AssetGroup,
  type LoadedAsset,
  type LoadedGroup,
} from "./assetCache";

// 伺服器短暫連不上（重啟、換版）時先等一下再試；明確拒絕（401／403／404）不重試。
const RETRY_DELAYS_MS = [1_000, 3_000];

export interface AvatarAssets {
  characterData: Uint8Array;
  /** True when every file came from the browser's copy, i.e. nothing was downloaded. */
  fromCache: boolean;
  runtimeScript: Blob;
  runtimeScriptUrl: string;
  runtimeWasm: ArrayBuffer;
  runtimeWasmUrl: string;
  video: Blob;
  videoUrl: string;
  /**
   * Set only when the video came from the browser's copy (a fresh download needs
   * no retry): downloads the video again, and forgets the stored character files.
   */
  storedVideo?: {
    download: () => Promise<Blob>;
    forget: () => Promise<void>;
  };
  /** Keeps freshly downloaded files for the next visit; call once the avatar is showing. */
  saveToCache: () => Promise<void>;
}

/**
 * Safari on iOS will not play a video from a blob URL whose blob is backed by a
 * Cache Storage file (first visit works, every later visit fails). A copy held in
 * memory plays like a fresh download.
 */
async function inMemory(blob: Blob, fallbackType: string): Promise<Blob> {
  return new Blob([await blob.arrayBuffer()], { type: blob.type || fallbackType });
}

export function runtimeUrls(resourceBaseUrl: string): { script: string; wasm: string } {
  return {
    script: `${resourceBaseUrl}/static/sdk/runtime/OpenVmanAvatarRuntime.js`,
    wasm: `${resourceBaseUrl}/static/sdk/runtime/OpenVmanAvatarRuntime.wasm`,
  };
}

export function characterUrls(
  assetsBaseUrl: string,
  characterId: string,
): { data: string; video: string } {
  const base = `${assetsBaseUrl}/${encodeURIComponent(characterId)}`;
  return { data: `${base}/combined_data.json.gz`, video: `${base}/01.webm` };
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

async function withRetry<T>(load: () => Promise<T>): Promise<T> {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await load();
    } catch (error) {
      if (!isTransientAssetError(error) || attempt >= RETRY_DELAYS_MS.length) throw error;
      await delay(RETRY_DELAYS_MS[attempt]);
    }
  }
}

function pick(files: Map<string, LoadedAsset>, url: string): LoadedAsset {
  const asset = files.get(url);
  if (!asset) throw new Error(`Missing avatar asset ${url}.`);
  return asset;
}

/** The key for character files, or undefined: a host-provided asset proxy never gets it. */
function assetKey(origin: string, assetsBaseUrl: string, embedKey?: string): string | undefined {
  return assetsBaseUrl === `${origin}/static/characters` ? embedKey : undefined;
}

/** 分開存：不帶金鑰的那次被拒會清掉自己的存檔，不能連帶清掉這一份。 */
function keyedGroup(group: AssetGroup, embedKey: string): AssetGroup {
  return {
    ...group, key: `${group.key}#key`, fileNamespace: `${group.fileNamespace ?? ""}key:`, embedKey,
  };
}

/**
 * Loads the character's files, presenting the embed key only after the server
 * refused the plain request. 公開人物照舊不帶金鑰：帶了就會算進金鑰的次數，也會被金鑰的
 * 人物清單擋下，原本能用的嵌入頁不能因此壞掉。
 */
async function loadCharacterGroup(
  group: AssetGroup, useCache: boolean, embedKey?: string,
): Promise<{ group: AssetGroup; loaded: LoadedGroup }> {
  try {
    return { group, loaded: await withRetry(() => loadAssetGroup(group, { useCache })) };
  } catch (error) {
    if (!embedKey || !isAssetDeniedError(error)) throw error;
    const keyed = keyedGroup(group, embedKey);
    return { group: keyed, loaded: await withRetry(() => loadAssetGroup(keyed, { useCache })) };
  }
}

/**
 * Gets the runtime and the character before anything is created on the page,
 * so a network failure leaves nothing behind and init() can simply run again.
 */
export async function loadAvatarAssets(
  resourceBaseUrl: string,
  assetsBaseUrl: string,
  characterId: string,
  useCache: boolean,
  embedKey?: string,
): Promise<AvatarAssets> {
  const runtime = runtimeUrls(resourceBaseUrl);
  const character = characterUrls(assetsBaseUrl, characterId);
  const [runtimeGroup, { group: characterGroup, loaded: characterGroupFiles }] = await Promise.all([
    withRetry(() => loadAssetGroup(
      { key: `runtime:${resourceBaseUrl}`, urls: [runtime.script, runtime.wasm] },
      { useCache },
    )),
    loadCharacterGroup(
      { key: `character:${character.data}`, urls: [character.data, character.video] },
      useCache,
      assetKey(resourceBaseUrl, assetsBaseUrl, embedKey),
    ),
  ]);
  const runtimeFiles = runtimeGroup.files;
  const characterFiles = characterGroupFiles.files;
  const all = [...runtimeFiles.values(), ...characterFiles.values()];
  const video = pick(characterFiles, character.video);
  return {
    characterData: new Uint8Array(await pick(characterFiles, character.data).blob.arrayBuffer()),
    fromCache: all.every((asset) => asset.fromCache),
    runtimeScript: pick(runtimeFiles, runtime.script).blob,
    runtimeScriptUrl: runtime.script,
    runtimeWasm: await pick(runtimeFiles, runtime.wasm).blob.arrayBuffer(),
    runtimeWasmUrl: runtime.wasm,
    video: video.fromCache ? await inMemory(video.blob, "video/webm") : video.blob,
    videoUrl: character.video,
    saveToCache: async () => {
      await Promise.all([runtimeGroup.save(), characterGroupFiles.save()]);
    },
    ...(video.fromCache
      ? {
        storedVideo: {
          download: () => downloadAsset(character.video, characterGroup.embedKey),
          forget: () => forgetAssetGroup(characterGroup.key),
        },
      }
      : {}),
  };
}

/** What each new engine needs of a character. gnm draws one photo, so it has no video. */
const ENGINE_FILES = {
  v2: { data: "render_data.json.gz", video: "01.webm", ready: "has_render_data" },
  gnm: { data: "gnm_face.vman.gz", video: null, ready: "has_gnm_data" },
} as const;

export type NewEngine = keyof typeof ENGINE_FILES;

export interface EngineAssets {
  engine: NewEngine;
  base: string;
  payload: Uint8Array;
  video: Blob | null;
  fromCache: boolean;
  saveToCache: () => Promise<void>;
}

type EngineChoice = NewEngine | "original" | "unknown";

/** The names in the site's list that this SDK can run. */
export function knownEngines(names: string[]): NewEngine[] {
  return (Object.keys(ENGINE_FILES) as NewEngine[]).filter((name) => names.includes(name));
}

/** "unknown" means the server could not answer, as opposed to answering "original". */
async function engineChoice(
  origin: string, characterId: string, wanted: NewEngine[], embedKey?: string,
): Promise<EngineChoice> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 2_000);
  try {
    const response = await fetch(`${origin}/api/v1/public/avatar/mouth-engines`, {
      signal: controller.signal,
      credentials: "omit",
      redirect: "error",
      headers: embedKey ? { "X-Embed-Key": embedKey } : {},
    });
    if (!response.ok) return response.status >= 500 ? "unknown" : "original";
    const info = (await response.json())?.engines?.[characterId];
    return wanted.find(
      (engine) => info?.mouth_engine === engine && info[ENGINE_FILES[engine].ready] === true,
    ) ?? "original";
  } catch {
    return "unknown";
  } finally {
    window.clearTimeout(timer);
  }
}

/** The character for the engine an administrator chose, if the site wants that one; otherwise the original's files. */
export async function selectAvatarAssets(
  origin: string, assetsBaseUrl: string, characterId: string, wanted: NewEngine[],
  useCache: boolean, embedKey?: string,
): Promise<AvatarAssets | EngineAssets> {
  const base = `${assetsBaseUrl}/${encodeURIComponent(characterId)}`;
  const urls = (engine: NewEngine) => {
    const { data, video } = ENGINE_FILES[engine];
    return { data: `${base}/${data}`, video: video && `${base}/${video}` };
  };
  const groupOf = (engine: NewEngine): AssetGroup => {
    const { data, video } = urls(engine);
    return { key: `character:${data}`, urls: video ? [data, video] : [data], fileNamespace: `${engine}:` };
  };
  const key = assetKey(origin, assetsBaseUrl, embedKey);
  const stored = (engine: NewEngine) => (
    key ? [groupOf(engine), keyedGroup(groupOf(engine), key)] : [groupOf(engine)]
  );
  const load = async (): Promise<{ engine: NewEngine; loaded: LoadedGroup } | null> => {
    const choice = await engineChoice(origin, characterId, wanted, embedKey);
    if (choice === "original") return null;
    if (choice !== "unknown") {
      const { loaded } = await loadCharacterGroup(groupOf(choice), useCache, key);
      // 人物換過引擎：另一種的存檔不留，伺服器下次沒回答時才不會拿到舊的那種。
      for (const other of Object.keys(ENGINE_FILES) as NewEngine[]) {
        if (other !== choice) for (const group of stored(other)) void forgetAssetGroup(group.key);
      }
      return { engine: choice, loaded };
    }
    if (!useCache) return null;
    // 伺服器暫時沒回答：這個瀏覽器上次存的是新引擎的人物，就照樣用它，跟原版斷線時一樣還能顯示。
    for (const engine of wanted) {
      for (const candidate of stored(engine)) {
        if (await hasStoredGroup(candidate)) return { engine, loaded: await loadAssetGroup(candidate, { useCache }) };
      }
    }
    return null;
  };
  // The sidecar may have disappeared since the catalog was read.
  const found = await load().catch(() => null);
  if (!found) return loadAvatarAssets(origin, assetsBaseUrl, characterId, useCache, embedKey);
  const { engine, loaded } = found, { data, video } = urls(engine);
  const source = video ? pick(loaded.files, video) : null;
  const payload = pick(loaded.files, data);
  return {
    engine,
    base,
    payload: new Uint8Array(await payload.blob.arrayBuffer()),
    video: source && (source.fromCache ? await inMemory(source.blob, "video/webm") : source.blob),
    fromCache: payload.fromCache && (source?.fromCache ?? true),
    saveToCache: loaded.save,
  };
}
