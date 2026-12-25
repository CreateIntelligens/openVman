//! 主視窗可以去哪裡。視窗沒有網址列，跑到別的網站就回不來，所以只留在設定的伺服器上。

use tauri::Url;

/// 網頁用這個網址通知外殼（見 `ui/shortcuts.js`、`ui/new-windows.js`）；網站因此不需要任何指令權限。
const SHELL_SCHEME: &str = "openvman-shell";

#[derive(Debug, PartialEq)]
pub enum Destination {
    Stay,
    Settings,
    ToggleFullscreen,
    /// 手機上原本要開新分頁的連結：交給系統瀏覽器。
    NewWindow(Url),
    /// 別的網站：交給系統瀏覽器。
    Elsewhere,
    Refused,
}

pub fn classify(url: &Url, server: Option<&Url>) -> Destination {
    match url.scheme() {
        SHELL_SCHEME => match url.path() {
            "settings" => Destination::Settings,
            "fullscreen" => Destination::ToggleFullscreen,
            "open" => url
                .query_pairs()
                .find(|(name, _)| name == "url")
                .and_then(|(_, target)| Url::parse(&target).ok())
                .map_or(Destination::Refused, Destination::NewWindow),
            _ => Destination::Refused,
        },
        _ if is_shell_page(url) => Destination::Stay,
        // 比完整來源，不只比主機：同一台的 http 或別的連接埠可能是別的服務，麥克風也會跟著放行。
        "http" | "https" => {
            if server.is_some_and(|server| server.origin() == url.origin()) {
                Destination::Stay
            } else {
                Destination::Elsewhere
            }
        }
        "about" | "blob" => Destination::Stay,
        _ => Destination::Refused,
    }
}

/// 外殼自己的頁面。各平台只認自己的那一種：在 Mac 與 iPhone 上，http://tauri.localhost 是這台機器上別的服務。
fn is_shell_page(url: &Url) -> bool {
    let (scheme, host) = if cfg!(any(windows, target_os = "android")) {
        ("http", "tauri.localhost")
    } else {
        ("tauri", "localhost")
    };
    url.scheme() == scheme && url.host_str() == Some(host) && url.port().is_none()
}

#[cfg(test)]
mod tests {
    use super::*;

    const SHELL_PAGE: &str = if cfg!(any(windows, target_os = "android")) {
        "http://tauri.localhost/#settings"
    } else {
        "tauri://localhost/#settings"
    };
    const OTHER_PLATFORMS_SHELL_PAGE: &str = if cfg!(any(windows, target_os = "android")) {
        "tauri://localhost/"
    } else {
        "http://tauri.localhost/"
    };

    fn go(url: &str) -> Destination {
        let server = Url::parse("https://vman.example.com/app").unwrap();
        classify(&Url::parse(url).unwrap(), Some(&server))
    }

    #[test]
    fn the_server_and_the_shell_pages_stay_in_the_window() {
        assert_eq!(go("https://vman.example.com/login"), Destination::Stay);
        assert_eq!(go(SHELL_PAGE), Destination::Stay);
        assert_ne!(go(OTHER_PLATFORMS_SHELL_PAGE), Destination::Stay);
    }

    #[test]
    fn other_sites_leave_the_window() {
        for url in [
            "https://example.com/",
            "https://vman.example.com.evil.test/",
            "https://sub.vman.example.com/",
            "http://vman.example.com/",
            "https://vman.example.com:8443/",
            "http://tauri.localhost:8080/",
        ] {
            assert_eq!(go(url), Destination::Elsewhere, "{url}");
        }
        let first_run = classify(&Url::parse("https://vman.example.com/").unwrap(), None);
        assert_eq!(first_run, Destination::Elsewhere);
    }

    #[test]
    fn pages_can_only_ask_for_harmless_actions() {
        assert_eq!(go("openvman-shell:settings"), Destination::Settings);
        assert_eq!(
            go("openvman-shell:fullscreen"),
            Destination::ToggleFullscreen
        );
        assert_eq!(
            go("openvman-shell:open?url=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1%26c%3D2"),
            Destination::NewWindow(Url::parse("https://example.com/a?b=1&c=2").unwrap())
        );
        for url in [
            "openvman-shell:open",
            "openvman-shell:open?url=nonsense",
            "openvman-shell:quit",
            "file:///c:/windows/win.ini",
            "ms-settings:privacy",
            "javascript:alert(1)",
        ] {
            assert_eq!(go(url), Destination::Refused, "{url}");
        }
    }
}
