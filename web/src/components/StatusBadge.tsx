import type { RunStatus } from "../api/client";

const TONE: Record<RunStatus, string> = {
  queued: "neutral",
  running: "busy",
  done: "good",
  failed: "bad",
  awaiting_approval: "warn",
  publishing: "busy",
  published: "good",
  publish_failed: "bad",
  rejected: "neutral",
};

export function StatusBadge({ status }: { status: RunStatus }) {
  return <span className={`badge badge-${TONE[status]}`}>{status.replaceAll("_", " ")}</span>;
}
