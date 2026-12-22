import {
  downloadAsset,
  forgetAssetGroup,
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
    // 分開存：不帶金鑰的那次被拒會清掉自己的存檔，不能連帶清掉這一份。
    const keyed = { ...group, key: `${group.key}#key`, fileNamespace: "key:", embedKey };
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

export interface EngineAssets {
  base: string;
  payload: Uint8Array;
  video: Blob;
  fromCache: boolean;
  saveToCache: () => Promise<void>;
}

async function usesExperimentalEngine(
  origin: string, characterId: string, embedKey?: string,
): Promise<boolean> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 2_000);
  try {
    const response = await fetch(`${origin}/api/v1/public/avatar/mouth-engines`, {
      signal: controller.signal,
      credentials: "omit",
      redirect: "error",
      headers: embedKey ? { "X-Embed-Key": embedKey } : {},
    });
    if (!response.ok) return false;
    const info = (await response.json())?.engines?.[characterId];
    return info?.mouth_engine === "experimental" && info.has_render_data === true;
  } catch {
    return false;
  } finally {
    window.clearTimeout(timer);
  }
}

export async function selectAvatarAssets(
  origin: string, assetsBaseUrl: string, characterId: string, useCache: boolean, embedKey?: string,
): Promise<AvatarAssets | EngineAssets> {
  if (await usesExperimentalEngine(origin, characterId, embedKey)) {
    const base = `${assetsBaseUrl}/${encodeURIComponent(characterId)}`;
    const data = `${base}/render_data.json.gz`;
    const video = `${base}/01.webm`;
    try {
      const group = await withRetry(() => loadAssetGroup({
        key: `character:${data}`,
        urls: [data, video],
        fileNamespace: "v2:",
        embedKey: assetKey(origin, assetsBaseUrl, embedKey),
      }, { useCache }));
      const source = pick(group.files, video);
      const payload = pick(group.files, data);
      return {
        base,
        payload: new Uint8Array(await payload.blob.arrayBuffer()),
        video: source.fromCache ? await inMemory(source.blob, "video/webm") : source.blob,
        fromCache: source.fromCache && payload.fromCache,
        saveToCache: group.save,
      };
    } catch {
      // The sidecar may have disappeared since the catalog was read.
    }
  }
  return loadAvatarAssets(origin, assetsBaseUrl, characterId, useCache, embedKey);
}
