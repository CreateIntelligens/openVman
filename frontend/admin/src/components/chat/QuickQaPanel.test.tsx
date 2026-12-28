import { fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import { describe, expect, it, vi } from "vitest";

import QuickQaPanel, { placePanel } from "./QuickQaPanel";

const fetchTree = vi.hoisted(() => vi.fn().mockResolvedValue([]));

vi.mock("../../hooks/useQaNodes", () => ({
  useQaNodes: () => ({
    nodesTree: [
      {
        node_id: "gout",
        label: "痛風",
        parent_ids: [],
        child_ids: [],
        order: 1,
        hidden: false,
        qa_entries: [
          {
            question: "如何預防痛風？",
            source_path: "knowledge/痛風.csv",
            hidden: false,
            image_id: null,
          },
        ],
        children: [],
      },
    ],
    loading: false,
    error: null,
    fetchTree,
  }),
}));

describe("QuickQaPanel", () => {
  it("displays the original question and sends it with its topic", () => {
    const onClose = vi.fn();
    const onSelectQuestion = vi.fn();
    render(
      <QuickQaPanel
        open
        onClose={onClose}
        onSelectQuestion={onSelectQuestion}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /痛風/ }));

    const questionButton = screen.getByRole("button", { name: /如何預防/ });
    expect(questionButton.textContent).toContain("如何預防痛風");

    fireEvent.click(questionButton);

    expect(onSelectQuestion).toHaveBeenCalledWith("痛風 如何預防痛風？");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("collapses on the × button, Escape and a click outside, but not on a click inside", () => {
    const onClose = vi.fn();
    const toggle = document.createElement("button");
    document.body.appendChild(toggle);
    const toggleRef = createRef<HTMLElement>();
    (toggleRef as { current: HTMLElement | null }).current = toggle;
    render(<QuickQaPanel open onClose={onClose} onSelectQuestion={vi.fn()} toggleRef={toggleRef} />);

    fireEvent.pointerDown(screen.getByRole("button", { name: /痛風/ }));
    fireEvent.pointerDown(toggle);
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.pointerDown(document.body);
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(2);
    expect(document.activeElement).toBe(toggle);

    fireEvent.click(screen.getByRole("button", { name: "收起快速問答" }));
    expect(onClose).toHaveBeenCalledTimes(3);
    toggle.remove();
  });

  it("renders nothing while closed", () => {
    render(<QuickQaPanel open={false} onClose={vi.fn()} onSelectQuestion={vi.fn()} />);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("caps its height to the space left above the composer", () => {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    anchor.getBoundingClientRect = () => ({ top: 216 } as DOMRect);
    render(<QuickQaPanel open onClose={vi.fn()} onSelectQuestion={vi.fn()} />, { container: anchor });

    expect(screen.getByRole("dialog").style.maxHeight).toBe("min(60vh, 28rem, 200px)");
    anchor.remove();
  });

  it("stays below the page's top bar (VH-479)", () => {
    const topBar = document.createElement("header");
    topBar.setAttribute("data-app-topbar", "");
    topBar.getBoundingClientRect = () => ({ bottom: 84 } as DOMRect);
    document.body.appendChild(topBar);
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    anchor.getBoundingClientRect = () => ({ top: 400 } as DOMRect);
    render(<QuickQaPanel open onClose={vi.fn()} onSelectQuestion={vi.fn()} />, { container: anchor });

    expect(screen.getByRole("dialog").style.maxHeight).toBe("min(60vh, 28rem, 300px)");
    anchor.remove();
    topBar.remove();
  });

  it("caps at the real space and moves below the top bar when even that is too short (VH-479)", () => {
    expect(placePanel({ top: 300, left: 0, width: 500 } as DOMRect, 84, 600)).toEqual({ kind: "above", maxHeight: 200 });
    expect(placePanel({ top: 200, left: 40, width: 500 } as DOMRect, 84, 560)).toEqual({
      kind: "overlay", top: 92, left: 40, width: 500, maxHeight: 460,
    });
  });
});
