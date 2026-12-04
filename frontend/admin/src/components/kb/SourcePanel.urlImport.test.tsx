import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import SourcePanel from "./SourcePanel";

describe("SourcePanel while URL import is paused", () => {
  it("does not show the paste-a-URL importer", () => {
    render(
      <SourcePanel
        onPickFiles={vi.fn()}
        maxUploadLabel="100 MB"
        targetDir="knowledge"
        targetOptions={[{ value: "knowledge", label: "文件（最上層）" }]}
        onTargetDirChange={vi.fn()}
        skipNormalize
        onSkipNormalizeChange={vi.fn()}
        crawlUrlValue=""
        setCrawlUrlValue={vi.fn()}
        crawling={false}
        onCrawl={vi.fn()}
        onOpenComposer={vi.fn()}
      />,
    );
    expect(screen.queryByText("貼網址，把網頁內容加入知識庫")).toBeNull();
    expect(screen.getByRole("button", { name: "自己輸入一篇文件" })).toBeTruthy();
  });
});
