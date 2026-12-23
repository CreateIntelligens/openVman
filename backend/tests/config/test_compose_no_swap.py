"""Services that answer visitors must not be swapped out to the disk.

閒置的 worker 被換到硬碟後，下一個請求要等它搬回來（2026-12-23 量到 9.8～61.7 秒）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.requires_repo_root

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "service", ["api", "api-chat", "embedding", "backend", "gateway-worker"],
)
def test_swap_is_off_for_services_on_the_answer_path(service):
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    settings = compose["services"][service]
    # Docker 在兩者相同時才把容器的 swap 設成 0；只設 mem_limit 反而多給一倍的 swap。
    assert settings["mem_limit"]
    assert settings["memswap_limit"] == settings["mem_limit"]
