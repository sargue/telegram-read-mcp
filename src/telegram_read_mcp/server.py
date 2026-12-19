"""FastMCP server exposing read-only Telegram tools, plus an opt-in mark_read."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager

from fastmcp import FastMCP, Context

from telegram_read_mcp.config import config
from telegram_read_mcp.errors import MCPError
from telegram_read_mcp.telegram_client import TelegramReader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Exit status when the Telegram connection is lost for good. EX_TEMPFAIL:
# a temporary failure, worth restarting.
EXIT_TELEGRAM_DISCONNECTED = 75


async def exit_when_disconnected(reader: TelegramReader) -> None:
    """Exit the process once Telethon stops trying to reconnect.

    Otherwise the server outlives its Telegram connection: HTTP keeps
    answering, every tool fails, and nothing restarts it. A non-zero exit
    lets the service manager (systemd Restart=on-failure) start a new
    process, which connects again.

    It exits with os._exit, not a graceful shutdown: after a SIGTERM, uvicorn
    re-raises the signal, and systemd treats death by SIGTERM, like status 0,
    as a clean exit that Restart=on-failure does not restart.
    """
    error = await reader.wait_disconnected()
    logger.error(
        "Telegram connection lost and Telethon stopped retrying (%s). "
        "Exiting with status %d so the service manager restarts the server.",
        error or "disconnected", EXIT_TELEGRAM_DISCONNECTED,
    )
    try:
        # Saves and closes the session file. Best effort: we exit regardless.
        await asyncio.wait_for(reader.disconnect(), timeout=5)
    except Exception:
        logger.exception("Error closing the Telegram client before exiting")
    logging.shutdown()
    os._exit(EXIT_TELEGRAM_DISCONNECTED)


@asynccontextmanager
async def lifespan(server):
    """Initialize and tear down the Telegram client."""
    config.validate()
    reader = TelegramReader(config)
    await reader.connect()
    sweeper = None
    if reader.images is not None:
        reader.images.check()
        sweeper = asyncio.create_task(reader.images.run_sweeper())
    watchdog = asyncio.create_task(exit_when_disconnected(reader))
    try:
        yield {"reader": reader}
    finally:
        # Cancel before disconnecting, or a normal shutdown would exit with
        # EXIT_TELEGRAM_DISCONNECTED.
        watchdog.cancel()
        if sweeper is not None:
            sweeper.cancel()
        await reader.disconnect()


mcp = FastMCP(
    "Telegram Read MCP",
    instructions=(
        "Read access to Telegram chats and forum topics, plus marking them as read"
        if config.allow_mark_read
        else "Read-only access to Telegram chats and forum topics"
    ),
    lifespan=lifespan,
)


def _get_reader(ctx: Context) -> TelegramReader:
    """Extract the TelegramReader from lifespan context."""
    return ctx.lifespan_context["reader"]


def _error_response(exc: MCPError) -> str:
    """Format an MCPError as JSON string for tool return."""
    return json.dumps(exc.to_dict())


@mcp.tool
async def list_chats(
    ctx: Context,
    include_archived: bool = False,
    limit: int = 200,
    query: str | None = None,
) -> str:
    """List joined Telegram groups and supergroups.

    Args:
        include_archived: Include archived chats. Default false.
        limit: Max chats to return (1-200). Default 200.
        query: Filter chats by title substring.

    Returns:
        JSON array of chat objects with id, title, type, is_forum, etc.
    """
    try:
        reader = _get_reader(ctx)
        chats = await reader.list_chats(include_archived, limit, query)
        return json.dumps([c.model_dump(mode="json") for c in chats])
    except MCPError as exc:
        return _error_response(exc)


@mcp.tool
async def get_chat(ctx: Context, chat_id: int) -> str:
    """Get metadata for a single Telegram chat.

    Args:
        chat_id: The Telegram chat ID.

    Returns:
        JSON object with chat metadata including is_forum flag.
    """
    try:
        reader = _get_reader(ctx)
        chat = await reader.get_chat(chat_id)
        return json.dumps(chat.model_dump(mode="json"))
    except MCPError as exc:
        return _error_response(exc)


@mcp.tool
async def list_topics(
    ctx: Context,
    chat_id: int,
    limit: int = 100,
    query: str | None = None,
) -> str:
    """List forum topics for a supergroup.

    Returns is_forum=false with empty topics list for non-forum chats.

    Args:
        chat_id: The forum supergroup chat ID.
        limit: Max topics to return (1-200). Default 100.
        query: Filter topics by title substring.

    Returns:
        JSON object with is_forum flag and topics array.
    """
    try:
        reader = _get_reader(ctx)
        result = await reader.list_topics(chat_id, limit, query)
        # Serialize TopicSummary objects in the topics list
        serialized = {
            "is_forum": result["is_forum"],
            "topics": [t.model_dump(mode="json") for t in result["topics"]],
        }
        return json.dumps(serialized)
    except MCPError as exc:
        return _error_response(exc)


@mcp.tool
async def get_messages(
    ctx: Context,
    chat_id: int,
    limit: int = 50,
    before_message_id: int | None = None,
    allow_forum_root: bool = False,
) -> str:
    """Read messages from a regular group chat.

    Rejects forum supergroups unless allow_forum_root=true is passed.
    Use get_topic_messages for forum topic messages.

    Args:
        chat_id: The chat ID.
        limit: Max messages to return (1-200). Default 50.
        before_message_id: Return messages before this ID (for pagination).
        allow_forum_root: Allow reading from forum supergroup root. Default false.

    Returns:
        JSON array of message objects.
    """
    try:
        reader = _get_reader(ctx)
        msgs = await reader.get_messages(chat_id, limit, before_message_id, allow_forum_root)
        return json.dumps([m.model_dump(mode="json") for m in msgs])
    except MCPError as exc:
        return _error_response(exc)


@mcp.tool
async def get_topic_messages(
    ctx: Context,
    chat_id: int,
    topic_id: int,
    limit: int = 50,
    before_message_id: int | None = None,
) -> str:
    """Read messages from a specific forum topic.

    Topic messages are retrieved using Telegram's thread/reply semantics.
    The General topic (topic_id=1) uses fallback filtering.

    Args:
        chat_id: The forum supergroup chat ID.
        topic_id: The topic ID (from list_topics).
        limit: Max messages to return (1-200). Default 50.
        before_message_id: Return messages before this ID (for pagination).

    Returns:
        JSON array of message objects belonging to the topic.
    """
    try:
        reader = _get_reader(ctx)
        msgs = await reader.get_topic_messages(chat_id, topic_id, limit, before_message_id)
        return json.dumps([m.model_dump(mode="json") for m in msgs])
    except MCPError as exc:
        return _error_response(exc)


@mcp.tool
async def search_messages(
    ctx: Context,
    chat_id: int,
    query: str,
    limit: int = 50,
) -> str:
    """Search messages in a chat using Telegram server-side search.

    Args:
        chat_id: The chat ID to search in.
        query: Search query string.
        limit: Max results (1-200). Default 50.

    Returns:
        JSON array of matching message objects.
    """
    try:
        reader = _get_reader(ctx)
        msgs = await reader.search_messages(chat_id, query, limit)
        return json.dumps([m.model_dump(mode="json") for m in msgs])
    except MCPError as exc:
        return _error_response(exc)


@mcp.tool
async def search_topic_messages(
    ctx: Context,
    chat_id: int,
    topic_id: int,
    query: str,
    limit: int = 50,
) -> str:
    """Search messages within a specific forum topic.

    Uses client-side filtering since Telegram doesn't support combined
    search + thread filtering. May be slower for large topics.

    Args:
        chat_id: The forum supergroup chat ID.
        topic_id: The topic ID to search within.
        query: Search query string.
        limit: Max results (1-200). Default 50.

    Returns:
        JSON array of matching message objects from the topic.
    """
    try:
        reader = _get_reader(ctx)
        msgs = await reader.search_topic_messages(chat_id, topic_id, query, limit)
        return json.dumps([m.model_dump(mode="json") for m in msgs])
    except MCPError as exc:
        return _error_response(exc)


async def get_message_image(
    ctx: Context,
    chat_id: int,
    message_id: int,
    topic_id: int | None = None,
) -> str:
    """Save the image in one Telegram message to a local file and return its path.

    Accepts photos and image documents (JPEG, PNG, WebP, GIF). Web page
    previews, stickers, videos and other files are rejected. Nothing is
    marked as read.

    The file gets a server-generated name in a fixed directory and is deleted
    at expires_at. The path is only usable by a process on the same host that
    can read that directory.

    Args:
        chat_id: The chat ID.
        message_id: The message ID, e.g. from get_topic_messages where
            has_media is true and media_type is MessageMediaPhoto or
            MessageMediaDocument.
        topic_id: Forum topic ID (from list_topics). Optional. If set, the
            message must belong to that topic.

    Returns:
        JSON object with chat_id, topic_id, message_id, media_type,
        mime_type, size (bytes), width, height, path (absolute) and
        expires_at.
    """
    try:
        reader = _get_reader(ctx)
        image = await reader.get_message_image(chat_id, message_id, topic_id)
        return json.dumps(image.model_dump(mode="json"))
    except MCPError as exc:
        return _error_response(exc)


# Writes downloaded images to TG_IMAGE_DIR, so it is registered only when that
# directory is configured. It does not change Telegram state.
if config.image_dir:
    mcp.tool(get_message_image, annotations={"readOnlyHint": True})


async def mark_read(
    ctx: Context,
    chat_id: int,
    topic_id: int | None = None,
    max_message_id: int | None = None,
) -> str:
    """Mark a chat or forum topics as read. This changes Telegram state.

    - Regular group: marks the whole chat as read. Omit topic_id.
    - Forum with topic_id: marks that topic as read (General is topic_id=1).
    - Forum without topic_id: marks every topic with unread messages as read.

    In small groups, senders can see that you have read their messages.

    Args:
        chat_id: The chat ID.
        topic_id: Forum topic to mark as read (from list_topics). Omit to
            mark the whole chat.
        max_message_id: Only mark messages up to and including this ID.
            Pass the newest message ID you actually read so messages that
            arrived since stay unread. Default: everything.

    Returns:
        JSON object with chat_id, is_forum, marked (topic_id and read_max_id
        for each chat or topic marked) and failed (topics that could not be
        marked, with the Telegram error).
    """
    try:
        reader = _get_reader(ctx)
        result = await reader.mark_read(chat_id, topic_id, max_message_id)
        return json.dumps(result.model_dump(mode="json"))
    except MCPError as exc:
        return _error_response(exc)


# The only state-changing tool, so it is registered only on explicit opt-in.
if config.allow_mark_read:
    mcp.tool(
        mark_read,
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    )


def main():
    """Entry point for the MCP server."""
    config.validate()
    if config.allow_mark_read:
        logger.info("TG_ALLOW_MARK_READ is on: the mark_read tool is enabled")
    if config.image_dir:
        logger.info("get_message_image is enabled, saving images to %s", config.image_dir)
    transport = "stdio" if "--stdio" in sys.argv else "http"
    if transport == "http":
        logger.info(
            "Starting Telegram Read MCP on %s:%d",
            config.mcp_host, config.mcp_port,
        )
        mcp.run(transport="http", host=config.mcp_host, port=config.mcp_port)
    else:
        logger.info("Starting Telegram Read MCP in stdio mode")
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
