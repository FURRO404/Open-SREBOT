import json
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from relay_gateway.channels import build_channels
from relay_gateway.gateway import create_app
from relay_gateway.keys import KeyStore, hash_token


def _keyfile(tmp_path: Path, tokens: dict[str, dict]) -> Path:
    kf = tmp_path / "relay_keys.json"
    kf.write_text(
        json.dumps({hash_token(t): m for t, m in tokens.items()}), encoding="utf-8"
    )
    return kf


async def _client(tmp_path, tokens) -> TestClient:
    kf = _keyfile(tmp_path, tokens)
    channels = build_channels(tmp_path, sre_upstream="http://127.0.0.1:1")
    app = create_app(key_store=KeyStore(kf), channels=channels)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def test_health_is_open(tmp_path):
    client = await _client(tmp_path, {"k": {"name": "n", "level": "all"}})
    resp = await client.get("/health")
    assert resp.status == 200
    await client.close()


async def test_missing_token_is_401(tmp_path):
    client = await _client(tmp_path, {"k": {"name": "n", "level": "sre"}})
    resp = await client.get("/api/sre/info")
    assert resp.status == 401
    await client.close()


async def test_unknown_channel_is_404(tmp_path):
    client = await _client(tmp_path, {"k": {"name": "n", "level": "sre"}})
    resp = await client.get("/api/tss/info", headers={"Authorization": "Bearer k"})
    assert resp.status == 404
    await client.close()


async def test_sre_proxy_reaches_upstream(tmp_path):
    client = await _client(tmp_path, {"k": {"name": "n", "level": "sre"}})
    resp = await client.get("/api/sre/info", headers={"Authorization": "Bearer k"})
    assert resp.status == 502  # upstream at port 1 is down; the request was proxied
    await client.close()


async def test_whoami_returns_grant(tmp_path):
    client = await _client(tmp_path, {"k": {"name": "cn", "level": "sre"}})
    resp = await client.get("/api/whoami", headers={"Authorization": "Bearer k"})
    assert resp.status == 200
    body = await resp.json()
    assert body == {"name": "cn", "level": "sre", "channels": ["sre"]}
    await client.close()


async def test_ws_rejects_unknown_channel(tmp_path):
    client = await _client(tmp_path, {"k": {"name": "n", "level": "sre"}})
    ws = await client.ws_connect("/ws/tss", headers={"Authorization": "Bearer k"})
    msg = await ws.receive()
    assert msg.type.name in {"CLOSE", "CLOSED", "CLOSING"}
    await client.close()


async def test_dot_segments_cannot_leave_the_api_prefix(tmp_path):
    from yarl import URL

    client = await _client(tmp_path, {"k": {"name": "n", "level": "sre"}})
    for path in ("/api/sre/%2e%2e/health", "/api/sre/..%2F..%2Fhealth", "/api/sre/x/%2e/info"):
        resp = await client.get(URL(path, encoded=True), headers={"Authorization": "Bearer k"})
        assert resp.status == 400, path
    await client.close()
