"""
Tests for the autolog dispatch worker in bot/autolog/dispatch.py
(no Discord connection, no network — dispatch_batch is stubbed).

The websocket queue processor awaits handle_ws_replays, so any Discord work
left inline stops the bot from reading new replays. These tests hold the
contract that keeps ingest free of that: queueing a batch returns at once,
batches that pile up during a slow send are merged into one guild-mapping
pass, and a failed batch does not kill the worker.

Usage:
    pytest tests/test_dispatch_worker.py
"""
import asyncio

import pytest

from bot.autolog import dispatch


@pytest.fixture(autouse=True)
def _restore_autolog():
    real_dispatch_batch = dispatch.dispatch_batch
    yield
    _reset_worker()
    dispatch.dispatch_batch = real_dispatch_batch


def _reset_worker():
    """Drop any pending batches and any task left by a previous test."""
    if dispatch._dispatch_worker_task is not None:
        dispatch._dispatch_worker_task.cancel()
    dispatch._dispatch_worker_task = None
    dispatch._dispatch_wakeup = None
    dispatch._pending_batches.clear()


class DispatchSpy:
    """Stands in for dispatch_batch; records each batch and can stall on demand."""

    def __init__(self, gate: asyncio.Event | None = None, fail_first: bool = False):
        self.gate = gate
        self.fail_first = fail_first
        self.batches: list[list[str]] = []
        self.started = asyncio.Event()

    async def __call__(self, games, squadrons_json):
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        self.batches.append([g["sessionIdHex"] for g in games])
        if self.fail_first and len(self.batches) == 1:
            raise RuntimeError("simulated Discord failure")


def _games(*session_ids):
    return [{"sessionIdHex": sid} for sid in session_ids]


async def test_queueing_does_not_wait_for_discord():
    """queue_batch_for_dispatch must return while the send is still running."""
    _reset_worker()
    gate = asyncio.Event()
    spy = DispatchSpy(gate=gate)
    dispatch.dispatch_batch = spy

    dispatch.queue_batch_for_dispatch(_games("aaa"), {})
    await spy.started.wait()  # worker is inside dispatch_batch, blocked on the gate

    # Ingest carries on: a second batch queues without waiting on the first.
    dispatch.queue_batch_for_dispatch(_games("bbb"), {})
    assert spy.batches == [], "dispatch finished early; the gate should still hold it"

    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert spy.batches[0] == ["aaa"], f"first batch was {spy.batches}"


async def test_batches_queued_during_a_send_are_merged():
    """build_hex_plus_guild walks every guild, so a backlog must merge into one pass."""
    _reset_worker()
    gate = asyncio.Event()
    spy = DispatchSpy(gate=gate)
    dispatch.dispatch_batch = spy

    dispatch.queue_batch_for_dispatch(_games("aaa"), {})
    await spy.started.wait()

    dispatch.queue_batch_for_dispatch(_games("bbb"), {})
    dispatch.queue_batch_for_dispatch(_games("ccc", "ddd"), {})

    gate.set()
    for _ in range(20):
        await asyncio.sleep(0)
        if len(spy.batches) >= 2:
            break

    assert spy.batches[0] == ["aaa"], f"first batch was {spy.batches[0]}"
    assert spy.batches[1] == ["bbb", "ccc", "ddd"], f"second batch was {spy.batches[1]}"


async def test_worker_survives_a_failed_batch():
    """One bad batch must not stop every later scoreboard."""
    _reset_worker()
    spy = DispatchSpy(fail_first=True)
    dispatch.dispatch_batch = spy

    dispatch.queue_batch_for_dispatch(_games("aaa"), {})
    for _ in range(20):
        await asyncio.sleep(0)
        if spy.batches:
            break

    dispatch.queue_batch_for_dispatch(_games("bbb"), {})
    for _ in range(20):
        await asyncio.sleep(0)
        if len(spy.batches) >= 2:
            break

    assert spy.batches == [["aaa"], ["bbb"]], f"batches were {spy.batches}"
    assert not dispatch._dispatch_worker_task.done(), "worker died on a failed batch"


async def test_backlog_is_reported():
    """A dispatch that falls behind must be visible, since ingest no longer waits."""
    _reset_worker()
    gate = asyncio.Event()
    spy = DispatchSpy(gate=gate)
    dispatch.dispatch_batch = spy

    dispatch.queue_batch_for_dispatch(_games("aaa"), {})
    await spy.started.wait()
    dispatch.queue_batch_for_dispatch(_games("bbb", "ccc"), {})

    from bot.services import health
    backlog = health._health_state["autolog_backlog"]
    assert backlog["pending_batches"] == 1, backlog
    assert backlog["pending_games"] == 2, backlog
    assert backlog["oldest_wait_seconds"] >= 0, backlog

    gate.set()
    for _ in range(20):
        await asyncio.sleep(0)
        if len(spy.batches) >= 2:
            break


async def test_empty_batch_is_not_queued():
    _reset_worker()
    spy = DispatchSpy()
    dispatch.dispatch_batch = spy

    dispatch.queue_batch_for_dispatch([], {})
    await asyncio.sleep(0)
    assert dispatch._dispatch_worker_task is None, "empty batch started a worker"
    assert spy.batches == []
