# AGENTS.md

Read-only Telegram MCP server: Telethon (user session) behind FastMCP, exposing 7 tools for reading chats and forum topics, plus two opt-in tools: `get_message_image` (saves a message image to a local file) and `mark_read`. `scripts/` holds the login script and run wrappers, and `systemd/` holds the deployment unit and the tmpfiles.d entry for the image directory.

## Hard constraints

- Read-only by default. The single approved exception is `mark_read` (`TelegramReader.mark_read`), which `server.py` registers only when `TG_ALLOW_MARK_READ` is true. Never add other Telegram calls that change state (send, edit, delete, react, join/leave), or register a state-changing tool unconditionally, without explicit approval.
- Keep `MCP_HOST` on loopback: the HTTP transport has no auth and no TLS.
- `get_message_image` (`TelegramReader.get_message_image`, registered only when `TG_IMAGE_DIR` is set) writes only to `TG_IMAGE_DIR`, under names from `image_store.py`, and returns a path, never image bytes. Keep it to photos and image documents: no web page previews, external URLs, videos, generic documents or caller-chosen paths.
- `.env` and `*.session` files are credentials (a session file grants full account access). Never commit, print, or copy them.

## Commands

```bash
uv sync                                            # commit uv.lock after dependency changes
uv run telegram-read-mcp                           # HTTP on 127.0.0.1:8765/mcp
uv run python -m telegram_read_mcp.server --stdio  # stdio
uv run pytest                                      # tests (integration test skips without TG_TEST_* vars)
```

## Verifying changes

Run `uv run pytest`. The unit tests need no credentials. The integration test (`tests/test_get_message_image_integration.py`) needs a running server and IDs from environment variables, and is skipped otherwise. Running the server needs `.env` credentials and an authorized session file. `scripts/first-login.py` creates the session, but it is interactive (QR scan or phone code), so ask the user to run it. Without a session, this offline check imports everything and lists the registered tools:

```bash
uv run python -c "import asyncio; from telegram_read_mcp.server import mcp; print(sorted(t.name for t in asyncio.run(mcp.list_tools())))"
```

`.env` and the session file (`TG_SESSION_PATH`, default `telegram_read_mcp`) are resolved relative to the working directory, so run from the repo root.

Put tests in `tests/test_<feature>.py`. `tests/conftest.py` has Telethon object builders and a `FakeClient` that fails on any call outside an allowlist. Still missing: pagination and the other tools' forum-topic edge cases.

## Conventions

- All Telethon calls live in `TelegramReader` (`telegram_client.py`). Tools in `server.py` are thin wrappers. Image file handling (directory checks, naming, TTL, limits) lives in `ImageStore` (`image_store.py`).
- Tools return a JSON string and don't raise for expected failures. The reader raises `MCPError(code, message)`, and the tool catches it and returns `{"error": code, "message": message}`. Serialize models with `model_dump(mode="json")`.
- `uv.lock` pins FastMCP 3.x even though `pyproject.toml` allows `>=2.0`. Write against the 3.x API.
- No formatter or linter is configured. Match the style of nearby code and don't reformat unrelated lines.
- Conventional Commits (`feat:`, `fix:`, `docs:`, `build:`), one focused change per commit. PR descriptions list user-visible changes, any `.env` or deployment changes, and the manual verification done. For tool changes, include example inputs and outputs.

## Forum topic semantics

- A forum is one supergroup chat. Its topics are threads inside it, not separate chats. `topic_id` comes from `list_topics`.
- `get_messages` rejects forum chats (`FORUM_ROOT_REJECTED`) unless `allow_forum_root=true`. Topic reads go through `get_topic_messages`.
- Primary path: `iter_messages(entity, reply_to=topic_id)`, which becomes Telegram's `GetRepliesRequest`.
- Fallback: only an `RPCError` from the primary path triggers it (this is the expected case for the General topic, id=1). The fallback scans recent chat messages and filters them client-side, up to `MAX_SCAN` (5000), so results can be incomplete. An empty primary result does not trigger it, whatever the method docstring says.
- Client-side topic membership: `reply_to_top_id` if set, otherwise `reply_to_msg_id` (a direct reply to the topic root). For General, a message with no `reply_to` also belongs to the topic.
- `get_message_image` checks an optional `topic_id` with the same rule (`_in_topic`). A test compares it with the fallback filter, so change both together.
- `search_topic_messages` runs a server-side `search=` over the whole chat, then applies the same client-side topic filter, capped at `MAX_SCAN`.
- Mark as read mirrors Telegram Desktop. For a non-forum chat it calls `send_read_acknowledge` (ReadHistory). For a forum it calls `messages.ReadDiscussionRequest(peer, msg_id=topic_id, read_max_id=top_message)` for one topic, or for every topic with `unread_count > 0` when no `topic_id` is given. The General topic uses the same call with `msg_id=1`. Telegram Desktop marks a whole forum read the same way, topic by topic, so there is no single call for it.
- Topics are listed with `telethon.tl.functions.messages.GetForumTopicsRequest(peer=...)`. The old `channels` variant with `channel=` no longer exists in Telethon 1.42. Telegram returns at most 100 topics per request. `list_topics` returns one page. `_list_all_topics` pages with the last topic's id plus the id and date of its `top_message`, as Telegram Desktop does.
