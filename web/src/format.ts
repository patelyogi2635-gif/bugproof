import type { RunStatus } from "./api/client";

export type RunEvent = {
  seq: number;
  type: string;
  data: Record<string, unknown>;
  at: string;
};

export const SETTLED: ReadonlySet<RunStatus> = new Set<RunStatus>([
  "done",
  "failed",
  "awaiting_approval",
  "published",
  "publish_failed",
  "rejected",
]);

export const REPORT_READY: ReadonlySet<RunStatus> = new Set<RunStatus>([
  "done",
  "awaiting_approval",
  "publishing",
  "published",
  "publish_failed",
  "rejected",
]);

export const APPROVABLE: ReadonlySet<RunStatus> = new Set<RunStatus>(["awaiting_approval", "publish_failed"]);

export const LOGIN_ERRORS: Record<string, string> = {
  login_failed: "The login did not finish. Please try again.",
  login_not_allowed: "This GitHub account is not on this server's allowlist.",
  auth_not_configured: "Login is not configured on this server yet.",
  upstream_failed: "GitHub did not answer. Please try again in a minute.",
  db_unavailable: "The server is not ready. Please try again in a minute.",
};

const STEP_LABELS: Record<string, string> = {
  clone: "Clone the pinned commit",
  map: "Build the repo map",
  baseline: "Run the existing tests in the sandbox",
  scan: "Static scan (ruff, bandit)",
  hunt: "Agent: look for bugs",
  triage: "Agent: rank hypotheses",
  verify: "Agent: prove bugs with failing tests",
  fix: "Agent: patch confirmed bugs",
  report: "Agent: write the report",
};

export function shortSha(sha: string): string {
  return sha.slice(0, 12);
}

function text(value: unknown): string {
  return typeof value === "string" || typeof value === "number" || typeof value === "boolean" ? String(value) : "";
}

export function describeEvent(event: RunEvent): string {
  const data = event.data;
  const step = STEP_LABELS[text(data.step)] ?? text(data.step);
  switch (event.type) {
    case "run_created":
      return `Run queued at commit ${shortSha(text(data.commit_sha))}`;
    case "status_changed":
      return `Status: ${text(data.status).replaceAll("_", " ")}`;
    case "step_started":
      return `${step}…`;
    case "step_finished":
      return `${step}: done`;
    case "map_ready":
      return data.cached ? "Repo map ready (cached)" : "Repo map ready";
    case "baseline_ready":
      return `Baseline: ${text(data.passed)} passed, ${text(data.failed)} failed of ${text(data.total)}`;
    case "scan_ready":
      return `Static scan: ${text(data.total)} leads`;
    case "hypotheses_ready":
      return `${text(data.hypotheses)} hypotheses, ${text(data.selected)} selected for proof`;
    case "finding_verified":
      return `Finding #${text(data.seq)}: ${text(data.status)}`;
    case "finding_fixed":
      return `Fix for #${text(data.seq)}: ${text(data.status)}`;
    case "agent_finished":
      return `Agent finished: ${text(data.confirmed)} confirmed, ${text(data.fixed)} fixed`;
    case "retry_scheduled":
      return `Retry scheduled (${text(data.error_code)})`;
    case "lease_expired":
      return "Worker lost, the run will be retried";
    case "publish_started":
      return "Publishing the draft pull request…";
    case "published":
      return `Draft pull request #${text(data.pr_number)} opened`;
    case "publish_failed":
      return `Publishing failed (${text(data.error_code)})`;
    default:
      return event.type.replaceAll("_", " ");
  }
}

export function isGitHubUrl(value: string | null | undefined): value is string {
  if (!value) {
    return false;
  }
  try {
    const url = new URL(value);
    return url.protocol === "https:" && url.hostname === "github.com" && url.username === "" && url.password === "";
  } catch {
    return false;
  }
}

export function formatTime(value: string | null | undefined): string {
  if (!value) {
    return "";
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}
