"""Pytest bootstrap for the plugin unit tests.

The plugin imports the AstrBot runtime, which is not available (and not
needed) to exercise its logic. This module installs a minimal, deterministic
stub of the parts it touches *before* ``main`` is imported, so the tests stay
hermetic and run in plain CI without an AstrBot checkout.

If the real package is importable it is deliberately ignored: the stubs keep
the assertions stable across AstrBot versions.
"""

import logging
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class Component:
    """Stand-in for a message-chain component (Plain, Image, File, ...)."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class TextPart:
    """Stand-in for ``astrbot.core.agent.message.TextPart``."""

    def __init__(self, text: str = "") -> None:
        self.text = text
        self._no_save = False

    def mark_as_temp(self):
        self._no_save = True
        return self


class AstrBotConfig(dict):
    """Stand-in for ``astrbot.api.AstrBotConfig`` (a dict subclass)."""


class ProviderRequest:
    """Stand-in for ``astrbot.api.provider.ProviderRequest``."""

    def __init__(self, prompt=None, contexts=None, **kwargs) -> None:
        self.prompt = prompt
        self.contexts = [] if contexts is None else contexts
        self.extra_user_content_parts = []
        self.system_prompt = ""
        self.__dict__.update(kwargs)


class Star:
    """Stand-in for ``astrbot.api.star.Star`` with an in-memory KV store."""

    def __init__(self, context, config=None) -> None:
        self.context = context
        self.kv_store: dict[str, object] = {}

    async def put_kv_data(self, key, value) -> None:
        self.kv_store[key] = value

    async def get_kv_data(self, key, default):
        return self.kv_store.get(key, default)


class Context:
    """Stand-in for ``astrbot.api.star.Context``."""

    def get_provider_by_id(self, provider_id):
        return None

    def get_using_provider(self, umo=None):
        return None


class _Filter:
    """Decorator stand-in: every hook decorator is a no-op."""

    class EventMessageType:
        ALL = "ALL"

    @staticmethod
    def event_message_type(*args, **kwargs):
        return lambda func: func

    @staticmethod
    def after_message_sent(*args, **kwargs):
        return lambda func: func

    @staticmethod
    def on_llm_request(*args, **kwargs):
        return lambda func: func


def _register(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def _install() -> None:
    component_names = (
        "Plain",
        "Image",
        "File",
        "Record",
        "Video",
        "At",
        "Reply",
        "Forward",
        "Face",
    )

    astrbot = _register("astrbot")
    api = _register("astrbot.api", AstrBotConfig=AstrBotConfig)
    api.logger = logging.getLogger("astrbot.plugin.test")

    components = _register(
        "astrbot.api.message_components",
        **{name: type(name, (Component,), {}) for name in component_names},
    )
    event = _register(
        "astrbot.api.event",
        AstrMessageEvent=type("AstrMessageEvent", (), {}),
        filter=_Filter,
    )
    provider = _register("astrbot.api.provider", Provider=type("Provider", (), {}))
    provider.ProviderRequest = ProviderRequest
    star = _register("astrbot.api.star", Context=Context, Star=Star)

    core = _register("astrbot.core")
    agent = _register("astrbot.core.agent")
    message = _register("astrbot.core.agent.message", TextPart=TextPart)

    astrbot.api = api
    astrbot.core = core
    api.message_components = components
    api.event = event
    api.provider = provider
    api.star = star
    core.agent = agent
    agent.message = message


_install()
