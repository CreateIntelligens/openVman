"""內網免 token 的 embedding 設定：預設不放行，token 不進版控。"""

import re
from pathlib import Path

NATIVE = Path(__file__).resolve().parents[3] / "infra/nginx/native"
MAPS = (NATIVE / "embedding-lan.conf").read_text(encoding="utf-8")
LOCATION = (NATIVE / "embedding-lan-location.conf").read_text(encoding="utf-8")


def _directives(text: str) -> str:
    return "\n".join(line.split("#", 1)[0].rstrip() for line in text.splitlines())


def test_unknown_sources_are_not_trusted():
    geo = re.search(r"geo \$embedding_from_lan \{(.*?)\}", _directives(MAPS), re.S).group(1)
    entries = dict(line.strip(" ;").split() for line in geo.splitlines() if line.strip())

    assert entries.pop("default") == "0"
    assert entries and all(re.fullmatch(r"[\d.]+/\d+", net) for net in entries)
    assert not any(net.endswith("/0") for net in entries)


def test_source_comes_from_the_connection_not_a_client_header():
    config = _directives(MAPS) + _directives(LOCATION)

    # geo 不指定變數時用 $remote_addr；real_ip 或轉送標頭都能被呼叫端偽造。
    assert "geo $embedding_from_lan" in config
    assert "real_ip" not in config
    assert "http_x_" not in config


def test_token_stays_in_the_root_only_file():
    config = _directives(MAPS) + _directives(LOCATION)

    assert "Bearer" not in config
    assert "include /etc/nginx/embedding-secrets/lan-token.map;" in config
    assert "default $http_authorization;" in config
    assert "proxy_set_header Authorization $embedding_authorization;" in config


def test_only_the_embedding_paths_get_the_token():
    blocks = re.findall(r"location ([^{]+) \{(.*?)\}", _directives(LOCATION), re.S)

    assert [path for path, _ in blocks] == ["= /api/embedding", "^~ /api/embedding/"]
    # 兩段要一起改，不然同一個服務的兩種路徑會有不同的限速或驗證。
    assert blocks[0][1] == blocks[1][1]
