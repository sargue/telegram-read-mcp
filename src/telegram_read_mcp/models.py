"""Pydantic v2 models for normalized MCP tool output."""

from __future__ import annotations

from datetime import datetime
from pydantic import BaseModel


class ChatSummary(BaseModel):
    """Normalized chat metadata."""
    chat_id: int
    title: str
    username: str | None = None
    type: str  # "group", "supergroup", "channel", "user"
    is_forum: bool = False
    participant_count: int | None = None
    unread_count: int | None = None
    last_message_at: datetime | None = None


class TopicSummary(BaseModel):
    """Normalized forum topic metadata."""
    topic_id: int
    title: str
    icon_color: int | None = None
    icon_emoji_id: int | None = None
    top_message_id: int | None = None
    unread_count: int | None = None
    is_general: bool = False
    is_closed: bool = False
    is_hidden: bool = False
    last_message_at: datetime | None = None


class MessageSummary(BaseModel):
    """Normalized message data."""
    chat_id: int
    topic_id: int | None = None
    message_id: int
    date: datetime
    sender_id: int | None = None
    sender_name: str | None = None
    sender_username: str | None = None
    text: str | None = None
    has_media: bool = False
    media_type: str | None = None
    media_caption: str | None = None
    reply_to_message_id: int | None = None
    reply_to_top_id: int | None = None
    is_service: bool = False
