"""Workspace concurrency: in-flight paging vs. close, and restart safety."""

from __future__ import annotations

import os
import threading
import time

import pytest

from app.faults import FaultController
from app.pool import EvictionError
from app.storage import PageStorage
from app.workspaces import (
    WorkspaceClosed,
    WorkspaceManager,
    WorkspaceNotFound,
)


def _manager(tmp_path, max_cached_pages=2, page_size=64, delay=0.0):
    faults = FaultController(delay_seconds=delay)
    data_dir = str(tmp_path / "data")
    manager = WorkspaceManager(data_dir, page_size, max_cached_pages, faults)
    return manager, faults, data_dir


def test_close_waits_for_slow_eviction_write_then_deletes_all(tmp_path):
    # Slow disk: every durable write takes 0.8s. Filling the cache forces an
    # eviction write; close must wait for that in-flight write and still leave
    # no workspace files behind.
    manager, faults, data_dir = _manager(tmp_path, max_cached_pages=2, delay=0.8)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    subdir = os.path.join(data_dir, PageStorage.workspace_subdir(wid))

    manager.write_page(wid, "a", b"a1")
    manager.write_page(wid, "b", b"b1")

    eviction_started = threading.Event()
    eviction_box: dict = {}

    def force_eviction():
        # The cache is full; writing 'c' evicts the dirty LRU page 'a', and
        # that eviction flush goes through the slow (0.8s) disk write.
        eviction_started.set()
        try:
            manager.write_page(wid, "c", b"c1")
            eviction_box["ok"] = True
        except Exception as exc:  # pragma: no cover - surfaces races
            eviction_box["error"] = exc

    t = threading.Thread(target=force_eviction)
    t.start()
    eviction_started.wait(1)
    time.sleep(0.15)  # let the eviction enter the slow disk write

    start = time.monotonic()
    result = manager.close_workspace(wid)
    waited = time.monotonic() - start
    t.join(timeout=5)

    assert eviction_box.get("ok") is True, eviction_box
    # Close had to wait for the in-flight eviction (most of its 0.8s window).
    assert waited >= 0.5, f"close returned before in-flight paging finished ({waited:.2f}s)"
    assert result["closed"] is True
    assert not os.path.exists(subdir), "workspace directory survived close"
    assert manager.list_workspaces() == []


def test_writes_after_close_starts_are_rejected_under_concurrency(tmp_path):
    manager, faults, data_dir = _manager(tmp_path, max_cached_pages=3)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    manager.write_page(wid, "seed", b"s")

    rejected: list[Exception] = []
    accepted = 0
    barrier = threading.Barrier(8)

    def worker():
        nonlocal accepted
        barrier.wait()
        try:
            manager.write_page(wid, f"p{threading.get_ident()}", b"v")
            accepted += 1
        except (WorkspaceClosed, WorkspaceNotFound) as exc:
            # WorkspaceClosed: the closing flag was already set.
            # WorkspaceNotFound: close finished and deregistered the id first.
            rejected.append(exc)
        except EvictionError as exc:
            # Contention on the tiny 3-page cache: all candidates were being
            # evicted concurrently. This is ordinary pool behavior, not a
            # workspace-lifecycle violation.
            rejected.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(7)]
    for t in threads:
        t.start()
    # Race the close against the workers; the barrier releases them together.
    close_thread = threading.Thread(target=barrier.wait)
    close_thread.start()
    close_thread.join(1)
    result = manager.close_workspace(wid)
    for t in threads:
        t.join(timeout=5)

    assert result["closed"] is True
    assert not os.path.exists(
        os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    )
    # Every worker either completed before the closing flag or was rejected;
    # none may touch the workspace after the successful close.
    assert accepted + len(rejected) == 7
    assert all(
        isinstance(exc, (WorkspaceClosed, WorkspaceNotFound, EvictionError))
        for exc in rejected
    )


def test_io_is_rejected_with_409_while_close_is_draining(tmp_path):
    # Deterministic closing-state check: hold one operation in flight so the
    # close cannot finish, then assert new I/O gets WorkspaceClosed (HTTP 409).
    manager, faults, data_dir = _manager(tmp_path, max_cached_pages=2, delay=0.8)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    manager.write_page(wid, "a", b"a1")
    manager.write_page(wid, "b", b"b1")

    def slow_eviction():
        # Filling the cache triggers an eviction whose disk write takes 0.8s.
        manager.write_page(wid, "c", b"c1")

    t = threading.Thread(target=slow_eviction)
    t.start()
    time.sleep(0.2)  # eviction write (0.8s) now in flight

    close_box: dict = {}

    def closing():
        try:
            manager.close_workspace(wid)
            close_box["ok"] = True
        except Exception as exc:  # pragma: no cover - surfaces races
            close_box["error"] = exc

    ct = threading.Thread(target=closing)
    ct.start()
    time.sleep(0.2)  # close has flipped the state and is draining

    # The workspace is in closing while the in-flight write drains.
    assert manager.stats(wid)["state"] == "closing"
    with pytest.raises(WorkspaceClosed):
        manager.read_page(wid, "a")
    with pytest.raises(WorkspaceClosed):
        manager.write_page(wid, "a", b"blocked")
    with pytest.raises(WorkspaceClosed):
        manager.flush_page(wid, "a")

    t.join(timeout=5)
    ct.join(timeout=5)
    assert close_box.get("ok") is True
    assert not os.path.exists(
        os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    )


def test_concurrent_workspaces_have_independent_caches_and_locks(tmp_path):
    manager, faults, data_dir = _manager(tmp_path, max_cached_pages=2, delay=0.2)
    ws1 = manager.open_workspace()
    ws2 = manager.open_workspace()
    errors: list[Exception] = []

    def traffic(wid, token):
        try:
            for i in range(6):
                manager.write_page(wid, f"p{i % 3}", f"{token}-{i}".encode())
                manager.read_page(wid, f"p{i % 2}")
                if i % 2 == 0:
                    manager.flush_page(wid, f"p{i % 3}")
        except Exception as exc:  # pragma: no cover - surfaces races
            errors.append(exc)

    threads = [
        threading.Thread(target=traffic, args=(ws1["workspace_id"], "one")),
        threading.Thread(target=traffic, args=(ws2["workspace_id"], "two")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors, errors[:3]

    # Each workspace kept its own contents under its own page numbers.
    assert manager.read_page(ws1["workspace_id"], "p0")["data"].startswith(b"one-")
    assert manager.read_page(ws2["workspace_id"], "p0")["data"].startswith(b"two-")

    manager.close_workspace(ws1["workspace_id"])
    sub2 = os.path.join(data_dir, PageStorage.workspace_subdir(ws2["workspace_id"]))
    assert os.path.isdir(sub2)  # closing ws1 never touched ws2's files
    manager.close_workspace(ws2["workspace_id"])
    assert not os.path.isdir(sub2)


def test_retry_close_with_slow_disk_eventually_removes_everything(tmp_path):
    manager, faults, data_dir = _manager(tmp_path, delay=0.3)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    subdir = os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    for name in ("a", "b", "c"):
        manager.write_page(wid, name, name.encode())
        manager.flush_page(wid, name)

    faults.configure(unlink_fail=True)
    with pytest.raises(Exception):
        manager.close_workspace(wid)
    assert os.path.isdir(subdir) and os.listdir(subdir)

    faults.configure(unlink_fail=False)
    # Retried under a slow disk: the in-flight counter must already be zero
    # (the failed attempt never ran pool I/O), so this is pure cleanup.
    result = manager.close_workspace(wid)
    assert result["closed"] is True
    assert not os.path.exists(subdir)
