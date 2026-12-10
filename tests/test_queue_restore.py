"""The restore of the persisted queue takes the interrupted downloads up again.

`app/sabnzbd_api.py::_load_state()` runs at the **import** of the module and
has therefore already put the persisted entries into `download_queue` before
the lifespan of the app starts. The old inline block of the lifespan only
took the jobs that were **not** yet in the queue (`if nzo_id and nzo_id not
in download_queue`) - a condition that was therefore always false for every
entry of the state file.

An entry persisted with the status "Downloading" therefore kept that status.
The download handler only takes entries with the status "Queued", so such an
entry hung in the queue forever (#1088).

The restore lives in `app/main.py::restore_persisted_queue()`. It sets every
entry with an active status back to "Queued" - the entry stays **complete** -
and it takes the jobs of the queue file up as complete items.
"""

import asyncio

import pytest

from app import sabnzbd_api
from app.download_handler import download_handler
from app.main import restore_persisted_queue
from app.sabnzbd_api import QueueItem

RELEASE_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def queue():
    """The queue of the bridge - the previous content is restored afterwards.

    The dict object itself must not be replaced: `app/download_handler.py`
    holds a reference to it.
    """
    vorher = dict(sabnzbd_api.download_queue)
    sabnzbd_api.download_queue.clear()
    yield sabnzbd_api.download_queue
    sabnzbd_api.download_queue.clear()
    sabnzbd_api.download_queue.update(vorher)


def _item(nzo_id: str = "nzo-1", status: str = "Downloading") -> QueueItem:
    """A queue entry with all the fields the download handler needs."""
    return QueueItem(
        nzo_id=nzo_id,
        filename="Some.Release-GRP",
        category="movies",
        status=status,
        release_id=RELEASE_ID,
        links=["https://example.invalid/file.bin"],
        size_bytes=1000,
        sizeleft_bytes=400,
        payload="cGF5bG9hZA==",
    )


def test_eintrag_im_status_downloading_wird_wieder_auf_queued_gesetzt(queue):
    """The status is the reason for the hang - it goes back to "Queued"."""
    queue["nzo-1"] = _item()

    restore_persisted_queue(queue, [])

    assert queue["nzo-1"].status == "Queued"


def test_der_eintrag_bleibt_vollstaendig(queue):
    """The reset must not turn the entry into a hollow shell.

    Without the payload the download handler fails the job with "Invalid
    payload", without the size the *arr apps show 0 MB.
    """
    queue["nzo-1"] = _item()

    restore_persisted_queue(queue, [])

    eintrag = queue["nzo-1"]
    assert eintrag.payload == "cGF5bG9hZA=="
    assert eintrag.release_id == RELEASE_ID
    assert eintrag.links == ["https://example.invalid/file.bin"]
    assert eintrag.size_bytes == 1000
    assert eintrag.sizeleft_bytes == 400


async def test_der_download_handler_nimmt_den_eintrag_wieder_auf(queue, monkeypatch):
    """The behaviour that matters: the handler processes the job again.

    The handler only takes entries with the status "Queued" - that is the
    filter that made the interrupted job hang forever.
    """
    queue["nzo-1"] = _item()
    restore_persisted_queue(queue, [])

    aufgerufen = []

    async def _fake_process(nzo_id, item):
        aufgerufen.append(nzo_id)

    async def _stop(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(download_handler, "_process_download", _fake_process)
    monkeypatch.setattr(asyncio, "sleep", _stop)
    monkeypatch.setattr(download_handler, "running", True)

    with pytest.raises(asyncio.CancelledError):
        await download_handler._process_loop()

    assert aufgerufen == ["nzo-1"]


def test_job_aus_der_queue_datei_wird_vollstaendig_aufgenommen(queue):
    """A job of the queue file that is not in the queue yet is added."""
    jobs = [
        {
            "id": "nzo-2",
            "status": "Queued",
            "filename": "Other.Release-GRP",
            "category": "tv",
            "payload": "cGF5bG9hZA==",
            "size_bytes": 2000,
            "sizeleft_bytes": 2000,
            "links": ["https://example.invalid/other.bin"],
            "release_id": RELEASE_ID,
        }
    ]

    restore_persisted_queue(queue, jobs)

    eintrag = queue["nzo-2"]
    assert eintrag.status == "Queued"
    assert eintrag.payload == "cGF5bG9hZA=="
    assert eintrag.release_id == RELEASE_ID
    assert eintrag.links == ["https://example.invalid/other.bin"]
    assert eintrag.size_bytes == 2000


def test_fehlende_felder_werden_aus_der_queue_datei_ergaenzt(queue):
    """An old state file did not carry every field - the queue file does."""
    queue["nzo-1"] = QueueItem(
        nzo_id="nzo-1",
        filename="",
        category="",
        status="Downloading",
    )
    jobs = [
        {
            "id": "nzo-1",
            "status": "Downloading",
            "filename": "Some.Release-GRP",
            "category": "movies",
            "payload": "cGF5bG9hZA==",
            "size_bytes": 1000,
            "sizeleft_bytes": 1000,
            "links": ["https://example.invalid/file.bin"],
            "release_id": RELEASE_ID,
        }
    ]

    restore_persisted_queue(queue, jobs)

    eintrag = queue["nzo-1"]
    assert eintrag.status == "Queued"
    assert eintrag.payload == "cGF5bG9hZA=="
    assert eintrag.release_id == RELEASE_ID
    assert eintrag.links == ["https://example.invalid/file.bin"]
    assert eintrag.size_bytes == 1000
    assert eintrag.filename == "Some.Release-GRP"


def test_eintraege_mit_abgeschlossenem_status_werden_nicht_angefasst(queue):
    """Only the active statuses are reset - a finished job stays as it is."""
    queue["nzo-1"] = _item(status="Completed")

    restore_persisted_queue(queue, [])

    assert queue["nzo-1"].status == "Completed"
