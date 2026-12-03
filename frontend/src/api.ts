import type {
  AccountAction,
  AccountOptions,
  BatchResult,
  CutSpan,
  Job,
  Mask,
  MasksPayload,
  Settings,
} from "./types";

async function readError(response: Response): Promise<string> {
  try {
    const data = (await response.json()) as { detail?: unknown };
    if (typeof data.detail === "string") return data.detail;
    if (Array.isArray(data.detail)) {
      return data.detail
        .map((item) => (item && typeof item === "object" && "msg" in item ? String(item.msg) : ""))
        .filter(Boolean)
        .join("；");
    }
  } catch {
    return `请求失败（${response.status}）`;
  }
  return `请求失败（${response.status}）`;
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init);
  if (!response.ok) throw new Error(await readError(response));
  return (await response.json()) as T;
}

export function getSettings(): Promise<Settings> {
  return request<Settings>("/api/settings");
}

export function getHealth(): Promise<{ ok: boolean; mcp?: boolean; desktop?: boolean }> {
  return request<{ ok: boolean; mcp?: boolean; desktop?: boolean }>("/api/health");
}

/** 管理控制台在另一个本机端口，地址由后端给。 */
export function getConsoleInfo(): Promise<{ enabled: boolean; url: string }> {
  return request<{ enabled: boolean; url: string }>("/api/console");
}

export interface CompanyRuleDocument {
  tenant_id: number | null;
  categories: string[];
  phrases: { id?: string; text: string; category: string; source: string }[];
  ignore_phrases: Array<string | { id?: string; text: string }>;
  note: string;
  version: number;
  updated_at: string | null;
}

export interface CompanyRuleSubmission {
  id: number;
  op: string;
  op_label: string;
  target: string;
  summary: string;
  status: string;
  status_label: string;
  review_comment: string;
  created_at: string;
}

export interface CompanyRuleChange {
  op: string;
  target: string;
  item_id: string;
  before: Record<string, string> | null;
  after: Record<string, string> | null;
}

export function fetchCompanyRules(): Promise<CompanyRuleDocument> {
  return request<CompanyRuleDocument>("/api/company-rules");
}

export function submitCompanyRules(changes: CompanyRuleChange[]): Promise<{ submitted: number; items: CompanyRuleSubmission[] }> {
  return request<{ submitted: number; items: CompanyRuleSubmission[] }>("/api/company-rules/submissions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ changes }),
  });
}

export function fetchMyRuleSubmissions(): Promise<CompanyRuleSubmission[]> {
  return request<CompanyRuleSubmission[]>("/api/company-rules/submissions");
}

export function saveSettings(body: Record<string, unknown>): Promise<Settings> {
  return request<Settings>("/api/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function accountOptions(): Promise<AccountOptions> {
  return request<AccountOptions>("/api/account/options");
}

function accountPost(path: string, body?: Record<string, unknown>): Promise<AccountAction> {
  return request<AccountAction>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
}

export function accountSendCode(email: string): Promise<AccountAction> {
  return accountPost("/api/account/send-code", { email });
}

export function accountRegister(email: string, password: string, verifyCode: string): Promise<AccountAction> {
  return accountPost("/api/account/register", { email, password, verify_code: verifyCode });
}

export function accountLogin(email: string, password: string): Promise<AccountAction> {
  return accountPost("/api/account/login", { email, password });
}

export function accountLogin2fa(totpCode: string): Promise<AccountAction> {
  return accountPost("/api/account/login/2fa", { totp_code: totpCode });
}

export function accountLogout(): Promise<AccountAction> {
  return accountPost("/api/account/logout");
}

export function accountRefresh(): Promise<AccountAction> {
  return accountPost("/api/account/refresh");
}

export function createJob(form: FormData): Promise<Job> {
  return request<Job>("/api/jobs", { method: "POST", body: form });
}

export function createJobs(form: FormData): Promise<BatchResult> {
  return request<BatchResult>("/api/jobs/batch", { method: "POST", body: form });
}

export function takeDroppedPaths(): Promise<{ paths: { path: string; kind: "file" | "dir" }[] }> {
  return request<{ paths: { path: string; kind: "file" | "dir" }[] }>("/api/system/dropped-paths", { method: "POST" });
}

export function chooseImportPaths(): Promise<{ files: { path: string; label: string }[]; error: string }> {
  return request<{ files: { path: string; label: string }[]; error: string }>("/api/system/choose-import", {
    method: "POST",
  });
}

export function importVideos(paths: string[], fps: number, concurrency: number): Promise<BatchResult> {
  return request<BatchResult>("/api/jobs/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paths, fps, concurrency }),
  });
}

export function listJobs(): Promise<Job[]> {
  return request<Job[]>("/api/jobs");
}

export function getQueue(): Promise<{ paused: boolean }> {
  return request<{ paused: boolean }>("/api/queue");
}

export function pauseQueue(): Promise<{ paused: boolean }> {
  return request<{ paused: boolean }>("/api/queue/pause", { method: "POST" });
}

export function resumeQueue(): Promise<{ paused: boolean }> {
  return request<{ paused: boolean }>("/api/queue/resume", { method: "POST" });
}

export function clearQueue(): Promise<{ ok: boolean; deleted: number }> {
  return request<{ ok: boolean; deleted: number }>("/api/queue", { method: "DELETE" });
}

export function deleteAllJobs(): Promise<{ ok: boolean; deleted: number }> {
  return request<{ ok: boolean; deleted: number }>("/api/jobs", { method: "DELETE" });
}

export function getJob(id: string): Promise<Job> {
  return request<Job>(`/api/jobs/${id}`);
}

export function cancelJob(id: string): Promise<Job> {
  return request<Job>(`/api/jobs/${id}/cancel`, { method: "POST" });
}

export function retryFailedFrames(id: string): Promise<Job> {
  return request<Job>(`/api/jobs/${id}/retry-frames`, { method: "POST" });
}

export function retrySpeech(id: string, part: "transcribe" | "judge"): Promise<Job> {
  return request<Job>(`/api/jobs/${id}/retry-speech`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ part }),
  });
}

export function deleteJob(id: string): Promise<void> {
  return request<void>(`/api/jobs/${id}`, { method: "DELETE" });
}

interface EditPlanProgress {
  status: "running" | "done" | "failed";
  message: string;
}

export async function planEdit(
  id: string,
  paddingSec: number,
  onProgress: (text: string) => void,
): Promise<Job> {
  const url = `/api/jobs/${id}/edit/plan/background`;
  let progress = await request<EditPlanProgress>(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ padding_sec: paddingSec }),
  });
  while (progress.status === "running") {
    onProgress(progress.message);
    await new Promise((resolve) => window.setTimeout(resolve, 500));
    progress = await request<EditPlanProgress>(url, { cache: "no-store" });
  }
  if (progress.status === "failed") throw new Error(progress.message);
  return getJob(id);
}

export function saveCuts(id: string, cuts: CutSpan[]): Promise<Job> {
  return request<Job>(`/api/jobs/${id}/cuts`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ cuts }),
  });
}

export function getMasks(id: string): Promise<MasksPayload> {
  return request<MasksPayload>(`/api/jobs/${id}/masks`);
}

export function saveMasks(id: string, masks: Mask[]): Promise<MasksPayload> {
  return request<MasksPayload>(`/api/jobs/${id}/masks`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ masks }),
  });
}

export function uploadSticker(file: File): Promise<{ id: string }> {
  const body = new FormData();
  body.append("file", file);
  return request<{ id: string }>("/api/stickers", { method: "POST", body });
}

export function listStickers(): Promise<{ id: string }[]> {
  return request<{ id: string }[]>("/api/stickers");
}

export function stickerUrl(id: string): string {
  return `/api/stickers/${id}`;
}

export function renderEdit(id: string, allowUncovered = false): Promise<Job> {
  return request<Job>(`/api/jobs/${id}/cut/render`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ allow_uncovered: allowUncovered }),
  });
}

export function saveRenderedVideo(id: string): Promise<{ ok: boolean; cancelled: boolean; filename: string; message: string }> {
  return request(`/api/jobs/${id}/output/save`, { method: "POST" });
}

export function openDir(target: "exports" | "data"): Promise<{ path: string }> {
  return request<{ path: string }>("/api/system/open-dir", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target }),
  });
}

export function revealJob(id: string): Promise<{ path: string }> {
  return request<{ path: string }>(`/api/jobs/${id}/reveal`, { method: "POST" });
}

export async function downloadExport(id: string, fmt: "json" | "xlsx"): Promise<void> {
  const response = await fetch(`/api/jobs/${id}/export?fmt=${fmt}`);
  if (!response.ok) throw new Error(await readError(response));
  await saveDownload(response, `合规结果.${fmt}`);
}

export async function downloadBatchExport(ids: string[]): Promise<void> {
  const response = await fetch("/api/jobs/export", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids }),
  });
  if (!response.ok) throw new Error(await readError(response));
  await saveDownload(response, "批量合规结果.xlsx");
}

async function saveDownload(response: Response, fallback: string): Promise<void> {
  const blob = await response.blob();
  const disposition = response.headers.get("Content-Disposition") || "";
  const matched = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  const filename = matched ? decodeURIComponent(matched[1]) : fallback;
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}
