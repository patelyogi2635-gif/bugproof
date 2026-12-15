import { describe, expect, it } from "vitest";
import { describeEvent, isGitHubUrl } from "./format";

describe("format", () => {
  it.each([
    ["https://github.com/o/n/pull/3", true],
    ["http://github.com/o/n", false],
    ["https://github.com.evil.example/x", false],
    ["https://user:pw@github.com/x", false],
    ["javascript:alert(1)", false],
    ["", false],
    [null, false],
  ])("only trusts https github.com links: %s", (value, expected) => {
    expect(isGitHubUrl(value)).toBe(expected);
  });

  it("describes events in plain words", () => {
    const at = "2026-12-13T10:00:00Z";
    expect(describeEvent({ seq: 1, type: "step_started", data: { step: "baseline" }, at })).toBe(
      "Run the existing tests in the sandbox…",
    );
    expect(describeEvent({ seq: 2, type: "published", data: { pr_number: 7 }, at })).toBe(
      "Draft pull request #7 opened",
    );
    expect(describeEvent({ seq: 3, type: "step_started", data: { step: { nested: "<b>" } }, at })).toBe("…");
  });
});
