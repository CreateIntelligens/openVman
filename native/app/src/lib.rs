//! Vman App 的外殼：開啟設定好的 Vman 網站，網站載不起來就一直重試。
//!
//! 各平台共用這一份；電腦與手機不同的地方在 `desktop.rs` 與 `mobile.rs`，兩邊提供一樣的函式。

mod navigation;
#[cfg_attr(desktop, path = "desktop.rs")]
#[cfg_attr(mobile, path = "mobile.rs")]
mod platform;
mod settings;

use std::{net::TcpStream, path::PathBuf, sync::Mutex, thread, time::Duration};

use navigation::Destination;
use serde::Serialize;
use settings::Settings;
use tauri::{
    webview::{PermissionKind, PermissionResponse},
    AppHandle, Manager, State, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
};
use tauri_plugin_opener::OpenerExt;

const WINDOW: &str = "main";
const WATCH_INTERVAL: Duration = Duration::from_secs(5);
const PORT_TIMEOUT: Duration = Duration::from_secs(3);
/// 網站沒載起來：瀏覽器自己的錯誤頁，或載完了卻沒有前台（`#app`）或後台（`#root`）的掛載點，例如 502 頁面。
const LOST_PAGE_CHECK: &str = "location.protocol === 'chrome-error:' || \
    (document.readyState === 'complete' && !document.querySelector('#app, #root'))";

struct Shell {
    path: PathBuf,
    settings: Mutex<Settings>,
    /// 外殼自己的頁面網址，由它第一次呼叫時記下（各平台的寫法不同）。
    home: Mutex<Option<Url>>,
}

impl Shell {
    fn settings(&self) -> Settings {
        self.settings.lock().unwrap().clone()
    }
}

/// 設定頁要的資料。
#[derive(Serialize)]
struct Page {
    settings: Settings,
    /// 手機沒有開機啟動與快速鍵，設定頁不顯示那些。
    mobile: bool,
}

#[tauri::command]
fn get_settings(window: WebviewWindow, shell: State<Shell>) -> Page {
    if let Ok(mut url) = window.url() {
        url.set_fragment(None);
        *shell.home.lock().unwrap() = Some(url);
    }
    Page {
        settings: shell.settings(),
        mobile: cfg!(mobile),
    }
}

#[tauri::command]
fn save_settings(
    app: AppHandle,
    shell: State<Shell>,
    mut settings: Settings,
) -> Result<(), String> {
    settings.server = settings::normalize_server(&settings.server)?;
    let previous = shell.settings().autostart;
    let autostart = platform::set_autostart(&app, settings.autostart);
    if autostart.is_err() {
        // 沒設成就記原本的值，設定頁顯示的才跟 Windows 實際的一樣。
        settings.autostart = previous;
    }
    if let Err(error) = settings.save(&shell.path) {
        let _ = platform::set_autostart(&app, previous);
        return Err(format!("設定存不起來：{error}"));
    }
    *shell.settings.lock().unwrap() = settings;
    autostart.map_err(|error| format!("設定已存，但開機自動啟動沒設成：{error}"))
}

#[tauri::command]
fn connect(window: WebviewWindow, shell: State<Shell>) -> Result<(), String> {
    let settings = shell.settings();
    let url = settings.entry_url().ok_or("還沒設定網址")?;
    // 全螢幕設不成不影響使用，照樣開網站。
    platform::set_fullscreen(&window, settings.kiosk);
    window.navigate(url).map_err(|error| error.to_string())
}

/// 伺服器的連接埠有沒有開。`ui/main.js` 試連失敗時用它分辨是網站沒開，還是瀏覽器擋了試連。
#[tauri::command(async)]
fn port_open(shell: State<Shell>) -> bool {
    let Some(url) = shell.settings().server_url() else {
        return false;
    };
    url.socket_addrs(|| None).is_ok_and(|addresses| {
        addresses
            .iter()
            .any(|address| TcpStream::connect_timeout(address, PORT_TIMEOUT).is_ok())
    })
}

/// 回到外殼自己的頁面做什麼。
#[derive(PartialEq)]
enum Home {
    Settings,
    // Android 沒有工具列選單，也不會通知網頁被系統收掉。
    #[cfg_attr(target_os = "android", allow(dead_code))]
    Connect,
    /// 網站開得到卻是壞的（例如 502）：先等一下再試，不然畫面會一直來回閃。
    Lost,
}

fn go_home(app: &AppHandle, home: Home) {
    let (Some(window), Some(mut url)) = (
        app.get_webview_window(WINDOW),
        app.state::<Shell>().home.lock().unwrap().clone(),
    ) else {
        return;
    };
    url.set_fragment(match home {
        Home::Settings => Some("settings"),
        Home::Connect => None,
        Home::Lost => Some("lost"),
    });
    if home == Home::Settings {
        platform::set_fullscreen(&window, false);
    }
    let _ = window.navigate(url);
}

fn open_in_browser(app: &AppHandle, url: &Url) {
    // 展示機沒有人能關掉另外跳出來的瀏覽器。
    let kiosk = app.state::<Shell>().settings().kiosk;
    if !kiosk && matches!(url.scheme(), "http" | "https") {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

fn build_window(app: &AppHandle) -> tauri::Result<()> {
    let navigating = app.clone();
    let window = WebviewWindowBuilder::new(app, WINDOW, WebviewUrl::App("index.html".into()))
        .initialization_script(include_str!("../ui/shortcuts.js"))
        .on_navigation(move |url| {
            let server = navigating.state::<Shell>().settings().server_url();
            let destination = navigation::classify(url, server.as_ref());
            if destination == Destination::Stay {
                return true;
            }
            // 這裡還在 WebView 的事件裡，再導覽或改視窗要等它結束。
            let (app, url) = (navigating.clone(), url.clone());
            thread::spawn(move || match destination {
                Destination::Settings => go_home(&app, Home::Settings),
                Destination::ToggleFullscreen => platform::toggle_fullscreen(&app),
                Destination::NewWindow(url) => open_in_browser(&app, &url),
                Destination::Elsewhere => open_in_browser(&app, &url),
                Destination::Stay | Destination::Refused => {}
            });
            false
        })
        // 主視窗只會停在外殼頁面或設定的伺服器，所以語音與鏡頭不必再問一次。
        // 嵌在網頁裡的別家框架，要網站自己用 allow 授權才拿得到；網站本來就能用麥克風，沒有多給權限。
        .on_permission_request(|_, kind| match kind {
            PermissionKind::Microphone | PermissionKind::Camera => PermissionResponse::Allow,
            _ => PermissionResponse::Default,
        });
    platform::shape_window(app, window).build()?;
    Ok(())
}

/// 網站載不起來時回到連線頁，由它一直重試；已經載好的網頁斷線時不動它，網站自己會重連。
fn watch_page(app: AppHandle) {
    thread::spawn(move || loop {
        thread::sleep(WATCH_INTERVAL);
        let Some(window) = app.get_webview_window(WINDOW) else {
            return;
        };
        let app = app.clone();
        let _ = window.eval_with_callback(LOST_PAGE_CHECK, move |lost| {
            if lost == "true" {
                let app = app.clone();
                thread::spawn(move || go_home(&app, Home::Lost));
            }
        });
    });
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let builder = tauri::Builder::default();
    // 系統會收掉背景 App 的網頁（iPhone 很常見），切回來是一片白，重新連線才會恢復。
    #[cfg(any(target_os = "macos", target_os = "ios"))]
    let builder = builder.on_web_content_process_terminate(|webview| {
        let app = webview.app_handle().clone();
        thread::spawn(move || go_home(&app, Home::Connect));
    });
    platform::plugins(builder)
        // 不讓它在網頁裡插手連結；連結去哪裡由 on_navigation 決定。
        .plugin(
            tauri_plugin_opener::Builder::new()
                .open_js_links_on_click(false)
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            get_settings,
            save_settings,
            connect,
            port_open
        ])
        .setup(|app| {
            let path = app.path().app_config_dir()?.join("settings.json");
            app.manage(Shell {
                settings: Mutex::new(Settings::load(&path)),
                path,
                home: Mutex::new(None),
            });
            build_window(app.handle())?;
            platform::setup(app.handle())?;
            watch_page(app.handle().clone());
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("Vman failed to start");
}
