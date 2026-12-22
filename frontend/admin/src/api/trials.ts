import { apiUrl, fetchJson, jsonRequest, post } from "./common";

const TRIALS_PATH = "/trial-projects";

export type TrialState = "creating" | "default" | "processing" | "ready" | "failed" | "cleanup";

export interface Trial {
  trial_id: string;
  company: string | null;
  project_id: string | null;
  project_name: string | null;
  state: TrialState;
  expired: boolean;
  upload_filename: string | null;
  created_at: string;
  expires_at: string;
}

export interface TrialList {
  /** 部署有沒有把試用設定齊；沒設齊時開關沒有作用。 */
  configured: boolean;
  open: boolean;
  created_today: number;
  daily_limit: number;
  trials: Trial[];
}

export interface TrialDeleteResult {
  trial_id: string;
  result: "deleted" | "busy" | "failed" | "not_found";
}

/** 一次最多送幾筆，跟後端的上限一致。 */
export const TRIAL_DELETE_BATCH = 50;

export function fetchTrials() {
  return fetchJson<TrialList>(apiUrl(TRIALS_PATH));
}

export function setTrialsOpen(open: boolean) {
  return jsonRequest<{ open: boolean }>("PUT", `${TRIALS_PATH}/settings`, { open });
}

export async function deleteTrials(trialIds: string[]): Promise<TrialDeleteResult[]> {
  const results: TrialDeleteResult[] = [];
  for (let start = 0; start < trialIds.length; start += TRIAL_DELETE_BATCH) {
    const batch = await post<{ results: TrialDeleteResult[] }>(`${TRIALS_PATH}/delete`, {
      trial_ids: trialIds.slice(start, start + TRIAL_DELETE_BATCH),
    });
    results.push(...batch.results);
  }
  return results;
}
