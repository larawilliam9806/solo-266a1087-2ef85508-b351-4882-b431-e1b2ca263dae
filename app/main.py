"""FastAPI application wiring."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from .config import Settings, load_settings
from .faults import DiskWriteError, FaultController
from .pool import BufferPool, EvictionError, PageNotFound
from .schemas import (
    FaultConfig,
    FlushResult,
    PageView,
    Stats,
    WorkspaceCloseResult,
    WorkspaceList,
    WorkspaceStats,
    WorkspaceView,
    WritePageRequest,
    WriteResult,
    b64encode,
)
from .storage import InvalidPageId, PageStorage
from .workspaces import (
    WorkspaceClosed,
    WorkspaceManager,
    WorkspaceNotFound,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    faults = FaultController(
        delay_seconds=settings.write_delay_seconds, fail=settings.write_fail
    )
    storage = PageStorage(settings.data_dir, settings.page_size, faults)
    bp = BufferPool(storage, faults, settings.max_cached_pages)
    # Each workspace gets its own pool/storage but the same page size, cache
    # cap and fault controller; construction also sweeps leftover _ws_* dirs.
    workspaces = WorkspaceManager(
        settings.data_dir,
        settings.page_size,
        settings.max_cached_pages,
        faults,
    )

    app = FastAPI(
        title="Single-process buffer pool API",
        version="1.0.0",
        description=(
            "Fixed-size page cache with explicit flush semantics. Writes stay "
            "in memory until flushed; only revisions actually written by a "
            "flush are acknowledged as durable."
        ),
    )

    def _invalid_page(exc: Exception) -> HTTPException:
        return HTTPException(status_code=400, detail=str(exc))

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/pages/{page_id}", response_model=PageView)
    def read_page(page_id: str) -> PageView:
        try:
            view = bp.read_page(page_id)
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except PageNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"page {exc.args[0]!r} does not exist"
            ) from exc
        text = None
        try:
            text = view["data"].decode("utf-8").rstrip("\x00")
        except UnicodeDecodeError:
            pass
        return PageView(
            page_id=view["page_id"],
            revision=view["revision"],
            flushed_revision=view["flushed_revision"],
            dirty=view["dirty"],
            data_b64=b64encode(view["data"]),
            text_utf8=text,
            size=len(view["data"]),
        )

    @app.put("/pages/{page_id}", response_model=WriteResult)
    def write_page(page_id: str, body: WritePageRequest) -> WriteResult:
        try:
            payload = body.payload()
            result = bp.write_page(page_id, payload)
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except EvictionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return WriteResult(**result)

    @app.post("/pages/{page_id}/flush", response_model=FlushResult)
    def flush_page(page_id: str) -> FlushResult:
        try:
            result = bp.flush_page(page_id)
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except PageNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"page {exc.args[0]!r} does not exist"
            ) from exc
        except DiskWriteError as exc:
            # The flush wrote nothing: the in-memory revision remains unflushed.
            raise HTTPException(
                status_code=507, detail=f"disk write failed: {exc}"
            ) from exc
        return FlushResult(**result)

    @app.get("/stats", response_model=Stats)
    def get_stats() -> Stats:
        return Stats(**bp.stats())

    @app.post("/admin/faults")
    def configure_faults(body: FaultConfig) -> dict:
        faults.configure(
            delay_seconds=body.delay_seconds,
            fail=body.fail,
            unlink_fail=body.unlink_fail,
        )
        return faults.snapshot()

    @app.get("/admin/faults")
    def get_faults() -> dict:
        return faults.snapshot()

    # ------------------------------------------------- temporary workspaces
    def _ws_not_found(exc: WorkspaceNotFound) -> HTTPException:
        return HTTPException(
            status_code=404,
            detail=f"workspace {exc.workspace_id} does not exist (or is already closed)",
        )

    @app.post("/workspaces", response_model=WorkspaceView, status_code=201)
    def open_workspace() -> WorkspaceView:
        return WorkspaceView(**workspaces.open_workspace())

    @app.get("/workspaces", response_model=WorkspaceList)
    def list_workspaces() -> WorkspaceList:
        return WorkspaceList(
            workspaces=[WorkspaceView(**item) for item in workspaces.list_workspaces()]
        )

    @app.get("/workspaces/{workspace_id}", response_model=WorkspaceStats)
    def workspace_stats(workspace_id: int) -> WorkspaceStats:
        try:
            return WorkspaceStats(**workspaces.stats(workspace_id))
        except WorkspaceNotFound as exc:
            raise _ws_not_found(exc) from exc

    @app.get("/workspaces/{workspace_id}/pages/{page_id}", response_model=PageView)
    def read_workspace_page(workspace_id: int, page_id: str) -> PageView:
        try:
            view = workspaces.read_page(workspace_id, page_id)
        except WorkspaceNotFound as exc:
            raise _ws_not_found(exc) from exc
        except WorkspaceClosed as exc:
            raise HTTPException(
                status_code=409,
                detail=f"workspace {exc.workspace_id} is closing or closed; "
                "new reads are rejected",
            ) from exc
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except PageNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"page {exc.args[0]!r} does not exist"
            ) from exc
        text = None
        try:
            text = view["data"].decode("utf-8").rstrip("\x00")
        except UnicodeDecodeError:
            pass
        return PageView(
            page_id=view["page_id"],
            revision=view["revision"],
            flushed_revision=view["flushed_revision"],
            dirty=view["dirty"],
            data_b64=b64encode(view["data"]),
            text_utf8=text,
            size=len(view["data"]),
        )

    @app.put("/workspaces/{workspace_id}/pages/{page_id}", response_model=WriteResult)
    def write_workspace_page(workspace_id: int, page_id: str, body: WritePageRequest) -> WriteResult:
        try:
            payload = body.payload()
            result = workspaces.write_page(workspace_id, page_id, payload)
        except WorkspaceNotFound as exc:
            raise _ws_not_found(exc) from exc
        except WorkspaceClosed as exc:
            raise HTTPException(
                status_code=409,
                detail=f"workspace {exc.workspace_id} is closing or closed; "
                "new writes are rejected",
            ) from exc
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except EvictionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return WriteResult(**result)

    @app.post(
        "/workspaces/{workspace_id}/pages/{page_id}/flush",
        response_model=FlushResult,
    )
    def flush_workspace_page(workspace_id: int, page_id: str) -> FlushResult:
        try:
            result = workspaces.flush_page(workspace_id, page_id)
        except WorkspaceNotFound as exc:
            raise _ws_not_found(exc) from exc
        except WorkspaceClosed as exc:
            raise HTTPException(
                status_code=409,
                detail=f"workspace {exc.workspace_id} is closing or closed; "
                "new flushes are rejected",
            ) from exc
        except InvalidPageId as exc:
            raise _invalid_page(exc) from exc
        except PageNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"page {exc.args[0]!r} does not exist"
            ) from exc
        except DiskWriteError as exc:
            raise HTTPException(
                status_code=507, detail=f"disk write failed: {exc}"
            ) from exc
        return FlushResult(**result)

    @app.post("/workspaces/{workspace_id}/close", response_model=WorkspaceCloseResult)
    def close_workspace(workspace_id: int) -> WorkspaceCloseResult:
        try:
            result = workspaces.close_workspace(workspace_id)
        except WorkspaceNotFound as exc:
            raise _ws_not_found(exc) from exc
        except DiskWriteError as exc:
            # Cleanup did not finish: the workspace stays registered in the
            # "closing" state and the same id can be retried.
            raise HTTPException(
                status_code=507,
                detail=f"workspace cleanup failed: {exc}; "
                f"retry POST /workspaces/{workspace_id}/close",
            ) from exc
        return WorkspaceCloseResult(**result)

    return app


app = create_app()
