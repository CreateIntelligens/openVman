#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod navigation;
mod settings;

use std::{net::TcpStream, path::PathBuf, sync::Mutex, thread, time::Duration};

use auto_launch::{AutoLaunchBuilder, WindowsEnableMode};
use navigation::Destination;
use settings::Settings;
use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    webview::{NewWindowResponse, PermissionKind, PermissionResponse},
    AppHandle, Manager, State, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
};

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

/// 登入後自動開啟，只寫目前使用者。套件預設在有管理員權限時會寫成全機，一般使用者之後就關不掉。
fn set_autostart(app: &AppHandle, enabled: bool) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|error| error.to_string())?;
    let launcher = AutoLaunchBuilder::new()
        .set_app_name(&app.package_info().name)
        .set_app_path(&exe.to_string_lossy())
        .set_windows_enable_mode(WindowsEnableMode::CurrentUser)
        .build()
        .map_err(|error| error.to_string())?;
    let changed = match launcher.is_enabled() {
        Ok(current) if current == enabled => Ok(()),
        _ if enabled => launcher.enable(),
        _ => launcher.disable(),
    };
    changed.map_err(|error| error.to_string())
}

#[tauri::command]
fn get_settings(window: WebviewWindow, shell: State<Shell>) -> Settings {
    if let Ok(mut url) = window.url() {
        url.set_fragment(None);
        *shell.home.lock().unwrap() = Some(url);
    }
    shell.settings()
}

#[tauri::command]
fn save_settings(
    app: AppHandle,
    shell: State<Shell>,
    mut settings: Settings,
) -> Result<(), String> {
    settings.server = settings::normalize_server(&settings.server)?;
    let previous = shell.settings().autostart;
    let autostart = set_autostart(&app, settings.autostart);
    if autostart.is_err() {
        // 沒設成就記原本的值，設定頁顯示的才跟 Windows 實際的一樣。
        settings.autostart = previous;
    }
    if let Err(error) = settings.save(&shell.path) {
        let _ = set_autostart(&app, previous);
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
    let _ = window.set_fullscreen(settings.kiosk);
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

/// 回到外殼自己的頁面；`settings` 開設定，否則重新連線。
fn go_home(app: &AppHandle, settings: bool) {
    let (Some(window), Some(mut url)) = (
        app.get_webview_window(WINDOW),
        app.state::<Shell>().home.lock().unwrap().clone(),
    ) else {
        return;
    };
    if settings {
        url.set_fragment(Some("settings"));
        let _ = window.set_fullscreen(false);
    }
    let _ = window.navigate(url);
}

fn toggle_fullscreen(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(WINDOW) {
        let _ = window.set_fullscreen(!window.is_fullscreen().unwrap_or(false));
    }
}

fn show_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(WINDOW) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn open_in_browser(app: &AppHandle, url: &Url) {
    // 展示機沒有人能關掉另外跳出來的瀏覽器。
    let kiosk = app.state::<Shell>().settings().kiosk;
    if !kiosk && matches!(url.scheme(), "http" | "https") {
        let _ = tauri_plugin_opener::open_url(url.as_str(), None::<&str>);
    }
}

fn build_window(app: &AppHandle) -> tauri::Result<()> {
    let navigating = app.clone();
    let opening = app.clone();
    WebviewWindowBuilder::new(app, WINDOW, WebviewUrl::App("index.html".into()))
        .title("Vman")
        .inner_size(1280.0, 800.0)
        .maximized(true)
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
                Destination::Settings => go_home(&app, true),
                Destination::ToggleFullscreen => toggle_fullscreen(&app),
                Destination::Elsewhere => open_in_browser(&app, &url),
                Destination::Stay | Destination::Refused => {}
            });
            false
        })
        .on_new_window(move |url, _| {
            let app = opening.clone();
            thread::spawn(move || open_in_browser(&app, &url));
            NewWindowResponse::Deny
        })
        // 主視窗只會停在外殼頁面或設定的伺服器，所以語音與鏡頭不必再問一次。
        // 嵌在網頁裡的別家框架，要網站自己用 allow 授權才拿得到；網站本來就能用麥克風，沒有多給權限。
        .on_permission_request(|_, kind| match kind {
            PermissionKind::Microphone | PermissionKind::Camera => PermissionResponse::Allow,
            _ => PermissionResponse::Default,
        })
        .build()?;
    Ok(())
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let menu = Menu::with_items(
        app,
        &[
            &MenuItem::with_id(app, "settings", "設定", true, None::<&str>)?,
            &MenuItem::with_id(app, "reconnect", "重新連線", true, None::<&str>)?,
            &MenuItem::with_id(app, "fullscreen", "切換全螢幕", true, None::<&str>)?,
            &MenuItem::with_id(app, "quit", "結束", true, None::<&str>)?,
        ],
    )?;
    let mut tray = TrayIconBuilder::new()
        .tooltip("Vman")
        .menu(&menu)
        .on_menu_event(|app, event| {
            show_window(app);
            match event.id().as_ref() {
                "settings" => go_home(app, true),
                "reconnect" => go_home(app, false),
                "fullscreen" => toggle_fullscreen(app),
                "quit" => app.exit(0),
                _ => {}
            }
        });
    if let Some(icon) = app.default_window_icon() {
        tray = tray.icon(icon.clone());
    }
    tray.build(app)?;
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
                thread::spawn(move || go_home(&app, false));
            }
        });
    });
}

fn main() {
    tauri::Builder::default()
        // 要第一個註冊：第二次開啟時在其他東西啟動前就結束，只把原本的視窗叫出來。
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            show_window(app)
        }))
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
            build_tray(app.handle())?;
            watch_page(app.handle().clone());
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("Vman failed to start");
}
