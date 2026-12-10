"""The dev stack reaches production's embedding through one shared network.

Production's embedding must stay on its own default network (its api resolves
``embedding`` there) and also join ``embedding-shared`` under the
``openvman-embedding`` alias; docker-compose.shared-embedding.yml connects only
the dev Brain services to that network, by the name Compose gives it in the
production project.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROD_PROJECT = "openvman"


def _load(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def test_embedding_keeps_default_and_joins_the_shared_network():
    embedding = _load("docker-compose.yml")["services"]["embedding"]
    networks = embedding.get("networks") or {}
    assert "default" in networks, "embedding 漏掉 default，正式站 api 會找不到 embedding"
    shared = networks.get("embedding-shared") or {}
    assert "openvman-embedding" in (shared.get("aliases") or [])


def test_shared_network_has_no_fixed_name():
    # 固定名稱會讓每個開 embedding 的 stack 搶同一個網路。
    network = _load("docker-compose.yml")["networks"]["embedding-shared"] or {}
    assert "name" not in network


def test_embedding_accepts_a_separate_dev_token():
    env = _load("docker-compose.yml")["services"]["embedding"]["environment"]
    assert "EMBEDDING_DEV_BEARER_TOKEN=${EMBEDDING_DEV_BEARER_TOKEN:-}" in env


def test_dev_brain_joins_production_network_by_its_project_name():
    overlay = _load("docker-compose.shared-embedding.yml")
    network = overlay["networks"]["prod-embedding"]
    assert network["external"] is True
    assert network["name"] == f"{PROD_PROJECT}_embedding-shared"
    for service in ("api", "api-chat"):
        networks = overlay["services"][service]["networks"]
        assert "default" in networks, f"{service} 漏掉 default，會連不到 dev 自己的 redis"
        assert "prod-embedding" in networks
    # dev 自己的 embedding 不能掛進正式站的網路，否則 alias 會有兩台。
    assert "embedding" not in overlay["services"]
