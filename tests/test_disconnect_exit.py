"""The server exits once Telethon stops reconnecting, so systemd can restart it."""

from __future__ import annotations

import asyncio

import pytest

from conftest import make_reader
from telegram_read_mcp import server


class DisconnectClient:
    """Mimics TelegramClient.disconnected.

    Telethon returns a shielded future that fails with the last error when its
    reconnection attempts run out, and resolves to None on disconnect().
    """

    def __init__(self) -> None:
        self.future = asyncio.get_running_loop().create_future()
        self.disconnect_calls = 0

    async def connect(self):
        pass

    async def is_user_authorized(self):
        return True

    @property
    def disconnected(self):
        return asyncio.shield(self.future)

    async def disconnect(self):
        self.disconnect_calls += 1
        if not self.future.done():
            self.future.set_result(None)

    def give_up(self):
        self.future.set_exception(ConnectionError("Connection to Telegram failed 5 time(s)"))


class Exited(Exception):
    pass


@pytest.fixture
def exits(monkeypatch):
    """Records os._exit calls instead of ending the test run."""
    codes = []

    def fake_exit(code):
        codes.append(code)
        raise Exited(code)

    monkeypatch.setattr(server.os, "_exit", fake_exit)
    monkeypatch.setattr(server.logging, "shutdown", lambda: None)
    return codes


@pytest.fixture
def fake_lifespan(monkeypatch):
    """Makes server.lifespan build a reader around a DisconnectClient."""
    readers = []

    def build(cfg):
        reader = make_reader(DisconnectClient(), None)
        readers.append(reader)
        return reader

    monkeypatch.setattr(server, "TelegramReader", build)
    monkeypatch.setattr(server.config, "validate", lambda: None)
    return readers


def test_wait_disconnected_returns_the_error_telethon_gave_up_with():
    async def run():
        client = DisconnectClient()
        waiter = asyncio.create_task(make_reader(client, None).wait_disconnected())
        await asyncio.sleep(0)
        client.give_up()
        return await waiter

    error = asyncio.run(run())
    assert isinstance(error, ConnectionError)


def test_wait_disconnected_returns_none_after_disconnect():
    async def run():
        reader = make_reader(DisconnectClient(), None)
        waiter = asyncio.create_task(reader.wait_disconnected())
        await asyncio.sleep(0)
        await reader.disconnect()
        return await waiter

    assert asyncio.run(run()) is None


def test_exits_with_tempfail_when_telethon_gives_up(exits):
    async def run():
        client = DisconnectClient()
        watchdog = asyncio.create_task(server.exit_when_disconnected(make_reader(client, None)))
        await asyncio.sleep(0)
        client.give_up()
        with pytest.raises(Exited):
            await watchdog
        return client

    client = asyncio.run(run())
    assert exits == [server.EXIT_TELEGRAM_DISCONNECTED] == [75]
    assert client.disconnect_calls == 1


def test_lifespan_exits_when_telethon_gives_up(exits, fake_lifespan):
    async def run():
        async with server.lifespan(None) as ctx:
            assert exits == []
            ctx["reader"]._client.give_up()
            for _ in range(5):
                await asyncio.sleep(0)

    asyncio.run(run())
    assert exits == [75]


def test_lifespan_shutdown_does_not_exit(exits, fake_lifespan):
    async def run():
        async with server.lifespan(None):
            await asyncio.sleep(0)
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(run())
    assert exits == []
    assert fake_lifespan[0]._client.disconnect_calls == 1
