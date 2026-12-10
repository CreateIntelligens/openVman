"""Runtime code and shipped config must not point at anyone's personal services.

2026-12-10：publish_wiki 預設開著、直接把內容送到 wiki.david888.com，A2A hub 預設也指向
a2a.david888.com，都是前同事的個人網域；CI 與 compose 也還在用他的 Docker Hub 帳號
（tbdavid2019）推送、讀建置快取、當 image 來源。對外送資料的預設值要由部署明確設定，不能寫死。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = ("david888", "webtalk-nine.vercel.app", "tbdavid2019")
# 歷史紀錄與測試資料可以提到；會被執行或被複製去部署的檔案不行。
EXCLUDE = (":!CHANGELOG.md", ":!docs/archive/**", ":!**/tests/**", ":!tests/**", ":!**/__tests__/**")


def test_no_personal_service_urls_in_runtime_code_or_config():
    hits = []
    for needle in FORBIDDEN:
        result = subprocess.run(
            ["git", "grep", "-n", "-I", "-i", needle, "--", ".", *EXCLUDE],
            cwd=ROOT, capture_output=True, text=True,
        )
        hits += [line for line in result.stdout.splitlines() if line.strip()]
    assert hits == [], "personal service URLs found:\n" + "\n".join(hits)
