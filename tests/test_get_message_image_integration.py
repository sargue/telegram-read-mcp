"""Integration test for get_message_image against a running server.

Non-destructive: it only reads. It never calls mark_read. Run it as the user
that will open the images (for example the agent user), on the server host:

    TG_TEST_MCP_URL=http://127.0.0.1:8765/mcp \\
    TG_TEST_IMAGE_CHAT_ID=<chat id> TG_TEST_IMAGE_MESSAGE_ID=<id of a photo message> \\
    uv run pytest tests/test_get_message_image_integration.py -v

Optional: TG_TEST_IMAGE_TOPIC_ID (forum topic of that message) and
TG_TEST_TEXT_MESSAGE_ID (a message in the same chat without an image). The
IDs come from the environment so no private IDs live in the repo. The test
is skipped when they are missing or the server (and its Telegram session) is
not reachable. Output never includes the image or its caption.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from telegram_read_mcp.image_store import ALLOWED_MIME_TYPES, sniff_image_mime

URL = os.environ.get("TG_TEST_MCP_URL", "")
CHAT_ID = os.environ.get("TG_TEST_IMAGE_CHAT_ID", "")
MESSAGE_ID = os.environ.get("TG_TEST_IMAGE_MESSAGE_ID", "")
TOPIC_ID = os.environ.get("TG_TEST_IMAGE_TOPIC_ID", "")
TEXT_MESSAGE_ID = os.environ.get("TG_TEST_TEXT_MESSAGE_ID", "")

pytestmark = pytest.mark.skipif(
    not (URL and CHAT_ID and MESSAGE_ID),
    reason="set TG_TEST_MCP_URL, TG_TEST_IMAGE_CHAT_ID and TG_TEST_IMAGE_MESSAGE_ID",
)

READ_TOOLS = {
    "list_chats", "get_chat", "list_topics", "get_messages", "get_topic_messages",
    "search_messages", "search_topic_messages",
}


async def _call(tool: str | None, args: dict):
    from fastmcp import Client

    async with Client(URL) as client:
        if tool is None:
            return await client.list_tools()
        result = await client.call_tool(tool, args, raise_on_error=False)
        assert not result.is_error, result.content[0].text
        return json.loads(result.content[0].text)


def call(tool: str, **args):
    return asyncio.run(_call(tool, args))


@pytest.fixture(scope="module")
def tools():
    try:
        return {t.name: t for t in asyncio.run(_call(None, {}))}
    except Exception as exc:  # server down or session not authorized
        pytest.skip(f"MCP server at {URL} not reachable: {type(exc).__name__}")


@pytest.fixture(scope="module")
def ids():
    return {
        "chat_id": int(CHAT_ID),
        "message_id": int(MESSAGE_ID),
        "topic_id": int(TOPIC_ID) if TOPIC_ID else None,
    }


def _unread(chat_id: int) -> int | None:
    for chat in call("list_chats", include_archived=True):
        if chat["chat_id"] == chat_id:
            return chat["unread_count"]
    return None


def test_tools_list(tools):
    assert READ_TOOLS <= set(tools)
    assert "get_message_image" in tools
    schema = tools["get_message_image"].inputSchema
    assert set(schema["properties"]) == {"chat_id", "message_id", "topic_id"}
    assert set(schema["required"]) == {"chat_id", "message_id"}
    if "mark_read" in tools:  # opt-in; unchanged contract when enabled
        mark = tools["mark_read"]
        assert set(mark.inputSchema["properties"]) == {"chat_id", "topic_id", "max_message_id"}
        assert mark.annotations.readOnlyHint is False


def test_existing_tools_still_work(tools, ids):
    chat = call("get_chat", chat_id=ids["chat_id"])
    assert chat["chat_id"] == ids["chat_id"]
    before = ids["message_id"] + 1
    if ids["topic_id"] is not None:
        msgs = call("get_topic_messages", chat_id=ids["chat_id"], topic_id=ids["topic_id"],
                    limit=1, before_message_id=before)
    else:
        msgs = call("get_messages", chat_id=ids["chat_id"], limit=1,
                    before_message_id=before, allow_forum_root=True)
    assert msgs and msgs[0]["message_id"] == ids["message_id"]
    assert msgs[0]["has_media"] is True
    assert msgs[0]["media_type"] in ("MessageMediaPhoto", "MessageMediaDocument")


def test_download_is_readable_image(tools, ids):
    unread_before = _unread(ids["chat_id"])
    args = {k: v for k, v in ids.items() if v is not None}
    image = call("get_message_image", **args)

    assert "error" not in image, image
    assert image["chat_id"] == ids["chat_id"]
    assert image["message_id"] == ids["message_id"]
    assert image["mime_type"] in ALLOWED_MIME_TYPES
    path = image["path"]
    assert os.path.isabs(path) and os.path.realpath(path) == path

    # Readable by this user (the client), with the expected format and size.
    with open(path, "rb") as f:
        data = f.read()
    assert len(data) == image["size"] > 0
    assert sniff_image_mime(data[:16]) == image["mime_type"]
    if image["mime_type"] == "image/jpeg":
        assert data.rstrip(b"\x00").endswith(b"\xff\xd9")

    # Group-readable only; nobody else can list or read the directory.
    st = os.stat(path)
    assert stat.S_IMODE(st.st_mode) == 0o640
    dir_st = os.stat(os.path.dirname(path))
    assert dir_st.st_mode & 0o007 == 0
    if st.st_uid != os.geteuid():
        assert not os.access(os.path.dirname(path), os.W_OK)
        assert not os.access(path, os.W_OK)

    # Downloading must not mark anything as read.
    if unread_before is not None:
        assert _unread(ids["chat_id"]) >= unread_before


def test_negative_cases(tools, ids):
    chat_id = ids["chat_id"]
    assert call("get_message_image", chat_id=chat_id, message_id=0)["error"] == "INVALID_MESSAGE_ID"
    assert call("get_message_image", chat_id=chat_id, message_id=-3)["error"] == "INVALID_MESSAGE_ID"
    assert call("get_message_image", chat_id=chat_id, message_id=2**31 - 1)["error"] == "MESSAGE_NOT_FOUND"
    assert call("get_message_image", chat_id=1, message_id=ids["message_id"])["error"] == "CHAT_NOT_FOUND"

    text_id = int(TEXT_MESSAGE_ID) if TEXT_MESSAGE_ID else None
    if text_id is None:
        if ids["topic_id"] is not None:
            msgs = call("get_topic_messages", chat_id=chat_id, topic_id=ids["topic_id"], limit=50)
        else:
            msgs = call("get_messages", chat_id=chat_id, limit=50, allow_forum_root=True)
        text_id = next((m["message_id"] for m in msgs
                        if not m["has_media"] and not m["is_service"]), None)
    if text_id is None:
        pytest.skip("no message without media found; set TG_TEST_TEXT_MESSAGE_ID")
    assert call("get_message_image", chat_id=chat_id, message_id=text_id)["error"] == "NO_IMAGE"

    if ids["topic_id"] is not None:
        other = 1 if ids["topic_id"] != 1 else 2**31 - 1
        result = call("get_message_image", chat_id=chat_id, message_id=ids["message_id"], topic_id=other)
        assert result["error"] == "MESSAGE_NOT_FOUND"
