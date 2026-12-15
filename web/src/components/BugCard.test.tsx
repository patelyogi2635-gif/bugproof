import { cleanup, render } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it } from "vitest";
import type { ReportBug } from "../api/client";
import { BugCard } from "./BugCard";

const XSS_IMG = '<img src=x onerror="alert(1)">';
const XSS_SCRIPT = "<script>alert(2)</script>";
const XSS_LINK = "[click me](javascript:alert(3))";

function hostileBug(): ReportBug {
  return {
    seq: 1,
    file: `pkg/${XSS_IMG}.py`,
    line: 3,
    function: XSS_SCRIPT,
    severity: "high",
    claim: `Claim ${XSS_IMG} ${XSS_SCRIPT}`,
    expected: `expected ${XSS_SCRIPT}`,
    predicted_actual: { kind: "returns", value: XSS_IMG },
    observed: `observed ${XSS_IMG}`,
    evidence: [
      {
        kind: "docstring",
        file: "pkg/a.py",
        line: 2,
        rule: null,
        explanation: `because ${XSS_LINK} ${XSS_IMG}`,
        cited_text: `"""${XSS_SCRIPT}"""`,
      },
    ],
    repro_test: `def test_x():\n    assert f() == "${XSS_SCRIPT}"`,
    failure_output: `AssertionError: ${XSS_IMG}`,
    verify_attempts: 1,
    fix: {
      status: "fixed",
      reason: null,
      attempts: 1,
      diff: `--- a/pkg/a.py\n+++ b/pkg/a.py\n@@ -1 +1 @@\n-${XSS_SCRIPT}\n+${XSS_IMG}`,
      rationale: `Use the docs. ${XSS_IMG} ${XSS_SCRIPT} ${XSS_LINK} <a href="javascript:alert(4)">raw</a> ![pixel](https://evil.example/p.png)`,
      suite: null,
      warnings: [`special case ${XSS_SCRIPT}`],
      output: null,
    },
  } as ReportBug;
}

afterEach(cleanup);

describe("BugCard with repository-controlled text", () => {
  it("renders every payload as text and creates no active element", () => {
    const { container } = render(
      <MemoryRouter>
        <BugCard bug={hostileBug()} runId="run-1" />
      </MemoryRouter>,
    );

    expect(container.querySelectorAll("script, img, iframe, object, embed, svg, style")).toHaveLength(0);
    for (const element of container.querySelectorAll("*")) {
      for (const attribute of element.getAttributeNames()) {
        expect(attribute.startsWith("on")).toBe(false);
      }
    }
    for (const link of container.querySelectorAll("a")) {
      const href = link.getAttribute("href") ?? "";
      expect(href.startsWith("/") || href.startsWith("https:")).toBe(true);
    }
    expect(container.textContent).toContain(`Claim ${XSS_IMG} ${XSS_SCRIPT}`);
    expect(container.textContent).toContain(`+${XSS_IMG}`);
    expect(container.textContent).toContain(`special case ${XSS_SCRIPT}`);
  });

  it("colors diff lines without interpreting them", () => {
    const { container } = render(
      <MemoryRouter>
        <BugCard bug={hostileBug()} runId="run-1" />
      </MemoryRouter>,
    );

    expect(container.querySelector(".diff-add")?.textContent).toBe(`+${XSS_IMG}\n`);
    expect(container.querySelector(".diff-del")?.textContent).toBe(`-${XSS_SCRIPT}\n`);
  });
});
