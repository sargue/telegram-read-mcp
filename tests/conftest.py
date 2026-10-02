"""Shared fixtures: Telethon objects and a fake client that rejects unexpected calls."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from telethon.tl import types

from telegram_read_mcp.image_store import ImageStore
from telegram_read_mcp.telegram_client import TelegramReader

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 200 + b"\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
DATE = datetime(2026, 10, 1, tzinfo=timezone.utc)


def channel(forum: bool = True, channel_id: int = 1234) -> types.Channel:
    return types.Channel(
        id=channel_id, title="Test", photo=types.ChatPhotoEmpty(), date=DATE,
        megagroup=True, forum=forum,
    )


def photo(sizes=None, video_sizes=None) -> types.Photo:
    if sizes is None:
        sizes = [
            types.PhotoStrippedSize(type="i", bytes=b"\x01\x28\x1e"),
            types.PhotoSize(type="m", w=320, h=240, size=len(JPEG) // 2),
            types.PhotoSizeProgressive(type="y", w=1280, h=960, sizes=[100, len(JPEG)]),
        ]
    return types.Photo(
        id=1, access_hash=2, file_reference=b"", date=DATE, sizes=sizes, dc_id=2,
        video_sizes=video_sizes,
    )


def document(mime: str = "image/png", size: int = len(PNG), attributes=None) -> types.Document:
    if attributes is None:
        attributes = [
            types.DocumentAttributeImageSize(w=640, h=480),
            types.DocumentAttributeFilename(file_name="../../etc/passwd.png"),
        ]
    return types.Document(
        id=3, access_hash=4, file_reference=b"", date=DATE, mime_type=mime, size=size,
        dc_id=2, attributes=attributes,
    )


def message(msg_id: int = 100, media=None, reply_to=None, text: str = "") -> types.Message:
    return types.Message(
        id=msg_id, peer_id=types.PeerChannel(1234), date=DATE, message=text,
        media=media, reply_to=reply_to,
    )


def reply(msg_id: int | None = None, top_id: int | None = None) -> types.MessageReplyHeader:
    return types.MessageReplyHeader(
        reply_to_msg_id=msg_id, reply_to_top_id=top_id, forum_topic=True,
    )


class FakeClient:
    """Stands in for TelegramClient in the image path.

    Only get_entity, get_messages and download_media exist. Any other
    attribute, or a raw request via __call__, fails the test, which is how
    the tests prove the image path never marks anything as read or sends
    anything.
    """

    def __init__(self, entity=None, msg=None, payload: bytes = JPEG, chunk: int = 64,
                 download_error: Exception | None = None) -> None:
        self.entity = entity if entity is not None else channel()
        self.msg = msg
        self.payload = payload
        self.chunk = chunk
        self.download_error = download_error
        self.calls: list[tuple] = []

    async def get_entity(self, chat_id):
        self.calls.append(("get_entity", chat_id))
        if self.entity is False:
            raise ValueError(f"Could not find the input entity for {chat_id}")
        return self.entity

    async def get_messages(self, entity, ids=None, **kwargs):
        self.calls.append(("get_messages", ids, kwargs))
        return self.msg

    async def download_media(self, media, file=None, thumb=None):
        self.calls.append(("download_media", type(media).__name__, thumb))
        if self.download_error is not None:
            raise self.download_error
        for i in range(0, len(self.payload), self.chunk):
            file.write(self.payload[i:i + self.chunk])
        return file

    async def __call__(self, request):
        raise AssertionError(f"unexpected Telegram request {type(request).__name__}")

    def __getattr__(self, name):
        raise AssertionError(f"unexpected client call {name}")

    def call_names(self) -> list[str]:
        return [c[0] for c in self.calls]


def make_store(directory, **overrides) -> ImageStore:
    kwargs = dict(
        ttl_seconds=3600, max_bytes=1024 * 1024, dir_max_bytes=8 * 1024 * 1024,
        max_concurrent=2, rate_per_minute=100,
    )
    kwargs.update(overrides)
    return ImageStore(str(directory), **kwargs)


def make_reader(client, store) -> TelegramReader:
    """A TelegramReader with a fake client, without creating a session file."""
    reader = object.__new__(TelegramReader)
    reader._client = client
    reader.images = store
    return reader


@pytest.fixture
def image_dir(tmp_path):
    d = tmp_path / "images"
    d.mkdir()
    os.chmod(d, 0o750)
    return d


def dir_files(directory) -> list[str]:
    return sorted(os.listdir(directory))
