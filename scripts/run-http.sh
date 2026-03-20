#!/usr/bin/env bash
# Start the Telegram Read MCP server in HTTP mode.
# Reads config from .env in the project root.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

exec python -m telegram_read_mcp.server
