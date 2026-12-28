"""The gnm worker opens pictures people upload, so it sees its own folders and nothing else of ``data/``."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    class Loader(yaml.SafeLoader):
        pass

    Loader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node, deep=True))
    Loader.add_constructor("!reset", lambda loader, node: None)
    return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader)["services"]["gnm-pipeline"]


def test_it_sees_the_jobs_and_the_models_only():
    mounts = {volume["target"]: volume["source"] for volume in _load("docker-compose.yml")["volumes"]}
    assert mounts == {
        "/data/avatar-jobs/gnm": "./data/avatar-jobs/gnm",
        "/models": "${GNM_MODELS_DIR:-./data/gnm-models}",
    }


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.dev.yml"])
def test_it_is_not_given_the_keys_of_the_site_nor_more_folders(name):
    service = _load(name)
    assert "env_file" not in service, ".env 有全站的金鑰"
    if name != "docker-compose.yml":
        assert "volumes" not in service


def test_docker_does_not_make_a_folder_nobody_can_write_to():
    prepared = (ROOT / "scripts/ensure-data-dirs.sh").read_text(encoding="utf-8")
    for volume in _load("docker-compose.yml")["volumes"]:
        assert volume["bind"]["create_host_path"] is False, volume["target"]
    for folder in ("data/avatar-jobs", "data/avatar-jobs/gnm", "data/gnm-models"):
        assert f'"{folder}"' in prepared


def test_the_backend_puts_the_photos_where_the_worker_looks():
    source = (ROOT / "backend/app/avatar/jobs.py").read_text(encoding="utf-8")
    assert 'Path(get_tts_config().avatar_jobs_dir) / "gnm"' in source
    assert "AVATAR_JOBS_DIR=/data/avatar-jobs\n" in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
