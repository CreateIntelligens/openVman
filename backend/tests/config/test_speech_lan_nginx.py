"""內網免金鑰的語音 API 設定：預設不放行，金鑰不進版控。"""

import re
from pathlib import Path

import pytest

from app.auth.speech_service import SPEECH_API_PREFIX

pytestmark = pytest.mark.requires_repo_root

NATIVE = Path(__file__).resolve().parents[3] / "infra/nginx/native"


def _directives(name: str) -> str:
    text = (NATIVE / name).read_text(encoding="utf-8")
    return "\n".join(line.split("#", 1)[0].rstrip() for line in text.splitlines())


@pytest.fixture(scope="module")
def maps() -> str:
    return _directives("speech-lan.conf")


@pytest.fixture(scope="module")
def location() -> str:
    return _directives("speech-lan-location.conf")


def test_unknown_sources_are_not_trusted(maps):
    geo = re.search(r"geo \$speech_from_lan \{(.*?)\}", maps, re.S).group(1)
    entries = dict(line.strip(" ;").split() for line in geo.splitlines() if line.strip())
    assert entries.pop("default") == "0"
    assert entries and not any(net.endswith("/0") for net in entries)


def test_source_comes_from_the_connection_not_a_client_header(maps, location):
    assert "real_ip" not in maps + location
    assert "http_x_" not in maps + location


def test_key_stays_in_the_root_only_file(maps, location):
    assert re.findall(r"Bearer[^\"]*", maps + location) == ["Bearer intranet"]
    assert "include /etc/nginx/speech-secrets/lan-key.map;" in maps
    assert "proxy_set_header Authorization $speech_authorization;" in location


def test_only_the_speech_paths_get_the_key(location):
    assert re.findall(r"location ([^{]+) \{", location) == [f"^~ {SPEECH_API_PREFIX}/"]
