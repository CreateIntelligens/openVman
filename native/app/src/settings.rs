//! 使用者設定：伺服器網址、展示模式、開機自動啟動。

use std::{
    fs,
    io::{self, Write},
    path::Path,
};

use serde::{Deserialize, Serialize};
use tauri::Url;

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    /// 正規化過的網站網址；空字串表示還沒設定。
    pub server: String,
    pub kiosk: bool,
    pub autostart: bool,
}

impl Settings {
    /// 讀不到或壞掉就當作沒設定過，畫面會請使用者重填，不能讓程式開不起來。
    pub fn load(path: &Path) -> Self {
        fs::read(path)
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or_default()
    }

    /// 先寫暫存檔再換名：展示機常直接斷電，不能留下寫到一半的設定。
    pub fn save(&self, path: &Path) -> io::Result<()> {
        if let Some(dir) = path.parent() {
            fs::create_dir_all(dir)?;
        }
        let draft = path.with_extension("json.new");
        let mut file = fs::File::create(&draft)?;
        file.write_all(&serde_json::to_vec_pretty(self)?)?;
        // 沒等內容真的寫進硬碟就換名，斷電後可能剩一個空檔。
        file.sync_all()?;
        drop(file);
        fs::rename(draft, path)
    }

    pub fn server_url(&self) -> Option<Url> {
        Url::parse(&self.server).ok()
    }

    /// 實際要開的網址；展示模式用網站原有的 `?kiosk=1`。
    pub fn entry_url(&self) -> Option<Url> {
        let mut url = self.server_url()?;
        if self.kiosk {
            url.set_query(Some("kiosk=1"));
        }
        Some(url)
    }
}

/// 整理使用者輸入的網址。麥克風只有在 https（或本機）才能用，所以其他 http 一律不收。
pub fn normalize_server(input: &str) -> Result<String, &'static str> {
    let input = input.trim();
    if input.is_empty() {
        return Err("請輸入網址");
    }
    let full = if input.contains("://") {
        input.to_owned()
    } else {
        format!("https://{input}")
    };
    let mut url = Url::parse(&full).map_err(|_| "網址格式不對")?;
    let local = matches!(url.host_str(), Some("localhost" | "127.0.0.1"));
    match url.scheme() {
        "https" => {}
        "http" if local => {}
        "http" => return Err("網址要用 https，否則麥克風不能用"),
        _ => return Err("網址格式不對"),
    }
    if url.host_str().is_none() || !url.username().is_empty() || url.password().is_some() {
        return Err("網址格式不對");
    }
    url.set_query(None);
    url.set_fragment(None);
    Ok(url.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn server_input_is_cleaned_up() {
        assert_eq!(
            normalize_server(" vman.example.com ").unwrap(),
            "https://vman.example.com/"
        );
        assert_eq!(
            normalize_server("https://vman.example.com:8787/app?kiosk=0#x").unwrap(),
            "https://vman.example.com:8787/app"
        );
        assert_eq!(
            normalize_server("http://127.0.0.1:3000").unwrap(),
            "http://127.0.0.1:3000/"
        );
    }

    #[test]
    fn unusable_servers_are_refused() {
        for bad in [
            "",
            "  ",
            "http://vman.example.com",
            "file:///c:/a",
            "javascript://x",
            "https://a:b@example.com",
        ] {
            assert!(normalize_server(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn kiosk_mode_uses_the_sites_own_switch() {
        let mut settings = Settings {
            server: "https://vman.example.com/".into(),
            ..Default::default()
        };
        assert_eq!(
            settings.entry_url().unwrap().as_str(),
            "https://vman.example.com/"
        );
        settings.kiosk = true;
        assert_eq!(
            settings.entry_url().unwrap().as_str(),
            "https://vman.example.com/?kiosk=1"
        );
        assert_eq!(Settings::default().entry_url(), None);
    }

    #[test]
    fn settings_survive_a_restart_and_a_broken_file() {
        let dir = std::env::temp_dir().join(format!("vman-settings-{}", std::process::id()));
        let path = dir.join("nested").join("settings.json");
        assert_eq!(Settings::load(&path), Settings::default());
        let settings = Settings {
            server: "https://vman.example.com/".into(),
            kiosk: true,
            autostart: true,
        };
        settings.save(&path).unwrap();
        settings.save(&path).unwrap();
        assert_eq!(Settings::load(&path), settings);
        fs::write(&path, b"{\"server\":").unwrap();
        assert_eq!(Settings::load(&path), Settings::default());
        fs::remove_dir_all(dir).unwrap();
    }
}
