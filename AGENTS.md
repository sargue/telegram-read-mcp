# Repository Guidelines

## Project Structure & Module Organization
Core code lives in `src/telegram_read_mcp/`. Keep transport and tool registration in `server.py`, Telegram API access in `telegram_client.py`, shared schemas in `models.py`, configuration in `config.py`, and structured failures in `errors.py`. Helper entrypoints live in `scripts/` (`first-login.py`, `run-http.sh`, `run-stdio.sh`). Deployment assets are in `systemd/`. Use `.env.example` as the template for local configuration; do not commit real credentials or `.session` files.

## Build, Test, and Development Commands
Create a local environment and install the package in editable mode:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

Run the one-time Telegram login flow with `python scripts/first-login.py`. Start the server in HTTP mode with `scripts/run-http.sh` or in stdio mode with `scripts/run-stdio.sh`. The packaged entrypoint is `telegram-read-mcp`; `python -m telegram_read_mcp.server --stdio` is the equivalent direct module command.

## Coding Style & Naming Conventions
Follow the existing Python style: 4-space indentation, `snake_case` for modules/functions, `PascalCase` for classes, and explicit type hints on public functions. Keep imports grouped as standard library, third-party, then local package imports. Match the current style of short docstrings and straightforward control flow. No formatter or linter config is committed yet, so keep changes PEP 8 aligned and consistent with nearby files.

## Testing Guidelines
There is no committed automated test suite or coverage gate yet. For now, validate changes manually by running the login script, starting the server, and exercising the affected MCP tools. If you add tests, place them under `tests/` and name files `test_<feature>.py`. Prioritize coverage around pagination, forum-topic edge cases, and error handling.

## Commit & Pull Request Guidelines
Recent history uses Conventional Commits such as `feat:`, `fix:`, and `docs:`; continue that format. Keep commits focused and explain behavior changes, not implementation trivia. Pull requests should include a short problem statement, a summary of user-visible changes, any required `.env` or deployment updates, and the manual verification steps you ran. For protocol changes, include example tool inputs or outputs.

## Security & Architecture Notes
This server is intentionally read-only. Do not add message sending or other mutating Telegram operations without explicit approval. Keep `MCP_HOST` on loopback unless you are also adding authentication and transport security.
