import { describe, expect, it } from "vitest";
import type { RunEvent } from "../format";
import { mergeEvents, parseEvent, settledBy } from "./events";

function event(seq: number, type = "step_started", data: Record<string, unknown> = {}): RunEvent {
  return { seq, type, data, at: "2026-12-13T10:00:00Z" };
}

describe("run events", () => {
  it("parses a server frame", () => {
    const parsed = parseEvent("finding_verified", '{"run_id":"r","seq":7,"data":{"seq":2,"status":"confirmed"},"at":"t"}');

    expect(parsed).toEqual({ seq: 7, type: "finding_verified", data: { seq: 2, status: "confirmed" }, at: "t" });
  });

  it.each(["not json", '{"seq":"7"}', '{"seq":0}', '{"seq":1.5}', "null"])("ignores a bad frame %s", (raw) => {
    expect(parseEvent("step_started", raw)).toBeNull();
  });

  it("keeps events ordered and unique when a reconnect replays them", () => {
    let events: RunEvent[] = [];
    for (const seq of [1, 2, 3, 2, 3, 4, 1, 5]) {
      events = mergeEvents(events, event(seq));
    }

    expect(events.map((item) => item.seq)).toEqual([1, 2, 3, 4, 5]);
  });

  it("knows which status ends the stream", () => {
    expect(settledBy(event(1, "status_changed", { status: "done" }))).toBe(true);
    expect(settledBy(event(1, "status_changed", { status: "awaiting_approval" }))).toBe(true);
    expect(settledBy(event(1, "status_changed", { status: "running" }))).toBe(false);
    expect(settledBy(event(1, "status_changed", { status: "publishing" }))).toBe(false);
    expect(settledBy(event(1, "step_finished", { status: "done" }))).toBe(false);
  });
});
