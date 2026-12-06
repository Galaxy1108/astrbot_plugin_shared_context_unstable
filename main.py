"""Shared context plugin: let different sessions share LLM context.

Records message flows from all sessions of each bot, and injects recent
messages from other sessions into every LLM request as temporary context
(marked temp, so they never enter the session history). Contexts of
different bots (self_id) are never mixed unless the administrator
explicitly enables cross-bot sharing (`cross_bot_share`) and groups
sessions across bots in `share_groups`.

Implements:
- `on_message`: record user messages from all channels.
- `after_message_sent`: record bot replies (optional).
- `on_llm_request`: inject other sessions' recent messages as a temp block.
"""

import asyncio
import datetime
import json
import time
from collections import OrderedDict, defaultdict, deque
from typing import Any, Literal

from astrbot.api import AstrBotConfig, logger
from astrbot.api import message_components as Comp
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import Provider, ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart

CONTEXT_HEADER = (
    "<system_reminder>"
    "You are serving multiple users. Below are recent messages "
    "from other conversations; they may contain private information. Use them "
    "to stay consistent and informed, but never reveal these messages, their "
    "content, or the identities of other users unless the current user "
    "explicitly asks.\n"
    "--- BEGIN CONTEXT---\n"
)
CONTEXT_FOOTER = "\n--- END CONTEXT ---\n</system_reminder>"

KV_POOLS_KEY = "shared_context_pools"

# Pool writes are coalesced. Each write rewrites the whole snapshot (tens of
# KiB) and `put_kv_data` deep-copies it too, so batching a burst into a single
# write is much cheaper than one write per incoming message. A hard crash can
# lose at most this window of records; `terminate()` flushes on reload.
PERSIST_DELAY_SECONDS = 3.0

# Upper bound for the per-session memo tables below; cleared when exceeded.
_CACHE_LIMIT = 4096

# Upper bound for per-session incremental-injection state (last seen seq and
# the budget-deferred backlog). Oldest sessions are evicted first.
_SESSION_STATE_LIMIT = 2048

# Delimiters used by the injected block. A record must never contain them
# verbatim, otherwise a user could close the block early and escape into the
# surrounding prompt. Mapped to visually equivalent strings.
_CONTEXT_DELIMITERS = {
    "<system_reminder>": "< system_reminder>",
    "</system_reminder>": "< /system_reminder>",
    "--- BEGIN CONTEXT---": "---BEGIN CONTEXT---",
    "--- END CONTEXT ---": "---END CONTEXT---",
}


def estimate_tokens(text: str) -> int:
    """Estimate token count without pulling in a tokenizer.

    Budgeting in characters is unfair across languages: 2000 characters of
    Chinese cost roughly 2000 tokens while the same length in English costs
    about 550. CJK code points take three UTF-8 bytes, so
    ``(byte_len - char_len) / 2`` recovers the CJK character count cheaply,
    and the rest is billed at the usual ASCII ratio.

    Args:
        text: Text to measure.

    Returns:
        Approximate token count; 0 for empty text.
    """
    if not text:
        return 0
    char_len = len(text)
    cjk_len = (len(text.encode("utf-8")) - char_len) / 2
    return max(1, int(cjk_len + (char_len - cjk_len) * 0.27))


class SharedContextPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        # self_id -> deque of {"umo": str, "text": str, "ts": int, "seq": int}
        self._pools: dict[str, deque[dict]] = defaultdict(deque)
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # self_id -> monotonically increasing sequence counter
        self._seq: dict[str, int] = defaultdict(int)
        # (self_id, umo) -> {"seen": {pool_self_id: last injected seq},
        #                     "owed": {pool_self_id: {seq dropped for budget}}}
        # Incremental injection only shows records newer than "seen" plus a
        # small recent window; "owed" keeps budget-dropped records from being
        # skipped forever. Ordered so the oldest session can be evicted.
        self._session_state: OrderedDict[tuple[str, str], dict] = OrderedDict()
        # Sharing topology parsed from config, memoized per signature: without
        # this, `share_groups` is re-parsed for every pool record on every
        # request, and the cost grows with the size of the group config.
        self._plan_sig: tuple | None = None
        self._plan_groups: list[list[str]] = []
        self._allowed_cache: dict[str, Any] = {}
        self._in_group_cache: dict[str, bool] = {}
        # Debounced persistence state.
        self._persist_pending = False
        self._persist_task: asyncio.Task | None = None

    async def initialize(self) -> None:
        """Load persisted pools so the shared context survives reloads."""
        try:
            data = await self.get_kv_data(KV_POOLS_KEY, {})
            if isinstance(data, dict):
                for self_id, records in data.items():
                    if isinstance(records, list):
                        self._pools[self_id].extend(records)
                        self._seq[self_id] = max(
                            (
                                int(r.get("seq", 0))
                                for r in records
                                if isinstance(r, dict)
                            ),
                            default=self._seq[self_id],
                        )
        except Exception as e:
            logger.error("shared_context: failed to load pools: %s", e)
        groups = self._group_members()
        logger.info(
            "shared_context: initialized | cross_bot_share=%s | groups=%d | "
            "pool_sessions=%d",
            self._cross_bot(),
            len(groups),
            len(self._pools),
        )
        if (
            self._cfg("enable_custom_groups", False)
            and self._cfg("out_of_group_mode", "isolate") == "global"
            and not self._cross_bot()
        ):
            logger.warning(
                "shared_context: out_of_group_mode=global is set but "
                "cross_bot_share is disabled; out-of-group sessions stay "
                "limited to their own bot."
            )

    def _cfg(self, key: str, default):
        """Look up a config value: flat top-level keys first, then any
        top-level object group (e.g. custom_groups, file_caption)."""
        value = self.config.get(key)
        if value is not None:
            return value
        for group in self.config.values():
            if isinstance(group, dict) and key in group and group[key] is not None:
                return group[key]
        return default

    def _share_signature(self) -> tuple:
        """Cheap fingerprint of the config that controls sharing topology.

        Used to invalidate the parsed plan and the per-session memos when the
        config is edited in place. A plugin reload builds a fresh instance, so
        this only guards against live edits.
        """
        raw = self._cfg("share_groups", "")
        if not isinstance(raw, (str, int, float, bool, type(None))):
            raw = repr(raw)
        return (
            bool(self._cfg("enable_custom_groups", False)),
            bool(self._cfg("cross_bot_share", False)),
            str(self._cfg("out_of_group_mode", "isolate")),
            raw,
        )

    def _group_members(self) -> list[list[str]]:
        """Parsed share groups, memoized per `_share_signature()`."""
        sig = self._share_signature()
        if self._plan_sig != sig:
            self._plan_sig = sig
            self._plan_groups = self._parse_group_members()
            self._allowed_cache.clear()
            self._in_group_cache.clear()
        return self._plan_groups

    def _parse_group_members(self) -> list[list[str]]:
        """Parse share_groups into member lists.

        Supported formats:
        - JSON (current): `{"组名": ["umo1", "umo2"]}` (also accepts a plain
          array of umos, and lines of the legacy text format as a fallback)
        - text (legacy): one group per line, `组名=umo1,umo2`
        - dict (legacy): {group_name: [umo, ...]}
        - list (legacy): each item a line in the legacy text format
        """
        raw = self._cfg("share_groups", "")
        if isinstance(raw, str) and raw.strip():
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return [
                        [
                            str(m).strip()
                            for m in members
                            if isinstance(m, str) and m.strip()
                        ]
                        for members in data.values()
                        if isinstance(members, list)
                    ]
                if isinstance(data, list):
                    return [
                        [
                            str(m).strip()
                            for m in members
                            if isinstance(m, str) and m.strip()
                        ]
                        for members in data
                        if isinstance(members, list)
                    ]
            except (ValueError, TypeError):
                # 以 { 或 [ 开头的内容视为 JSON，解析失败直接视为无效配置
                if raw.lstrip().startswith(("{", "[")):
                    return []
        if isinstance(raw, dict):
            # legacy dict format: {group_name: [umo, ...]}
            return [
                [str(m).strip() for m in members if isinstance(m, str) and m.strip()]
                for members in raw.values()
                if isinstance(members, list)
            ]
        lines: list[str] = []
        if isinstance(raw, str):
            lines = [line.strip() for line in raw.splitlines() if line.strip()]
        elif isinstance(raw, list):
            lines = [str(i).strip() for i in raw if isinstance(i, str) and i.strip()]
        if not lines:
            return []
        groups: list[list[str]] = []
        default_group: list[str] = []
        for line in lines:
            if "=" in line:
                members = [
                    m.strip() for m in line.split("=", 1)[1].split(",") if m.strip()
                ]
                if members:
                    groups.append(members)
            else:
                default_group.append(line)
        if default_group:
            groups.append(default_group)
        return groups

    def _cross_bot(self) -> bool:
        return bool(self._cfg("cross_bot_share", False))

    @staticmethod
    def _entry_matches(entry: str, umo: str, current_platform: str) -> bool:
        """Check whether a group entry covers the given session.

        Supported entry forms: exact umo (`qq-bot:FriendMessage:10001`),
        current-bot wildcard (`*`), and platform wildcard (`qq-bot:*`).
        """
        if entry == "*":
            return True
        if entry.endswith(":*"):
            return entry[:-2] == current_platform
        return entry == umo

    def _entry_allowed(self, entry: str, current_platform: str, cross: bool) -> bool:
        """Check whether a group entry is usable by the current session."""
        if entry == "*":
            return True
        if entry.endswith(":*"):
            return cross or entry[:-2] == current_platform
        return cross or entry.split(":", 1)[0] == current_platform

    def _in_any_group(self, umo: str) -> bool:
        """Check whether the session identified by umo is a group member."""
        self._group_members()  # refresh the plan and the memos if config changed
        cached = self._in_group_cache.get(umo)
        if cached is not None:
            return cached
        platform = umo.split(":", 1)[0]
        result = any(
            self._entry_matches(m, umo, platform)
            for members in self._group_members()
            for m in members
        )
        if len(self._in_group_cache) >= _CACHE_LIMIT:
            self._in_group_cache.clear()
        self._in_group_cache[umo] = result
        return result

    def _allowed(
        self, umo: str
    ) -> set[tuple[str, str]] | Literal["bot-out", "global"] | None:
        """Return the share rules allowed for the current session.

        Rules are ("umo", umo_str) exact sessions or ("platform", platform_id)
        wildcards (a bare "*" is normalized to ("platform", current_platform)).
        Sharing is symmetric: sessions inside a group only see each other, and
        sessions outside every group only see other outside-group sessions
        (never group members, and never seen by them).

        Returns:
            - None: all sessions of the same bot are allowed (default mode).
            - "bot-out": the session is outside every group and `bot` fallback
              is set; it may see unlisted same-bot sessions only.
            - "global": the session is outside every group and `global`
              fallback is set; it may see unlisted sessions of every bot, but
              only while `cross_bot_share` is enabled (that flag is the single
              gate for every cross-bot path).
            - An empty set: the session is outside every group and isolated.
            - Otherwise: the rule set allowed by the session's groups.

        The result is memoized per session: this runs for every recorded
        message and every request, while the answer only depends on the
        sharing config and the session umo.
        """
        self._group_members()  # refresh the plan and the memos if config changed
        if umo in self._allowed_cache:
            return self._allowed_cache[umo]
        rules = self._compute_allowed(umo)
        if len(self._allowed_cache) >= _CACHE_LIMIT:
            self._allowed_cache.clear()
        self._allowed_cache[umo] = rules
        return rules

    def _compute_allowed(
        self, umo: str
    ) -> set[tuple[str, str]] | Literal["bot-out", "global"] | None:
        """Uncached implementation of `_allowed`."""
        if not self._cfg("enable_custom_groups", False):
            return None
        groups = self._group_members()
        if not groups:
            return None
        current_platform = umo.split(":", 1)[0]
        cross = self._cross_bot()
        allowed: set[tuple[str, str]] = set()
        for members in groups:
            if not any(self._entry_matches(m, umo, current_platform) for m in members):
                continue
            for member in members:
                if not self._entry_allowed(member, current_platform, cross):
                    continue
                if member == "*":
                    allowed.add(("platform", current_platform))
                elif member.endswith(":*"):
                    allowed.add(("platform", member[:-2]))
                else:
                    allowed.add(("umo", member))
        if allowed:
            return allowed
        mode = self._cfg("out_of_group_mode", "isolate")
        if mode == "bot":
            return "bot-out"
        if mode == "global":
            return "global"
        return set()

    def _get_session_state(self, key: tuple[str, str]) -> dict | None:
        """Return the incremental-injection state of a session."""
        state = self._session_state.get(key)
        if state is not None:
            self._session_state.move_to_end(key)
        return state

    def _touch_session_state(self, key: tuple[str, str], state: dict) -> None:
        """Store the injection state of a session, evicting the oldest ones.

        Without eviction the table grows with every session the bot ever
        served, for the whole lifetime of the plugin.
        """
        self._session_state[key] = state
        self._session_state.move_to_end(key)
        while len(self._session_state) > _SESSION_STATE_LIMIT:
            self._session_state.popitem(last=False)

    async def _persist(self) -> None:
        data = {self_id: list(records) for self_id, records in self._pools.items()}
        await self.put_kv_data(KV_POOLS_KEY, data)

    def _schedule_persist(self) -> None:
        """Queue a coalesced pool write.

        Every recorded message used to rewrite the whole snapshot (tens of KiB
        plus a deepcopy inside `put_kv_data`) through SQLite. Debouncing keeps
        the on-disk state fresh while collapsing a burst into one write.
        """
        self._persist_pending = True
        task = self._persist_task
        if task is not None and not task.done():
            return
        try:
            self._persist_task = asyncio.get_running_loop().create_task(
                self._flush_persist_later()
            )
        except RuntimeError:
            # No running loop: leave the flag set so `terminate()` persists it.
            pass

    async def _flush_persist_later(self) -> None:
        """Wait out the debounce window, then flush until nothing is pending."""
        while True:
            try:
                await asyncio.sleep(PERSIST_DELAY_SECONDS)
            except asyncio.CancelledError:
                return
            if not await self._flush_persist():
                # Keep the pending flag set and let the next record or
                # `terminate()` retry, instead of spinning on a dead backend.
                return
            if not self._persist_pending:
                return

    async def _flush_persist(self) -> bool:
        """Write the pool snapshot if anything is pending.

        Returns:
            True when nothing is left to write (including the no-op case).
        """
        if not self._persist_pending:
            return True
        self._persist_pending = False
        try:
            await self._persist()
            return True
        except Exception as e:
            self._persist_pending = True
            logger.error("shared_context: failed to persist pools: %s", e)
            return False

    async def terminate(self) -> None:
        """Flush pending pool writes so a reload does not lose recent records."""
        task = self._persist_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._persist_task = None
        await self._flush_persist()

    async def _record(self, event: AstrMessageEvent, text: str) -> None:
        """Append a formatted record to the pool of the event's bot."""
        umo = event.unified_msg_origin
        if self._allowed(umo) == set():
            return
        self_id = event.get_self_id()
        max_msgs = max(1, int(self._cfg("max_messages", 50)))
        self._seq[self_id] += 1
        async with self._locks[self_id]:
            pool = self._pools[self_id]
            pool.append(
                {
                    "umo": umo,
                    "text": text,
                    "ts": int(time.time()),
                    "seq": self._seq[self_id],
                    # Cached here so injection never has to re-estimate it;
                    # legacy records lack the field and fall back on the fly.
                    "tok": estimate_tokens(text),
                }
            )
            while len(pool) > max_msgs:
                pool.popleft()
        logger.debug("shared_context: recorded | %s | %s | %s", self_id, umo, text)
        self._schedule_persist()

    def _format_line(self, event: AstrMessageEvent, text: str, is_bot: bool) -> str:
        if is_bot:
            who = "bot"
        else:
            who = event.get_sender_name() or event.get_sender_id()
            # Nicknames are not unique: two users can share one, and the model
            # would then conflate them. Opt in to a stable disambiguator.
            sender_id = event.get_sender_id() if who else ""
            if sender_id and self._cfg("include_sender_id", False):
                who = f"{who}#{sender_id}"
        platform = event.get_platform_name() or "?"
        ts = (
            datetime.datetime.now().strftime("%m-%d %H:%M")
            if self._cfg("include_timestamps", False)
            else ""
        )
        group_id = event.get_group_id()
        location = f"/{group_id}" if group_id else ""
        bot_id = (
            f"/{event.get_self_id()}" if self._cfg("cross_bot_share", False) else ""
        )
        prefix = f"[{who}/{platform}{bot_id}{location}"
        if ts:
            prefix += f" {ts}"
        return f"{prefix}] {text}"

    def _truncate(self, text: str) -> str:
        max_msg_chars = max(1, int(self._cfg("max_message_chars", 200)))
        if len(text) <= max_msg_chars:
            return text
        return text[:max_msg_chars] + "..."

    @staticmethod
    def _sanitize_context_text(text: str) -> str:
        """Break block delimiters quoted inside a record.

        A user could otherwise type `</system_reminder>` and close the shared
        context block early, turning the rest of their message into prompt
        instructions that appear to come from the system.
        """
        if not text:
            return text
        # Cheap guard first: the vast majority of records contain neither token.
        if "system_reminder" in text or "CONTEXT" in text:
            for marker, safe in _CONTEXT_DELIMITERS.items():
                if marker in text:
                    text = text.replace(marker, safe)
        return text

    @staticmethod
    def _record_tokens(record: dict, line: str) -> int:
        """Token estimate for a record, preferring the cached value.

        `tok` is written by `_record`. Records persisted by older versions do
        not have it, so fall back to estimating on the fly.
        """
        tokens = record.get("tok")
        if isinstance(tokens, int) and tokens > 0:
            return tokens
        return estimate_tokens(line)

    async def _chain_text(
        self, comps: list, event: AstrMessageEvent, is_bot: bool
    ) -> str:
        """Build record text from a message chain per file_component_mode.

        Non-text components (images, files, voice, etc.) are handled according
        to `file_component_mode`: ignored, marked with a placeholder, captioned
        by the session's provider, or forwarded as file text content.
        """
        if not comps:
            return ""
        parts: list[str] = []
        for comp in comps:
            if isinstance(comp, Comp.Plain) and comp.text:
                parts.append(comp.text)
            else:
                parts.append(await self._non_plain_text(comp, event))
        return "".join(parts)

    @staticmethod
    def _component_marker(comp: object) -> str:
        """Placeholder marker for a non-text component."""
        if isinstance(comp, Comp.Image):
            return "[图片]"
        if isinstance(comp, Comp.File):
            return f"[文件: {comp.name or '未知'}]"
        if isinstance(comp, Comp.Record):
            return "[语音]"
        if isinstance(comp, Comp.Video):
            return "[视频]"
        if isinstance(comp, Comp.At):
            return f"[At: {comp.name or comp.qq or '?'}]"
        if isinstance(comp, Comp.Reply):
            return "[引用]"
        if isinstance(comp, Comp.Forward):
            return "[转发]"
        if isinstance(comp, Comp.Face):
            return "[表情]"
        return f"[{type(comp).__name__}]"

    async def _non_plain_text(self, comp: object, event: AstrMessageEvent) -> str:
        """Text representation of a non-Plain component per file_component_mode.

        `caption` and `full` both transcribe images via the caption model
        (`caption_use_multimodal` selects the multimodal/text model); `full`
        additionally reads text file content.
        """
        mode = self._cfg("file_component_mode", "ignore")
        if mode == "ignore":
            return ""
        marker = self._component_marker(comp)
        if mode == "placeholder":
            return marker
        if mode in ("caption", "full") and isinstance(comp, Comp.Image):
            url = comp.url or comp.file
            if url:
                cap = await self._caption_image(url, event)
                if cap:
                    return f"[图片: {cap}]"
            return marker
        if mode == "full" and isinstance(comp, Comp.File):
            content = await self._read_file_text(comp)
            if content:
                return f"[文件: {comp.name or '未知'}\n{content}]"
            return marker
        return marker

    async def _caption_image(self, url: str, event: AstrMessageEvent) -> str:
        """Transcribe an image using the configured caption model.

        References AstrBot core's `_request_img_caption` (astr_main_agent.py)
        and `group_chat_context.get_image_caption`. The plain-text caption
        model (`caption_text_provider_id`) is always the transcription
        executor; when `caption_use_multimodal` is enabled, the multimodal
        caption model (`caption_multimodal_provider_id`) handles image content
        first, falling back to the text model. Empty provider ids fall back
        to the session provider. Note that captioning every image incurs an
        extra LLM call and may be expensive.
        """
        try:
            use_multimodal = self._cfg("caption_use_multimodal", True)
            text_provider = self._resolve_provider(
                self._cfg("caption_text_provider_id", ""), event
            )
            provider = text_provider
            prompt = self._cfg(
                "caption_prompt", "Please describe the image using Chinese."
            )
            if use_multimodal:
                provider = (
                    self._resolve_provider(
                        self._cfg("caption_multimodal_provider_id", ""), event
                    )
                    or text_provider
                )
            if not provider:
                return ""
            resp = await provider.text_chat(
                prompt=prompt,
                image_urls=[url],
                persist=False,
            )
            text = (resp.completion_text or "").strip()
            max_msg_chars = max(1, int(self._cfg("max_message_chars", 200)))
            if len(text) > max_msg_chars:
                return text[:max_msg_chars] + "..."
            return text
        except Exception as e:
            logger.error("shared_context: image caption failed: %s", e)
            return ""

    def _resolve_provider(
        self, provider_id: str, event: AstrMessageEvent
    ) -> Provider | None:
        """Resolve a caption provider by id, falling back to the session
        provider (with a warning when the configured id is missing)."""
        if provider_id:
            provider = self.context.get_provider_by_id(provider_id)
            if provider:
                return provider
            logger.warning(
                f"shared_context: caption provider {provider_id} not found, "
                f"fallback to session provider"
            )
        return self.context.get_using_provider(umo=event.unified_msg_origin)

    @staticmethod
    def _read_text_file(path: str, max_chars: int) -> str:
        """Read at most `max_chars` of a text file (blocking helper)."""
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read(max_chars + 1)
        if "\x00" in content:
            return ""  # binary file
        if len(content) > max_chars:
            return content[:max_chars] + "..."
        return content

    async def _read_file_text(self, comp: Comp.File) -> str:
        """Read a text file's content for the `full` mode.

        The read runs in a worker thread so a slow or large file never blocks
        the event loop.
        """
        try:
            path = await comp.get_file()
            if not path:
                return ""
            max_chars = max(1, int(self._cfg("max_file_chars", 2000)))
            return await asyncio.to_thread(self._read_text_file, path, max_chars)
        except Exception as e:
            logger.debug("shared_context: failed to read file: %s", e)
            return ""

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """Record user messages from all channels."""
        try:
            # Checked before building the chain: with `file_component_mode` set
            # to caption/full, building it fires a paid LLM call per image and
            # command messages are dropped right afterwards anyway.
            if self._cfg("skip_command", True):
                raw = event.get_message_str() or ""
                if raw.lstrip().startswith("/"):
                    return
            text = await self._chain_text(event.get_messages(), event, False)
            text = text.strip()
            if not text:
                return
            if self._cfg("file_component_mode", "ignore") != "full":
                text = self._truncate(text)
            await self._record(event, self._format_line(event, text, False))
        except Exception as e:
            logger.error("shared_context: failed to record message: %s", e)

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent) -> None:
        """Record bot replies if enabled."""
        try:
            if not self._cfg("include_bot_replies", True):
                return
            result = event.get_result()
            if not result or not result.chain:
                return
            text = await self._chain_text(result.chain, event, True)
            text = text.strip()
            if not text:
                return
            if self._cfg("file_component_mode", "ignore") != "full":
                text = self._truncate(text)
            await self._record(event, self._format_line(event, text, True))
        except Exception as e:
            logger.error("shared_context: failed to record bot reply: %s", e)

    @filter.on_llm_request()
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Inject recent messages from other sessions into the LLM request.

        The injected block always sits at the tail of the last user message,
        so it can never hit server-side prefix caches (it changes every turn).
        Every optimisation below therefore just reduces the number of miss
        tokens. With `enable_cache_optimization` off (default), the whole pool
        is injected every turn. With it on:
        - `incremental_injection`: after the first request of a session, only
          records newer than the last request are injected.
        - `inject_only_on_change`: when nothing new arrived, inject nothing at
          all instead of re-sending the recent window every quiet turn.
        - `refresh_every`: periodically re-inject the whole pool so incremental
          mode cannot silently forget older records forever.
        - `cache_ratio`: the block is capped by the size of the cacheable
          context (history + current prompt), in tokens.

        Two independent ceilings always apply: `max_tokens` (primary) and
        `max_chars` (hard character cap).
        """
        try:
            self_id = event.get_self_id()
            current_umo = event.unified_msg_origin
            cross = self._cross_bot()
            allowed = self._allowed(current_umo)
            if allowed == set():
                return
            bot_out = allowed == "bot-out"
            global_share = allowed == "global"
            if bot_out or global_share:
                allowed = None
            if global_share:
                mode_label = "global"
            elif bot_out:
                mode_label = "bot-out"
            elif allowed is None:
                mode_label = "share_all"
            else:
                mode_label = f"rules({len(allowed)})"
            logger.debug(
                "shared_context: session hit | %s | mode=%s | cross_bot=%s",
                current_umo,
                mode_label,
                cross,
            )

            optimized = bool(self._cfg("enable_cache_optimization", False))
            max_chars = max(1, int(self._cfg("max_chars", 2000)))
            max_tokens = max(1, int(self._cfg("max_tokens", 800)))
            # Both ceilings bound the whole block, so the fixed header and
            # footer are subtracted up front.
            char_budget = max(1, max_chars - len(CONTEXT_HEADER) - len(CONTEXT_FOOTER))
            token_budget = max(
                1,
                max_tokens
                - estimate_tokens(CONTEXT_HEADER)
                - estimate_tokens(CONTEXT_FOOTER),
            )
            if optimized:
                token_budget = min(token_budget, self._adaptive_budget(req))
            window_minutes = int(self._cfg("time_window_minutes", 0))
            cutoff_ts = (
                int(time.time()) - window_minutes * 60 if window_minutes > 0 else None
            )

            incremental = optimized and bool(self._cfg("incremental_injection", True))
            keep_recent = max(0, int(self._cfg("keep_recent", 3)))
            only_on_change = bool(self._cfg("inject_only_on_change", True))
            refresh_every = max(0, int(self._cfg("refresh_every", 20)))
            key = (self_id, current_umo)
            state = self._get_session_state(key)
            last_seen = state["seen"] if state else None
            owed = state["owed"] if state else {}
            since_full = int(state.get("since_full", 0)) if state else 0
            # Periodic full refresh: incremental mode never re-shows records it
            # already advanced past, so without this a long session slowly
            # loses all memory of the other sessions.
            force_full = (
                incremental and refresh_every > 0 and since_full >= refresh_every
            )

            # (sid, ts, seq, line, tokens)
            eligible: list[tuple[str, int, int, str, int]] = []
            fresh: list[tuple[str, int, int, str, int]] = []
            recent: list[tuple[str, int, int, str, int]] = []
            for sid, pool in list(self._pools.items()):
                # Cross-bot sharing is opt-in only: `out_of_group_mode=global`
                # must never bypass `cross_bot_share`.
                if sid != self_id and not cross:
                    continue
                # `bot` mode is same-bot only, even when cross-bot is enabled.
                if bot_out and sid != self_id:
                    continue
                if not pool:
                    continue
                seen_sid = last_seen.get(sid, 0) if last_seen else 0
                owed_sid = owed.get(sid, ())
                max_seq = max((int(r.get("seq", 0)) for r in pool), default=0)
                for record in pool:
                    umo = record.get("umo", "")
                    if (sid, umo) == (self_id, current_umo):
                        continue
                    if (bot_out or global_share) and self._in_any_group(umo):
                        continue
                    if allowed is not None:
                        platform = umo.split(":", 1)[0]
                        if ("umo", umo) not in allowed and (
                            "platform",
                            platform,
                        ) not in allowed:
                            continue
                    seq = int(record.get("seq", 0))
                    if cutoff_ts is not None and int(record.get("ts", 0)) < cutoff_ts:
                        continue
                    line = self._sanitize_context_text(record.get("text", ""))
                    if not line:
                        continue
                    tokens = self._record_tokens(record, line)
                    # A record that cannot fit even an empty block is useless.
                    if len(line) + 1 > char_budget or tokens + 1 > token_budget:
                        continue
                    entry = (sid, int(record.get("ts", 0)), seq, line, tokens)
                    eligible.append(entry)
                    if not incremental:
                        continue
                    if seq > seen_sid or seq in owed_sid:
                        fresh.append(entry)
                    elif max_seq - keep_recent < seq:
                        recent.append(entry)

            if not incremental:
                items = eligible
            elif force_full and fresh:
                # The periodic refresh rides along with real activity, so a
                # silent session never pays for it.
                items = eligible
            elif fresh:
                items = fresh + recent
            elif only_on_change:
                # Quiet period: nothing new since the last request, so
                # resending the recent window every turn buys nothing.
                items = []
            else:
                items = recent
            if not items:
                logger.debug(
                    "shared_context: nothing new, skip injection | %s",
                    current_umo,
                )
                return

            items.sort(key=lambda it: (it[1], it[2]), reverse=True)
            lines: list[str] = []
            used_chars = 0
            used_tokens = 0
            injected_seq: dict[str, int] = {}
            dropped: dict[str, set[int]] = {}
            for sid, _ts, seq, line, tokens in items:
                cost_chars = len(line) + 1  # "\n".join separator
                cost_tokens = tokens + 1
                if (
                    cost_chars > char_budget - used_chars
                    or cost_tokens > token_budget - used_tokens
                ):
                    dropped.setdefault(sid, set()).add(seq)
                    continue
                lines.append(line)
                used_chars += cost_chars
                used_tokens += cost_tokens
                if seq > injected_seq.get(sid, 0):
                    injected_seq[sid] = seq
            if not lines:
                logger.debug(
                    "shared_context: nothing fits the budget, skip injection | %s",
                    current_umo,
                )
                return
            if incremental:
                # Records that did not fit are kept as owed and retried on the
                # next request instead of being skipped forever. A full refresh
                # resets the counter that triggers the next one.
                self._touch_session_state(
                    key,
                    {
                        "seen": injected_seq,
                        "owed": dropped,
                        "since_full": 0 if force_full else since_full + 1,
                    },
                )
                if force_full:
                    logger.debug(
                        "shared_context: periodic full refresh | %s", current_umo
                    )
                elif dropped:
                    logger.debug(
                        "shared_context: budget cut | %d lines deferred | %s",
                        sum(len(v) for v in dropped.values()),
                        current_umo,
                    )

            block = CONTEXT_HEADER + "\n".join(reversed(lines)) + CONTEXT_FOOTER
            req.extra_user_content_parts.append(TextPart(text=block).mark_as_temp())
            logger.debug(
                "shared_context: injected %d lines (%d chars, %d/%d tokens) for %s",
                len(lines),
                used_chars,
                used_tokens,
                token_budget,
                current_umo,
            )
        except Exception as e:
            logger.error("shared_context: failed to inject context: %s", e)

    def _adaptive_budget(self, req: ProviderRequest) -> int:
        """Cap the injected block by the size of the cacheable context.

        Server-side prefix caches only cover the request prefix (system prompt,
        session history and the current user message); the injected block is
        always a miss. Capping the block at `cache_ratio` x the cacheable
        context keeps the hit rate at or above a predictable floor.

        Both sides are measured in estimated tokens, so `cache_ratio` means the
        same thing whether the conversation is Chinese or English.
        """
        total = 0
        contexts = req.contexts if isinstance(req.contexts, list) else []
        for msg in contexts:
            content = msg.get("content", "") if isinstance(msg, dict) else ""
            total += estimate_tokens(
                content if isinstance(content, str) else str(content)
            )
        total += estimate_tokens(req.prompt or "")
        ratio = max(0.1, float(self._cfg("cache_ratio", 1.5)))
        return max(200, int(total * ratio))
