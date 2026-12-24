"""Shared test fixtures and module stubs for backend tests."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SESSION_JWT_SECRET", "test-session-jwt-secret-for-backend-unit-tests-32")
os.environ.setdefault("AUTH_COOKIE_SECURE", "false")
# 單元測試不能真的連微軟試念；Edge 偵測只在 tests/tts/test_edge_tts_probe.py 用假的合成測。
os.environ.setdefault("TTS_EDGE_PROBE_INTERVAL_SECONDS", "0")
# 背景健康探測同理：要測的在 tests/test_upstream_timeouts.py 直接呼叫 probe_once。
os.environ.setdefault("UPSTREAM_PROBE_INTERVAL_SECONDS", "0")

# Repo-structure tests read docker-compose.yml / Dockerfile / .env.example from
# the project root. Only the backend subtree is mounted into the container, so
# they can only run on the host.
_REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT_AVAILABLE = (_REPO_ROOT / "docker-compose.yml").is_file()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "requires_repo_root: needs project-root files (host only, not mounted in container)",
    )


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    if REPO_ROOT_AVAILABLE:
        return
    skip = pytest.mark.skip(reason="project root not available (running inside container)")
    for item in items:
        if "requires_repo_root" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _clear_auth_and_config_caches(tmp_path_factory):
    from unittest.mock import patch
    from app.auth.gemini_tts_route import clear_gemini_route_cache
    from app.auth.runtime import get_auth_runtime
    from app.config import get_tts_config

    test_db = str(tmp_path_factory.mktemp("auth") / "accounts.db")
    with patch.dict(
        os.environ,
        {
            "SESSION_JWT_SECRET": "test-session-jwt-secret-for-backend-unit-tests-32",
            "AUTH_DATABASE_PATH": test_db,
            "AUTH_COOKIE_SECURE": "false",
            # bcrypt 12 rounds 一次 0.3 秒；auth 測試建帳號、登入上百次，
            # 這一項就吃掉幾分鐘。4 是 bcrypt 允許的最小值，雜湊格式不變。
            "AUTH_BCRYPT_ROUNDS": "4",
            # 預設會連正式 Clef；單元測試一律關掉，要測的自己打開並 mock 傳輸層。
            "VISION_CLEF_URL": "",
            "CLEF_URL": "",
            "TTS_HANJI_CONVERT_URL": "",
            "TTS_HANJI_CONVERT_ENABLED": "false",
            # 共用的 Gemini 金鑰（環境變數或 backend/.env）會讓 Gemini 語音直連變成
            # 可用，測試就會真的打 Google。要測的自己帶：用 GEMINI_API_KEY= 傳，
            # 以欄位名稱 gemini_api_key= 傳會被這裡的環境變數蓋掉。
            "GEMINI_API_KEY": "",
        },
        clear=False,
    ):
        get_tts_config.cache_clear()
        get_auth_runtime.cache_clear()
        clear_gemini_route_cache()
        yield
        get_tts_config.cache_clear()
        # 每個 runtime 開著 5 個檔案；不關的話，全套跑到後面會超過容器的開檔上限。
        if get_auth_runtime.cache_info().currsize:
            get_auth_runtime().database.close()
        get_auth_runtime.cache_clear()
        clear_gemini_route_cache()

# ---------------------------------------------------------------------------
# Stub heavy external dependencies that are not installed in test env
# ---------------------------------------------------------------------------

sys.modules.setdefault("boto3", types.ModuleType("boto3"))
sys.modules.setdefault("edge_tts", types.ModuleType("edge_tts"))

_fake_tts_mod = types.ModuleType("google.cloud.texttospeech")
_fake_tts_mod.TextToSpeechClient = MagicMock  # type: ignore[attr-defined]
_fake_tts_mod.SynthesisInput = MagicMock  # type: ignore[attr-defined]
_fake_tts_mod.VoiceSelectionParams = MagicMock  # type: ignore[attr-defined]
_fake_tts_mod.AudioConfig = MagicMock  # type: ignore[attr-defined]
_fake_tts_mod.AudioEncoding = types.SimpleNamespace(LINEAR16="LINEAR16")  # type: ignore[attr-defined]
sys.modules.setdefault("google", types.ModuleType("google"))
sys.modules.setdefault("google.cloud", types.ModuleType("google.cloud"))
sys.modules.setdefault("google.cloud.texttospeech", _fake_tts_mod)

# Stub AnyDoc when its native Python binding is not installed in the test env.
try:
    import anydoc  # noqa: F401
except ImportError:
    _fake_anydoc = types.ModuleType("anydoc")
    _fake_anydoc.to_markdown = MagicMock(return_value="")  # type: ignore[attr-defined]
    sys.modules.setdefault("anydoc", _fake_anydoc)

# Stub openai if not installed
try:
    import openai
except ImportError:
    _fake_openai = types.ModuleType("openai")
    _fake_openai.AsyncOpenAI = MagicMock  # type: ignore[attr-defined]
    _fake_openai.OpenAI = MagicMock  # type: ignore[attr-defined]
    sys.modules.setdefault("openai", _fake_openai)

# Stub pytesseract (may not be installed in test env)
_fake_pytesseract = types.ModuleType("pytesseract")
_fake_pytesseract.image_to_string = MagicMock(return_value="")  # type: ignore[attr-defined]
sys.modules.setdefault("pytesseract", _fake_pytesseract)

# Stub PIL/Pillow only when it is missing: upload validation reads real image
# headers through it, so a stub would hide size/format checks.
try:
    import PIL.Image  # noqa: F401
except ImportError:
    _fake_pil = types.ModuleType("PIL")
    _fake_pil_image = types.ModuleType("PIL.Image")
    _fake_pil_image.open = MagicMock()  # type: ignore[attr-defined]
    _fake_pil.Image = _fake_pil_image  # type: ignore[attr-defined]
    sys.modules.setdefault("PIL", _fake_pil)
    sys.modules.setdefault("PIL.Image", _fake_pil_image)

# Stub readability (may not be installed in test env)
_fake_readability = types.ModuleType("readability")
_fake_readability.Document = MagicMock  # type: ignore[attr-defined]
sys.modules.setdefault("readability", _fake_readability)


def _install_fake_prometheus_client() -> None:
    if "prometheus_client" in sys.modules:
        return

    module = types.ModuleType("prometheus_client")
    module.CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"
    _metrics: dict[str, "_FakeMetric"] = {}

    class CollectorRegistry:
        def __init__(self) -> None:
            self.metrics: dict[str, "_FakeMetric"] = {}

    class _FakeMetricChild:
        def __init__(self, metric: "_FakeMetric", labels: tuple[tuple[str, str], ...]) -> None:
            self._metric = metric
            self._labels = labels

        def inc(self, amount: float = 1.0) -> None:
            self._metric._values[self._labels] = self._metric._values.get(self._labels, 0.0) + amount

        def observe(self, value: float) -> None:
            key = ("sum",) + self._labels
            count_key = ("count",) + self._labels
            self._metric._values[key] = self._metric._values.get(key, 0.0) + value
            self._metric._values[count_key] = self._metric._values.get(count_key, 0.0) + 1.0

        def set(self, value: float) -> None:
            self._metric._values[self._labels] = value

    class _FakeMetric:
        def __init__(
            self,
            name: str,
            _doc: str,
            labelnames: list[str] | tuple[str, ...] | None = None,
            *,
            registry: CollectorRegistry | None = None,
            **_kwargs,
        ) -> None:
            self._name = name
            self._labelnames = tuple(labelnames or ())
            self._values: dict[tuple[tuple[str, str], ...] | tuple[object, ...], float] = {}
            if registry is None:
                _metrics[name] = self
            else:
                registry.metrics[name] = self

        def labels(self, *args, **kwargs) -> _FakeMetricChild:
            if kwargs:
                labels = tuple((name, str(kwargs[name])) for name in self._labelnames)
            else:
                labels = tuple((name, str(value)) for name, value in zip(self._labelnames, args, strict=False))
            return _FakeMetricChild(self, labels)

        def inc(self, amount: float = 1.0) -> None:
            self.labels().inc(amount)

        def observe(self, value: float) -> None:
            self.labels().observe(value)

        def set(self, value: float) -> None:
            self.labels().set(value)

    def _escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    def _render_line(name: str, labels: tuple[tuple[str, str], ...], value: float) -> str:
        if not labels:
            return f"{name} {value}"
        rendered = ",".join(f'{key}="{_escape(val)}"' for key, val in labels)
        return f"{name}{{{rendered}}} {value}"

    def generate_latest(registry: CollectorRegistry | None = None) -> bytes:
        lines: list[str] = []
        metrics = registry.metrics if registry is not None else _metrics
        for name, metric in metrics.items():
            for labels, value in metric._values.items():
                if labels and labels[0] in {"sum", "count"}:
                    suffix, *rest = labels
                    lines.append(_render_line(f"{name}_{suffix}", tuple(rest), value))
                else:
                    lines.append(_render_line(name, labels, value))
        return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")

    module.CollectorRegistry = CollectorRegistry
    module.Counter = _FakeMetric
    module.Gauge = _FakeMetric
    module.Histogram = _FakeMetric
    module.generate_latest = generate_latest
    sys.modules["prometheus_client"] = module


_install_fake_prometheus_client()

# Note: yaml (pyyaml) is not stubbed — tests that need it should install it or mock locally


@pytest.fixture(autouse=True)
def _reset_upstream_breakers():
    """Breakers live per process; one test's failing fake must not cool the next test's engine."""
    from app.upstream_guard import (
        ASR_BREAKER,
        TTS_BREAKER,
        clear_recent_attempts,
        clear_request_id,
        set_tts_chain_end,
    )

    from app.upstream_probe import reset_probe_state

    reset_probe_state()
    clear_request_id()
    set_tts_chain_end(None)
    TTS_BREAKER.reset()
    ASR_BREAKER.reset()
    clear_recent_attempts()
    yield
    TTS_BREAKER.reset()
    ASR_BREAKER.reset()
