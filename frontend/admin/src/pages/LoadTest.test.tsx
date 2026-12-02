import { describe, expect, it } from "vitest";

import { loadtestEntryUrl } from "./LoadTest";

describe("loadtestEntryUrl", () => {
  it("points at the official frontend on the same site", () => {
    expect(loadtestEntryUrl({ origin: "https://example.test", pathname: "/admin/loadtest" }))
      .toBe("https://example.test/loadtest");
  });

  it("keeps the /openvman prefix of the public site", () => {
    expect(loadtestEntryUrl({ origin: "https://example.test", pathname: "/openvman/admin/loadtest" }))
      .toBe("https://example.test/openvman/loadtest");
  });
});
