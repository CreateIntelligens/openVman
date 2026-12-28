import hashlib
import io

import pytest

from pipeline import files


@pytest.fixture
def one(tmp_path, monkeypatch):
    monkeypatch.setenv("GNM_MODELS_DIR", str(tmp_path))
    good = b"the right file"
    monkeypatch.setitem(files.FILES, "one", files.Download("a/b.bin", "https://x.invalid/b", hashlib.sha256(good).hexdigest()))
    return tmp_path / "a/b.bin", good


def test_a_file_is_fetched_once(one):
    path, good = one
    with pytest.raises(FileNotFoundError, match="fetch"):
        files.get("one")
    assert files.fetch("one", lambda _: io.BytesIO(good)) is True
    assert files.get("one") == path and path.read_bytes() == good
    assert files.fetch("one", lambda _: pytest.fail("asked again")) is False


def test_another_file_is_not_kept(one):
    path, good = one
    with pytest.raises(ValueError, match="SHA-256"):
        files.fetch("one", lambda _: io.BytesIO(b"something else"))
    assert not path.exists() and not list(path.parent.iterdir())
    path.write_bytes(b"damaged")
    assert files.fetch("one", lambda _: io.BytesIO(good)) is True


def test_every_download_names_one_version():
    for item in files.FILES.values():
        assert len(item.sha256) == 64
        assert "/main/" not in item.url and "/latest/" not in item.url and "/master/" not in item.url
