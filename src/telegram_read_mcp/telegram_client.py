"""Thin Telethon wrapper for Telegram reads and the opt-in mark-as-read."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient
from telethon.tl.types import (
    Channel,
    Chat,
    User,
    MessageService,
    PeerChannel,
    ForumTopic,
    MessageMediaPhoto,
    MessageMediaDocument,
    Photo,
    PhotoSize,
    PhotoSizeProgressive,
    Document,
    DocumentAttributeImageSize,
    DocumentAttributeSticker,
    DocumentAttributeCustomEmoji,
    DocumentAttributeVideo,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
)
from telethon.tl.functions.messages import (
    GetForumTopicsRequest,
    GetForumTopicsByIDRequest,
    ReadDiscussionRequest,
)
from telethon.errors import (
    ChatIdInvalidError,
    ChannelPrivateError,
    FloodWaitError,
    PeerIdInvalidError,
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
    INVALID_MESSAGE_ID,
    MESSAGE_NOT_FOUND,
    NO_IMAGE,
    UNSUPPORTED_IMAGE_FORMAT,
    IMAGE_DIR_UNAVAILABLE,
    RATE_LIMITED,
)
from telegram_read_mcp.image_store import (
    ALLOWED_MIME_TYPES,
    ImageStore,
    normalize_mime,
)
from telegram_read_mcp.models import (
    ChatSummary,
    TopicSummary,
    MessageSummary,
    MarkReadResult,
    ReadMark,
    ReadFailure,
    MessageImage,
)

logger = logging.getLogger(__name__)

MAX_LIMIT = 200
MAX_SCAN = 5000  # Safety cap for client-side filtered iterations
MAX_TOPIC_PAGES = 50  # Safety cap when paging all forum topics (100 per page)
MAX_MESSAGE_ID = 2**31 - 1  # Message IDs are 32-bit in the Telegram API
DOWNLOAD_TIMEOUT = 120  # seconds for one image download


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


def _in_topic(msg, topic_id: int) -> bool:
    """Whether msg belongs to a forum topic.

    The same rule as the client-side filters in _get_topic_messages_filtered
    and search_topic_messages: reply_to_top_id if set, otherwise
    reply_to_msg_id (a direct reply to the topic root). For General (id=1),
    messages with no reply_to also belong.
    """
    top_id = None
    if msg.reply_to:
        top_id = getattr(msg.reply_to, "reply_to_top_id", None)
        if top_id is None:
            top_id = getattr(msg.reply_to, "reply_to_msg_id", None)
    if topic_id == 1:
        return top_id is None or top_id == 1
    return top_id == topic_id or msg.id == topic_id


def _largest_photo_size(photo: Photo) -> tuple[PhotoSize | PhotoSizeProgressive | None, int]:
    """Largest full-size image of a photo and its byte count.

    Inline thumbnails, SVG outlines and video sizes are skipped, so the
    download is always a real image.
    """
    best, best_bytes = None, -1
    for size in photo.sizes:
        if isinstance(size, PhotoSize):
            n = size.size
        elif isinstance(size, PhotoSizeProgressive) and size.sizes:
            n = max(size.sizes)
        else:
            continue
        if n > best_bytes:
            best, best_bytes = size, n
    return best, best_bytes


def _image_source(media) -> tuple:
    """Pick the image to download from a message's media, or raise MCPError.

    Only a photo or an image document qualifies. Web page previews, games,
    invoices, stories and other media are rejected even when they carry a
    photo, so nothing outside the message itself is fetched.

    Returns (Photo or Document, thumb size type or None, declared size,
    width, height).
    """
    if isinstance(media, MessageMediaPhoto):
        if media.ttl_seconds:
            raise MCPError(NO_IMAGE, "Self-destructing photos are not supported.")
        photo = media.photo
        if not isinstance(photo, Photo):
            raise MCPError(NO_IMAGE, "The photo is no longer available.")
        size, n = _largest_photo_size(photo)
        if size is None:
            raise MCPError(NO_IMAGE, "The photo has no downloadable image size.")
        return photo, size.type, n, size.w, size.h

    if isinstance(media, MessageMediaDocument):
        if media.ttl_seconds:
            raise MCPError(NO_IMAGE, "Self-destructing media is not supported.")
        doc = media.document
        if not isinstance(doc, Document):
            raise MCPError(NO_IMAGE, "The document is no longer available.")
        if media.video or media.round or media.voice:
            raise MCPError(NO_IMAGE, "The document is a video, animation or audio file.")
        av_kinds = (DocumentAttributeVideo, DocumentAttributeAnimated, DocumentAttributeAudio)
        width = height = None
        for attr in doc.attributes:
            if isinstance(attr, (DocumentAttributeSticker, DocumentAttributeCustomEmoji)):
                raise MCPError(NO_IMAGE, "Stickers are not supported.")
            if isinstance(attr, av_kinds):
                raise MCPError(NO_IMAGE, "The document is a video, animation or audio file.")
            if isinstance(attr, DocumentAttributeImageSize):
                width, height = attr.w, attr.h
        mime = normalize_mime(doc.mime_type)
        if not mime.startswith("image/"):
            raise MCPError(NO_IMAGE, f"The document is not an image (type {mime or 'unknown'}).")
        if mime not in ALLOWED_MIME_TYPES:
            raise MCPError(
                UNSUPPORTED_IMAGE_FORMAT,
                f"Image type {mime} is not supported. Supported: "
                f"{', '.join(ALLOWED_MIME_TYPES)}.",
            )
        return doc, None, doc.size, width, height

    kind = type(media).__name__ if media is not None else "none"
    raise MCPError(NO_IMAGE, f"The message has no photo or image document (media: {kind}).")


def _rpc_error(exc: RPCError, action: str) -> MCPError:
    """Map a Telegram error to MCPError, keeping flood waits distinct."""
    if isinstance(exc, FloodWaitError):
        return MCPError(RATE_LIMITED, f"Telegram rate limit while {action}. Retry in {exc.seconds} s.")
    return MCPError(TELEGRAM_ERROR, f"Telegram error while {action}: {exc}")


class TelegramReader:
    """Telegram client wrapper.

    Read-only except for mark_read, which the server only exposes when
    TG_ALLOW_MARK_READ is enabled.
    """

    def __init__(self, cfg: Config) -> None:
        self._client = TelegramClient(
            cfg.tg_session_path, cfg.tg_api_id, cfg.tg_api_hash
        )
        self.images: ImageStore | None = None
        if cfg.image_dir:
            self.images = ImageStore(
                cfg.image_dir,
                ttl_seconds=cfg.image_ttl_seconds,
                max_bytes=cfg.image_max_bytes,
                dir_max_bytes=cfg.image_dir_max_bytes,
                max_concurrent=cfg.image_max_concurrent,
                rate_per_minute=cfg.image_rate_per_minute,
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

    async def wait_disconnected(self) -> BaseException | None:
        """Wait until the client is disconnected for good.

        After a drop, Telethon reconnects on its own up to connection_retries
        times (5 by default). If those run out, it stays disconnected and every
        request fails with "Cannot send requests while disconnected".

        Returns the error Telethon gave up with, or None after disconnect().
        Call only after connect().
        """
        try:
            await self._client.disconnected
        except Exception as exc:
            return exc
        return None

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
            input_peer = await self._client.get_input_entity(chat_id)
            result = await self._client(
                GetForumTopicsRequest(
                    peer=input_peer,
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

    async def get_message_image(
        self,
        chat_id: int,
        message_id: int,
        topic_id: int | None = None,
    ) -> MessageImage:
        """Download the image in one message to the image directory.

        Read-only: fetches the message by ID and downloads the photo or image
        document with upload.getFile. Nothing is marked as read, sent or
        edited. Accepts MessageMediaPhoto, and MessageMediaDocument when the
        MIME type is an allowed image type. The file content is checked
        again after download.
        """
        if self.images is None:
            raise MCPError(IMAGE_DIR_UNAVAILABLE, "Image downloads are disabled. Set TG_IMAGE_DIR.")
        if not 1 <= message_id <= MAX_MESSAGE_ID:
            raise MCPError(INVALID_MESSAGE_ID, f"message_id must be a positive message ID, got {message_id}")
        if topic_id is not None and not 1 <= topic_id <= MAX_MESSAGE_ID:
            raise MCPError(INVALID_MESSAGE_ID, f"topic_id must be a positive message ID, got {topic_id}")

        async with self.images.slot():
            try:
                entity = await self._client.get_entity(chat_id)
            except (ChatIdInvalidError, ChannelPrivateError, PeerIdInvalidError, ValueError) as exc:
                raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")
            except RPCError as exc:
                raise _rpc_error(exc, f"getting chat {chat_id}")

            if topic_id is not None and not _is_forum(entity):
                raise MCPError(NOT_A_FORUM, f"Chat {chat_id} is not a forum supergroup.")

            try:
                msg = await self._client.get_messages(entity, ids=message_id)
            except RPCError as exc:
                raise _rpc_error(exc, f"getting message {message_id}")
            if msg is None:
                raise MCPError(MESSAGE_NOT_FOUND, f"Message {message_id} not found in chat {chat_id}.")
            if topic_id is not None and not _in_topic(msg, topic_id):
                raise MCPError(
                    MESSAGE_NOT_FOUND,
                    f"Message {message_id} is not in topic {topic_id} of chat {chat_id}.",
                )

            media = getattr(msg, "media", None)
            source, thumb, declared_size, width, height = _image_source(media)
            pending = self.images.create(declared_size)
            try:
                result = await asyncio.wait_for(
                    self._client.download_media(source, file=pending, thumb=thumb),
                    DOWNLOAD_TIMEOUT,
                )
                if result is None:
                    raise MCPError(TELEGRAM_ERROR, "Telegram returned no image data.")
                path, mime, size, mtime = pending.commit()
            except RPCError as exc:
                raise _rpc_error(exc, f"downloading the image in message {message_id}")
            except TimeoutError:
                raise MCPError(TELEGRAM_ERROR, f"Image download timed out after {DOWNLOAD_TIMEOUT} s.")
            finally:
                pending.discard()  # no-op after a successful commit

        logger.info("Saved image from chat %d message %d (%d bytes)", chat_id, message_id, size)
        reply_to_top_id = getattr(msg.reply_to, "reply_to_top_id", None) if msg.reply_to else None
        return MessageImage(
            chat_id=chat_id,
            topic_id=topic_id if topic_id is not None else reply_to_top_id,
            message_id=message_id,
            media_type=type(media).__name__,
            mime_type=mime,
            size=size,
            width=width,
            height=height,
            path=path,
            expires_at=datetime.fromtimestamp(mtime, timezone.utc)
            + timedelta(seconds=self.images.ttl_seconds),
        )

    async def mark_read(
        self,
        chat_id: int,
        topic_id: int | None = None,
        max_message_id: int | None = None,
    ) -> MarkReadResult:
        """Mark a chat, one forum topic, or every forum topic as read.

        This is the only method that changes Telegram state. It mirrors
        Telegram Desktop:
        - Non-forum chat: ReadHistory up to the latest message.
        - Forum with topic_id: ReadDiscussion for that topic (General is id=1).
        - Forum without topic_id: ReadDiscussion for every topic with unread
          messages. Per-topic failures are collected, not raised.

        max_message_id caps the read position, so messages that arrived after
        the caller last looked stay unread.
        """
        if max_message_id is not None and max_message_id < 1:
            raise MCPError(
                INVALID_MESSAGE_ID,
                f"max_message_id must be positive, got {max_message_id}",
            )

        try:
            entity = await self._client.get_entity(chat_id)
        except (ChatIdInvalidError, ChannelPrivateError, ValueError) as exc:
            raise MCPError(CHAT_NOT_FOUND, f"Chat {chat_id} not found: {exc}")

        def cap(msg_id: int) -> int:
            if max_message_id is None:
                return msg_id
            return min(msg_id, max_message_id)

        if not _is_forum(entity):
            if topic_id is not None:
                raise MCPError(
                    NOT_A_FORUM, f"Chat {chat_id} is not a forum supergroup."
                )
            try:
                latest = await self._client.get_messages(entity, limit=1)
                if not latest:
                    return MarkReadResult(chat_id=chat_id, is_forum=False)
                read_max_id = cap(latest[0].id)
                await self._client.send_read_acknowledge(entity, max_id=read_max_id)
            except RPCError as exc:
                raise MCPError(
                    TELEGRAM_ERROR, f"Failed to mark chat {chat_id} as read: {exc}"
                )
            return MarkReadResult(
                chat_id=chat_id,
                is_forum=False,
                marked=[ReadMark(read_max_id=read_max_id)],
            )

        input_peer = await self._client.get_input_entity(entity)

        if topic_id is not None:
            try:
                result = await self._client(
                    GetForumTopicsByIDRequest(peer=input_peer, topics=[topic_id])
                )
            except RPCError as exc:
                raise MCPError(TELEGRAM_ERROR, f"Failed to get topic {topic_id}: {exc}")
            topic = next(
                (
                    t for t in result.topics
                    if isinstance(t, ForumTopic) and t.id == topic_id
                ),
                None,
            )
            if topic is None:
                raise MCPError(
                    TOPIC_NOT_FOUND, f"Topic {topic_id} not found in chat {chat_id}."
                )
            read_max_id = cap(topic.top_message)
            try:
                await self._client(
                    ReadDiscussionRequest(
                        peer=input_peer, msg_id=topic_id, read_max_id=read_max_id
                    )
                )
            except RPCError as exc:
                raise MCPError(
                    TELEGRAM_ERROR, f"Failed to mark topic {topic_id} as read: {exc}"
                )
            return MarkReadResult(
                chat_id=chat_id,
                is_forum=True,
                marked=[ReadMark(topic_id=topic_id, read_max_id=read_max_id)],
            )

        try:
            topics = await self._list_all_topics(input_peer)
        except RPCError as exc:
            raise MCPError(TELEGRAM_ERROR, f"Failed to list topics: {exc}")

        marked: list[ReadMark] = []
        failed: list[ReadFailure] = []
        for topic in topics:
            read_max_id = cap(topic.top_message)
            if not topic.unread_count or read_max_id <= topic.read_inbox_max_id:
                continue
            try:
                await self._client(
                    ReadDiscussionRequest(
                        peer=input_peer, msg_id=topic.id, read_max_id=read_max_id
                    )
                )
            except RPCError as exc:
                logger.warning(
                    "Failed to mark topic %d in chat %d as read: %s",
                    topic.id, chat_id, exc,
                )
                failed.append(ReadFailure(topic_id=topic.id, message=str(exc)))
                continue
            marked.append(ReadMark(topic_id=topic.id, read_max_id=read_max_id))

        return MarkReadResult(
            chat_id=chat_id, is_forum=True, marked=marked, failed=failed
        )

    async def _list_all_topics(self, input_peer) -> list[ForumTopic]:
        """Fetch every topic in a forum, paging GetForumTopicsRequest.

        Offsets follow Telegram Desktop: the last topic's id plus the id and
        date of its latest message. Deleted topics are skipped. Stops after
        MAX_TOPIC_PAGES pages.
        """
        topics: list[ForumTopic] = []
        seen: set[int] = set()
        offset_date = None
        offset_id = 0
        offset_topic = 0

        for _ in range(MAX_TOPIC_PAGES):
            result = await self._client(
                GetForumTopicsRequest(
                    peer=input_peer,
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_topic=offset_topic,
                    limit=100,
                )
            )
            new_topics = [t for t in result.topics if t.id not in seen]
            if not new_topics:
                break
            for t in new_topics:
                seen.add(t.id)
                if isinstance(t, ForumTopic):
                    topics.append(t)
            if len(seen) >= result.count:
                break

            msg_dates = {
                m.id: m.date for m in result.messages if getattr(m, "date", None)
            }
            last = result.topics[-1]
            offset_topic = last.id
            last_msg_id = getattr(last, "top_message", None)
            if last_msg_id in msg_dates:
                offset_id = last_msg_id
                offset_date = msg_dates[last_msg_id]
        else:
            logger.warning(
                "Stopped listing forum topics after %d pages (%d topics)",
                MAX_TOPIC_PAGES, len(seen),
            )

        return topics
