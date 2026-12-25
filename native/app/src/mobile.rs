//! 手機版：App 本來就佔滿畫面，也沒有工具列圖示與開機啟動。函式與 `desktop.rs` 對齊。

use tauri::{AppHandle, Builder, WebviewWindow, WebviewWindowBuilder, Wry};

type WindowBuilder<'a> = WebviewWindowBuilder<'a, Wry, AppHandle>;

pub fn plugins(builder: Builder<Wry>) -> Builder<Wry> {
    builder
}

pub fn shape_window<'a>(_app: &AppHandle, window: WindowBuilder<'a>) -> WindowBuilder<'a> {
    window.initialization_script(include_str!("../ui/new-windows.js"))
}

pub fn setup(_app: &AppHandle) -> tauri::Result<()> {
    Ok(())
}

pub fn set_autostart(_app: &AppHandle, _enabled: bool) -> Result<(), String> {
    Ok(())
}

pub fn set_fullscreen(_window: &WebviewWindow, _enabled: bool) {}

pub fn toggle_fullscreen(_app: &AppHandle) {}
