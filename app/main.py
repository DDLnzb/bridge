"""
DDLnzb Bridge - Main Application

Local bridge that acts as SABnzbd for *arr apps and sends downloads to JDownloader.
"""

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app import settings as settings_store
from app import webui
from app.api_key import key_matches
from app.config import config
from app.download_handler import download_handler
from app.heartbeat import jd_heartbeat
from app.jdownloader import jdownloader
from app.metrics import (
    bridge_http_request_duration_seconds,
    bridge_http_requests_in_flight,
    bridge_http_requests_total,
    bridge_queue_depth,
    metrics_payload,
)
from app.persistence import queue_persistence
from app.sabnzbd_api import (
    SAB_STATUS_DOWNLOADING,
    SAB_STATUS_QUEUED,
    QueueItem,
    download_queue,
    queue_item_from_dict,
)
from app.sabnzbd_api import router as sabnzbd_router
from app.webui import router as webui_router

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
if config.LOG_LEVEL.upper() == "DEBUG":
    logging.getLogger("uvicorn.access").setLevel(logging.DEBUG)


#: The statuses of a queue entry that the download handler still has to
#: process. `app/download_handler.py` only takes entries with the status
#: "Queued" - an entry with the status "Downloading" that survived a restart
#: hangs in the queue forever (#1088).
ACTIVE_QUEUE_STATUS = (SAB_STATUS_QUEUED, SAB_STATUS_DOWNLOADING)


def _queue_item_from_job(nzo_id: str, job: dict[str, Any]) -> QueueItem:
    """Build a **complete** queue item from a job of the queue file.

    The fields the persistence writes - without them the restored entry is a
    hollow shell: the download handler needs the payload to resolve the
    release, and the *arr apps read the size.
    """
    return queue_item_from_dict(
        {
            "nzo_id": nzo_id,
            "filename": job.get("filename", ""),
            "category": job.get("category", ""),
            "payload": job.get("payload") or None,
            "release_id": job.get("release_id") or None,
            "size_bytes": job.get("size_bytes", 0),
            "sizeleft_bytes": job.get("sizeleft_bytes", 0),
            "links": job.get("links", []),
        }
    )


def _complete_item_fields(item: QueueItem, job: dict[str, Any]) -> None:
    """Complete the fields of a restored entry from the job of the queue file.

    The state file of an older bridge version did not carry every field; the
    queue file does - both are written at the same time (`_persist_state`).
    Only **missing** fields are taken over: what the state file has is the
    newer state of the entry.
    """
    if not item.payload and job.get("payload"):
        item.payload = job["payload"]
    if not item.release_id and job.get("release_id"):
        item.release_id = job["release_id"]
    if not item.links and job.get("links"):
        item.links = list(job["links"])
    if not item.size_bytes and job.get("size_bytes"):
        item.size_bytes = job["size_bytes"]
    if not item.sizeleft_bytes and job.get("sizeleft_bytes"):
        item.sizeleft_bytes = job["sizeleft_bytes"]
    if not item.filename and job.get("filename"):
        item.filename = job["filename"]
    if not item.category and job.get("category"):
        item.category = job["category"]


def restore_persisted_queue(queue: dict[str, Any], saved_jobs: list[dict[str, Any]]) -> int:
    """Restore the persisted queue after a restart.

    Two sources fill the queue at the start:

    - the **state file** (`sabnzbd_api._load_state()`) - it runs at the import
      of `app.sabnzbd_api` and has therefore already put its entries into
      `queue` before the lifespan starts.
    - the **queue file** (`persistence.QueuePersistence`) - its jobs are read
      here.

    The old inline block only took the jobs that were **not** yet in the queue
    (`if nzo_id and nzo_id not in download_queue`). Because the state file has
    already filled the queue, that condition was false for every job of the
    state file - and an entry persisted with the status "Downloading" kept
    that status. The download handler only takes entries with the status
    "Queued", so such an entry hung in the queue forever (#1088).

    The restore therefore does two things:

    1. Every entry of the queue with an **active** status ("Queued" or
       "Downloading") is set back to "Queued" - the download of a job that
       the restart interrupted is retried. The entry stays **complete**: the
       release ID, the byte counts, the links and the payload are kept.
    2. Every job of the queue file that is not in the queue yet is added - as
       a complete item (see `_queue_item_from_job`).

    Returns the number of entries that are ready for the download handler.
    """
    jobs = {job.get("id"): job for job in saved_jobs if job.get("id")}

    # 1. The entries that the state file has restored.
    for nzo_id, item in list(queue.items()):
        if getattr(item, "status", "") not in ACTIVE_QUEUE_STATUS:
            continue
        job = jobs.get(nzo_id)
        if job:
            _complete_item_fields(item, job)
        item.status = SAB_STATUS_QUEUED

    # 2. The jobs of the queue file that are not in the queue yet.
    for nzo_id, job in jobs.items():
        if nzo_id not in queue:
            queue[nzo_id] = _queue_item_from_job(nzo_id, job)

    return sum(1 for item in queue.values() if getattr(item, "status", "") == SAB_STATUS_QUEUED)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler."""
    # The settings file is applied **before** the first decision that depends
    # on the configuration: the health check of the API, the connection to
    # JDownloader and the setup token. Without this the configuration entered
    # via the web UI was lost with every restart of the process - the file was
    # only read by the write routes of the UI (#715).
    config.reload()

    print(f"Starting DDLnzb Bridge on {config.BRIDGE_HOST}:{config.BRIDGE_PORT}")
    logger = logging.getLogger("ddlnzb.bridge")
    if not config.DDLNZB_API_KEY:
        logger.warning("DDLnzb API key not configured")

    # The settings file lives in the data directory. If that directory cannot
    # be written - the usual cause is a bind mount with the ownership of the
    # host - the web UI accepts the configuration but loses it with the next
    # restart. The warning names the path and the missing rights.
    if not settings_store.storage_writable():
        logger.warning(
            "The data directory is not writable - the web UI cannot save the configuration. %s",
            settings_store.not_writable_hint(),
        )

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"{config.DDLNZB_API_URL}/health")
        if response.status_code == 200:
            logger.info("DDLnzb API reachable: %s", config.DDLNZB_API_URL)
            webui.record_test("api", True, f"HTTP {response.status_code}")
        else:
            logger.error(
                "DDLnzb API unreachable (status %s): %s",
                response.status_code,
                config.DDLNZB_API_URL,
            )
            webui.record_test("api", False, f"HTTP {response.status_code}")
    except Exception as exc:
        logger.error("DDLnzb API connection failed: %s (%s)", config.DDLNZB_API_URL, exc)
        webui.record_test("api", False, str(exc))

    # Connect to JDownloader if credentials are configured
    if config.MYJD_EMAIL and config.MYJD_PASSWORD:
        try:
            await jdownloader.connect()
            device = await jdownloader.get_device()
            if device:
                print(f"Connected to JDownloader device: {device.get('name')}")
            else:
                print(f"JDownloader device '{config.MYJD_DEVICE_NAME}' not found")
        except Exception as e:
            print(f"Failed to connect to JDownloader: {e}")
    else:
        print("JDownloader credentials not configured")

    # Without an API key the bridge is functionally unusable - then the setup
    # token is needed for the initial setup via /ui. The token is in the log.
    if not config.DDLNZB_API_KEY:
        webui.setup_token()

    # Load persisted queue
    try:
        saved_jobs = queue_persistence.load()
        restored = restore_persisted_queue(download_queue, saved_jobs)
        logger.info("Restored %d pending jobs from persistence", restored)
    except Exception as e:
        logger.warning("Failed to load persisted queue: %s", e)

    # Start download handler loop
    try:
        await download_handler.start()
    except Exception as e:
        print(f"Failed to start download handler: {e}")

    # Start JDownloader heartbeat
    try:
        await jd_heartbeat.start()
    except Exception as e:
        logger.warning("Failed to start JD heartbeat: %s", e)

    yield

    # Cleanup
    await jd_heartbeat.stop()
    await download_handler.stop()

    # Save queue state before shutdown
    try:
        queue_persistence.save(download_queue)
    except Exception as e:
        logger.warning("Failed to save queue on shutdown: %s", e)

    await jdownloader.disconnect()
    print("DDLnzb Bridge stopped")


app = FastAPI(
    title="DDLnzb Bridge",
    description="Local bridge for DDLnzb - SABnzbd-compatible API for *arr apps",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS
#
# The bridge needs **no** CORS: the *arr apps are not browsers, and the web UI
# is served from the same origin as the API. `allow_origins=["*"]` together
# with `allow_credentials=True` made Starlette reflect **every** origin - the
# only thing that still protected the UI was the `SameSite=Strict` attribute
# of the session cookie (#720).
#
# `BRIDGE_CORS_ORIGINS` (comma separated) is an explicit allowlist for the
# case where the UI is operated from another origin. It is empty by default:
# then no foreign origin is allowed at all.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(config.CORS_ORIGINS),
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)


def _route_template(request: Request) -> str:
    """Route template instead of the raw path as the label value.

    The raw path is unbounded in cardinality: every link title and every
    scanner hit produces its own series. The template (`/api`) keeps the label
    bounded.

    The template is only resolved **after** `call_next`, because Starlette sets
    the route during the routing step. Requests without a match end up in
    `unmatched`.
    """
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    return template or "unmatched"


@app.middleware("http")
async def prometheus_metrics(request: Request, call_next):
    service = "bridge"
    method = request.method
    start_time = time.perf_counter()

    bridge_http_requests_in_flight.labels(service=service).inc()
    try:
        response = await call_next(request)
        endpoint = _route_template(request)
        status_code = str(response.status_code)
        duration = time.perf_counter() - start_time
        bridge_http_requests_total.labels(
            method=method,
            endpoint=endpoint,
            status_code=status_code,
            service=service,
        ).inc()
        bridge_http_request_duration_seconds.labels(
            method=method,
            endpoint=endpoint,
            service=service,
        ).observe(duration)
        return response
    except Exception:
        duration = time.perf_counter() - start_time
        endpoint = _route_template(request)
        bridge_http_requests_total.labels(
            method=method,
            endpoint=endpoint,
            status_code="500",
            service=service,
        ).inc()
        bridge_http_request_duration_seconds.labels(
            method=method,
            endpoint=endpoint,
            service=service,
        ).observe(duration)
        raise
    finally:
        bridge_http_requests_in_flight.labels(service=service).dec()


# Include SABnzbd-compatible API
app.include_router(sabnzbd_router)

# Web UI for the setup (see app/webui.py)
app.include_router(webui_router)

# Static files of the web UI (CSS/JS). The mount must live under /ui, because
# the routes there are registered with the /ui prefix.
app.mount(
    "/ui/static",
    StaticFiles(directory=str(Path(__file__).parent / "static")),
    name="ui-static",
)


async def require_bridge_key(
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    apikey: str | None = Query(None),
    authorization: str | None = Header(None),
) -> None:
    """Bridge key check for all routes except `/health`.

    Matches the check in `sabnzbd_api.py` and also closes when the
    configuration is missing: if `DDLNZB_API_KEY` is empty, no call is valid.
    Otherwise a bridge without a key could be disabled through the back door.

    Three ways are accepted:
    - `X-API-Key: <key>` (header) - the way of the *arr apps and the backend
    - `?apikey=<key>` (query) - SABnzbd compatibility
    - `Authorization: Bearer <key>` - Prometheus can only send a bearer token
      (`bearer_token_file`), no free-form header. Without this path a
      protected `/metrics` could not be queried.
    """
    bearer = ""
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
    presented = x_api_key or apikey or bearer
    if not key_matches(presented, config.DDLNZB_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid API key")


@app.get("/", dependencies=[Depends(require_bridge_key)])
async def root():
    """Root endpoint."""
    return {
        "name": "DDLnzb Bridge",
        "version": "1.0.0",
        "status": "running",
        "jdownloader_connected": jdownloader.device_id is not None,
    }


@app.get("/health")
async def health():
    """Health check endpoint.

    Deliberately without auth: load balancers and the Docker HEALTHCHECK must
    be able to reach the endpoint without credentials. Nothing besides `status`
    is returned here.
    """
    return {"status": "healthy"}


@app.get("/metrics", dependencies=[Depends(require_bridge_key)])
async def metrics() -> Response:
    """Prometheus metrics endpoint.

    Protected like `/status`: the bridge port 6789 is published in the prod
    compose file, and the metrics reveal queue depth and request patterns.
    Prometheus supplies the key as a bearer token (`bearer_token_file` in
    `monitoring/prometheus/prometheus.yml`).
    """
    queued = sum(1 for item in download_queue.values() if getattr(item, "status", "") == "Queued")
    downloading = sum(
        1 for item in download_queue.values() if getattr(item, "status", "") == "Downloading"
    )
    bridge_queue_depth.labels(state="total").set(len(download_queue))
    bridge_queue_depth.labels(state="queued").set(queued)
    bridge_queue_depth.labels(state="downloading").set(downloading)

    payload, content_type = metrics_payload()
    return Response(content=payload, media_type=content_type)


@app.get("/status", dependencies=[Depends(require_bridge_key)])
async def status():
    """Detailed status endpoint."""
    return {
        "name": "DDLnzb Bridge",
        "version": "1.0.0",
        "jdownloader": {
            "connected": jdownloader.device_id is not None,
            "device_id": jdownloader.device_id,
            "device_name": config.MYJD_DEVICE_NAME,
            # The reason of the last failure - e.g. the answer of
            # JDownloader on a dead session (`TYPE: TOKEN_INVALID`). Without
            # it the status says "connected" while the session is long dead.
            "last_error": jdownloader.last_error,
        },
        "heartbeat": jd_heartbeat.status,
        "queue": {
            "total": len(download_queue),
            "active": sum(
                1
                for item in download_queue.values()
                if getattr(item, "status", "") in ("Queued", "Downloading")
            ),
        },
    }


@app.post("/heartbeat/reconnect", dependencies=[Depends(require_bridge_key)])
async def force_reconnect():
    """Force JDownloader reconnect."""
    success = await jd_heartbeat.force_reconnect()
    return {"success": success, "status": jd_heartbeat.status}


def main():
    """Run the bridge server."""
    uvicorn.run(
        "app.main:app",
        host=config.BRIDGE_HOST,
        port=config.BRIDGE_PORT,
        reload=True,
    )


if __name__ == "__main__":
    main()
