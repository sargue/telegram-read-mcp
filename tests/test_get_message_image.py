"""Unit tests for get_message_image: media selection, topic rule, storage and limits."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import time

import pytest
from telethon.errors import FloodWaitError
from telethon.tl import types

from telegram_read_mcp import server
from telegram_read_mcp.errors import MCPError
from telegram_read_mcp.image_store import sniff_image_mime
from telegram_read_mcp.telegram_client import _image_source, _in_topic

from conftest import (
    JPEG, PNG, FakeClient, channel, dir_files, document, make_reader, make_store,
    message, photo, reply,
)

NAME_RE = r"^tg-[0-9a-f]{32}\.(jpg|png|webp|gif)$"


def fetch(reader, *args):
    return asyncio.run(reader.get_message_image(*args))


def error_code(reader, *args) -> str:
    with pytest.raises(MCPError) as exc:
        fetch(reader, *args)
    return exc.value.code


# --- format sniffing -------------------------------------------------------

@pytest.mark.parametrize("head, mime", [
    (JPEG, "image/jpeg"),
    (PNG, "image/png"),
    (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp"),
    (b"GIF89a\x01\x00", "image/gif"),
    (b"<svg xmlns=", None),
    (b"%PDF-1.7", None),
    (b"\x00\x00\x00\x18ftypheic", None),
    (b"", None),
])
def test_sniff_image_mime(head, mime):
    assert sniff_image_mime(head) == mime


# --- topic membership ------------------------------------------------------

@pytest.mark.parametrize("reply_to, msg_id, topic_id, expected", [
    (reply(msg_id=500), 501, 500, True),               # top-level post in topic 500
    (reply(msg_id=510, top_id=500), 511, 500, True),   # reply inside topic 500
    (reply(msg_id=510, top_id=500), 511, 600, False),  # other topic
    (None, 500, 500, True),                            # the topic root itself
    (None, 42, 500, False),                            # General message, asked for 500
    (None, 42, 1, True),                               # General: no reply_to
    (reply(msg_id=1), 43, 1, True),                    # General: explicit thread 1
    (reply(msg_id=500), 501, 1, False),                # topic 500 is not General
])
def test_in_topic(reply_to, msg_id, topic_id, expected):
    assert _in_topic(message(msg_id, reply_to=reply_to), topic_id) is expected


def test_in_topic_matches_existing_filter():
    """_in_topic must agree with the filter in _get_topic_messages_filtered."""
    msgs = [
        message(1), message(42), message(43, reply_to=reply(msg_id=1)),
        message(500), message(501, reply_to=reply(msg_id=500)),
        message(511, reply_to=reply(msg_id=510, top_id=500)),
        message(601, reply_to=reply(msg_id=600)),
        message(612, reply_to=reply(msg_id=42)),
    ]

    class IterClient:
        def iter_messages(self, **kwargs):
            async def gen():
                for m in msgs:
                    yield m
            return gen()

    reader = make_reader(IterClient(), None)
    for topic_id in (1, 500, 600):
        filtered = asyncio.run(
            reader._get_topic_messages_filtered(None, 1234, topic_id, 100, None)
        )
        assert [m.message_id for m in filtered] == [
            m.id for m in msgs if _in_topic(m, topic_id)
        ]


# --- media selection -------------------------------------------------------

def test_photo_uses_largest_real_size():
    video = types.VideoSize(type="u", w=640, h=640, size=10**7)
    src, thumb, size, w, h = _image_source(
        types.MessageMediaPhoto(photo=photo(video_sizes=[video]))
    )
    assert isinstance(src, types.Photo)
    assert (thumb, size, w, h) == ("y", len(JPEG), 1280, 960)


def test_image_document_accepted():
    src, thumb, size, w, h = _image_source(types.MessageMediaDocument(document=document()))
    assert isinstance(src, types.Document)
    assert (thumb, size, w, h) == (None, len(PNG), 640, 480)


@pytest.mark.parametrize("media, code", [
    (None, "NO_IMAGE"),
    # Web page previews carry a photo but are external content.
    (types.MessageMediaWebPage(webpage=types.WebPage(
        id=1, url="https://example.com", display_url="example.com", hash=0, photo=photo(),
    )), "NO_IMAGE"),
    (types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1)), "NO_IMAGE"),
    (types.MessageMediaPhoto(photo=photo(), ttl_seconds=10), "NO_IMAGE"),
    (types.MessageMediaPhoto(photo=photo(sizes=[
        types.PhotoStrippedSize(type="i", bytes=b"\x01"),
    ])), "NO_IMAGE"),
    (types.MessageMediaDocument(document=document(mime="application/pdf")), "NO_IMAGE"),
    (types.MessageMediaDocument(document=document(mime="video/mp4", attributes=[
        types.DocumentAttributeVideo(duration=1, w=1, h=1),
    ])), "NO_IMAGE"),
    (types.MessageMediaDocument(document=document(mime="image/webp", attributes=[
        types.DocumentAttributeSticker(alt="x", stickerset=types.InputStickerSetEmpty()),
    ])), "NO_IMAGE"),
    (types.MessageMediaDocument(document=document(mime="image/gif", attributes=[
        types.DocumentAttributeAnimated(),
    ])), "NO_IMAGE"),
    (types.MessageMediaDocument(document=document(), ttl_seconds=5), "NO_IMAGE"),
    (types.MessageMediaDocument(document=types.DocumentEmpty(id=1)), "NO_IMAGE"),
    (types.MessageMediaDocument(document=document(mime="image/heic")), "UNSUPPORTED_IMAGE_FORMAT"),
    (types.MessageMediaDocument(document=document(mime="image/svg+xml")), "UNSUPPORTED_IMAGE_FORMAT"),
    (types.MessageMediaGeo(geo=types.GeoPointEmpty()), "NO_IMAGE"),
])
def test_rejected_media(media, code):
    with pytest.raises(MCPError) as exc:
        _image_source(media)
    assert exc.value.code == code


# --- end to end with a fake client -----------------------------------------

def test_photo_download(image_dir):
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    store = make_store(image_dir)
    before = time.time()
    image = fetch(make_reader(client, store), -1001234, 100)

    assert client.call_names() == ["get_entity", "get_messages", "download_media"]
    assert client.calls[2] == ("download_media", "Photo", "y")
    assert image.media_type == "MessageMediaPhoto"
    assert image.mime_type == "image/jpeg"
    assert image.size == len(JPEG)
    assert (image.width, image.height) == (1280, 960)
    assert os.path.dirname(image.path) == os.path.realpath(image_dir)
    assert os.path.basename(image.path) in dir_files(image_dir)
    assert re.match(NAME_RE, os.path.basename(image.path))
    assert image.path.endswith(".jpg")
    with open(image.path, "rb") as f:
        assert f.read() == JPEG
    assert stat.S_IMODE(os.stat(image.path).st_mode) == 0o640
    assert image.expires_at.timestamp() >= before + 3600 - 1
    assert dir_files(image_dir) == [os.path.basename(image.path)]  # no temp files left


def test_document_name_ignores_sender_file_name(image_dir):
    client = FakeClient(
        msg=message(100, types.MessageMediaDocument(document=document())), payload=PNG,
    )
    image = fetch(make_reader(client, make_store(image_dir)), -1001234, 100)
    assert image.mime_type == "image/png"
    assert image.path.endswith(".png")
    assert "passwd" not in image.path
    assert os.path.dirname(image.path) == os.path.realpath(image_dir)


def test_file_mode_with_restrictive_umask(image_dir):
    old = os.umask(0o077)
    try:
        client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
        image = fetch(make_reader(client, make_store(image_dir)), -1001234, 100)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(image.path).st_mode) == 0o640


def test_web_page_is_never_downloaded(image_dir):
    media = types.MessageMediaWebPage(webpage=types.WebPage(
        id=1, url="https://example.com", display_url="example.com", hash=0, photo=photo(),
    ))
    client = FakeClient(msg=message(100, media))
    assert error_code(make_reader(client, make_store(image_dir)), -1001234, 100) == "NO_IMAGE"
    assert "download_media" not in client.call_names()
    assert dir_files(image_dir) == []


def test_text_message(image_dir):
    client = FakeClient(msg=message(100, text="hello"))
    assert error_code(make_reader(client, make_store(image_dir)), -1001234, 100) == "NO_IMAGE"


@pytest.mark.parametrize("message_id, topic_id", [(0, None), (-5, None), (2**31, None), (10, 0), (10, -1)])
def test_invalid_ids_make_no_calls(image_dir, message_id, topic_id):
    client = FakeClient()
    reader = make_reader(client, make_store(image_dir))
    assert error_code(reader, -1001234, message_id, topic_id) == "INVALID_MESSAGE_ID"
    assert client.calls == []


def test_message_not_found(image_dir):
    client = FakeClient(msg=None)
    assert error_code(make_reader(client, make_store(image_dir)), -1001234, 999) == "MESSAGE_NOT_FOUND"


def test_chat_not_found(image_dir):
    client = FakeClient(entity=False)
    assert error_code(make_reader(client, make_store(image_dir)), 42, 1) == "CHAT_NOT_FOUND"


def test_topic_mismatch(image_dir):
    media = types.MessageMediaPhoto(photo=photo())
    client = FakeClient(msg=message(511, media, reply_to=reply(msg_id=510, top_id=500)))
    reader = make_reader(client, make_store(image_dir))
    assert error_code(reader, -1001234, 511, 600) == "MESSAGE_NOT_FOUND"
    assert "download_media" not in client.call_names()


def test_topic_match_and_general(image_dir):
    media = types.MessageMediaPhoto(photo=photo())
    store = make_store(image_dir)
    in_topic = FakeClient(msg=message(511, media, reply_to=reply(msg_id=510, top_id=500)))
    assert fetch(make_reader(in_topic, store), -1001234, 511, 500).topic_id == 500
    general = FakeClient(msg=message(42, media))
    assert fetch(make_reader(general, store), -1001234, 42, 1).topic_id == 1


def test_topic_on_non_forum_chat(image_dir):
    client = FakeClient(entity=channel(forum=False), msg=message(100))
    assert error_code(make_reader(client, make_store(image_dir)), -1001234, 100, 5) == "NOT_A_FORUM"


def test_declared_size_too_large(image_dir):
    big = document(size=5 * 1024 * 1024)
    client = FakeClient(msg=message(100, types.MessageMediaDocument(document=big)))
    reader = make_reader(client, make_store(image_dir, max_bytes=1024 * 1024))
    assert error_code(reader, -1001234, 100) == "IMAGE_TOO_LARGE"
    assert "download_media" not in client.call_names()
    assert dir_files(image_dir) == []


def test_actual_size_too_large(image_dir):
    # Declared size is small, but Telegram sends more bytes than the limit.
    client = FakeClient(
        msg=message(100, types.MessageMediaDocument(document=document(size=100))),
        payload=PNG + b"\x00" * 4096, chunk=512,
    )
    reader = make_reader(client, make_store(image_dir, max_bytes=2048))
    assert error_code(reader, -1001234, 100) == "IMAGE_TOO_LARGE"
    assert dir_files(image_dir) == []
    assert reader.images._reserved == 0


def test_content_not_matching_an_image(image_dir):
    client = FakeClient(
        msg=message(100, types.MessageMediaDocument(document=document(mime="image/jpeg"))),
        payload=b"<html><script>alert(1)</script></html>",
    )
    assert error_code(make_reader(client, make_store(image_dir)), -1001234, 100) == "UNSUPPORTED_IMAGE_FORMAT"
    assert dir_files(image_dir) == []


def test_flood_wait_is_rate_limited(image_dir):
    client = FakeClient(
        msg=message(100, types.MessageMediaPhoto(photo=photo())),
        download_error=FloodWaitError(request=None, capture=30),
    )
    assert error_code(make_reader(client, make_store(image_dir)), -1001234, 100) == "RATE_LIMITED"
    assert dir_files(image_dir) == []


def test_rate_limit(image_dir):
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    reader = make_reader(client, make_store(image_dir, rate_per_minute=2))
    fetch(reader, -1001234, 100)
    fetch(reader, -1001234, 100)
    assert error_code(reader, -1001234, 100) == "RATE_LIMITED"
    assert client.call_names().count("get_entity") == 2


def test_storage_full(image_dir):
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    reader = make_reader(client, make_store(image_dir, max_bytes=len(JPEG), dir_max_bytes=len(JPEG) * 2))
    fetch(reader, -1001234, 100)
    fetch(reader, -1001234, 100)
    assert error_code(reader, -1001234, 100) == "IMAGE_STORAGE_FULL"
    assert len(dir_files(image_dir)) == 2


def test_concurrency_limit(image_dir):
    active = 0
    peak = 0

    class SlowClient(FakeClient):
        async def download_media(self, media, file=None, thumb=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return await super().download_media(media, file, thumb)

    client = SlowClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    reader = make_reader(client, make_store(image_dir, max_concurrent=2))

    async def run():
        return await asyncio.gather(*(reader.get_message_image(-1001234, 100) for _ in range(6)))

    assert len(asyncio.run(run())) == 6
    assert peak == 2


# --- directory handling and TTL --------------------------------------------

def test_sweep_deletes_only_expired_own_files(image_dir):
    store = make_store(image_dir, ttl_seconds=60)
    old = time.time() - 3600
    names = {
        "expired": "tg-" + "a" * 32 + ".jpg",
        "fresh": "tg-" + "b" * 32 + ".png",
        "stale_part": ".tg-" + "c" * 32 + ".part",
        "foreign": "notes.txt",
        "foreign_like": "tg-short.jpg",
    }
    for key, name in names.items():
        (image_dir / name).write_bytes(b"x")
        if key != "fresh":
            os.utime(image_dir / name, (old, old))
    store.sweep()
    assert dir_files(image_dir) == sorted([names["fresh"], names["foreign"], names["foreign_like"]])


@pytest.mark.parametrize("mode, ok", [(0o750, True), (0o2750, True), (0o700, True), (0o755, False), (0o770, False), (0o777, False)])
def test_directory_permission_checks(image_dir, mode, ok):
    os.chmod(image_dir, mode)
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    reader = make_reader(client, make_store(image_dir))
    if ok:
        fetch(reader, -1001234, 100)
    else:
        assert error_code(reader, -1001234, 100) == "IMAGE_DIR_UNAVAILABLE"
        assert "download_media" not in client.call_names()


def test_missing_directory(tmp_path):
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    reader = make_reader(client, make_store(tmp_path / "missing"))
    assert error_code(reader, -1001234, 100) == "IMAGE_DIR_UNAVAILABLE"


def test_directory_swapped_for_symlink(tmp_path, image_dir):
    store = make_store(image_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    os.rmdir(image_dir)
    os.symlink(elsewhere, image_dir)
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    assert error_code(make_reader(client, store), -1001234, 100) == "IMAGE_DIR_UNAVAILABLE"
    assert os.listdir(elsewhere) == []


def test_relative_directory_rejected():
    with pytest.raises(ValueError):
        make_store("images")


# --- tool wrapper ----------------------------------------------------------

class _Ctx:
    def __init__(self, reader):
        self.lifespan_context = {"reader": reader}


def test_tool_returns_json(image_dir):
    client = FakeClient(msg=message(100, types.MessageMediaPhoto(photo=photo())))
    ctx = _Ctx(make_reader(client, make_store(image_dir)))
    result = json.loads(asyncio.run(server.get_message_image(ctx, -1001234, 100)))
    assert set(result) == {
        "chat_id", "topic_id", "message_id", "media_type", "mime_type", "size",
        "width", "height", "path", "expires_at",
    }
    assert result["chat_id"] == -1001234 and result["message_id"] == 100


def test_tool_returns_error_json(image_dir):
    ctx = _Ctx(make_reader(FakeClient(msg=None), make_store(image_dir)))
    result = json.loads(asyncio.run(server.get_message_image(ctx, -1001234, 7)))
    assert result["error"] == "MESSAGE_NOT_FOUND"
    assert "message" in result
