import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import WebSearchAccessField from "./WebSearchAccessField";

describe("WebSearchAccessField", () => {
  it("is hidden while web search is paused", () => {
    render(<WebSearchAccessField checked onChange={vi.fn()} />);
    expect(screen.queryByText("可用網路搜尋")).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
  });
});
