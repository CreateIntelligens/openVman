"""Unit tests for A2AClient with mocked HTTP transport."""

import json
import httpx
import pytest

from app.gateway.a2a_client import A2AClient, A2ARateLimitError, A2ARateLimiter
from app.gateway.a2a_store import A2ACredentials, compute_key_hash


@pytest.mark.asyncio
async def test_a2a_client_register():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/hub/v1/agents/register"
        assert request.headers.get("X-Hub-Key") == "test-private-circle"
        data = json.loads(request.content.decode())
        assert data["displayName"] == "openVman"
        assert data["providerFamily"] == "openvman"

        resp_body = {
            "identity": {
                "hubId": "public",
                "agentId": "agent-test-123",
                "circleId": "test-private-circle",
                "agentToken": "secret-token-xyz",
                "expiresAt": "2027-01-01T00:00:00Z",
            }
        }
        return httpx.Response(200, json=resp_body)

    mock_transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=mock_transport) as mock_http:
        client = A2AClient(
            hub_url="https://a2a.david888.com",
            hub_key="test-private-circle",
            http_client=mock_http,
        )
        creds = await client.register(display_name="openVman")
        assert creds.agent_id == "agent-test-123"
        assert creds.agent_token == "secret-token-xyz"
        assert creds.circle_id == "test-private-circle"
        assert creds.hub_key_hash == compute_key_hash("test-private-circle")


@pytest.mark.asyncio
async def test_a2a_client_instant_ack():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/hub/v1/agents/agent-123/inbox/42/ack"
        assert request.headers.get("X-Agent-ID") == "agent-123"
        assert request.headers.get("Authorization") == "Bearer secret-abc"
        return httpx.Response(204)

    mock_transport = httpx.MockTransport(handler)
    creds = A2ACredentials(
        agentId="agent-123",
        agentToken="secret-abc",
        circleId="ai360",
        hubUrl="https://a2a.david888.com",
        hubKeyHash=compute_key_hash("ai360"),
    )
    async with httpx.AsyncClient(transport=mock_transport) as mock_http:
        client = A2AClient(
            hub_url="https://a2a.david888.com",
            credentials=creds,
            http_client=mock_http,
        )
        ok = await client.acknowledge_task(sequence=42)
        assert ok is True


@pytest.mark.asyncio
async def test_a2a_client_send_task():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/hub/v1/agents/target-agent/tasks"
        assert request.headers.get("X-Agent-ID") == "agent-123"
        data = json.loads(request.content.decode())
        assert data["message"] == "Hello from openVman"
        assert "taskId" in data
        return httpx.Response(200, json={"status": "QUEUED", "taskId": data["taskId"]})

    mock_transport = httpx.MockTransport(handler)
    creds = A2ACredentials(
        agentId="agent-123",
        agentToken="secret-abc",
        circleId="ai360",
        hubUrl="https://a2a.david888.com",
        hubKeyHash=compute_key_hash("ai360"),
    )
    async with httpx.AsyncClient(transport=mock_transport) as mock_http:
        client = A2AClient(
            hub_url="https://a2a.david888.com",
            credentials=creds,
            http_client=mock_http,
        )
        res = await client.send_task(target_agent_id="target-agent", message="Hello from openVman")
        assert res["status"] == "QUEUED"


@pytest.mark.asyncio
async def test_a2a_client_list_peers():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/hub/v1/agents"
        assert request.url.params.get("state") == "online"
        return httpx.Response(200, json=[
            {"agentId": "peer-1", "displayName": "OpenClaw", "state": "ONLINE"}
        ])

    mock_transport = httpx.MockTransport(handler)
    creds = A2ACredentials(
        agentId="agent-123",
        agentToken="secret-abc",
        circleId="ai360",
        hubUrl="https://a2a.david888.com",
        hubKeyHash=compute_key_hash("ai360"),
    )
    async with httpx.AsyncClient(transport=mock_transport) as mock_http:
        client = A2AClient(
            hub_url="https://a2a.david888.com",
            credentials=creds,
            http_client=mock_http,
        )
        peers = await client.list_peers(state="online")
        assert len(peers) == 1
        assert peers[0]["displayName"] == "OpenClaw"


class _FakeSlidingWindowRedis:
    """In-memory stand-in executing the exact sliding-window semantics of _REDIS_WINDOW_SCRIPT."""

    def __init__(self):
        self.sets: dict[str, dict[str, float]] = {}

    async def eval(self, _script, _numkeys, key, now, window, limit, member):
        moment = float(now)
        window_s = float(window)
        max_calls = int(limit)
        bucket = self.sets.setdefault(key, {})
        for k, score in list(bucket.items()):
            if score <= moment - window_s:
                del bucket[k]
        if len(bucket) >= max_calls:
            oldest = min(bucket.values())
            return str(oldest).encode("utf-8")
        bucket[str(member)] = moment
        return b""

    async def delete(self, key):
        self.sets.pop(key, None)


@pytest.mark.asyncio
async def test_a2a_rate_limiter_single_process_and_reset(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "app.gateway.a2a_client.get_tts_config",
        lambda: SimpleNamespace(backend_workers=1),
    )
    limiter = A2ARateLimiter(max_calls=2, window_seconds=60.0)
    await limiter.acquire()
    await limiter.acquire()
    with pytest.raises(A2ARateLimitError) as exc_info:
        await limiter.acquire()
    assert exc_info.value.retry_after >= 1
    await limiter.reset()
    await limiter.acquire()


@pytest.mark.asyncio
async def test_a2a_rate_limiter_shared_redis_across_workers():
    shared_redis = _FakeSlidingWindowRedis()
    w1 = A2ARateLimiter(max_calls=3, window_seconds=60.0, redis_client=shared_redis, key="hub-a")
    w2 = A2ARateLimiter(max_calls=3, window_seconds=60.0, redis_client=shared_redis, key="hub-a")

    assert await w1.check(now=1000.0) == 0
    assert await w2.check(now=1001.0) == 0
    assert await w1.check(now=1002.0) == 0
    # 4th call from another worker hits shared cap and returns retry_after > 0
    retry_after = await w2.check(now=1003.0)
    assert retry_after > 0
    # Once oldest expires (1000 + 60 = 1060), slot frees up
    assert await w2.check(now=1060.5) == 0


@pytest.mark.asyncio
async def test_a2a_rate_limiter_redis_outage_falls_back_to_local():
    class _BrokenRedis:
        async def eval(self, *args, **kwargs):
            raise ConnectionError("redis down")

    limiter = A2ARateLimiter(max_calls=2, window_seconds=60.0, redis_client=_BrokenRedis(), key="hub-a")
    assert await limiter.check(now=10.0) == 0
    assert await limiter.check(now=11.0) == 0
    assert await limiter.check(now=12.0) > 0


def test_a2a_has_no_default_hub():
    # 沒有預設 hub：A2A 打開時一定要明確設定 A2A_HUB_URL，不會默默連到任何人的個人服務。
    import pytest

    from app.config import TTSRouterConfig
    from app.gateway.a2a_client import A2AClient

    assert TTSRouterConfig(_env_file=None).a2a_hub_url == ""
    with pytest.raises(ValueError, match="A2A_HUB_URL"):
        A2AClient()
