#!/usr/bin/env bash
# Start the Telegram Read MCP server in stdio mode.
# Useful for direct MCP client integration without HTTP.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

exec uv run python -m telegram_read_mcp.server --stdio
