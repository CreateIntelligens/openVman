import PageTabsShell from "../components/app/PageTabsShell";
import { useAdminSubView } from "../hooks/useAdminSubView";

type LoadTestView = "battle" | "history";

const TABS: { id: LoadTestView; label: string }[] = [
  { id: "battle", label: "會戰" },
  { id: "history", label: "歷史" },
];

const VIEW_IDS = TABS.map((item) => item.id);

/** 同事掃 QR 進來的網址；經公開網域的 /openvman 子路徑開後台時，進場網址也帶同一個前綴。 */
export function loadtestEntryUrl(location: Pick<Location, "origin" | "pathname"> = window.location): string {
  const prefix = location.pathname.startsWith("/openvman/") ? "/openvman" : "";
  return `${location.origin}${prefix}/loadtest`;
}

// 路由骨架：功能（會戰開關、QR、灌量、歷史）見 docs/plans/loadtest-battle.md，之後補上。
export default function LoadTest() {
  const [view, setView] = useAdminSubView<LoadTestView>("LoadTest", "battle", VIEW_IDS);

  return (
    <PageTabsShell idPrefix="loadtest" title="壓測" tabs={TABS} active={view} onSelect={setView}>
      {view === "battle" ? (
        <section className="space-y-2 p-6 text-sm">
          <p>會戰開關、測試專案、進場 QR 與加入人數會放在這裡（尚未實作）。</p>
          <p>
            進場網址：<code>{loadtestEntryUrl()}</code>
          </p>
        </section>
      ) : (
        <section className="p-6 text-sm">
          <p>歷次會戰與灌量結果會列在這裡（尚未實作）。</p>
        </section>
      )}
    </PageTabsShell>
  );
}
