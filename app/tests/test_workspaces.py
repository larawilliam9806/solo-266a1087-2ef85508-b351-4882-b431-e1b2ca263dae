"""Temporary workspace semantics: isolation, paging, close and restart sweep."""

from __future__ import annotations

import os

import pytest

from app.faults import DiskWriteError, FaultController
from app.storage import PageStorage
from app.workspaces import (
    CLOSING,
    OPEN,
    WorkspaceClosed,
    WorkspaceManager,
    WorkspaceNotFound,
)


def _manager(tmp_path, max_cached_pages=2, page_size=64, **faults):
    faults_ctrl = FaultController(**faults)
    data_dir = str(tmp_path / "data")
    manager = WorkspaceManager(data_dir, page_size, max_cached_pages, faults_ctrl)
    return manager, faults_ctrl, data_dir


def test_open_returns_unique_ids_and_isolated_pages(tmp_path):
    manager, _, data_dir = _manager(tmp_path)
    ws1 = manager.open_workspace()
    ws2 = manager.open_workspace()
    assert ws1["workspace_id"] != ws2["workspace_id"]
    assert ws1["state"] == OPEN
    assert ws1["page_size"] == 64 and ws1["max_cached_pages"] == 2

    # Same page number, different content per workspace.
    manager.write_page(ws1["workspace_id"], "p1", b"workspace-one")
    manager.write_page(ws2["workspace_id"], "p1", b"workspace-two")
    assert manager.read_page(ws1["workspace_id"], "p1")["data"].startswith(b"workspace-one")
    assert manager.read_page(ws2["workspace_id"], "p1")["data"].startswith(b"workspace-two")

    sub1 = os.path.join(data_dir, PageStorage.workspace_subdir(ws1["workspace_id"]))
    sub2 = os.path.join(data_dir, PageStorage.workspace_subdir(ws2["workspace_id"]))
    assert os.path.isdir(sub1) and os.path.isdir(sub2)
    assert sub1 != sub2


def test_evicted_page_can_be_read_back_from_disk(tmp_path):
    manager, _, data_dir = _manager(tmp_path, max_cached_pages=2)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    manager.write_page(wid, "a", b"alpha")
    manager.flush_page(wid, "a")
    manager.write_page(wid, "b", b"bravo")
    manager.flush_page(wid, "b")
    # Cache holds a, b (both clean). A third write evicts the LRU page 'a'.
    manager.write_page(wid, "c", b"charlie")
    stats = manager.stats(wid)
    assert "a" not in stats["cached_page_ids"]
    assert stats["cached_pages"] == 2

    # The evicted page comes back from the workspace's own disk area.
    view = manager.read_page(wid, "a")
    assert view["data"].startswith(b"alpha")
    assert view["revision"] == 1 and view["flushed_revision"] == 1
    assert os.path.isfile(
        os.path.join(
            data_dir,
            PageStorage.workspace_subdir(wid),
            "a.page",
        )
    )


def test_workspace_pages_do_not_collide_with_ordinary_pool(tmp_path):
    # The ordinary pool keeps a page 'shared' directly in data_dir; a
    # workspace using the same id keeps an independent file under _ws_<id>.
    faults = FaultController()
    data_dir = str(tmp_path / "data")
    storage = PageStorage(data_dir, 64, faults)
    from app.pool import BufferPool

    bp = BufferPool(storage, faults, 2)
    bp.write_page("shared", b"ordinary-pool")
    bp.flush_page("shared")

    manager = WorkspaceManager(data_dir, 64, 2, faults)
    ws = manager.open_workspace()
    manager.write_page(ws["workspace_id"], "shared", b"workspace-copy")
    manager.flush_page(ws["workspace_id"], "shared")

    assert bp.read_page("shared")["data"].startswith(b"ordinary-pool")
    assert manager.read_page(ws["workspace_id"], "shared")["data"].startswith(
        b"workspace-copy"
    )


def test_close_rejects_new_io_and_deletes_everything(tmp_path):
    manager, _, data_dir = _manager(tmp_path)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    subdir = os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    manager.write_page(wid, "a", b"x")
    manager.flush_page(wid, "a")
    manager.write_page(wid, "b", b"y")  # dirty page: cache must be dropped, not flushed

    result = manager.close_workspace(wid)
    assert result == {"workspace_id": wid, "closed": True, "files_remaining": 0}
    assert not os.path.exists(subdir)
    assert all(item["workspace_id"] != wid for item in manager.list_workspaces())

    # Every new operation against the old id is rejected.
    with pytest.raises(WorkspaceNotFound):
        manager.read_page(wid, "a")
    with pytest.raises(WorkspaceNotFound):
        manager.write_page(wid, "a", b"z")
    with pytest.raises(WorkspaceNotFound):
        manager.close_workspace(wid)


def test_cleanup_failure_keeps_workspace_and_retry_succeeds(tmp_path):
    manager, faults, data_dir = _manager(tmp_path)
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    subdir = os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    manager.write_page(wid, "a", b"x")
    manager.flush_page(wid, "a")
    manager.write_page(wid, "b", b"y")
    manager.flush_page(wid, "b")
    page_files = sorted(os.listdir(subdir))
    assert page_files  # two staged pages exist on disk

    # Make file deletion fail: close must error but keep the workspace alive.
    faults.configure(unlink_fail=True)
    with pytest.raises(DiskWriteError):
        manager.close_workspace(wid)
    assert os.path.isdir(subdir)
    assert sorted(os.listdir(subdir)) == page_files
    surviving = manager.stats(wid)
    assert surviving["state"] == CLOSING

    # New I/O is rejected while closing, but the same id can be retried.
    with pytest.raises(WorkspaceClosed):
        manager.read_page(wid, "a")
    with pytest.raises(WorkspaceClosed):
        manager.write_page(wid, "a", b"z")

    faults.configure(unlink_fail=False)
    result = manager.close_workspace(wid)
    assert result["closed"] is True
    assert not os.path.exists(subdir)
    with pytest.raises(WorkspaceNotFound):
        manager.stats(wid)


def test_restart_sweeps_legacy_workspaces_but_keeps_ordinary_pages(tmp_path):
    data_dir = str(tmp_path / "data")
    faults = FaultController()
    first = WorkspaceManager(data_dir, 64, 2, faults)
    ws = first.open_workspace()
    wid = ws["workspace_id"]
    first.write_page(wid, "a", b"spill")
    first.flush_page(wid, "a")
    legacy_dir = os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    assert os.path.isdir(legacy_dir)

    # Ordinary pool page lives next to the workspace dir and must survive.
    storage = PageStorage(data_dir, 64, faults)
    from app.pool import BufferPool

    bp = BufferPool(storage, faults, 2)
    bp.write_page("normal", b"keep-me")
    bp.flush_page("normal")

    # Simulate restart: a brand new manager over the same data volume.
    second = WorkspaceManager(data_dir, 64, 2, FaultController())
    assert PageStorage.workspace_subdir(wid) in second.swept_on_startup
    assert not os.path.exists(legacy_dir)

    # Old workspace id is invalid; ordinary pages are restored as before.
    with pytest.raises(WorkspaceNotFound):
        second.read_page(wid, "a")
    assert bp.read_page("normal")["data"].startswith(b"keep-me")
    assert storage.read("normal").data.startswith(b"keep-me")

    # New workspaces still work and start their own fresh directory set.
    ws2 = second.open_workspace()
    second.write_page(ws2["workspace_id"], "q", b"fresh")
    assert second.read_page(ws2["workspace_id"], "q")["data"].startswith(b"fresh")


def test_restart_sweeps_leftover_tmp_files(tmp_path):
    data_dir = str(tmp_path / "data")
    manager = WorkspaceManager(data_dir, 64, 2, FaultController())
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    subdir = os.path.join(data_dir, PageStorage.workspace_subdir(wid))
    # Simulate a crash mid-write: a page file plus an orphaned temp file.
    with open(os.path.join(subdir, "a.page"), "wb") as fh:
        fh.write(b"x")
    with open(os.path.join(subdir, "a.123.tmp"), "wb") as fh:
        fh.write(b"half-written")

    restarted = WorkspaceManager(data_dir, 64, 2, FaultController())
    assert not os.path.exists(subdir)
    assert restarted.swept_on_startup == [os.path.basename(subdir)]


def test_unknown_workspace_and_invalid_page_ids(tmp_path):
    manager, *_ = _manager(tmp_path)
    with pytest.raises(WorkspaceNotFound):
        manager.read_page(999, "p")
    ws = manager.open_workspace()
    wid = ws["workspace_id"]
    for bad in ["", "../escape", "a/b", ".hidden"]:
        with pytest.raises(Exception):
            manager.write_page(wid, bad, b"x")


def test_other_workspaces_keep_working_while_one_closes(tmp_path):
    manager, _, _ = _manager(tmp_path)
    ws1 = manager.open_workspace()
    ws2 = manager.open_workspace()
    manager.write_page(ws2["workspace_id"], "p", b"unaffected")
    manager.close_workspace(ws1["workspace_id"])
    # ws2 is untouched and fully usable.
    view = manager.read_page(ws2["workspace_id"], "p")
    assert view["data"].startswith(b"unaffected")
    manager.write_page(ws2["workspace_id"], "p", b"still-writable")
    assert manager.read_page(ws2["workspace_id"], "p")["revision"] == 2
