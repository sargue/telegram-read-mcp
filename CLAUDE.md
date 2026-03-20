# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

A read-only Telegram MCP server using Telethon (user sessions) and FastMCP (Streamable HTTP). Exposes 7 tools for reading Telegram chats and forum topics. Strictly read-only — no writes to Telegram.

## Commands

```bash
# Install / sync project environment
uv sync

# Run server (HTTP on 127.0.0.1:8765/mcp)
uv run telegram-read-mcp

# Run server (stdio for direct MCP client integration)
uv run python -m telegram_read_mcp.server --stdio

# First-time login (creates .session file)
uv run python scripts/first-login.py
```

No test suite exists — validation is manual against a live Telegram account.

`uv.lock` should be committed. Use `uv sync --frozen` for reproducible deploys. `uvx` is not the primary runtime path for this repo; use the project-local environment instead.

## Architecture

**Data flow:** `config.py` → `telegram_client.py` → `server.py`

- **config.py** — Singleton `config` loaded from `.env` at import time. `validate()` checks credentials and warns on non-loopback binding.
- **errors.py** — `MCPError(code, message)` with 7 structured error codes. Tools catch these and return JSON `{"error": code, "message": msg}` instead of raising.
- **models.py** — Three Pydantic v2 models: `ChatSummary`, `TopicSummary`, `MessageSummary`. All tool output is serialized via `model_dump(mode="json")`.
- **telegram_client.py** — `TelegramReader` class wrapping Telethon. All read operations live here. Key constants: `MAX_LIMIT=200`, `MAX_SCAN=5000` (safety cap for client-side filtering).
- **server.py** — FastMCP app with async lifespan that creates/destroys the `TelegramReader`. 7 `@mcp.tool` functions delegate to `TelegramReader` methods and serialize results as JSON strings.

**Lifespan pattern:** The `TelegramReader` is created in an `@asynccontextmanager` lifespan, yielded as `{"reader": reader}`, and accessed in tools via `ctx.lifespan_context["reader"]`.

## Telegram Forum Topic Semantics

This is the trickiest part of the codebase:

- Forum supergroups are **one chat** with thread-based topics, not separate chats.
- **Primary path:** `iter_messages(entity, reply_to=topic_id)` maps to Telegram's `GetRepliesRequest`. Works for regular topics in megagroups.
- **Fallback path:** For the General topic (id=1) or when `reply_to` fails with `RPCError`, falls back to iterating messages and filtering by `reply_to_top_id`. Capped at `MAX_SCAN` messages.
- **General topic (id=1):** Messages may have no `reply_to` at all. Filter logic: include messages where `top_id is None` or `top_id == 1`.
- `get_messages()` **rejects** forum supergroups by default — callers must use `get_topic_messages()` or pass `allow_forum_root=true`.
- `GetForumTopicsRequest` uses `peer=` (not `channel=`) and is capped at 100 per request (Telegram API limit).
- `search_topic_messages` uses server-side search first (`search=query`), then client-side topic filtering on results.

## Media Caption Handling

When a Telegram message has media, Telethon puts the caption in `msg.text`. The code separates this: `text=None` and `media_caption=caption`. Service messages also get `text=None` with `is_service=True`.

## FastMCP API Notes

- FastMCP 3.x uses `instructions=` not `description=` in the constructor.
- Transport: `mcp.run(transport="http", host=..., port=...)` serves at `/mcp`.
- Tools return `str` (JSON), not Pydantic models directly.

## Login

QR code login (option 1 in `first-login.py`) is the recommended method — phone+code delivery via `SentCodeTypeApp` can be unreliable. The script handles 2FA (`SessionPasswordNeededError`).
