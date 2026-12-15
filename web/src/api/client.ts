import type { components } from "./schema";

export type Schemas = components["schemas"];
export type Me = Schemas["MeOut"];
export type Quota = Schemas["QuotaOut"];
export type Run = Schemas["RunOut"];
export type RunPage = Schemas["RunPage"];
export type RunStatus = Schemas["RunStatus"];
export type Report = Schemas["RunReport"];
export type ReportBug = Schemas["ReportBug"];
export type FindingDetail = Schemas["FindingDetail"];
export type Publication = Schemas["PublicationOut"];

export type ApiError = Error & {
  status: number;
  code: string;
  details: Record<string, unknown>;
};

export const API_BASE = "/api";
export const CSRF_HEADER = "X-CSRF-Token";

let csrfToken: string | null = null;

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

export function isApiError(value: unknown): value is ApiError {
  return value instanceof Error && typeof (value as ApiError).code === "string";
}

function apiError(status: number, code: string, message: string, details: Record<string, unknown>): ApiError {
  return Object.assign(new Error(message), { status, code, details });
}

async function readError(response: Response): Promise<ApiError> {
  try {
    const body = (await response.json()) as { error?: { code?: unknown; message?: unknown; details?: unknown } };
    const error = body.error ?? {};
    return apiError(
      response.status,
      typeof error.code === "string" ? error.code : "http_error",
      typeof error.message === "string" ? error.message : `Request failed (${response.status})`,
      typeof error.details === "object" && error.details !== null ? (error.details as Record<string, unknown>) : {},
    );
  } catch {
    return apiError(response.status, "http_error", `Request failed (${response.status})`, {});
  }
}

export async function request<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && csrfToken !== null) {
    headers[CSRF_HEADER] = csrfToken;
  }
  const response = await fetch(`${API_BASE}${path}`, {
    method,
    headers,
    credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    throw await readError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export const api = {
  me: () => request<Me>("GET", "/auth/me"),
  logout: () => request<void>("POST", "/auth/logout"),
  quota: () => request<Quota>("GET", "/runs/quota"),
  listRuns: (cursor?: string) =>
    request<RunPage>("GET", cursor ? `/runs?cursor=${encodeURIComponent(cursor)}` : "/runs"),
  createRun: (repoUrl: string, ref?: string) =>
    request<Run>("POST", "/runs", ref ? { repo_url: repoUrl, ref } : { repo_url: repoUrl }),
  getRun: (runId: string) => request<Run>("GET", `/runs/${encodeURIComponent(runId)}`),
  report: (runId: string) => request<Report>("GET", `/runs/${encodeURIComponent(runId)}/report`),
  finding: (runId: string, seq: number) =>
    request<FindingDetail>("GET", `/runs/${encodeURIComponent(runId)}/findings/${seq}`),
  publication: (runId: string) => request<Publication>("GET", `/runs/${encodeURIComponent(runId)}/publication`),
  approve: (runId: string) => request<Publication>("POST", `/runs/${encodeURIComponent(runId)}/approve`),
  reject: (runId: string, reason?: string) =>
    request<Run>("POST", `/runs/${encodeURIComponent(runId)}/reject`, reason ? { reason } : undefined),
};

export const LOGIN_URL = `${API_BASE}/auth/login`;
