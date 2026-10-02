"""Structured MCP error codes."""

from __future__ import annotations


# Error code constants
CHAT_NOT_FOUND = "CHAT_NOT_FOUND"
NOT_A_FORUM = "NOT_A_FORUM"
TOPIC_NOT_FOUND = "TOPIC_NOT_FOUND"
INVALID_LIMIT = "INVALID_LIMIT"
TELEGRAM_ERROR = "TELEGRAM_ERROR"
TELEGRAM_AUTH_REQUIRED = "TELEGRAM_AUTH_REQUIRED"
FORUM_ROOT_REJECTED = "FORUM_ROOT_REJECTED"
INVALID_MESSAGE_ID = "INVALID_MESSAGE_ID"
MESSAGE_NOT_FOUND = "MESSAGE_NOT_FOUND"
NO_IMAGE = "NO_IMAGE"
UNSUPPORTED_IMAGE_FORMAT = "UNSUPPORTED_IMAGE_FORMAT"
IMAGE_TOO_LARGE = "IMAGE_TOO_LARGE"
IMAGE_STORAGE_FULL = "IMAGE_STORAGE_FULL"
IMAGE_DIR_UNAVAILABLE = "IMAGE_DIR_UNAVAILABLE"
RATE_LIMITED = "RATE_LIMITED"


class MCPError(Exception):
    """Structured error with machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}
