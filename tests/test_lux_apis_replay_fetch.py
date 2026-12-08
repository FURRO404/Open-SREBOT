"""The /v1/replays/sort response is a msgpack map of zstd(Envelope) blobs."""

import msgpack
import zstandard as zstd

from bot.gamedata.spectra_protobuf import message_classes  # noqa: E402
from bot.services.stream import replay_from_sort_body


def _blob(replay_id: str, name: str = "Alice", kind: str = "full") -> bytes:
    classes = message_classes(1)
    body = classes["Replay"]() if kind == "full" else classes["LightReplay"]()
    light = body.light if kind == "full" else body
    light.id = replay_id
    player = light.players.add()
    player.uid = "1"
    player.name = name
    envelope = classes["Envelope"](
        schema_version=1, kind=kind, body=body.SerializeToString()
    )
    return zstd.ZstdCompressor().compress(envelope.SerializeToString())


def test_returns_the_replay_for_the_requested_id():
    payload = msgpack.packb({"111": _blob("111"), "222": _blob("222", "Bob")}, use_bin_type=True)

    game = replay_from_sort_body(payload, "222")

    assert game["_id"] == "222"
    assert game["players"]["1"]["name"] == "Bob"


def test_falls_back_to_the_only_entry_when_the_key_does_not_match():
    # The id is echoed as Spectra stores it, which need not be the string we sent.
    payload = msgpack.packb({"463391108263081012": _blob("463391108263081012")}, use_bin_type=True)

    game = replay_from_sort_body(payload, "0x1a2b")

    assert game["_id"] == "463391108263081012"


def test_light_body_decodes_too():
    payload = msgpack.packb({"111": _blob("111", kind="light")}, use_bin_type=True)

    assert replay_from_sort_body(payload, "111")["players"]["1"]["name"] == "Alice"


def test_empty_map_returns_none():
    assert replay_from_sort_body(msgpack.packb({}, use_bin_type=True), "111") is None


def test_garbage_body_returns_none():
    assert replay_from_sort_body(b"not-msgpack-at-all", "111") is None


def test_invalid_envelope_returns_none():
    payload = msgpack.packb({"111": b"\xff\xff\xff"}, use_bin_type=True)

    assert replay_from_sort_body(payload, "111") is None
