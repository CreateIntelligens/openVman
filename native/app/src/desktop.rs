//! 只有電腦才有的部分：工具列圖示、開機自動啟動、全螢幕。

use std::thread;

use auto_launch::{AutoLaunchBuilder, WindowsEnableMode};
use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    webview::NewWindowResponse,
    AppHandle, Builder, Manager, WebviewWindow, WebviewWindowBuilder, Wry,
};

use crate::{go_home, open_in_browser, Home, WINDOW};

type WindowBuilder<'a> = WebviewWindowBuilder<'a, Wry, AppHandle>;

pub fn plugins(builder: Builder<Wry>) -> Builder<Wry> {
    // 要第一個註冊：第二次開啟時在其他東西啟動前就結束，只把原本的視窗叫出來。
    builder.plugin(tauri_plugin_single_instance::init(|app, _, _| {
        show_window(app)
    }))
}

pub fn shape_window<'a>(app: &AppHandle, window: WindowBuilder<'a>) -> WindowBuilder<'a> {
    let app = app.clone();
    window
        .title("Vman")
        .inner_size(1280.0, 800.0)
        .maximized(true)
        .on_new_window(move |url, _| {
            let app = app.clone();
            thread::spawn(move || open_in_browser(&app, &url));
            NewWindowResponse::Deny
        })
}

pub fn setup(app: &AppHandle) -> tauri::Result<()> {
    build_tray(app)
}

pub fn set_fullscreen(window: &WebviewWindow, enabled: bool) {
    let _ = window.set_fullscreen(enabled);
}

/// 登入後自動開啟，只寫目前使用者。套件預設在有管理員權限時會寫成全機，一般使用者之後就關不掉。
pub fn set_autostart(app: &AppHandle, enabled: bool) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|error| error.to_string())?;
    let launcher = AutoLaunchBuilder::new()
        .set_app_name(&app.package_info().name)
        .set_app_path(&exe.to_string_lossy())
        .set_windows_enable_mode(WindowsEnableMode::CurrentUser)
        .set_bundle_identifiers(&[&app.config().identifier])
        .build()
        .map_err(|error| error.to_string())?;
    let changed = match launcher.is_enabled() {
        // 已經開著也重寫一次：程式搬過位置的話，原本記的路徑就開不起來了。
        _ if enabled => launcher.enable(),
        Ok(false) => Ok(()),
        _ => launcher.disable(),
    };
    changed.map_err(|error| error.to_string())
}

pub fn toggle_fullscreen(app: &AppHandle) {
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
                "settings" => go_home(app, Home::Settings),
                "reconnect" => go_home(app, Home::Connect),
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
