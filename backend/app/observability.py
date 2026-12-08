"""TTS routing observability — metrics and structured logging."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import defaultdict, deque
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

_logger = logging.getLogger("tts_router")
if not _logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Lightweight metrics store (mirrors brain/api/safety/observability.py)
# ---------------------------------------------------------------------------

_metrics_lock = Lock()
_counters: dict[str, int] = defaultdict(int)
_TIMING_HISTORY_LIMIT = 256
_HTTP_METRICS_SKIP_ENDPOINTS = frozenset({
    "/healthz",
    "/metrics",
    "/metrics/prometheus",
    "/api/v1/health",
    "/api/v1/metrics",
})


def _new_timing_bucket() -> dict[str, Any]:
    return {
        "count": 0,
        "sum_ms": 0.0,
        "max_ms": 0.0,
        "history": deque(maxlen=_TIMING_HISTORY_LIMIT),
    }


_timings: dict[str, dict[str, Any]] = defaultdict(_new_timing_bucket)
# 只留最近的事件；以前無上限，長時間運作會一直長。
_events: deque[dict[str, Any]] = deque(maxlen=1000)

# Backend 開多個 process 時（docker/start-backend-container.sh 設 BACKEND_METRICS_DIR），
# 每個 process 把計數與耗時寫進自己的分片，讀的時候全部加總。
_shards: Any = None
_shards_ready = False


def _metric_shards() -> Any:
    global _shards, _shards_ready
    if not _shards_ready:
        directory = os.environ.get("BACKEND_METRICS_DIR", "").strip()
        if directory:
            from app.multiprocess_metrics import MetricShards

            _shards = MetricShards(Path(directory))
        _shards_ready = True
    return _shards

# ---------------------------------------------------------------------------
# Prometheus metrics registry (bridge alongside existing in-memory store)
# ---------------------------------------------------------------------------

_prom_ttfb_ms = Histogram(
    "vman_ttfb_ms",
    "Time to first audio byte (ms)",
    buckets=[10, 25, 50, 100, 250, 500, 1000, 2500, 5000],
)
_prom_tts_latency_ms = Histogram(
    "vman_tts_latency_ms",
    "TTS provider end-to-end latency (ms)",
    buckets=[50, 100, 250, 500, 1000, 2500, 5000, 10000],
)
_prom_active_sessions = Gauge(
    "vman_active_sessions", "Active WebSocket sessions", multiprocess_mode="livesum",
)
_prom_error_total = Counter("vman_error_total", "Total errors")
# 備援只記起訖兩端；原因字串種類不固定，放 log（tts_fallback_hop 事件）不放 label。
_prom_tts_fallback_hops_total = Counter(
    "vman_tts_fallback_hops_total",
    "TTS requests handed from one route to the next",
    ["from_target", "to_target"],
)
_prom_tts_chain_exhausted_total = Counter(
    "vman_tts_chain_exhausted_total", "TTS requests that failed on every route",
)
_prom_http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["endpoint", "method", "status_code"],
)
_prom_ws_disconnect_total = Counter("live_ws_disconnect_total", "WebSocket disconnections", ["reason"])
_prom_ws_errors_total = Counter("live_ws_errors_total", "WebSocket errors", ["error_type"])
_prom_ws_reconnect_total = Counter("live_ws_reconnect_total", "WebSocket reconnections")


def _request_id() -> str:
    from app.upstream_guard import current_request_id

    return current_request_id()


def log_event(event: str, **fields: Any) -> None:
    """Emit a structured log line and store the event."""
    entry = {"event": event, **fields}
    _logger.info(json.dumps(entry, ensure_ascii=False, default=str))
    with _metrics_lock:
        _events.append(entry)


def increment_counter(name: str, amount: int = 1) -> None:
    with _metrics_lock:
        _counters[name] += amount
    if (shards := _metric_shards()) is not None:
        shards.record(name, (), "counter", amount)


def record_timing(name: str, value_ms: float) -> None:
    with _metrics_lock:
        bucket = _timings[name]
        bucket["count"] += 1
        bucket["sum_ms"] += value_ms
        bucket["max_ms"] = max(bucket["max_ms"], value_ms)
        bucket["history"].append(value_ms)
    if (shards := _metric_shards()) is not None:
        shards.record(name, (), "timing", value_ms)


def _percentile(sorted_values: list[float], p: float) -> float | None:
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def _timing_summary(bucket: dict[str, Any]) -> dict[str, Any]:
    count = int(bucket["count"])
    sum_ms = bucket["sum_ms"]
    values = list(bucket["history"])
    summary = {
        "count": count,
        "sum_ms": sum_ms,
        "avg_ms": round(sum_ms / count, 2) if count else 0.0,
        "min": None,
        "max_ms": bucket["max_ms"],
        "p50": None,
        "p95": None,
        "p99": None,
    }

    if not values:
        return summary

    sorted_values = sorted(values)
    return summary | {
        "min": sorted_values[0],
        "p50": _percentile(sorted_values, 0.50),
        "p95": _percentile(sorted_values, 0.95),
        "p99": _percentile(sorted_values, 0.99),
    }


def get_metrics_snapshot() -> dict[str, Any]:
    """Return a copy of all counters, timings, and events."""
    with _metrics_lock:
        snapshot = {
            "counters": dict(_counters),
            "timings": {k: _timing_summary(v) for k, v in _timings.items()},
            "events": list(_events),
        }
    shards = _metric_shards()
    if shards is None:
        return snapshot
    # 多 process：次數、總和、最大值是全部 process 加總；百分位數、事件與
    # 直接設定的值（例如 live_active_sessions）只有回應這次請求的 process。
    counters, timings = shards.read()
    merged = dict(snapshot["counters"])
    merged.update({name: value for (name, _labels), value in counters.items()})
    snapshot["counters"] = merged
    for (name, _labels), bucket in timings.items():
        local = snapshot["timings"].get(name) or {}
        snapshot["timings"][name] = local | {
            "count": bucket["count"],
            "sum_ms": bucket["sum_ms"],
            "max_ms": bucket["max_ms"],
            "avg_ms": round(bucket["sum_ms"] / bucket["count"], 2) if bucket["count"] else 0.0,
        }
    snapshot["scope"] = {"totals": "all_processes", "percentiles_and_events": "this_process", "pid": os.getpid()}
    return snapshot


def reset_metrics() -> None:
    """Clear all metrics (for testing)."""
    with _metrics_lock:
        _counters.clear()
        _timings.clear()
        _events.clear()


def get_prometheus_sample_value(metric_name: str) -> float:
    """Return the current Prometheus sample value for an unlabeled metric."""
    payload = generate_latest()
    text = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)
    prefix = f"{metric_name} "

    for line in text.splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix):].strip())

    return 0.0


def build_prometheus_response() -> Response:
    """Wrap the Prometheus exposition payload in a FastAPI response."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        # 多 process：每次抓取把所有 process 的計數加總，不會跳來跳去。
        from prometheus_client import CollectorRegistry, multiprocess

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return Response(content=generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


def normalize_http_metrics_endpoint(request: Request) -> str:
    """Prefer the resolved FastAPI route template over the raw URL path."""
    route_path = getattr(request.scope.get("route"), "path", "")
    return route_path or request.url.path


def should_record_http_metrics(endpoint: str) -> bool:
    """Skip health and metrics endpoints to avoid self-observation noise."""
    return endpoint not in _HTTP_METRICS_SKIP_ENDPOINTS


# ---------------------------------------------------------------------------
# TTS routing metrics helpers
# ---------------------------------------------------------------------------

def record_route_attempt(
    *,
    target: str,
    result: str,
    latency_ms: float,
    reason: str = "",
) -> None:
    """Record a single TTS route attempt."""
    increment_counter(f"tts_route_attempts_total|target={target}|result={result}")
    record_timing(f"tts_provider_latency_ms|{target}|{result}", latency_ms)
    _prom_tts_latency_ms.observe(latency_ms)
    if result == "failure":
        increment_counter(f"tts_provider_failures_total|provider={target}|reason={reason}")
        _prom_error_total.inc()
    log_event(
        "tts_route_attempt",
        target=target,
        result=result,
        latency_s=round(latency_ms / 1000, 3),
        reason=reason,
        request_id=_request_id(),
    )


def record_fallback_hop(
    *,
    from_target: str,
    to_target: str,
    reason: str,
) -> None:
    """Record a fallback hop between routes."""
    increment_counter(
        f"tts_fallback_hops_total|from_target={from_target}"
        f"|to_target={to_target}|reason={reason}"
    )
    _prom_tts_fallback_hops_total.labels(from_target=from_target, to_target=to_target).inc()
    log_event(
        "tts_fallback_hop",
        from_target=from_target,
        to_target=to_target,
        reason=reason,
        request_id=_request_id(),
    )


def record_chain_exhausted(*, final_reason: str, hops: int) -> None:
    """Record that the entire TTS fallback chain was exhausted."""
    increment_counter(f"tts_chain_exhausted_total|final_reason={final_reason}")
    _prom_tts_chain_exhausted_total.inc()
    log_event("tts_chain_exhausted", final_reason=final_reason, hops=hops)


def record_provider_request(*, provider: str, result: str) -> None:
    """Record a provider-level request."""
    increment_counter(f"tts_provider_requests_total|provider={provider}|result={result}")


def record_cache_hit(latency_ms: float) -> None:
    """Record a successful TTS cache lookup."""
    increment_counter("tts_cache_hit")
    record_timing("tts_cache_get_ms", latency_ms)
    log_event("tts_cache_hit", latency_s=round(latency_ms / 1000, 3))


def record_cache_miss(latency_ms: float) -> None:
    """Record a TTS cache miss."""
    increment_counter("tts_cache_miss")
    record_timing("tts_cache_get_ms", latency_ms)
    log_event("tts_cache_miss", latency_s=round(latency_ms / 1000, 3))


def record_cache_store(latency_ms: float) -> None:
    """Record a successful TTS cache write."""
    increment_counter("tts_cache_store")
    record_timing("tts_cache_put_ms", latency_ms)


def record_cache_error(operation: str, error: str) -> None:
    """Record a cache operation failure (operation: 'get' or 'put')."""
    increment_counter("tts_cache_error")
    log_event("tts_cache_error", operation=operation, error=error)


# ---------------------------------------------------------------------------
# Live pipeline metrics helpers
# ---------------------------------------------------------------------------

def set_active_sessions(count: int) -> None:
    """Set the current number of active websocket sessions."""
    with _metrics_lock:
        _counters["live_active_sessions"] = count
    _prom_active_sessions.set(count)


def record_interruption(reason: str = "user") -> None:
    """Record a successful interruption event."""
    increment_counter(f"live_interruptions_total|reason={reason}")
    log_event("live_interruption", reason=reason)


def record_voice_latency(latency_ms: float) -> None:
    """Record user_speak to first-audio latency."""
    record_timing("live_voice_latency_ms", latency_ms)
    _prom_ttfb_ms.observe(latency_ms)
    log_event("live_voice_latency", latency_s=round(latency_ms / 1000, 3))


# ---------------------------------------------------------------------------
# HTTP request metrics helpers
# ---------------------------------------------------------------------------

def record_http_request(*, endpoint: str, method: str, status_code: int, duration_ms: float) -> None:
    """Record an HTTP request with endpoint, method, status code, and duration."""
    increment_counter(f"http_requests_total|endpoint={endpoint}|method={method}|status_code={status_code}")
    record_timing(f"http_request_duration_ms|endpoint={endpoint}|method={method}", duration_ms)
    _prom_http_requests_total.labels(endpoint=endpoint, method=method, status_code=str(status_code)).inc()
    if status_code >= 500:
        increment_counter(f"http_errors_5xx_total|endpoint={endpoint}|method={method}|status_code={status_code}")


# ---------------------------------------------------------------------------
# WebSocket disconnect / reconnect metrics helpers
# ---------------------------------------------------------------------------

def record_ws_disconnect(reason: str = "normal") -> None:
    """Record a WebSocket disconnection."""
    increment_counter(f"live_ws_disconnect_total|reason={reason}")
    _prom_ws_disconnect_total.labels(reason=reason).inc()
    log_event("live_ws_disconnect", reason=reason)


def record_ws_error(error_type: str) -> None:
    """Record an unexpected WebSocket error."""
    increment_counter(f"live_ws_errors_total|error_type={error_type}")
    _prom_ws_errors_total.labels(error_type=error_type).inc()
    _prom_error_total.inc()
    log_event("live_ws_error", error_type=error_type)


def record_ws_reconnect() -> None:
    """Record a WebSocket session reconnect (new session replacing a previous one for same client)."""
    increment_counter("live_ws_reconnect_total")
    _prom_ws_reconnect_total.inc()
    log_event("live_ws_reconnect")
