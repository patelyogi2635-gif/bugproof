import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SafeMarkdown, safeUrl } from "./SafeMarkdown";

afterEach(cleanup);

describe("SafeMarkdown", () => {
  it("keeps plain formatting", () => {
    const { container } = render(<SafeMarkdown text={"Use `int(x)` and **round**."} />);

    expect(container.querySelector("code")?.textContent).toBe("int(x)");
    expect(container.querySelector("strong")?.textContent).toBe("round");
  });

  it("drops raw HTML, scripts and images", () => {
    const { container } = render(
      <SafeMarkdown text={'<script>alert(1)</script><b onclick="x()">bold</b> ![x](https://evil.example/p.png)'} />,
    );

    expect(container.querySelectorAll("script, img, b")).toHaveLength(0);
    expect(container.innerHTML).not.toContain("onclick");
  });

  it("only links to https and never opens the page to the target", () => {
    const { container } = render(
      <SafeMarkdown text={"[bad](javascript:alert(1)) [data](data:text/html,hi) [good](https://docs.python.org/3/)"} />,
    );

    const links = [...container.querySelectorAll("a")];
    expect(links.map((link) => link.getAttribute("href"))).toEqual(["https://docs.python.org/3/"]);
    expect(links[0]?.getAttribute("rel")).toContain("noopener");
    expect(container.textContent).toContain("bad");
  });

  it("rejects non-https URLs", () => {
    for (const url of ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "http://x.example", "data:x", "/relative", ""]) {
      expect(safeUrl(url, "href", { type: "element", tagName: "a", properties: {}, children: [] })).toBe("");
    }
  });
});
