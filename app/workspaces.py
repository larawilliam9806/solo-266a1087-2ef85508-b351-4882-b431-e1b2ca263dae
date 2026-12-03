"""Temporary page workspaces for external-sort style staging.

A workspace is an isolated staging area handed out to callers that need to
spill intermediate results that do not fit in memory. Each workspace gets:

* its own :class:`~app.storage.PageStorage` rooted at a dedicated
  ``_ws_<id>`` subdirectory of the data volume, and
* its own :class:`~app.pool.BufferPool` with the same fixed page size, the
  same cache cap and the same LRU replacement rules as the ordinary pool.

The same numeric page number in two workspaces (or in the ordinary pool)
therefore refers to completely independent bytes.

Lifecycle
---------
* ``open_workspace`` returns a fresh, process-unique workspace id.
* While the workspace is *open* its pages can be read and written exactly
  like ordinary pages, including eviction to disk and read-back.
* ``close_workspace`` first flips the workspace into the *closing* state,
  after which every new read/write/flush is rejected. It then waits for
  operations already in flight (including a slow eviction write) to finish,
  empties the in-memory cache and finally deletes every staged file and the
  staging directory itself.
* If the deletion fails the workspace stays in *closing* with its id still
  registered, so the caller can retry the close with the same id; nothing is
  deleted from the registry until the destroy succeeds.
* At process start, any ``_ws_*`` directories left on the data volume by a
  previous process are swept away and old workspace ids never come back.

Concurrency model
-----------------
A single per-manager lock guards the workspace registry; each workspace adds
a condition variable, an in-flight operation counter and a state flag. The
in-flight counter is what lets a close wait for eviction I/O that has already
left the cache's own locks: an eviction write still counts as one in-flight
operation, so no workspace file can be unlinked while it is being written.
"""

from __future__ import annotations

import threading

from .faults import FaultController
from .pool import BufferPool
from .storage import PageStorage, validate_page_id

# Workspace states.
OPEN = "open"
CLOSING = "closing"


class WorkspaceNotFound(KeyError):
    """Raised when no (live) workspace is registered for an id."""

    def __init__(self, workspace_id: int) -> None:
        super().__init__(workspace_id)
        self.workspace_id = workspace_id


class WorkspaceClosed(RuntimeError):
    """Raised when I/O is attempted on a workspace that is closing/closed."""

    def __init__(self, workspace_id: int) -> None:
        super().__init__(f"workspace {workspace_id} is closing or closed")
        self.workspace_id = workspace_id


class Workspace:
    """One isolated staging area: its own storage directory and buffer pool."""

    def __init__(
        self,
        workspace_id: int,
        storage: PageStorage,
        pool: BufferPool,
    ) -> None:
        self.id = workspace_id
        self.storage = storage
        self.pool = pool
        self.state = OPEN
        self.in_flight = 0
        self.cond = threading.Condition()

    def snapshot(self) -> dict:
        return {
            "workspace_id": self.id,
            "state": self.state,
            "in_flight": self.in_flight,
            "page_size": self.pool.page_size,
            "max_cached_pages": self.pool.max_cached_pages,
            **self.pool.stats_minimal(),
        }


class WorkspaceManager:
    def __init__(
        self,
        data_dir: str,
        page_size: int,
        max_cached_pages: int,
        faults: FaultController,
    ) -> None:
        self._data_dir = data_dir
        self._page_size = page_size
        self._max_cached_pages = max_cached_pages
        self._faults = faults
        self._registry_lock = threading.RLock()
        self._workspaces: dict[int, Workspace] = {}
        # Monotonic counter; ids are never reused within one process, and the
        # startup sweep guarantees ids from a previous process stay invalid.
        self._next_id = 1
        # Clean up leftovers from a previous process before serving anyone.
        self.swept_on_startup = PageStorage.sweep_workspace_dirs(data_dir)

    # ------------------------------------------------------------ internals
    def _get_open(self, workspace_id: int) -> Workspace:
        with self._registry_lock:
            workspace = self._workspaces.get(workspace_id)
        if workspace is None:
            raise WorkspaceNotFound(workspace_id)
        with workspace.cond:
            if workspace.state != OPEN:
                raise WorkspaceClosed(workspace_id)
            workspace.in_flight += 1
        return workspace

    def _finish(self, workspace: Workspace) -> None:
        with workspace.cond:
            workspace.in_flight -= 1
            if workspace.in_flight == 0:
                workspace.cond.notify_all()

    # -------------------------------------------------------------- registry
    def list_workspaces(self) -> list[dict]:
        with self._registry_lock:
            workspaces = list(self._workspaces.values())
        return [ws.snapshot() for ws in workspaces]

    def open_workspace(self) -> dict:
        with self._registry_lock:
            workspace_id = self._next_id
            self._next_id += 1
            subdir = PageStorage.workspace_subdir(workspace_id)
            storage = PageStorage(
                self._data_dir, self._page_size, self._faults, subdir=subdir
            )
            pool = BufferPool(storage, self._faults, self._max_cached_pages)
            workspace = Workspace(workspace_id, storage, pool)
            self._workspaces[workspace_id] = workspace
        return workspace.snapshot()

    # ------------------------------------------------------------------ I/O
    def read_page(self, workspace_id: int, page_id: str) -> dict:
        validate_page_id(page_id)
        workspace = self._get_open(workspace_id)
        try:
            return workspace.pool.read_page(page_id)
        finally:
            self._finish(workspace)

    def write_page(self, workspace_id: int, page_id: str, data: bytes) -> dict:
        validate_page_id(page_id)
        workspace = self._get_open(workspace_id)
        try:
            return workspace.pool.write_page(page_id, data)
        finally:
            self._finish(workspace)

    def flush_page(self, workspace_id: int, page_id: str) -> dict:
        validate_page_id(page_id)
        workspace = self._get_open(workspace_id)
        try:
            return workspace.pool.flush_page(page_id)
        finally:
            self._finish(workspace)

    def stats(self, workspace_id: int) -> dict:
        with self._registry_lock:
            workspace = self._workspaces.get(workspace_id)
        if workspace is None:
            raise WorkspaceNotFound(workspace_id)
        snapshot = workspace.snapshot()
        snapshot["stats"] = workspace.pool.stats()
        return snapshot

    # -------------------------------------------------------------- teardown
    def close_workspace(self, workspace_id: int) -> dict:
        """Close a workspace and delete everything it staged.

        From the moment this call starts, new reads/writes/flushes against
        the workspace are rejected. Operations already in flight (including
        eviction writes stuck on a slow disk) are awaited before any file is
        deleted. On success the cache is empty and the staging directory is
        gone; on failure the workspace remains registered in ``closing`` and
        the same id can be retried.
        """
        with self._registry_lock:
            workspace = self._workspaces.get(workspace_id)
        if workspace is None:
            raise WorkspaceNotFound(workspace_id)

        with workspace.cond:
            # Reject all new I/O from this point on; repeated close attempts
            # simply re-enter the waiting/destroy path.
            workspace.state = CLOSING
            while workspace.in_flight > 0:
                workspace.cond.wait()

        # No pool operation can be running anymore. Empty the cache without
        # flushing: every file below is about to be deleted anyway.
        workspace.pool.clear_cache()
        # Disk I/O happens outside the condition/registry locks.
        workspace.storage.destroy()

        # Destroy succeeded: only now forget the id, so that a failed attempt
        # can always be retried with the same number.
        with self._registry_lock:
            self._workspaces.pop(workspace_id, None)
        return {
            "workspace_id": workspace_id,
            "closed": True,
            "files_remaining": 0,
        }
