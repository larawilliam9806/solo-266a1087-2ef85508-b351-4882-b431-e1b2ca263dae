"""End-to-end HTTP tests for the temporary workspace API."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.storage import PageStorage


def _settings(tmp_path, **overrides):
    defaults = dict(
        page_size=128,
        max_cached_pages=2,
        data_dir=str(tmp_path / "data"),
        write_delay_seconds=0.0,
        write_fail=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.fixture
def client(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as c:
        yield c, settings


def test_open_list_and_page_isolation_over_http(client):
    c, settings = client
    r1 = c.post("/workspaces")
    assert r1.status_code == 201
    ws1 = r1.json()
    ws2 = c.post("/workspaces").json()
    assert ws1["workspace_id"] != ws2["workspace_id"]
    assert ws1["state"] == "open"

    listed = c.get("/workspaces").json()["workspaces"]
    assert {w["workspace_id"] for w in listed} == {
        ws1["workspace_id"],
        ws2["workspace_id"],
    }

    # Same page number in two workspaces holds different content.
    c.put(f"/workspaces/{ws1['workspace_id']}/pages/p1", json={"text": "one"})
    c.put(f"/workspaces/{ws2['workspace_id']}/pages/p1", json={"text": "two"})
    assert (
        c.get(f"/workspaces/{ws1['workspace_id']}/pages/p1").json()["text_utf8"]
        == "one"
    )
    assert (
        c.get(f"/workspaces/{ws2['workspace_id']}/pages/p1").json()["text_utf8"]
        == "two"
    )


def test_eviction_readback_and_flush_semantics_over_http(client, tmp_path):
    c, settings = client
    ws = c.post("/workspaces").json()
    wid = ws["workspace_id"]

    c.put(f"/workspaces/{wid}/pages/a", json={"text": "alpha"})
    flushed = c.post(f"/workspaces/{wid}/pages/a/flush").json()
    assert flushed["newly_flushed_revision"] == 1
    c.put(f"/workspaces/{wid}/pages/b", json={"text": "bravo"})
    c.post(f"/workspaces/{wid}/pages/b/flush")

    # Cache cap is 2; the third page evicts LRU 'a' to the workspace dir.
    c.put(f"/workspaces/{wid}/pages/c", json={"text": "charlie"})
    stats = c.get(f"/workspaces/{wid}").json()
    assert "a" not in stats["cached_page_ids"]
    assert os.path.isfile(
        os.path.join(
            settings.data_dir,
            PageStorage.workspace_subdir(wid),
            "a.page",
        )
    )

    # Read-back serves the evicted page straight from disk.
    view = c.get(f"/workspaces/{wid}/pages/a").json()
    assert view["text_utf8"] == "alpha" and view["flushed_revision"] == 1


def test_close_deletes_files_and_rejects_further_requests(client, tmp_path):
    c, settings = client
    ws = c.post("/workspaces").json()
    wid = ws["workspace_id"]
    subdir = os.path.join(
        settings.data_dir, PageStorage.workspace_subdir(wid)
    )
    c.put(f"/workspaces/{wid}/pages/a", json={"text": "x"})
    c.post(f"/workspaces/{wid}/pages/a/flush")
    c.put(f"/workspaces/{wid}/pages/b", json={"text": "dirty"})
    assert os.path.isdir(subdir)

    r = c.post(f"/workspaces/{wid}/close")
    assert r.status_code == 200 and r.json()["closed"] is True
    assert not os.path.exists(subdir)

    assert c.get(f"/workspaces/{wid}/pages/a").status_code == 404
    assert (
        c.put(f"/workspaces/{wid}/pages/a", json={"text": "z"}).status_code
        == 404
    )
    assert c.post(f"/workspaces/{wid}/close").status_code == 404
    assert c.get("/workspaces").json()["workspaces"] == []


def test_cleanup_failure_returns_507_and_retry_with_same_id(client, tmp_path):
    c, settings = client
    ws = c.post("/workspaces").json()
    wid = ws["workspace_id"]
    subdir = os.path.join(
        settings.data_dir, PageStorage.workspace_subdir(wid)
    )
    c.put(f"/workspaces/{wid}/pages/a", json={"text": "x"})
    c.post(f"/workspaces/{wid}/pages/a/flush")

    c.post("/admin/faults", json={"unlink_fail": True})
    r = c.post(f"/workspaces/{wid}/close")
    assert r.status_code == 507
    assert "retry" in r.json()["detail"]
    assert os.path.isdir(subdir) and os.listdir(subdir)

    # While closing, new I/O is rejected with 409.
    assert c.get(f"/workspaces/{wid}/pages/a").status_code == 409
    assert (
        c.put(f"/workspaces/{wid}/pages/a", json={"text": "z"}).status_code
        == 409
    )

    c.post("/admin/faults", json={"unlink_fail": False})
    r = c.post(f"/workspaces/{wid}/close")
    assert r.status_code == 200 and r.json()["closed"] is True
    assert not os.path.exists(subdir)


def test_restart_sweeps_legacy_workspace_dirs(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as c:
        ws = c.post("/workspaces").json()
        wid = ws["workspace_id"]
        c.put(f"/workspaces/{wid}/pages/a", json={"text": "spill"})
        c.post(f"/workspaces/{wid}/pages/a/flush")
        # An ordinary pool page that must survive the restart.
        c.put("/pages/normal", json={"text": "keep"})
        c.post("/pages/normal/flush")

    legacy = os.path.join(
        settings.data_dir, PageStorage.workspace_subdir(wid)
    )
    assert os.path.isdir(legacy)

    app2 = create_app(settings)
    with TestClient(app2) as c2:
        assert not os.path.exists(legacy)
        # The old workspace id is invalid even though the new process's id
        # counter starts again from 1 (numbers may repeat, old state never
        # comes back).
        assert c2.get(f"/workspaces/{wid}/pages/a").status_code == 404
        assert c2.post(f"/workspaces/{wid}/close").status_code == 404
        new_ws = c2.post("/workspaces").json()
        new_ws_dir = os.path.join(
            settings.data_dir,
            PageStorage.workspace_subdir(new_ws["workspace_id"]),
        )
        # A freshly opened workspace starts empty regardless of id reuse.
        assert os.path.isdir(new_ws_dir) and os.listdir(new_ws_dir) == []
        # Ordinary pages recover normally.
        assert c2.get("/pages/normal").json()["text_utf8"] == "keep"


def test_workspace_eviction_failure_returns_503_and_preserves_page(client):
    c, _ = client
    ws = c.post("/workspaces").json()
    wid = ws["workspace_id"]
    c.put(f"/workspaces/{wid}/pages/a", json={"text": "a1"})
    c.put(f"/workspaces/{wid}/pages/b", json={"text": "b1"})
    c.post("/admin/faults", json={"fail": True})
    # Cache full and both pages dirty: eviction needs a failing disk write.
    r = c.put(f"/workspaces/{wid}/pages/c", json={"text": "c"})
    assert r.status_code == 503
    c.post("/admin/faults", json={"fail": False})
    # The victim's in-memory modification was preserved inside the workspace.
    assert c.get(f"/workspaces/{wid}/pages/a").json()["text_utf8"] == "a1"


def test_ordinary_pool_unaffected_by_workspace_lifecycle(client, tmp_path):
    c, settings = client
    c.put("/pages/keep", json={"text": "ordinary"})
    c.post("/pages/keep/flush")
    ws = c.post("/workspaces").json()
    wid = ws["workspace_id"]
    c.put(f"/workspaces/{wid}/pages/keep", json={"text": "temp"})
    c.post(f"/workspaces/{wid}/close")
    view = c.get("/pages/keep").json()
    assert view["text_utf8"] == "ordinary"
    assert os.path.isfile(os.path.join(settings.data_dir, "keep.page"))
