"""Services that answer visitors stay out of swap and cannot use up the host.

閒置的 worker 被換到硬碟後，下一個請求要等它搬回來（2026-12-23 量到 9.8～61.7 秒）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.requires_repo_root

ROOT = Path(__file__).resolve().parents[3]
_SERVICES = ("api", "api-chat", "embedding", "backend", "gateway-worker")
# 正式站主機 94 GB，還有其他服務；這五個同時失控也要留一半以上給別人。
_TOTAL_GB = 47


def _settings() -> dict[str, dict]:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    return {name: compose["services"][name] for name in _SERVICES}


@pytest.mark.parametrize("service", _SERVICES)
def test_swap_is_off_for_services_on_the_answer_path(service):
    settings = _settings()[service]
    # Docker 在兩者相同時才把容器的 swap 設成 0；只設 mem_limit 反而多給一倍的 swap。
    assert settings["mem_limit"]
    assert settings["memswap_limit"] == settings["mem_limit"]


def test_the_limits_together_leave_room_for_the_rest_of_the_host():
    # 「12g」或「${變數:-12g}」，都取預設值。
    limits = {
        name: int(re.search(r"(\d+)g\}?$", settings["mem_limit"])[1])
        for name, settings in _settings().items()
    }
    assert sum(limits.values()) <= _TOTAL_GB, limits
