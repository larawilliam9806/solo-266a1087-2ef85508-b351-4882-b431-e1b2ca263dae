"""On-disk page storage.

Each page is one file inside the data directory. A file starts with a fixed
binary header followed by exactly ``page_size`` payload bytes. Writes are made
durable by writing a temporary file in the same directory, flushing/fsync'ing
it and then atomically replacing the page file with ``os.replace``. A crash
therefore leaves either the previous complete version or the new one, never a
torn page.

Header layout (little-endian):
    magic      4 bytes  b"BP01"
    revision   8 bytes  unsigned 64-bit revision that was flushed
    size       4 bytes  page size used by the writing process
    padding   10 bytes  reserved, zero filled (total header = 26 bytes)
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass

from .faults import DiskWriteError, FaultController

MAGIC = b"BP01"
HEADER = struct.Struct("<4sQI10x")
HEADER_SIZE = HEADER.size  # 26
_TMP_SUFFIX = ".tmp"
# Prefix used for per-workspace staging directories, e.g. /data/_ws_3.
_WORKSPACE_DIR_PREFIX = "_ws_"


class PageNotFound(FileNotFoundError):
    """Raised when no on-disk file exists for a page id."""


class InvalidPageId(ValueError):
    """Raised when a page id cannot be mapped safely to a file name."""


@dataclass(frozen=True)
class StoredPage:
    page_id: str
    revision: int
    data: bytes


def validate_page_id(page_id: str) -> str:
    if not isinstance(page_id, str) or not page_id:
        raise InvalidPageId("page_id must be a non-empty string")
    if len(page_id) > 128:
        raise InvalidPageId("page_id is too long (max 128 characters)")
    if page_id in {".", ".."} or "/" in page_id or "\\" in page_id or "\x00" in page_id:
        raise InvalidPageId("page_id may not contain path separators")
    if page_id.startswith("."):
        raise InvalidPageId("page_id may not start with '.'")
    return page_id


class PageStorage:
    def __init__(
        self,
        data_dir: str,
        page_size: int,
        faults: FaultController,
        subdir: str | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.page_size = page_size
        self._faults = faults
        # ``subdir`` is used by temporary workspaces so that a whole workspace
        # (every staged page plus any leftover temp files) can be removed as a
        # unit without touching the ordinary pool's page files.
        self.root_dir = (
            os.path.join(data_dir, subdir) if subdir is not None else data_dir
        )
        os.makedirs(self.root_dir, exist_ok=True)

    def _path(self, page_id: str) -> str:
        return os.path.join(self.root_dir, f"{validate_page_id(page_id)}.page")

    def exists(self, page_id: str) -> bool:
        return os.path.exists(self._path(page_id))

    def read(self, page_id: str) -> StoredPage:
        path = self._path(page_id)
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
        except FileNotFoundError as exc:
            raise PageNotFound(page_id) from exc
        if len(blob) < HEADER_SIZE:
            raise ValueError(f"page file {path} is truncated")
        magic, revision, size = HEADER.unpack(blob[:HEADER_SIZE])
        if magic != MAGIC:
            raise ValueError(f"page file {path} has a bad header")
        data = blob[HEADER_SIZE:]
        if len(data) != size:
            raise ValueError(f"page file {path} payload size mismatch")
        return StoredPage(page_id=page_id, revision=revision, data=data)

    def write(self, page_id: str, revision: int, data: bytes) -> None:
        """Durably write one page version.

        The fault controller is consulted before touching the disk, which lets
        tests/demos force slowness or failure. Any error leaves the previously
        persisted file untouched (temp file is replaced atomically).
        """
        if len(data) > self.page_size:
            raise ValueError(f"payload of {len(data)} bytes exceeds page size {self.page_size}")
        payload = data + b"\x00" * (self.page_size - len(data))
        final_path = self._path(page_id)
        tmp_path = f"{final_path}.{os.getpid()}{_TMP_SUFFIX}"

        self._faults.before_write()
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(HEADER.pack(MAGIC, revision, self.page_size))
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, final_path)
            # Best-effort directory fsync so the rename itself is durable.
            try:
                dir_fd = os.open(self.root_dir, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except DiskWriteError:
            self._cleanup(tmp_path)
            raise
        except OSError as exc:
            self._cleanup(tmp_path)
            raise DiskWriteError(str(exc)) from exc

    # ------------------------------------------------------------- cleanup
    def destroy(self) -> None:
        """Delete every file of this storage and remove its directory.

        Used when a temporary workspace closes. Both committed ``*.page``
        files and leftover ``*.tmp`` files from interrupted writes are
        unlinked, so nothing belonging to the workspace can survive a
        successful destroy. The fault controller is consulted before each
        deletion: an injected (or real) deletion error aborts the destroy
        with whatever files remain, and the caller may retry the same call
        with the same workspace id.
        """
        try:
            names = os.listdir(self.root_dir)
        except FileNotFoundError:
            return
        for name in names:
            path = os.path.join(self.root_dir, name)
            if not os.path.isfile(path):
                continue
            self._faults.before_unlink()
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        # Only remove the directory once it is empty; if an unlink failed
        # above the error propagated and the staging directory stays put for
        # the retry.
        try:
            os.rmdir(self.root_dir)
        except FileNotFoundError:
            pass

    @staticmethod
    def sweep_workspace_dirs(data_dir: str) -> list[str]:
        """Best-effort removal of workspace directories left by an old run.

        Invoked at process start against the same data volume. Ordinary pool
        page files live directly in ``data_dir`` and are never touched. Fault
        injection is deliberately bypassed here so the restart sweep cannot
        be blocked by a fault flag persisted only in process memory. Returns
        the list of removed directory names.
        """
        removed: list[str] = []
        try:
            names = os.listdir(data_dir)
        except FileNotFoundError:
            return removed
        for name in names:
            if not name.startswith(_WORKSPACE_DIR_PREFIX):
                continue
            path = os.path.join(data_dir, name)
            if not os.path.isdir(path):
                continue
            for entry in os.listdir(path):
                entry_path = os.path.join(path, entry)
                try:
                    if os.path.isfile(entry_path) or os.path.islink(entry_path):
                        os.unlink(entry_path)
                except FileNotFoundError:
                    pass
            try:
                os.rmdir(path)
                removed.append(name)
            except OSError:
                # A non-empty/unremovable directory is left for the operator;
                # workspace ids from the old process remain invalid regardless.
                pass
        return removed

    @staticmethod
    def workspace_subdir(workspace_id: int) -> str:
        return f"{_WORKSPACE_DIR_PREFIX}{int(workspace_id)}"

    @staticmethod
    def _cleanup(path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            pass
