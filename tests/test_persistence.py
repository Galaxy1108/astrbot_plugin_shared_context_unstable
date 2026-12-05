"""Persistence: write coalescing, flush on unload and failure handling."""

import asyncio

import pytest

import main as plugin
from support import BOT, FakeEvent, make_plugin, run

SELF = f"{BOT}:FriendMessage:1"


@pytest.fixture
def fast_window(monkeypatch):
    """Shrink the debounce window so tests do not sleep for seconds."""
    monkeypatch.setattr(plugin, "PERSIST_DELAY_SECONDS", 0.05)
    return 0.05


def test_writes_are_coalesced(fast_window):
    writes = []

    async def capture(key, value):
        writes.append(value)

    async def scenario():
        plg = make_plugin()
        plg.put_kv_data = capture
        event = FakeEvent(SELF)
        for index in range(20):
            await plg._record(event, f"message {index}")

        assert writes == [], "writes must not happen synchronously per message"
        await asyncio.sleep(0.2)
        return plg

    run(scenario())

    assert len(writes) == 1
    assert len(writes[0][BOT]) == 20


def test_new_message_after_flush_writes_again(fast_window):
    writes = []

    async def capture(key, value):
        writes.append(value)

    async def scenario():
        plg = make_plugin()
        plg.put_kv_data = capture
        event = FakeEvent(SELF)
        await plg._record(event, "a")
        await asyncio.sleep(0.2)
        await plg._record(event, "b")
        await asyncio.sleep(0.2)

    run(scenario())

    assert len(writes) == 2
    assert len(writes[1][BOT]) == 2


def test_terminate_flushes_pending(fast_window):
    writes = []

    async def capture(key, value):
        writes.append(value)

    async def scenario():
        plg = make_plugin()
        plg.put_kv_data = capture
        await plg._record(FakeEvent(SELF), "a")
        assert writes == []
        await plg.terminate()
        return plg

    plg = run(scenario())

    assert len(writes) == 1
    assert plg._persist_task is None
    assert plg._persist_pending is False


def test_terminate_is_safe_without_pending_writes(fast_window):
    writes = []

    async def capture(key, value):
        writes.append(value)

    async def scenario():
        plg = make_plugin()
        plg.put_kv_data = capture
        await plg.terminate()
        return plg

    run(scenario())

    assert writes == []


def test_write_failure_keeps_pending_and_retries_on_terminate(fast_window):
    calls = []

    async def flaky(key, value):
        calls.append(value)
        if len(calls) == 1:
            raise OSError("disk full")

    async def scenario():
        plg = make_plugin()
        plg.put_kv_data = flaky
        await plg._record(FakeEvent(SELF), "a")
        await asyncio.sleep(0.2)
        assert plg._persist_pending is True
        assert len(calls) == 1, "a failing write must not spin"
        await plg.terminate()
        return plg

    plg = run(scenario())

    assert len(calls) == 2
    assert plg._persist_pending is False


def test_pool_is_bounded_by_max_messages():
    async def scenario():
        plg = make_plugin(max_messages=5)
        event = FakeEvent(SELF)
        for index in range(12):
            await plg._record(event, f"message {index}")
        return plg

    plg = run(scenario())

    assert len(plg._pools[BOT]) == 5
    assert plg._pools[BOT][-1]["text"].endswith("message 11")


def test_initialize_restores_pool_and_sequence():
    async def scenario():
        plg = make_plugin()
        plg.kv_store[plugin.KV_POOLS_KEY] = {
            BOT: [
                {"umo": SELF, "text": "old", "ts": 1, "seq": 7},
                {"umo": SELF, "text": "older", "ts": 2, "seq": 3},
            ]
        }
        await plg.initialize()
        return plg

    plg = run(scenario())

    assert len(plg._pools[BOT]) == 2
    assert plg._seq[BOT] == 7, "sequence must resume above the persisted max"


def test_initialize_tolerates_corrupt_data():
    async def scenario():
        plg = make_plugin()
        plg.kv_store[plugin.KV_POOLS_KEY] = {"bad": "not-a-list"}
        await plg.initialize()
        return plg

    plg = run(scenario())

    assert not plg._pools
