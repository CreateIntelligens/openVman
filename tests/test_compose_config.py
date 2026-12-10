"""Test Compose service routing, worker roles, GPU profiles and rollback."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def compose_config(
    overrides: dict[str, str | None],
    compose_files: tuple[str, ...] = (),
) -> dict:
    env = os.environ.copy()
    for name, value in overrides.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    command = ["docker", "compose"]
    for compose_file in compose_files:
        command.extend(["-f", compose_file])
    command.extend(["config", "--format", "json"])
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def volume_targets(service: dict) -> set[str]:
    return {volume["target"] for volume in service.get("volumes") or []}


def test_default_compose_uses_public_images_and_starts_watchtower():
    config = compose_config(
        {
            "COMPOSE_PROFILES": "",
            "DOCKERHUB_USERNAME": "",
            "OPENVMAN_IMAGE_PREFIX": "",
            "ENV": "prod",
        },
    )
    services = config["services"]

    assert services["backend"]["image"] == (
        "ghcr.io/createintelligens/openvman-backend:latest"
    )
    assert services["admin"]["image"] == (
        "ghcr.io/createintelligens/openvman-admin:latest"
    )
    assert services["admin"]["build"]["target"] == "runner"
    assert "watchtower" in services
    assert services["watchtower"]["command"] == [
        "--api-version",
        "1.44",
        "--label-enable",
        "--interval",
        "300",
        "--cleanup",
    ]
    assert "/app/app" not in volume_targets(services["backend"])
    assert "/app" not in volume_targets(services["api"])
    assert "/app" not in volume_targets(services["avatar"])
    assert "/app" not in volume_targets(services["admin"])


def test_a_leftover_docker_hub_username_no_longer_changes_the_image_source():
    # 12/10 前，主機 .env 留著 DOCKERHUB_USERNAME 就會改從那個個人 Docker Hub 拉 image（並由
    # watchtower 自動換版）；現在只認 OPENVMAN_IMAGE_PREFIX，預設公司 GHCR。
    def backend_image(env: dict[str, str]) -> str:
        base = {"COMPOSE_PROFILES": "", "ENV": "prod",
                "DOCKERHUB_USERNAME": "", "OPENVMAN_IMAGE_PREFIX": ""}
        return compose_config({**base, **env})["services"]["backend"]["image"]

    assert backend_image({"DOCKERHUB_USERNAME": "someone-personal"}) == (
        "ghcr.io/createintelligens/openvman-backend:latest"
    )
    assert backend_image({"OPENVMAN_IMAGE_PREFIX": "registry.example/openvman"}) == (
        "registry.example/openvman/openvman-backend:latest"
    )


def test_dev_compose_restores_worktree_mounts_and_disables_watchtower():
    config = compose_config(
        {
            "COMPOSE_PROFILES": "embedding",
            "DOCKERHUB_USERNAME": "",
            "OPENVMAN_IMAGE_PREFIX": "",
            "ENV": "prod",
            "PORT": "18786",
            "HTTPS_PORT": "18787",
        },
        ("docker-compose.yml", "docker-compose.dev.yml"),
    )
    services = config["services"]

    assert "watchtower" not in services
    assert services["admin"].get("image") is None
    assert services["admin"]["build"]["target"] == "dev"
    assert services["backend"]["environment"]["ENV"] == "dev"
    assert services["api"]["environment"]["ENV"] == "dev"
    assert services["gateway-worker"]["environment"]["ENV"] == "dev"
    assert "/app/app" in volume_targets(services["backend"])
    assert "/app" in volume_targets(services["api"])
    assert "/app" in volume_targets(services["avatar"])
    assert "/app/node_modules" in volume_targets(services["avatar"])
    assert "/app" in volume_targets(services["admin"])
    assert "/app/node_modules" in volume_targets(services["admin"])
    assert "/etc/nginx/http.d" in volume_targets(services["admin"])
    published_ports = {
        port["target"]: port["published"]
        for port in services["admin"]["ports"]
    }
    assert published_ports == {80: "18786", 443: "18787"}
    for service_name in (
        "admin",
        "api",
        "avatar",
        "backend",
        "embedding",
        "gateway-worker",
    ):
        assert services[service_name]["labels"][
            "com.centurylinklabs.watchtower.enable"
        ] == "false"


def test_direct_compose_routes_local_gpu_services():
    config = compose_config(
        {
            "COMPOSE_PROFILES": "embedding,vlm",
            "EMBEDDING_SERVICE_URL": "",
            "GATEWAY_INTERNAL_TOKEN": "test-internal-token",
            "TTS_INDEXTTS_URL": "",
            "VISION_LLM_API_KEY": "",
            "VISION_LLM_BASE_URL": "http://vlm:8000/v1",
        },
    )
    services = config["services"]

    assert "embedding" in services
    assert "vlm" in services
    assert "index-tts-vllm" not in services
    assert services["api"]["environment"]["EMBEDDING_SERVICE_URL"] == (
        "http://embedding:8009"
    )
    assert services["backend"]["environment"]["VISION_LLM_API_KEY"] == (
        "test-internal-token"
    )
    assert services["vlm"]["environment"]["VLLM_API_KEY"] == (
        "test-internal-token"
    )


def test_direct_compose_routes_external_gpu_services_without_local_profiles():
    config = compose_config(
        {
            "COMPOSE_PROFILES": "",
            "EMBEDDING_SERVICE_URL": "http://shared-gpu:8009",
            "GATEWAY_INTERNAL_TOKEN": "test-internal-token",
            "TTS_INDEXTTS_URL": "http://shared-gpu:8011",
            "VISION_LLM_API_KEY": "external-vlm-token",
            "VISION_LLM_BASE_URL": "http://shared-gpu:8000/v1",
        },
    )
    services = config["services"]

    assert "embedding" not in services
    assert "vlm" not in services
    assert "index-tts-vllm" not in services
    assert services["api"]["environment"]["EMBEDDING_SERVICE_URL"] == (
        "http://shared-gpu:8009"
    )
    assert services["backend"]["environment"]["TTS_INDEXTTS_URL"] == (
        "http://shared-gpu:8011"
    )
    assert services["backend"]["environment"]["VISION_LLM_API_KEY"] == (
        "external-vlm-token"
    )


def test_second_indextts_server_reaches_backend_and_gateway_worker():
    services = compose_config({
        "TTS_INDEXTTS_URL": "http://shared-gpu:8011",
        "TTS_INDEXTTS_NURSE_URL": "http://nurse-tts:8001",
    })["services"]

    for service_name in ("backend", "gateway-worker"):
        environment = services[service_name]["environment"]
        assert environment["TTS_INDEXTTS_URL"] == "http://shared-gpu:8011"
        assert environment["TTS_INDEXTTS_NURSE_URL"] == "http://nurse-tts:8001"
        # 沒設時展開成 hayley，不能是空字串。
        assert environment["TTS_INDEXTTS_NURSE_DEFAULT_CHARACTER"] == "hayley"


def test_chat_workers_share_data_without_inheriting_admin_gpu():
    services = compose_config({
        "COMPOSE_PROFILES": "",
        "BRAIN_CHAT_URL": None,
        "BRAIN_WORKERS": "",
    })["services"]
    admin = services["api"]
    chat = services["api-chat"]

    assert admin["environment"]["BRAIN_ROLE"] == "admin"
    assert admin["environment"]["BRAIN_WORKERS"] == "1"
    assert chat["environment"]["BRAIN_ROLE"] == "chat"
    assert chat["environment"]["BRAIN_WORKERS"] == "16"
    assert chat["environment"]["ENV"] == "prod"
    assert chat["environment"]["SESSION_BACKUP_ENABLED"] == "false"
    assert chat["environment"]["DREAMING_ENABLED"] == "false"
    assert chat["image"] == admin["image"]
    assert chat["healthcheck"] == admin["healthcheck"]
    assert not chat.get("deploy", {}).get("resources", {}).get("reservations")
    assert not chat.get("ports")
    assert "/app" not in volume_targets(chat)
    for target in ("/data", "/skills", "/contracts"):
        admin_mount = next(v for v in admin["volumes"] if v["target"] == target)
        chat_mount = next(v for v in chat["volumes"] if v["target"] == target)
        assert admin_mount["source"] == chat_mount["source"]
    for service in (admin, chat):
        assert service["environment"]["BRAIN_COORDINATION_DIR"] == (
            "/data/.coordination"
        )
        assert service["labels"]["com.centurylinklabs.watchtower.enable"] == "true"
    assert chat["depends_on"]["api"]["condition"] == "service_healthy"
    for name in ("backend", "gateway-worker"):
        assert services[name]["environment"]["BRAIN_CHAT_URL"] == (
            "http://api-chat:8100"
        )
        for dependency in ("api", "api-chat"):
            assert services[name]["depends_on"][dependency]["condition"] == (
                "service_healthy"
            )


def test_explicit_empty_chat_url_rolls_back_without_changing_admin_workers():
    services = compose_config({
        "BRAIN_CHAT_URL": "",
        "BRAIN_WORKERS": "8",
    })["services"]
    assert services["api"]["environment"]["BRAIN_WORKERS"] == "1"
    assert services["api-chat"]["environment"]["BRAIN_WORKERS"] == "8"
    for name in ("backend", "gateway-worker"):
        assert services[name]["environment"]["BRAIN_CHAT_URL"] == ""


def test_dev_chat_keeps_workers_source_mounts_and_disables_watchtower():
    services = compose_config(
        {"COMPOSE_PROFILES": "", "BRAIN_WORKERS": "4"},
        ("docker-compose.yml", "docker-compose.dev.yml"),
    )["services"]
    admin = services["api"]
    chat = services["api-chat"]
    assert admin["environment"]["ENV"] == "dev"
    assert admin["environment"]["BRAIN_WORKERS"] == "1"
    assert chat["environment"]["ENV"] == "prod"
    assert chat["environment"]["BRAIN_ROLE"] == "chat"
    assert chat["environment"]["BRAIN_WORKERS"] == "4"
    for target in ("/app", "/data", "/skills", "/contracts"):
        admin_mount = next(v for v in admin["volumes"] if v["target"] == target)
        chat_mount = next(v for v in chat["volumes"] if v["target"] == target)
        assert admin_mount["source"] == chat_mount["source"]
    assert chat["labels"]["com.centurylinklabs.watchtower.enable"] == "false"
    assert not chat.get("deploy", {}).get("resources", {}).get("reservations")
    assert not chat.get("ports")
