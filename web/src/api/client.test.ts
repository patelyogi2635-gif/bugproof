import { afterEach, describe, expect, it, vi } from "vitest";
import { api, CSRF_HEADER, isApiError, setCsrfToken } from "./client";

function reply(status: number, body: unknown): Response {
  return new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => setCsrfToken(null));

describe("api client", () => {
  it("sends the CSRF token on POST only, same-origin, under /api", async () => {
    const fetchMock = vi.fn(async () => reply(200, { id: "r" }));
    vi.stubGlobal("fetch", fetchMock);
    setCsrfToken("csrf-123");

    await api.getRun("r");
    await api.createRun("https://github.com/o/n");

    const [getUrl, getInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const [postUrl, postInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(getUrl).toBe("/api/runs/r");
    expect((getInit.headers as Record<string, string>)[CSRF_HEADER]).toBeUndefined();
    expect(postUrl).toBe("/api/runs");
    expect((postInit.headers as Record<string, string>)[CSRF_HEADER]).toBe("csrf-123");
    expect(postInit.credentials).toBe("same-origin");
    expect(JSON.parse(postInit.body as string)).toEqual({ repo_url: "https://github.com/o/n" });
  });

  it("turns the API error shape into an ApiError", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        reply(429, { error: { code: "quota_exceeded", message: "Try tomorrow", request_id: "x", details: { limit: 3 } } }),
      ),
    );

    const error = await api.createRun("https://github.com/o/n").catch((caught: unknown) => caught);

    expect(isApiError(error)).toBe(true);
    expect(error).toMatchObject({ status: 429, code: "quota_exceeded", message: "Try tomorrow", details: { limit: 3 } });
  });

  it("survives an error body that is not JSON", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => reply(502, "<html>bad gateway</html>")));

    const error = await api.me().catch((caught: unknown) => caught);

    expect(error).toMatchObject({ status: 502, code: "http_error" });
  });

  it("encodes path parts", async () => {
    const fetchMock = vi.fn(async () => reply(200, {}));
    vi.stubGlobal("fetch", fetchMock);

    await api.getRun("../auth/me");

    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe("/api/runs/..%2Fauth%2Fme");
  });
});
