"""Regression tests for HTTPS support on the nginx edge proxy."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

pytestmark = pytest.mark.requires_repo_root

ROOT = Path(__file__).resolve().parents[3]


def test_admin_compose_exposes_https_port_and_cert_mount():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert '"${HTTPS_PORT:-8787}:443"' in compose
    assert "./infra/nginx/certs:/etc/nginx/certs" in compose


def test_admin_nginx_listens_on_https_with_project_cert_paths():
    config = (ROOT / "frontend" / "admin" / "nginx" / "http.d" / "default.conf").read_text(encoding="utf-8")

    assert "listen 443 ssl;" in config
    assert "ssl_certificate /etc/nginx/certs/openvman.crt;" in config
    assert "ssl_certificate_key /etc/nginx/certs/openvman.key;" in config


def test_admin_images_prepare_self_signed_cert_before_nginx_starts():
    dockerfile = (ROOT / "frontend" / "admin" / "Dockerfile").read_text(encoding="utf-8")
    supervisord = (ROOT / "frontend" / "admin" / "supervisord.conf").read_text(encoding="utf-8")
    cert_script = (ROOT / "frontend" / "admin" / "docker" / "ensure-https-cert.sh").read_text(encoding="utf-8")

    assert "openssl" in dockerfile
    assert "EXPOSE 80 443 5173" in dockerfile
    assert "EXPOSE 80 443" in dockerfile
    assert "ensure-https-cert" in supervisord
    assert "ensure-https-cert && exec nginx" in dockerfile
    assert "OPENVMAN_TLS_CERT_OWNER" in cert_script
    assert 'chown "$cert_owner"' in cert_script


def test_admin_build_targets_select_dev_or_production_routes():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dev_compose = (ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8")
    workflow = (
        ROOT / ".github" / "workflows" / "docker-publish.yml"
    ).read_text(encoding="utf-8")
    dockerfile = (
        ROOT / "frontend" / "admin" / "Dockerfile"
    ).read_text(encoding="utf-8")
    edge_config = (
        ROOT / "frontend" / "admin" / "nginx" / "http.d" / "default.conf"
    ).read_text(encoding="utf-8")
    dev_routes = (
        ROOT / "frontend" / "admin" / "nginx" / "development.conf"
    ).read_text(encoding="utf-8")
    prod_routes = (
        ROOT / "frontend" / "admin" / "nginx" / "production.conf"
    ).read_text(encoding="utf-8")

    assert "./frontend/admin/nginx:/etc/nginx/http.d" not in compose
    assert "./frontend/admin/nginx/http.d:/etc/nginx/http.d:ro" not in compose
    assert "./frontend/admin/nginx/http.d:/etc/nginx/http.d:ro" in dev_compose
    assert "COPY nginx/ /etc/nginx/http.d/" not in dockerfile
    assert "target: runner" in compose
    assert "target: dev" in dev_compose
    assert "image: !reset null" in dev_compose
    assert "target: runner" in workflow
    assert "include /etc/nginx/admin-routes.conf;" in edge_config
    assert "proxy_pass http://localhost:5173;" in dev_routes
    assert "alias /usr/share/nginx/html/admin/;" in prod_routes
    assert "/@vite/client" not in prod_routes


def test_native_public_proxy_supports_openvman_root_relative_routes():
    config = (ROOT / "infra" / "nginx" / "native" / "146-openvman.conf").read_text(encoding="utf-8")

    assert "location /openvman/" in config
    assert "location ^~ /admin/" in config
    assert "location = /admin/login" in config
    for route in ("admin", "api", "v1", "static", "js", "wasm", "grafana", "vendor"):
        assert route in config
    assert "location = /widget.html" in config
    assert "proxy_pass https://127.0.0.1:8787" in config
    # 退役前綴不得再有自己的 location —— WebSocket 已改走 /api/v1/ws/，
    # SDK 與角色檔案改走 /static/。
    assert "location = /openvman-avatar-sdk.js" not in config
    assert "location = /characters" not in config


def test_vite_hmr_follows_the_browser_https_origin():
    app_vite = (ROOT / "frontend" / "app" / "vite.config.ts").read_text(encoding="utf-8")
    admin_vite = (ROOT / "frontend" / "admin" / "vite.config.ts").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")

    # 不固定 clientPort，讓同一份設定同時支援主機 nginx 443
    # 與區網直連 Docker edge 8787。
    for config in (app_vite, admin_vite):
        assert 'protocol: "wss"' in config
        assert "clientPort:" not in config
        assert "process.env.PUBLIC_HTTPS_PORT" not in config
    assert 'path: "/@vite/hmr"' in app_vite
    assert "PUBLIC_HTTPS_PORT" not in compose
    assert "PUBLIC_HTTPS_PORT" not in env_example


def test_native_vhost_matches_its_template():
    """The deployed vhost must stay renderable from the template.

    146-openvman.conf is what currently runs; the template is what a new
    machine renders. If they drift, a fresh deploy silently loses whatever
    was hand-edited into the live file.
    """
    template = (
        ROOT / "infra" / "nginx" / "native" / "openvman.conf.template"
    ).read_text(encoding="utf-8")
    current = (
        ROOT / "infra" / "nginx" / "native" / "146-openvman.conf"
    ).read_text(encoding="utf-8")

    rendered = template
    for placeholder, value in (
        ("${PUBLIC_DOMAIN}", "146.5gao.ai"),
        (
            "${LETSENCRYPT_DIR}",
            "/home/human/openVman/infra/nginx/certs/letsencrypt",
        ),
        ("${EDGE_UPSTREAM}", "127.0.0.1:8787"),
        ("${ACME_WEBROOT}", "/usr/share/nginx/html"),
    ):
        rendered = rendered.replace(placeholder, value)

    # render-native-nginx.sh 用 envsubst 展開整份範本，開頭的說明註解也會留在
    # 裝上去的檔案裡，所以整份比對，不去掉註解。
    assert "${" not in rendered, "template still has unsubstituted placeholders"
    assert rendered.strip() == current.strip()


def test_public_https_setup_wraps_initial_certificate_nginx_and_cron(tmp_path):
    script = ROOT / "scripts" / "setup-public-https.sh"
    renew_script = ROOT / "scripts" / "renew-letsencrypt.sh"
    source = script.read_text(encoding="utf-8")
    assert os.access(script, os.X_OK)
    assert os.access(renew_script, os.X_OK)
    env = os.environ.copy()
    env.pop("PUBLIC_DOMAIN", None)
    env.pop("LETSENCRYPT_EMAIL", None)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "PUBLIC_DOMAIN=avatar.example.com\n"
        "LETSENCRYPT_EMAIL=ops@example.com\n",
        encoding="utf-8",
    )
    env["OPENVMAN_ENV_FILE"] = str(env_file)

    result = subprocess.run(
        [str(script), "--dry-run"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert "render nginx vhost" in result.stdout
    assert "issue initial Let's Encrypt certificate" in result.stdout
    assert "install and reload host nginx" in result.stdout
    assert "install idempotent renewal cron" in result.stdout
    assert "render-native-nginx.sh" in source
    assert "certbot" in source and "certonly" in source
    assert "nginx" in source and "systemctl" in source
    assert "crontab" in source and "renew-letsencrypt.sh" in source
    assert "cron_begin=" in source and "cron_end=" in source
    assert 'run_root test -s "$FULLCHAIN"' in source
    assert "prepare_nginx_rollback" in source and "nginx_backup" in source
    assert source.index("prepare_nginx_rollback\nrun_root install") < source.index(
        'run_root install -m 0644 "$RENDERED_CONFIG"',
    )
    assert "existing jobs were not changed" in source


@pytest.mark.parametrize("name", ["146-openvman.conf", "openvman.conf.template"])
def test_native_proxy_keeps_grafana_on_the_internal_network(name):
    # 2026-12-07 入侵的入口是公網可達的 Grafana：/grafana 只放內網，/openvman/grafana 關閉。
    import re

    config = (ROOT / "infra" / "nginx" / "native" / name).read_text(encoding="utf-8")
    block = re.search(r"location \^~ /grafana \{(.*?)\n    \}", config, re.S)
    assert block, "/grafana needs its own prefix location ahead of the regex routes"
    rules = [line.strip() for line in block.group(1).splitlines() if line.strip().startswith(("allow", "deny"))]
    assert rules == ["allow 10.9.0.0/24;", "allow 127.0.0.1;", "deny all;"]
    assert re.search(r"location \^~ /openvman/grafana \{\s*return 404;", config)
