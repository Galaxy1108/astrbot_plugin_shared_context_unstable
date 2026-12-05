"""Sharing topology: groups, cross-bot gating and memoization."""

import json

import pytest

from support import (
    BOT,
    OTHER_BOT,
    FakeEvent,
    groups_config,
    inject,
    make_plugin,
    run,
    seed,
)

SELF = f"{BOT}:FriendMessage:1"
PEER = f"{BOT}:FriendMessage:2"


@pytest.mark.parametrize(
    ("out_mode", "cross", "sees_other_bot", "sees_same_bot"),
    [
        ("isolate", False, False, False),
        ("isolate", True, False, False),
        ("bot", False, False, True),
        ("bot", True, False, True),
        ("global", False, False, True),
        ("global", True, True, True),
    ],
)
def test_out_of_group_matrix(out_mode, cross, sees_other_bot, sees_same_bot):
    """`cross_bot_share` is the only cross-bot gate, for every fallback mode."""
    plg = make_plugin(
        **groups_config(
            {"g1": [f"{BOT}:FriendMessage:999"]},
            out_of_group_mode=out_mode,
            cross_bot_share=cross,
        )
    )
    seed(plg, OTHER_BOT, f"{OTHER_BOT}:FriendMessage:7", 1, prefix="wx")
    seed(plg, BOT, PEER, 1, prefix="qq")

    req = run(inject(plg, FakeEvent(SELF)))
    text = "\n".join(part.text for part in req.extra_user_content_parts)

    assert ("wx-0" in text) is sees_other_bot
    assert ("qq-0" in text) is sees_same_bot


def test_cross_bot_group_needs_both_switches():
    """An explicit cross-bot group only bridges while cross_bot_share is on."""
    groups = {"bridge": [SELF, f"{OTHER_BOT}:FriendMessage:7"]}

    enabled = make_plugin(**groups_config(groups, cross_bot_share=True))
    seed(enabled, OTHER_BOT, f"{OTHER_BOT}:FriendMessage:7", 1, prefix="wx")
    req = run(inject(enabled, FakeEvent(SELF)))
    assert "wx-0" in "\n".join(part.text for part in req.extra_user_content_parts)

    disabled = make_plugin(**groups_config(groups, cross_bot_share=False))
    seed(disabled, OTHER_BOT, f"{OTHER_BOT}:FriendMessage:7", 1, prefix="wx")
    req = run(inject(disabled, FakeEvent(SELF)))
    assert "wx-0" not in "\n".join(part.text for part in req.extra_user_content_parts)


def test_group_members_only_see_each_other():
    plg = make_plugin(**groups_config({"g1": [SELF, PEER]}))
    seed(plg, BOT, PEER, 1, prefix="in")
    seed(plg, BOT, f"{BOT}:FriendMessage:3", 1, prefix="out")

    req = run(inject(plg, FakeEvent(SELF)))
    text = "\n".join(part.text for part in req.extra_user_content_parts)
    assert "in-0" in text
    assert "out-0" not in text


def test_isolated_session_records_nothing():
    plg = make_plugin(
        **groups_config(
            {"g1": [f"{BOT}:FriendMessage:999"]}, out_of_group_mode="isolate"
        )
    )
    assert plg._allowed(SELF) == set()


def test_default_shares_every_same_bot_session():
    plg = make_plugin()
    assert plg._allowed(SELF) is None
    seed(plg, BOT, PEER, 1, prefix="peer")
    req = run(inject(plg, FakeEvent(SELF)))
    text = "\n".join(part.text for part in req.extra_user_content_parts)
    assert "peer-0" in text


@pytest.mark.parametrize("cross", [False, True])
@pytest.mark.parametrize("mode", ["isolate", "bot", "global"])
def test_allowed_matches_uncached(mode, cross):
    groups = {
        "a": [SELF, PEER],
        "b": [PEER, f"{BOT}:FriendMessage:3"],
        "c": ["*"],
        "d": [f"{OTHER_BOT}:*"],
    }
    plg = make_plugin(
        **groups_config(groups, out_of_group_mode=mode, cross_bot_share=cross)
    )
    for index in range(1, 6):
        umo = f"{BOT}:FriendMessage:{index}"
        assert plg._allowed(umo) == plg._compute_allowed(umo)


def test_memo_invalidates_when_config_changes_in_place():
    plg = make_plugin(**groups_config({"g1": [SELF]}))

    assert plg._allowed(PEER) == set()
    assert ("umo", PEER) not in (plg._allowed(SELF) or ())
    assert plg._in_any_group(PEER) is False

    plg.config["custom_groups"]["share_groups"] = json.dumps({"g1": [SELF, PEER]})

    assert ("umo", PEER) in plg._allowed(SELF)
    assert plg._allowed(PEER) != set()
    assert plg._in_any_group(PEER) is True


def test_in_any_group_invalidates_without_allowed_first():
    """`_in_any_group` must not serve a stale memo after an in-place edit."""
    plg = make_plugin(**groups_config({"g1": [SELF]}))

    assert plg._in_any_group(PEER) is False
    plg.config["custom_groups"]["share_groups"] = json.dumps({"g1": [PEER]})

    assert plg._in_any_group(PEER) is True
    assert plg._in_any_group(SELF) is False
