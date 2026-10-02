"""Regression tests: mark_read behaves as before and stays opt-in."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

from telethon.tl import types
from telethon.tl.functions.messages import GetForumTopicsByIDRequest, ReadDiscussionRequest

from conftest import DATE, channel, make_reader, message

READ_TOOLS = {
    "list_chats", "get_chat", "list_topics", "get_messages", "get_topic_messages",
    "search_messages", "search_topic_messages",
}


class MarkReadClient:
    def __init__(self, entity, latest_id=50, top_message=900):
        self.entity = entity
        self.latest_id = latest_id
        self.top_message = top_message
        self.calls = []

    async def get_entity(self, chat_id):
        return self.entity

    async def get_input_entity(self, entity):
        return types.InputPeerChannel(channel_id=1234, access_hash=0)

    async def get_messages(self, entity, limit=None):
        return [message(self.latest_id)]

    async def send_read_acknowledge(self, entity, max_id=None):
        self.calls.append(("send_read_acknowledge", max_id))

    async def __call__(self, request):
        self.calls.append((type(request).__name__, getattr(request, "read_max_id", None)))
        if isinstance(request, GetForumTopicsByIDRequest):
            topic = types.ForumTopic(
                id=request.topics[0], date=DATE, peer=types.PeerChannel(1234), title="t",
                icon_color=0, top_message=self.top_message, read_inbox_max_id=0,
                read_outbox_max_id=0, unread_count=3, unread_mentions_count=0,
                unread_reactions_count=0, from_id=types.PeerUser(1),
                notify_settings=types.PeerNotifySettings(),
            )
            return types.messages.ForumTopics(
                count=1, topics=[topic], messages=[], chats=[], users=[], pts=0,
            )
        assert isinstance(request, ReadDiscussionRequest)


def test_mark_read_regular_chat_caps_at_max_message_id():
    client = MarkReadClient(channel(forum=False), latest_id=50)
    result = asyncio.run(make_reader(client, None).mark_read(-1001234, max_message_id=40))
    assert client.calls == [("send_read_acknowledge", 40)]
    assert result.model_dump(mode="json") == {
        "chat_id": -1001234, "is_forum": False,
        "marked": [{"topic_id": None, "read_max_id": 40}], "failed": [],
    }


def test_mark_read_forum_topic_uses_read_discussion():
    client = MarkReadClient(channel(forum=True), top_message=900)
    result = asyncio.run(make_reader(client, None).mark_read(-1001234, topic_id=500))
    assert client.calls == [
        ("GetForumTopicsByIDRequest", None), ("ReadDiscussionRequest", 900),
    ]
    assert result.marked[0].topic_id == 500 and result.marked[0].read_max_id == 900


def _tool_names(cwd, **env) -> set[str]:
    code = (
        "import asyncio, json; from telegram_read_mcp.server import mcp; "
        "print(json.dumps(sorted(t.name for t in asyncio.run(mcp.list_tools()))))"
    )
    # Set both switches explicitly (empty means off) so a .env cannot override
    # them, and run outside the repo.
    env = {"TG_ALLOW_MARK_READ": "", "TG_IMAGE_DIR": "", **env}
    out = subprocess.run(
        [sys.executable, "-c", code], env={**os.environ, **env}, capture_output=True,
        text=True, check=True, cwd=cwd,
    )
    return set(json.loads(out.stdout))


def test_tool_registration(tmp_path):
    image_dir = "/var/cache/telegram-read-mcp"
    assert _tool_names(tmp_path) == READ_TOOLS
    assert _tool_names(tmp_path, TG_ALLOW_MARK_READ="true") == READ_TOOLS | {"mark_read"}
    assert _tool_names(tmp_path, TG_IMAGE_DIR=image_dir) == READ_TOOLS | {"get_message_image"}
    assert _tool_names(tmp_path, TG_ALLOW_MARK_READ="true", TG_IMAGE_DIR=image_dir) == (
        READ_TOOLS | {"mark_read", "get_message_image"}
    )
