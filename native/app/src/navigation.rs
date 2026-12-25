//! 主視窗可以去哪裡。視窗沒有網址列，跑到別的網站就回不來，所以只留在設定的伺服器上。

use tauri::Url;

/// 網頁用這個網址通知外殼（見 `ui/shortcuts.js`）；網站因此不需要任何指令權限。
const SHELL_SCHEME: &str = "openvman-shell";

#[derive(Debug, PartialEq)]
pub enum Destination {
    Stay,
    Settings,
    ToggleFullscreen,
    /// 別的網站：交給系統瀏覽器。
    Elsewhere,
    Refused,
}

pub fn classify(url: &Url, server: Option<&Url>) -> Destination {
    match url.scheme() {
        SHELL_SCHEME => match url.path() {
            "settings" => Destination::Settings,
            "fullscreen" => Destination::ToggleFullscreen,
            _ => Destination::Refused,
        },
        // Windows 上外殼自己的頁面是 http://tauri.localhost，其他平台是 tauri://localhost。
        "tauri" => Destination::Stay,
        // 比完整來源，不只比主機：同一台的 http 或別的連接埠可能是別的服務，麥克風也會跟著放行。
        "http" | "https" => {
            let shell = url.scheme() == "http"
                && url.host_str() == Some("tauri.localhost")
                && url.port().is_none();
            if shell || server.is_some_and(|server| server.origin() == url.origin()) {
                Destination::Stay
            } else {
                Destination::Elsewhere
            }
        }
        "about" | "blob" => Destination::Stay,
        _ => Destination::Refused,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn go(url: &str) -> Destination {
        let server = Url::parse("https://vman.example.com/app").unwrap();
        classify(&Url::parse(url).unwrap(), Some(&server))
    }

    #[test]
    fn the_server_and_the_shell_pages_stay_in_the_window() {
        assert_eq!(go("https://vman.example.com/login"), Destination::Stay);
        assert_eq!(go("http://tauri.localhost/#settings"), Destination::Stay);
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
    fn pages_can_only_ask_for_two_harmless_actions() {
        assert_eq!(go("openvman-shell:settings"), Destination::Settings);
        assert_eq!(
            go("openvman-shell:fullscreen"),
            Destination::ToggleFullscreen
        );
        for url in [
            "openvman-shell:quit",
            "file:///c:/windows/win.ini",
            "ms-settings:privacy",
            "javascript:alert(1)",
        ] {
            assert_eq!(go(url), Destination::Refused, "{url}");
        }
    }
}
