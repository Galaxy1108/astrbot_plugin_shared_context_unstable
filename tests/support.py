"""Shared helpers for the plugin unit tests."""

import asyncio
import copy
import json
import re
import types

from astrbot.api import AstrBotConfig
from astrbot.api.provider import ProviderRequest

import main as plugin

BOT = "qq-bot"
OTHER_BOT = "wx-bot"

CONTEXT_BEGIN = "--- BEGIN CONTEXT---\n"
CONTEXT_END = "\n--- END CONTEXT ---"

DEFAULT_CONFIG = {
    "custom_groups": {
        "enable_custom_groups": False,
        "out_of_group_mode": "isolate",
        "cross_bot_share": False,
        "share_groups": "{}",
    },
    "file_caption": {
        "file_component_mode": "ignore",
        "max_file_chars": 2000,
        "caption_use_multimodal": True,
        "caption_text_provider_id": "",
        "caption_prompt": "describe",
        "caption_multimodal_provider_id": "",
    },
    "cache_optimization": {
        "enable_cache_optimization": False,
        "incremental_injection": True,
        "keep_recent": 3,
        "cache_ratio": 1.5,
    },
    "include_timestamps": True,
    "include_sender_id": False,
    "max_messages": 50,
    "max_chars": 2000,
    "max_message_chars": 200,
    "time_window_minutes": 0,
    "include_bot_replies": True,
    "skip_command": True,
}


class FakeEvent:
    """Minimal stand-in for ``AstrMessageEvent``."""

    def __init__(
        self,
        umo: str,
        self_id: str = BOT,
        sender_name: str = "nick",
        sender_id: str = "10001",
        platform: str = "aiocqhttp",
        group_id: str = "",
        message_str: str = "",
        messages=None,
        result=None,
    ) -> None:
        self.unified_msg_origin = umo
        self._self_id = self_id
        self._sender_name = sender_name
        self._sender_id = sender_id
        self._platform = platform
        self._group_id = group_id
        self._message_str = message_str
        self._messages = messages or []
        self._result = result

    def get_self_id(self) -> str:
        return self._self_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_platform_name(self) -> str:
        return self._platform

    def get_group_id(self) -> str:
        return self._group_id

    def get_message_str(self) -> str:
        return self._message_str

    def get_messages(self) -> list:
        return self._messages

    def get_result(self):
        return self._result


class FakeResult:
    """Stand-in for the message event result used by ``after_message_sent``."""

    def __init__(self, chain) -> None:
        self.chain = chain


def make_config(**overrides) -> AstrBotConfig:
    config = copy.deepcopy(DEFAULT_CONFIG)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key].update(value)
        else:
            config[key] = value
    return AstrBotConfig(config)


def make_plugin(**overrides):
    return plugin.SharedContextPlugin(types.SimpleNamespace(), make_config(**overrides))


def groups_config(groups: dict, **custom_overrides) -> dict:
    """Return ``**overrides`` for ``make_plugin`` that enable a share_groups map."""
    custom = {
        "enable_custom_groups": True,
        "share_groups": json.dumps(groups),
    }
    custom.update(custom_overrides)
    return {"custom_groups": custom}


def seed(plg, bot: str, umo: str, count: int, *, prefix: str = "line", pad: int = 40):
    """Append ``count`` records for ``umo`` to the pool of ``bot``."""
    for index in range(count):
        plg._seq[bot] += 1
        plg._pools[bot].append(
            {
                "umo": umo,
                "text": f"[{prefix}-{index}] " + "x" * pad,
                "ts": 1_700_000_000 + plg._seq[bot],
                "seq": plg._seq[bot],
            }
        )


def make_request(prompt: str = "hi", context_chars: int = 0) -> ProviderRequest:
    contexts = [{"content": "y" * context_chars}] if context_chars else []
    return ProviderRequest(prompt=prompt, contexts=contexts)


def run(coro):
    """Run a coroutine in a fresh event loop (no pytest-asyncio dependency)."""
    return asyncio.run(coro)


async def inject(plg, event, *, prompt="hi", context_chars=0):
    """Run ``on_llm_request`` and return the resulting request."""
    req = make_request(prompt=prompt, context_chars=context_chars)
    await plg.on_llm_request(event, req)
    return req


def block(req) -> str:
    """Return the injected block text, or an empty string."""
    parts = [part.text for part in req.extra_user_content_parts if part.text]
    return "\n".join(parts)


def block_lines(req) -> list[str]:
    """Return the record lines inside the injected block."""
    text = block(req)
    if not text:
        return []
    body = text.split(CONTEXT_BEGIN, 1)[1].split(CONTEXT_END, 1)[0]
    return [line for line in body.splitlines() if line]


def record_indices(req) -> set[int]:
    """Return the seeded record indices ('line-N') present in the block."""
    return {int(match) for match in re.findall(r"line-(\d+)", block(req))}
