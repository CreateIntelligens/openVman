fn main() {
    // 列出指令後才會套用 capabilities：只有外殼自己的頁面能呼叫，網站不行。
    let commands = tauri_build::AppManifest::new().commands(&[
        "get_settings",
        "save_settings",
        "connect",
        "port_open",
    ]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(commands))
        .expect("tauri build script failed");
}
