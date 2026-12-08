"""The relay gateway end to end: proxying to a live upstream, channel access,
and the outbox-to-websocket relay."""
import asyncio
import json

import pytest
import zstandard as zstd
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

from relay_gateway import keys
from relay_gateway.channels import ChannelConfig, build_channels
from relay_gateway.gateway import create_app
from relay_gateway.keys import KeyStore, hash_token

TOKEN = "test-key"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _upstream_app(seen):
    async def info(request):
        return web.json_response({
            "endpoints": {"GET /api/maps": "maps", "GET /health": "health"},
            "availableEndpoints": ["GET /api/maps", "GET /api/sre/live", "bare"],
        })

    async def echo(request):
        seen.append({"method": request.method, "path": request.path, "query": request.query_string,
                     "auth": request.headers.get("Authorization"), "body": (await request.read()).decode()})
        return web.json_response({"ok": True}, headers={"Connection": "keep-alive", "X-Upstream": "1"})

    app = web.Application()
    app.router.add_get("/api/info", info)
    app.router.add_route("*", "/api/{tail:.*}", echo)
    return app


async def _gateway(tmp_path, upstream_url, channels=None, level="sre"):
    key_file = tmp_path / "relay_keys.json"
    key_file.write_text(json.dumps({hash_token(TOKEN): {"name": "tester", "level": level}}), encoding="utf-8")
    channels = channels or build_channels(tmp_path, sre_upstream=upstream_url)
    client = TestClient(TestServer(create_app(key_store=KeyStore(key_file), channels=channels)))
    await client.start_server()
    return client


async def _upstream():
    seen = []
    server = TestServer(_upstream_app(seen))
    await server.start_server()
    return server, seen


async def test_proxy_passes_method_query_body_and_upstream_token(tmp_path, monkeypatch):
    monkeypatch.setenv("SREBOT_EXTERNAL_UPSTREAM_BEARER_TOKEN", "upstream-secret")
    server, seen = await _upstream()
    client = await _gateway(tmp_path, str(server.make_url("/")))
    try:
        resp = await client.get("/api/sre/maps?season=2026-I&limit=5", headers=AUTH)
        assert resp.status == 200 and (await resp.json()) == {"ok": True}
        assert resp.headers.get("X-Upstream") == "1"
        resp = await client.post("/api/sre/thing", headers=AUTH, data=b'{"a":1}')
        assert resp.status == 200
        assert seen == [
            {"method": "GET", "path": "/api/maps", "query": "season=2026-I&limit=5",
             "auth": "Bearer upstream-secret", "body": ""},
            {"method": "POST", "path": "/api/thing", "query": "", "auth": "Bearer upstream-secret",
             "body": '{"a":1}'},
        ]
    finally:
        await client.close()
        await server.close()


async def test_info_paths_gain_the_channel_prefix(tmp_path):
    server, _ = await _upstream()
    client = await _gateway(tmp_path, str(server.make_url("/")))
    try:
        body = await (await client.get("/api/sre/info", headers=AUTH)).json()
        assert body["endpoints"] == {"GET /api/sre/maps": "maps", "GET /health": "health"}
        assert body["availableEndpoints"] == ["GET /api/sre/maps", "GET /api/sre/live", "bare"]
    finally:
        await client.close()
        await server.close()


async def test_channel_access(tmp_path, monkeypatch):
    monkeypatch.setitem(keys.CHANNELS_FOR_LEVEL, "both", ("sre", "tss"))
    channels = {
        **build_channels(tmp_path, sre_upstream="http://127.0.0.1:1"),
        "tss": ChannelConfig(name="tss", outbox_path=tmp_path / "tss.jsonl", upstream_url=None),
    }
    client = await _gateway(tmp_path, "", channels=channels)
    try:
        assert (await client.get("/api/tss/x", headers=AUTH)).status == 403
        resp = await client.get("/api/sqb/info", headers=AUTH)
        assert resp.status == 404 and "renamed to 'sre'" in (await resp.json())["detail"]
        assert (await client.get("/api/sre/x", headers={"Authorization": "Bearer wrong"})).status == 401
        assert (await client.get("/")).status == 200
    finally:
        await client.close()
    client = await _gateway(tmp_path, "", channels=channels, level="both")
    try:
        assert (await client.get("/api/tss/x", headers=AUTH)).status == 501
    finally:
        await client.close()


async def test_outbox_lines_reach_websocket_clients(tmp_path):
    client = await _gateway(tmp_path, "http://127.0.0.1:1")
    outbox = tmp_path / "external_bridge_outbox.jsonl"
    try:
        ws = await client.ws_connect("/ws/sre", headers=AUTH)
        await asyncio.sleep(0.1)
        envelope = {"type": "replay_batch", "replays": [{"session_id_hex": "abc"}]}
        outbox.write_text("not json\n" + json.dumps(envelope) + "\n", encoding="utf-8")
        msg = await asyncio.wait_for(ws.receive(), timeout=10)
        assert json.loads(zstd.ZstdDecompressor().decompress(msg.data)) == envelope
        assert int((tmp_path / "external_bridge_outbox.offset").read_text()) == outbox.stat().st_size
        await ws.close()

        with pytest.raises(WSServerHandshakeError) as refused:
            await client.ws_connect("/ws/sre")
        assert refused.value.status == 401
    finally:
        await client.close()
