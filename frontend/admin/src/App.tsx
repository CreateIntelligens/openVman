import {
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";

import AppSidebar from "./components/app/AppSidebar";
import ErrorBoundary from "./components/app/ErrorBoundary";
import {
  AdminPortalDeniedState,
  AuthLoadingState,
  AuthUnavailableState,
  ForbiddenState,
  LoginScreen,
} from "./components/auth/AuthStates";
import MascotWidget from "./components/app/MascotWidget";
import OfflineBanner from "./components/app/OfflineBanner";
import TopBar, { MobileNavDrawer } from "./components/app/TopBar";
import {
  accessSectionOf,
  buildAdminPath,
  canAccessRoute,
  isTab,
  pageComponents,
  parseAdminRoute,
  normalizeAdminRoute,
  readChatDeepLink,
  recallSubView,
  rememberSubView,
  publicAdminPath,
  type AdminRoute,
  type Tab,
  type TabAccess,
} from "./components/app/navigation";
import { BackendHealthProvider } from "./context/BackendHealthContext";
import { MascotProvider } from "./context/MascotContext";
import {
  createChatTestRequest,
  NavigationProvider,
  type ChatTestOptions,
  type ChatTestRequest,
} from "./context/NavigationContext";
import {
  NavigationGuardProvider,
  useNavigationGuard,
} from "./context/NavigationGuardContext";
import { ProjectProvider, useProject } from "./context/ProjectContext";
import { ThemeProvider, useTheme } from "./context/ThemeContext";
import { FONT_SCALES, FontSizeProvider, useFontSize } from "./context/FontSizeContext";
import { AuthProvider, useAuth } from "./context/AuthContext";
import { useNavigationGroups } from "./hooks/useNavigationGroups";
import { canOpenAccountKeys, isVendorUser } from "./utils/accountPermissions";
import { readScoped, removeScoped, writeScoped } from "./utils/scopedStorage";

/** 寬螢幕預設展開側欄，要滑過才看得到字的話，第一次來的人不知道每顆圖示是什麼。 */
function initialSidebarPinned(): boolean {
  const saved = readScoped("brain-sidebar-pinned");
  if (saved !== null) return saved === "true";
  return typeof window.matchMedia === "function"
    && window.matchMedia("(min-width: 80rem)").matches;
}

function initialRoute(): AdminRoute {
  const route = parseAdminRoute(window.location.pathname, window.location.search);
  if (route) {
    return route;
  }

  const saved = readScoped("brain-active-tab");
  if (!isTab(saved)) {
    return { tab: "Chat" };
  }

  // 子視圖跟著分頁一起記。只記分頁的話，從沒帶路由的網址進來（登入後轉址就是）
  // 會還原分頁卻掉回該頁預設視圖。存的是「這個分頁上次停在哪」，換分頁就不適用。
  const savedSubView = readScoped("brain-active-sub-view");
  return normalizeAdminRoute({ tab: saved, subView: savedSubView || undefined });
}

function AppContent() {
  const { account, logout } = useAuth();
  const [route, setRoute] = useState<AdminRoute>(initialRoute);
  const [chatTest, setChatTest] = useState<{ projectId: string; request: ChatTestRequest }>();
  const { collapsedGroups, toggleGroup } = useNavigationGroups(route.tab);
  const [isPinned, setIsPinned] = useState(initialSidebarPinned);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const closeMobileNav = useCallback(() => setMobileNavOpen(false), []);
  const {
    projectId,
    setProjectId,
    projects,
    loadingProjects,
    projectError,
    refreshProjects,
  } = useProject();
  const { theme, toggleTheme } = useTheme();
  const { level: fontLevel, setLevel: setFontLevel } = useFontSize();
  const { hasUnsavedChanges, requestNavigation } = useNavigationGuard();
  const currentUrlRef = useRef(
    buildAdminPath(route.tab, projectId, route.subView),
  );
  const ActiveComponent = pageComponents[route.tab];
  const access: TabAccess = account?.role ?? "user";
  const vendor = Boolean(account && isVendorUser(account));
  const accessSection = route.tab === "Access"
    ? accessSectionOf(route.subView)
    : undefined;
  // 專案與權限頁（Embed 金鑰綁專案除外）要在沒有任何專案授權時也進得去。
  const canLoadPage = projects.some((project) => project.project_id === projectId)
    || (accessSection !== undefined && accessSection !== "embed-keys")
    || route.tab === "ModelProviders";

  const applyRoute = useCallback(
    (
      nextRoute: AdminRoute,
      nextProjectId: string,
      historyMode: "push" | "replace" | "none" = "push",
      nextChatTest?: ChatTestRequest,
    ) => {
      const path = buildAdminPath(
        nextRoute.tab,
        nextProjectId,
        nextRoute.subView,
      );
      setRoute(normalizeAdminRoute(nextRoute));
      setChatTest(nextChatTest ? { projectId: nextProjectId, request: nextChatTest } : undefined);
      if (nextProjectId !== projectId) {
        setProjectId(nextProjectId);
      }
      currentUrlRef.current = path;
      if (historyMode === "replace") {
        window.history.replaceState(null, "", path);
      } else if (historyMode === "push") {
        window.history.pushState(null, "", path);
      }
    },
    [projectId, setProjectId],
  );

  useEffect(() => {
    const canonicalPath = buildAdminPath(
      route.tab,
      projectId,
      route.subView,
      route.tab === "Chat" ? readChatDeepLink(window.location.search) ?? undefined : undefined,
    );
    // 記住落腳處。寫在這裡而不是 applyRoute，因為從網址直接進來的路由不會經過
    // applyRoute——寫在那邊的話，切到沒有子視圖的分頁時舊值會殘留下來。
    writeScoped("brain-active-tab", route.tab);
    if (route.subView) {
      writeScoped("brain-active-sub-view", route.subView);
    } else {
      removeScoped("brain-active-sub-view");
    }
    // 每個分頁各記一份：從側欄切回來時還原到上次停的子視圖。
    rememberSubView(route.tab, route.subView);
    currentUrlRef.current = canonicalPath;
    if (`${window.location.pathname}${window.location.search}` !== canonicalPath) {
      window.history.replaceState(null, "", canonicalPath);
    }
  }, [projectId, route]);

  useEffect(() => {
    const handlePopState = () => {
      const targetRoute = parseAdminRoute(
        window.location.pathname,
        window.location.search,
      );
      if (!targetRoute) {
        window.history.replaceState(null, "", currentUrlRef.current);
        return;
      }

      const targetProject =
        new URLSearchParams(window.location.search).get("project") || "default";
      const targetPath = buildAdminPath(
        targetRoute.tab,
        targetProject,
        targetRoute.subView,
      );
      if (!hasUnsavedChanges) {
        applyRoute(targetRoute, targetProject, "none");
        return;
      }

      window.history.pushState(null, "", currentUrlRef.current);
      requestNavigation(() => {
        window.history.pushState(null, "", targetPath);
        applyRoute(targetRoute, targetProject, "none");
      });
    };

    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [applyRoute, hasUnsavedChanges, requestNavigation]);

  const switchTab = useCallback(
    (tab: Tab, subView?: string) => {
      // 側欄只給分頁不給子視圖；有記憶就回到上次停的地方，不要每次都掉回預設頁。
      const remembered = normalizeAdminRoute({ tab, subView: recallSubView(tab) });
      const nextRoute = normalizeAdminRoute({
        tab,
        subView: subView ?? (canAccessRoute(remembered, access, vendor) ? remembered.subView : undefined),
      });
      if (nextRoute.tab === route.tab && nextRoute.subView === route.subView) {
        return;
      }
      requestNavigation(() => applyRoute(nextRoute, projectId));
      setMobileNavOpen(false);
    },
    [access, applyRoute, projectId, requestNavigation, route, vendor],
  );

  const switchProject = useCallback(
    (nextProjectId: string) => {
      if (nextProjectId === projectId) {
        return;
      }
      requestNavigation(() => applyRoute(route, nextProjectId));
    },
    [applyRoute, projectId, requestNavigation, route],
  );

  const openChatTest = useCallback((options: ChatTestOptions) => {
    requestNavigation(() => {
      applyRoute({ tab: "Chat" }, projectId, "push", createChatTestRequest(options));
    });
  }, [applyRoute, projectId, requestNavigation]);

  if (!canAccessRoute(route, access, vendor)) {
    return <ForbiddenState routeDenied={vendor} />;
  }

  return (
    <NavigationProvider
      currentTab={route.tab}
      currentSubView={route.subView}
      onSelectTab={switchTab}
      chatTest={chatTest?.projectId === projectId ? chatTest.request : undefined}
      onOpenChatTest={openChatTest}
    >
      <div className="flex h-dvh overflow-hidden bg-surface text-content">
        <AppSidebar
          active={route.tab}
          projectId={projectId}
          isPinned={isPinned}
          access={access}
          vendor={vendor}
          collapsedGroups={collapsedGroups}
          onToggleGroup={toggleGroup}
          onSelectTab={switchTab}
          onTogglePin={() =>
            setIsPinned((value) => {
              const next = !value;
              writeScoped(
                "brain-sidebar-pinned",
                String(next),
              );
              return next;
            })
          }
        />

        <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
          <OfflineBanner />
          <TopBar
            active={route.tab}
            projectId={projectId}
            projects={projects}
            loadingProjects={loadingProjects}
            projectError={projectError}
            theme={theme}
            fontLevel={fontLevel}
            fontLevelCount={FONT_SCALES.length}
            account={account!}
            onSelectProject={switchProject}
            onRetryProjects={() => void refreshProjects()}
            onToggleTheme={toggleTheme}
            onChangeFontLevel={setFontLevel}
            onOpenMobileNav={() => setMobileNavOpen(true)}
            onLogout={() => void logout()}
            onOpenApiKeys={() => switchTab("Access", "api-keys")}
          />

          <MobileNavDrawer
            open={mobileNavOpen}
            active={route.tab}
            projectId={projectId}
            onClose={closeMobileNav}
            onSelectTab={switchTab}
            access={access}
            vendor={vendor}
            canManageApiKeys={canOpenAccountKeys(account)}
            onOpenApiKeys={() => switchTab("Access", "api-keys")}
            collapsedGroups={collapsedGroups}
            onToggleGroup={toggleGroup}
            fontLevel={fontLevel}
            fontLevelCount={FONT_SCALES.length}
            onChangeFontLevel={setFontLevel}
            username={account!.username}
            onLogout={() => void logout()}
          />

          <div className="relative min-h-0 flex-1 overflow-hidden">
            <div key={projectId} className="h-full w-full">
              <ErrorBoundary
                variant="page"
                resetKey={`${route.tab}/${route.subView ?? ""}`}
              >
                <Suspense
                  fallback={
                    <div
                      className="flex h-full items-center justify-center text-sm text-content-muted"
                      role="status"
                    >
                      載入中…
                    </div>
                  }
                >
                  {canLoadPage ? <ActiveComponent /> : (
                    <div className="flex h-full items-center justify-center p-6 text-sm text-content-muted" role="alert">
                      {projects.length
                        ? "目前專案無法存取，請從上方選擇可用專案。"
                        : "目前沒有可存取的專案，請聯絡管理員設定權限。"}
                    </div>
                  )}
                </Suspense>
              </ErrorBoundary>
            </div>
          </div>
        </main>

        {!vendor && accessSection !== "accounts"
          && accessSection !== "api-keys"
          && accessSection !== "graph"
          && <MascotWidget />}
      </div>
    </NavigationProvider>
  );
}

function ProjectGate() {
  const { hasLoadedProjects, projectError, refreshProjects } = useProject();

  if (!hasLoadedProjects) {
    return (
      <main className="flex h-dvh items-center justify-center bg-surface p-6 text-content">
        {projectError ? (
          <div className="space-y-4 text-center">
            <p role="alert">{projectError}</p>
            <button className="btn btn-primary" type="button" onClick={() => void refreshProjects()}>
              重試
            </button>
          </div>
        ) : (
          <p className="text-sm text-content-muted" role="status">正在載入可用專案…</p>
        )}
      </main>
    );
  }

  return (
    <NavigationGuardProvider>
      <MascotProvider>
        <AppContent />
      </MascotProvider>
    </NavigationGuardProvider>
  );
}

function AuthenticatedApp() {
  return (
    <ThemeProvider>
      <FontSizeProvider>
        <BackendHealthProvider>
          <ProjectProvider>
            <ProjectGate />
          </ProjectProvider>
        </BackendHealthProvider>
      </FontSizeProvider>
    </ThemeProvider>
  );
}

function AuthGate() {
  const { account, loading, forbidden, unavailable } = useAuth();

  useEffect(() => {
    if (!loading && account && window.location.pathname === publicAdminPath("/admin/login")) {
      window.history.replaceState(null, "", publicAdminPath("/admin/chat"));
    }
  }, [account, loading]);

  if (loading) return <AuthLoadingState />;
  if (unavailable && !account) return <AuthUnavailableState />;
  if (forbidden && !account) return <AdminPortalDeniedState />;
  if (!account) return <LoginScreen />;
  if (forbidden) {
    return (
      <div className="h-dvh bg-surface text-content">
        <ForbiddenState />
      </div>
    );
  }
  return <AuthenticatedApp />;
}

export default function App() {
  return (
    <ErrorBoundary variant="screen">
      <AuthProvider>
        <AuthGate />
      </AuthProvider>
    </ErrorBoundary>
  );
}
