"""Thin Telethon wrapper for read-only Telegram access."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from telethon import TelegramClient
from telethon.tl.types import (
    Channel,
    Chat,
    User,
    MessageService,
    PeerChannel,
)
from telethon.tl.functions.messages import GetForumTopicsRequest
from telethon.errors import (
    ChatIdInvalidError,
    ChannelPrivateError,
    RPCError,
)

from telegram_read_mcp.config import Config
from telegram_read_mcp.errors import (
    MCPError,
    CHAT_NOT_FOUND,
    NOT_A_FORUM,
    TOPIC_NOT_FOUND,
    TELEGRAM_ERROR,
    TELEGRAM_AUTH_REQUIRED,
    INVALID_LIMIT,
    FORUM_ROOT_REJECTED,
)
from telegram_read_mcp.models import ChatSummary, TopicSummary, MessageSummary

logger = logging.getLogger(__name__)

MAX_LIMIT = 200
MAX_SCAN = 5000  # Safety cap for client-side filtered iterations


def _clamp_limit(limit: int, default: int = 50) -> int:
    """Clamp limit to valid range [1, MAX_LIMIT]."""
    if limit < 1 or limit > MAX_LIMIT:
        raise MCPError(INVALID_LIMIT, f"limit must be 1-{MAX_LIMIT}, got {limit}")
    return limit


def _classify_entity(entity) -> str:
    """Return chat type string."""
    if isinstance(entity, Channel):
        if entity.megagroup:
            return "supergroup"
        return "channel"
    if isinstance(entity, Chat):
        return "group"
    if isinstance(entity, User):
        return "user"
    return "unknown"


def _is_forum(entity) -> bool:
    """Check if entity is a forum-enabled supergroup."""
    return isinstance(entity, Channel) and bool(getattr(entity, "forum", False))


def _build_message(msg, chat_id: int, topic_id: int | None = None) -> MessageSummary:
    """Convert a Telethon message to MessageSummary."""
    sender_id = None
    sender_name = None
    sender_username = None
    if msg.sender:
        sender_id = msg.sender_id
        if isinstance(msg.sender, User):
            parts = [msg.sender.first_name or "", msg.sender.last_name or ""]
            sender_name = " ".join(p for p in parts if p) or None
            sender_username = msg.sender.username
        elif hasattr(msg.sender, "title"):
            sender_name = msg.sender.title
            sender_username = getattr(msg.sender, "username", None)

    # Determine topic association from reply headers
    reply_to_msg_id = None
    reply_to_top_id = None
    if msg.reply_to:
        reply_to_msg_id = getattr(msg.reply_to, "reply_to_msg_id", None)
        reply_to_top_id = getattr(msg.reply_to, "reply_to_top_id", None)

    # Infer topic_id from message thread info if not provided
    effective_topic_id = topic_id
    if effective_topic_id is None and reply_to_top_id:
        effective_topic_id = reply_to_top_id

    # Media info
    has_media = msg.media is not None
    media_type = type(msg.media).__name__ if msg.media else None
    is_service = isinstance(msg, MessageService)

    # When media is present, Telethon puts the caption in msg.text.
    # We separate it: text gets None, media_caption gets the caption.
    text = None if is_service else msg.text
    media_caption = None
    if has_media and text:
        media_caption = text
        text = None

    return MessageSummary(
        chat_id=chat_id,
        topic_id=effective_topic_id,
        message_id=msg.id,
        date=msg.date.replace(tzinfo=timezone.utc) if msg.date else datetime.now(timezone.utc),
        sender_id=sender_id,
        sender_name=sender_name,
        sender_username=sender_username,
        text=text,
        has_media=has_media,
        media_type=media_type,
        media_caption=media_caption,
        reply_to_message_id=reply_to_msg_id,
        reply_to_top_id=reply_to_top_id,
        is_service=is_service,
    )


class TelegramReader:
    """Read-only Telegram client wrapper."""

    def __init__(self, cfg: Config) -> None:
        self._client = TelegramClient(
            cfg.tg_session_path, cfg.tg_api_id, cfg.tg_api_hash
        )

    async def connect(self) -> None:
        """Connect and verify authorization."""
        await self._client.connect()
        if not await self._client.is_user_authorized():
            raise MCPError(
                TELEGRAM_AUTH_REQUIRED,
                "Telegram session is not authorized. Run scripts/first-login.py first.",
            )
        logger.info("Telegram client connected and authorized.")

    async def disconnect(self) -> None:
        """Disconnect the client."""
        await self._client.disconnect()
        logger.info("Telegram client disconnected.")

    async def list_chats(
        self,
        include_archived: bool = False,
        limit: int = 200,
        query: str | None = None,
    ) -> list[ChatSummary]:
        """List joined groups and supergroups."""
        limit = _clamp_limit(limit, 200)
        results: list[ChatSummary] = []

        async for dialog in self._client.iter_dialogs(
            archived=include_archived
        ):
            entity = dialog.entity
            chat_type = _classify_entity(entity)

            # Only groups and supergroups by default
            if chat_type not in ("group", "supergroup"):
                continue

            title = getattr(entity, "title", "") or ""
            if query and query.lower() not in title.lower():
                continue

            username = getattr(entity, "username", None)
            participant_count = getattr(entity, "participants_count", None)

            results.append(
                ChatSummary(
                    chat_id=dialog.id,
                    title=title,
                    username=username,
                    type=chat_type,
                    is_forum=_is_forum(entity),
                    participant_count=participant_count,
                    unread_count=dialog.unread_count,
                    last_message_at=(
                        dialog.message.date if dialog.message else None
                    ),
                )
            )

            if len(results) >= limit:
                break

        return results

    async def get_chat(self, chat_id: int) -> ChatSummary:
        """Get metadata for a single chat."""
        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        chat_type = _classify_entity(entity)
        return ChatSummary(
            chat_id=chat_id,
            title=getattr(entity, "title", "") or "",
            username=getattr(entity, "username", None),
            type=chat_type,
            is_forum=_is_forum(entity),
            participant_count=getattr(entity, "participants_count", None),
        )

    async def list_topics(
        self, chat_id: int, limit: int = 100, query: str | None = None
    ) -> dict:
        """List forum topics. Returns dict with is_forum flag and topics list."""
        # Telegram's GetForumTopicsRequest caps at 100 per request
        limit = _clamp_limit(min(limit, 100), 100)

        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        if not _is_forum(entity):
            return {"is_forum": False, "topics": []}

        try:
            input_channel = await self._client.get_input_entity(chat_id)
            result = await self._client(
                GetForumTopicsRequest(
                    channel=input_channel,
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=limit,
                    q=query or "",
                )
            )
        except RPCError as exc:
            raise MCPError(TELEGRAM_ERROR, f"Failed to list topics: {exc}")

        # Build message-id-to-date lookup from the messages returned
        # alongside topics, so we can populate last_message_at.
        msg_dates: dict[int, datetime] = {}
        for m in getattr(result, "messages", []):
            if m.date:
                msg_dates[m.id] = m.date.replace(tzinfo=timezone.utc)

        topics: list[TopicSummary] = []
        for t in result.topics:
            # top_message is the ID of the latest message in this topic
            top_msg_id = getattr(t, "top_message", None)
            last_message_at = msg_dates.get(top_msg_id) if top_msg_id else None

            topics.append(
                TopicSummary(
                    topic_id=t.id,
                    title=t.title,
                    icon_color=getattr(t, "icon_color", None),
                    icon_emoji_id=getattr(t, "icon_emoji_id", None),
                    top_message_id=top_msg_id,
                    unread_count=getattr(t, "unread_count", None),
                    is_general=bool(getattr(t, "general", False)),
                    is_closed=bool(getattr(t, "closed", False)),
                    is_hidden=bool(getattr(t, "hidden", False)),
                    last_message_at=last_message_at,
                )
            )

        return {"is_forum": True, "topics": topics}

    async def get_messages(
        self,
        chat_id: int,
        limit: int = 50,
        before_message_id: int | None = None,
        allow_forum_root: bool = False,
    ) -> list[MessageSummary]:
        """Get messages from a regular group or non-forum chat."""
        limit = _clamp_limit(limit)

        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        if _is_forum(entity) and not allow_forum_root:
            raise MCPError(
                FORUM_ROOT_REJECTED,
                f"Chat {chat_id} is a forum supergroup. Use get_topic_messages "
                f"or pass allow_forum_root=true to read the root stream.",
            )

        kwargs: dict = {"entity": entity, "limit": limit}
        if before_message_id:
            kwargs["max_id"] = before_message_id

        messages: list[MessageSummary] = []
        async for msg in self._client.iter_messages(**kwargs):
            messages.append(_build_message(msg, chat_id))

        return messages

    async def get_topic_messages(
        self,
        chat_id: int,
        topic_id: int,
        limit: int = 50,
        before_message_id: int | None = None,
    ) -> list[MessageSummary]:
        """Get messages from a specific forum topic.

        Uses Telethon's reply_to parameter which maps to GetRepliesRequest
        for megagroups/forum supergroups. The General topic (topic_id=1)
        may need special handling — we fall back to client-side filtering
        if reply_to yields no results.
        """
        limit = _clamp_limit(limit)

        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        if not _is_forum(entity):
            raise MCPError(NOT_A_FORUM, f"Chat {chat_id} is not a forum supergroup.")

        kwargs: dict = {
            "entity": entity,
            "limit": limit,
            "reply_to": topic_id,
        }
        if before_message_id:
            kwargs["max_id"] = before_message_id

        messages: list[MessageSummary] = []
        try:
            async for msg in self._client.iter_messages(**kwargs):
                messages.append(_build_message(msg, chat_id, topic_id))
        except RPCError:
            # Fallback: General topic (id=1) or edge cases where
            # reply_to doesn't work. Use client-side filtering.
            logger.info(
                "reply_to=%d failed for chat %d, falling back to client-side filter",
                topic_id, chat_id,
            )
            messages = await self._get_topic_messages_filtered(
                entity, chat_id, topic_id, limit, before_message_id
            )

        return messages

    async def _get_topic_messages_filtered(
        self,
        entity,
        chat_id: int,
        topic_id: int,
        limit: int,
        before_message_id: int | None,
    ) -> list[MessageSummary]:
        """Fallback: iterate chat messages and filter by reply_to_top_id.

        Scans up to MAX_SCAN messages to avoid hanging on large chats.
        Results may be incomplete for very active chats.
        """
        kwargs: dict = {"entity": entity, "limit": MAX_SCAN}
        if before_message_id:
            kwargs["max_id"] = before_message_id

        messages: list[MessageSummary] = []
        async for msg in self._client.iter_messages(**kwargs):
            top_id = None
            if msg.reply_to:
                top_id = getattr(msg.reply_to, "reply_to_top_id", None)
                if top_id is None:
                    # Direct reply to topic root
                    top_id = getattr(msg.reply_to, "reply_to_msg_id", None)

            # For General topic (id=1), messages may have no reply_to at all
            if topic_id == 1:
                # General topic: messages with no thread association
                # or explicitly in thread 1
                if top_id is not None and top_id != 1:
                    continue
            else:
                if top_id != topic_id and msg.id != topic_id:
                    continue

            messages.append(_build_message(msg, chat_id, topic_id))
            if len(messages) >= limit:
                break

        return messages

    async def search_messages(
        self,
        chat_id: int,
        query: str,
        limit: int = 50,
    ) -> list[MessageSummary]:
        """Search messages in a chat using Telegram server-side search."""
        limit = _clamp_limit(limit)

        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        messages: list[MessageSummary] = []
        async for msg in self._client.iter_messages(
            entity=entity, search=query, limit=limit
        ):
            messages.append(_build_message(msg, chat_id))

        return messages

    async def search_topic_messages(
        self,
        chat_id: int,
        topic_id: int,
        query: str,
        limit: int = 50,
    ) -> list[MessageSummary]:
        """Search within a specific topic.

        Uses server-side search to narrow results, then filters by
        topic membership client-side. Scans up to MAX_SCAN search
        results to avoid hanging on large chats.
        """
        limit = _clamp_limit(limit)

        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        if not _is_forum(entity):
            raise MCPError(NOT_A_FORUM, f"Chat {chat_id} is not a forum supergroup.")

        messages: list[MessageSummary] = []
        scanned = 0

        # Server-side search first, then client-side topic filter
        async for msg in self._client.iter_messages(
            entity=entity, search=query, limit=MAX_SCAN
        ):
            scanned += 1

            # Check topic membership
            top_id = None
            if msg.reply_to:
                top_id = getattr(msg.reply_to, "reply_to_top_id", None)
                if top_id is None:
                    top_id = getattr(msg.reply_to, "reply_to_msg_id", None)

            if topic_id == 1:
                if top_id is not None and top_id != 1:
                    continue
            else:
                if top_id != topic_id and msg.id != topic_id:
                    continue

            messages.append(_build_message(msg, chat_id, topic_id))
            if len(messages) >= limit:
                break

        return messages
