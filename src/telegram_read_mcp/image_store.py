"""Local storage for images downloaded from Telegram messages.

Images are written to one fixed directory under server-generated names and
deleted after a TTL, so an MCP client running as another local user can open
them by path. The directory is expected to be setgid with the reader's group
(mode 2750, owner = server user, group = reader), so new files inherit that
group. Files are created 0600 and only chmod 0640 and renamed into place
after the content check passes, so the reader never sees partial or rejected
files. Modes are set explicitly because the service may run with UMask=0077.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import secrets
import stat
import time
from collections import deque
from contextlib import asynccontextmanager

from telegram_read_mcp.errors import (
    MCPError,
    IMAGE_DIR_UNAVAILABLE,
    IMAGE_STORAGE_FULL,
    IMAGE_TOO_LARGE,
    RATE_LIMITED,
    UNSUPPORTED_IMAGE_FORMAT,
)

logger = logging.getLogger(__name__)

# Formats a vision model can read without conversion: MIME type -> extension.
ALLOWED_MIME_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}

FILE_MODE = 0o640  # owner rw, directory group (the reader) r, others nothing
SWEEP_INTERVAL = 60  # seconds between background TTL sweeps
STALE_PART_SECONDS = 600  # temp files older than this are leftovers from a crash
RATE_WINDOW = 60.0  # seconds

# Only names this module generates. Cleanup never touches anything else, so a
# misconfigured directory cannot lose unrelated files.
_FINAL_NAME = re.compile(r"^tg-[0-9a-f]{32}\.(?:jpg|png|webp|gif)$")
_PART_NAME = re.compile(r"^\.tg-[0-9a-f]{32}\.part$")

_HEAD_BYTES = 16


def sniff_image_mime(head: bytes) -> str | None:
    """Return the MIME type of an allowed image format from its magic bytes."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def normalize_mime(mime: str | None) -> str:
    """Lowercase a MIME type and drop any parameters."""
    return (mime or "").split(";", 1)[0].strip().lower()


class PendingImage:
    """A temp file Telethon downloads into, capped at the store's max_bytes.

    Telethon only needs write(). The cap is checked on every chunk, so a file
    larger than its declared size is aborted mid-download. Owns dir_fd and
    closes it on commit() or discard().
    """

    def __init__(self, store: ImageStore, dir_fd: int, reserved: int) -> None:
        self._store = store
        self._dir_fd = dir_fd
        self._token = secrets.token_hex(16)
        self._part_name = f".tg-{self._token}.part"
        self._reserved = reserved
        self._fd = os.open(
            self._part_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        self._size = 0
        self._head = b""
        self._done = False

    @property
    def size(self) -> int:
        return self._size

    def write(self, chunk: bytes) -> int:
        if self._size + len(chunk) > self._store.max_bytes:
            raise MCPError(
                IMAGE_TOO_LARGE,
                f"Image exceeds the {self._store.max_bytes} byte limit.",
            )
        if len(self._head) < _HEAD_BYTES:
            self._head += chunk[: _HEAD_BYTES - len(self._head)]
        view = memoryview(chunk)
        while view:
            view = view[os.write(self._fd, view):]
        self._size += len(chunk)
        return len(chunk)

    def tell(self) -> int:
        return self._size

    def commit(self) -> tuple[str, str, int, float]:
        """Check the content is an allowed image and publish the file.

        Returns (absolute path, MIME type, size, mtime). On failure the temp
        file is removed and MCPError is raised.
        """
        mime = sniff_image_mime(self._head)
        if mime not in ALLOWED_MIME_TYPES:
            self.discard()
            raise MCPError(
                UNSUPPORTED_IMAGE_FORMAT,
                "Downloaded content is not a JPEG, PNG, WebP or GIF image.",
            )
        name = f"tg-{self._token}.{ALLOWED_MIME_TYPES[mime]}"
        try:
            os.fchmod(self._fd, FILE_MODE)
            mtime = os.fstat(self._fd).st_mtime
            os.rename(
                self._part_name, name,
                src_dir_fd=self._dir_fd, dst_dir_fd=self._dir_fd,
            )
        except OSError as exc:
            self.discard()
            raise MCPError(IMAGE_DIR_UNAVAILABLE, f"Could not save image: {exc.strerror}")
        self._close()
        return os.path.join(self._store.directory, name), mime, self._size, mtime

    def discard(self) -> None:
        """Remove the temp file. Safe to call more than once."""
        if self._done:
            return
        try:
            os.unlink(self._part_name, dir_fd=self._dir_fd)
        except FileNotFoundError:
            pass
        self._close()

    def _close(self) -> None:
        self._done = True
        os.close(self._fd)
        os.close(self._dir_fd)
        self._store._reserved -= self._reserved


class ImageStore:
    """Fixed directory of downloaded images with TTL, size and rate limits."""

    def __init__(
        self,
        directory: str,
        ttl_seconds: int,
        max_bytes: int,
        dir_max_bytes: int,
        max_concurrent: int,
        rate_per_minute: int,
    ) -> None:
        if not os.path.isabs(directory):
            raise ValueError(f"Image directory must be an absolute path: {directory}")
        # Canonical base path, resolved once. Every returned path is this
        # directory joined with a name generated here.
        self.directory = os.path.realpath(directory)
        self.ttl_seconds = ttl_seconds
        self.max_bytes = max_bytes
        self.dir_max_bytes = dir_max_bytes
        self.rate_per_minute = rate_per_minute
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._requests: deque[float] = deque()
        self._reserved = 0  # bytes promised to in-flight downloads

    def _open_dir(self) -> int:
        """Open the directory and check it is safe to write into."""
        try:
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise MCPError(
                IMAGE_DIR_UNAVAILABLE,
                f"Image directory {self.directory} is not accessible: {exc.strerror}",
            )
        st = os.fstat(fd)
        problem = None
        if st.st_uid != os.geteuid():
            problem = "is not owned by the server user"
        elif st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            problem = "is writable by other users"
        elif st.st_mode & (stat.S_IROTH | stat.S_IXOTH):
            problem = "is accessible to all users"
        if problem:
            os.close(fd)
            raise MCPError(IMAGE_DIR_UNAVAILABLE, f"Image directory {self.directory} {problem}.")
        return fd

    def check(self) -> None:
        """Log whether the directory is usable and sweep it. Run at startup."""
        try:
            fd = self._open_dir()
        except MCPError as exc:
            logger.error("%s get_message_image will fail until this is fixed.", exc.message)
            return
        try:
            st = os.fstat(fd)
            if not st.st_mode & stat.S_ISGID or st.st_gid == os.getegid():
                logger.warning(
                    "Image directory %s is not setgid to a reader group, "
                    "so other users may not be able to read the images.",
                    self.directory,
                )
            self._sweep(fd)
        finally:
            os.close(fd)

    def sweep(self) -> None:
        """Delete expired images and stale temp files."""
        try:
            fd = self._open_dir()
        except MCPError:
            return
        try:
            self._sweep(fd)
        finally:
            os.close(fd)

    def _sweep(self, dir_fd: int) -> int:
        """Delete expired files and return the bytes the remaining images use."""
        now = time.time()
        used = 0
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                is_image = bool(_FINAL_NAME.match(entry.name))
                if not is_image and not _PART_NAME.match(entry.name):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    max_age = self.ttl_seconds if is_image else STALE_PART_SECONDS
                    if now - st.st_mtime >= max_age:
                        os.unlink(entry.name, dir_fd=dir_fd)
                        continue
                except FileNotFoundError:
                    continue
                if is_image:
                    used += st.st_size
        return used

    async def run_sweeper(self) -> None:
        """Background task: enforce the TTL even when no images are requested."""
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            try:
                self.sweep()
            except OSError as exc:
                logger.warning("Image sweep failed: %s", exc)

    def _check_rate(self) -> None:
        now = time.monotonic()
        while self._requests and now - self._requests[0] >= RATE_WINDOW:
            self._requests.popleft()
        if len(self._requests) >= self.rate_per_minute:
            retry = math.ceil(RATE_WINDOW - (now - self._requests[0]))
            raise MCPError(
                RATE_LIMITED,
                f"More than {self.rate_per_minute} image requests per minute. "
                f"Retry in {retry} s.",
            )
        self._requests.append(now)

    @asynccontextmanager
    async def slot(self):
        """Count one request against the rate limit and hold a download slot."""
        self._check_rate()
        async with self._semaphore:
            yield

    def create(self, declared_size: int | None) -> PendingImage:
        """Sweep, check the size limits and open a new temp file."""
        if declared_size is not None and declared_size > self.max_bytes:
            raise MCPError(
                IMAGE_TOO_LARGE,
                f"Image is {declared_size} bytes, over the {self.max_bytes} byte limit.",
            )
        dir_fd = self._open_dir()
        try:
            used = self._sweep(dir_fd)
            needed = declared_size or self.max_bytes
            if used + self._reserved + needed > self.dir_max_bytes:
                raise MCPError(
                    IMAGE_STORAGE_FULL,
                    f"Image directory is full ({self.dir_max_bytes} byte limit). "
                    f"Retry after older images expire (TTL {self.ttl_seconds} s).",
                )
            pending = PendingImage(self, dir_fd, needed)
        except OSError as exc:
            os.close(dir_fd)
            raise MCPError(IMAGE_DIR_UNAVAILABLE, f"Could not create image file: {exc.strerror}")
        except BaseException:
            os.close(dir_fd)
            raise
        # Reserve before the download awaits, so concurrent requests see it.
        self._reserved += needed
        return pending
