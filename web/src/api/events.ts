import { useEffect, useState } from "react";
import { SETTLED, type RunEvent } from "../format";
import { API_BASE, type RunStatus } from "./client";

export const EVENT_TYPES = [
  "run_created",
  "status_changed",
  "step_started",
  "step_finished",
  "retry_scheduled",
  "lease_expired",
  "map_ready",
  "baseline_ready",
  "scan_ready",
  "hypotheses_ready",
  "finding_verified",
  "finding_fixed",
  "agent_finished",
  "publish_started",
  "published",
  "publish_failed",
] as const;

export function parseEvent(type: string, raw: string): RunEvent | null {
  try {
    const payload = JSON.parse(raw) as { seq?: unknown; data?: unknown; at?: unknown };
    if (typeof payload.seq !== "number" || !Number.isInteger(payload.seq) || payload.seq < 1) {
      return null;
    }
    const data = typeof payload.data === "object" && payload.data !== null ? payload.data : {};
    return {
      seq: payload.seq,
      type,
      data: data as Record<string, unknown>,
      at: typeof payload.at === "string" ? payload.at : "",
    };
  } catch {
    return null;
  }
}

export function mergeEvents(current: RunEvent[], incoming: RunEvent): RunEvent[] {
  if (current.some((event) => event.seq === incoming.seq)) {
    return current;
  }
  return [...current, incoming].sort((left, right) => left.seq - right.seq);
}

export function settledBy(event: RunEvent): boolean {
  return event.type === "status_changed" && SETTLED.has(event.data.status as RunStatus);
}

type Stream = { runId: string; events: RunEvent[]; live: boolean; failed: string | null };

export function useRunEvents(runId: string, generation: number): Stream {
  const [stream, setStream] = useState<Stream>({ runId, events: [], live: false, failed: null });

  useEffect(() => {
    const source = new EventSource(`${API_BASE}/runs/${encodeURIComponent(runId)}/events`);
    const update = (change: (previous: Stream) => Stream) =>
      setStream((previous) =>
        change(previous.runId === runId ? previous : { runId, events: [], live: false, failed: null }),
      );
    const onEvent = (message: MessageEvent<string>) => {
      const event = parseEvent(message.type, message.data);
      if (event === null) {
        return;
      }
      update((previous) => ({ ...previous, events: mergeEvents(previous.events, event), failed: null }));
      if (settledBy(event)) {
        source.close();
        update((previous) => ({ ...previous, live: false }));
      }
    };
    source.onopen = () => update((previous) => ({ ...previous, live: true }));
    for (const type of EVENT_TYPES) {
      source.addEventListener(type, onEvent);
    }
    source.addEventListener("error", (event) => {
      if (event instanceof MessageEvent) {
        update((previous) => ({ ...previous, failed: "The server could not read progress; retrying." }));
      } else if (source.readyState === EventSource.CLOSED) {
        update((previous) => ({ ...previous, live: false, failed: "Live progress stopped. Reload to retry." }));
      }
    });
    return () => source.close();
  }, [runId, generation]);

  return stream.runId === runId ? stream : { runId, events: [], live: false, failed: null };
}
