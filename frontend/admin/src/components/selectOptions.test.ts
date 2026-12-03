import { describe, expect, it } from "vitest";

import { fixedOption } from "./selectOptions";

const alpha = { value: "alpha", label: "Alpha" };
const beta = { value: "beta", label: "Beta" };

describe("fixedOption", () => {
  it("returns the only option when it matches the current value", () => {
    expect(fixedOption([alpha], "alpha")).toBe(alpha);
  });

  it("returns null for multiple options", () => {
    expect(fixedOption([alpha, beta], "alpha")).toBeNull();
  });

  it("returns null for an empty list", () => {
    expect(fixedOption([], "alpha")).toBeNull();
  });

  it.each(["gone", ""])("returns null for an unmatched value (%j)", (value) => {
    expect(fixedOption([alpha], value)).toBeNull();
  });
});
