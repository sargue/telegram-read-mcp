"""Environment-based configuration."""

import os
import logging
from dotenv import load_dotenv, find_dotenv

logger = logging.getLogger(__name__)

load_dotenv(find_dotenv(usecwd=True))


class Config:
    """Server configuration loaded from environment variables."""

    def __init__(self) -> None:
        self.tg_api_id: int = int(os.environ.get("TG_API_ID", "0"))
        self.tg_api_hash: str = os.environ.get("TG_API_HASH", "")
        self.tg_session_path: str = os.environ.get(
            "TG_SESSION_PATH", "telegram_read_mcp"
        )
        self.mcp_host: str = os.environ.get("MCP_HOST", "127.0.0.1")
        self.mcp_port: int = int(os.environ.get("MCP_PORT", "8765"))
        # Opt-in: the only setting that exposes a state-changing tool.
        self.allow_mark_read: bool = os.environ.get(
            "TG_ALLOW_MARK_READ", ""
        ).strip().lower() in ("1", "true", "yes")

    def validate(self) -> None:
        """Raise if config is invalid."""
        if not self.tg_api_id or not self.tg_api_hash:
            raise ValueError(
                "TG_API_ID and TG_API_HASH are required. "
                "Get them from https://my.telegram.org"
            )
        if self.mcp_host not in ("127.0.0.1", "localhost", "::1"):
            logger.warning(
                "MCP_HOST=%s is not loopback — this server has NO auth and NO TLS. "
                "Binding to non-loopback is strongly discouraged.",
                self.mcp_host,
            )


config = Config()
