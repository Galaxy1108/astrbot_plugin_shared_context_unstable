"""Token budgeting, quiet-period skipping and periodic full refresh."""

import pytest

import main as plugin
from support import (
    BOT,
    FakeEvent,
    block,
    block_lines,
    groups_config,
    inject,
    make_plugin,
    run,
    seed,
)

SELF = f"{BOT}:FriendMessage:1"
PEER = f"{BOT}:FriendMessage:2"


# --- token estimator -------------------------------------------------------


def test_estimator_is_language_aware():
    chinese = "你" * 1000
    english = "a" * 1000

    zh = plugin.estimate_tokens(chinese)
    en = plugin.estimate_tokens(english)

    assert 900 <= zh <= 1100, zh
    assert 200 <= en <= 350, en
    # The whole point: the same character count is ~4x the token cost.
    assert zh > en * 3


def test_estimator_edge_cases():
    assert plugin.estimate_tokens("") == 0
    assert plugin.estimate_tokens("a") == 1
    assert plugin.estimate_tokens("你好") >= 1


# --- token budget ----------------------------------------------------------


def test_token_budget_caps_the_block():
    plg = make_plugin(max_chars=100000, max_tokens=400, include_timestamps=False)
    for index in range(20):
        seed(plg, BOT, f"{BOT}:FriendMessage:{index + 10}", 1, prefix="msg", pad=200)

    req = run(inject(plg, FakeEvent(SELF)))
    text = block(req)

    assert text, "something should still be injected"
    assert plugin.estimate_tokens(text) <= 400


def test_char_ceiling_still_applies():
    """`max_chars` remains a hard cap even when tokens allow more."""
    plg = make_plugin(max_chars=600, max_tokens=100000, include_timestamps=False)
    for index in range(10):
        seed(plg, BOT, f"{BOT}:FriendMessage:{index + 10}", 1, prefix="msg", pad=200)

    req = run(inject(plg, FakeEvent(SELF)))

    assert len(block(req)) <= 600


def test_token_budget_smaller_than_overhead_injects_nothing():
    plg = make_plugin(max_tokens=50)
    seed(plg, BOT, PEER, 3, prefix="msg")
    assert block(run(inject(plg, FakeEvent(SELF)))) == ""


# --- scheme 1: quiet period ------------------------------------------------


def _incremental(**overrides):
    config = {
        "enable_cache_optimization": True,
        "incremental_injection": True,
        "keep_recent": 3,
    }
    config.update(overrides)
    return make_plugin(cache_optimization=config)


def test_quiet_period_injects_nothing():
    plg = _incremental()
    seed(plg, BOT, PEER, 3, prefix="msg")

    first = run(inject(plg, FakeEvent(SELF)))
    assert block(first), "the first request must inject the pool"

    # Nothing new happened: the recent window must not be re-sent every turn.
    for _ in range(3):
        assert block(run(inject(plg, FakeEvent(SELF)))) == ""


def test_quiet_period_can_still_repeat_recent_window():
    plg = _incremental(inject_only_on_change=False)
    seed(plg, BOT, PEER, 3, prefix="msg")

    run(inject(plg, FakeEvent(SELF)))
    again = run(inject(plg, FakeEvent(SELF)))

    assert len(block_lines(again)) == 3, "old behaviour re-sends keep_recent"


def test_new_message_end_quiet_period():
    plg = _incremental()
    seed(plg, BOT, PEER, 2, prefix="old")
    run(inject(plg, FakeEvent(SELF)))
    assert block(run(inject(plg, FakeEvent(SELF)))) == ""

    seed(plg, BOT, PEER, 1, prefix="brand-new")
    req = run(inject(plg, FakeEvent(SELF)))

    assert "brand-new-0" in block(req)


# --- scheme 2: periodic full refresh ---------------------------------------


def test_periodic_refresh_restores_old_records():
    """Without a refresh, incremental mode forgets everything it passed."""
    plg = _incremental(keep_recent=0, refresh_every=2)
    seed(plg, BOT, PEER, 3, prefix="v1")

    first = run(inject(plg, FakeEvent(SELF)))
    assert "v1-0" in block(first)

    # Incremental mode only ships the new batch.
    seed(plg, BOT, PEER, 1, prefix="v2")
    second = run(inject(plg, FakeEvent(SELF)))
    assert "v2-0" in block(second)
    assert "v1-0" not in block(second), "only the delta is sent"

    seed(plg, BOT, PEER, 1, prefix="v3")
    third = run(inject(plg, FakeEvent(SELF)))

    sent = block(third)
    assert "v1-0" in sent and "v2-0" in sent and "v3-0" in sent, (
        "the refresh must bring the whole pool back"
    )


def test_refresh_is_disabled_with_zero():
    plg = _incremental(keep_recent=0, refresh_every=0)
    seed(plg, BOT, PEER, 3, prefix="v1")
    run(inject(plg, FakeEvent(SELF)))

    for index in range(4):
        seed(plg, BOT, PEER, 1, prefix=f"n{index}")
        req = run(inject(plg, FakeEvent(SELF)))
        assert "v1-0" not in block(req)


def test_refresh_does_not_fire_on_silence():
    """A silent session must stay free; the counter waits for real activity."""
    plg = _incremental(keep_recent=0, refresh_every=2)
    seed(plg, BOT, PEER, 2, prefix="v1")
    run(inject(plg, FakeEvent(SELF)))

    for _ in range(6):
        assert block(run(inject(plg, FakeEvent(SELF)))) == ""


# --- token caching ---------------------------------------------------------


def test_record_stores_token_count():
    async def scenario():
        plg = make_plugin()
        await plg._record(FakeEvent(SELF), "hello world")
        return plg

    plg = run(scenario())

    record = plg._pools[BOT][0]
    assert isinstance(record["tok"], int) and record["tok"] > 0
    assert record["tok"] == plugin.estimate_tokens(record["text"])


def test_legacy_records_without_token_count_still_work():
    plg = make_plugin()
    plg._pools[BOT].append(
        {"umo": PEER, "text": "[legacy] hi there", "ts": 1, "seq": 1}
    )
    plg._seq[BOT] = 1

    req = run(inject(plg, FakeEvent(SELF)))
    assert "legacy" in block(req)


@pytest.mark.parametrize("cross", [False, True])
def test_budget_stays_within_limits_when_configured(cross):
    plg = make_plugin(
        max_chars=1000,
        max_tokens=300,
        cache_optimization={"enable_cache_optimization": True},
        **groups_config({"g": [SELF, PEER]}, cross_bot_share=cross),
    )
    seed(plg, BOT, PEER, 10, prefix="msg", pad=100)

    text = block(run(inject(plg, FakeEvent(SELF))))
    assert len(text) <= 1000
    assert plugin.estimate_tokens(text) <= 300
