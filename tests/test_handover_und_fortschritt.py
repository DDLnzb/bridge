"""Handover und Fortschritts-Monitoring sind entkoppelt (#1177).

Der Betreiber meldete zwei Symptome mit derselben Ursache:

- **Die Queue arbeitet zu langsam.** Solange ein Release überwacht wurde,
  bekam kein weiteres Release die Links an JDownloader übergeben - das
  Monitoring blockierte bis zu 30 Minuten.
- **Der Downloadstatus wird nicht live mit den arrs synchronisiert.** Der
  Queue-Slot stand auf 0 Prozent, obwohl der Download in JDownloader lief.

JDownloader baut den Namen eines Pakets aus den Dateinamen der Links. Der
Name weicht daher oft vom Titel des Releases ab - die Bridge fand das Paket
über den Namen nicht und beendete den Job nach 30 Minuten als "Download
timeout", obwohl der Download lief.

Geprüft wird das **Verhalten**:

- die Übergabe läuft weiter, während ein Monitoring läuft;
- ein Eintrag hat genau ein Monitoring;
- der Fortschritt bewegt sich auch bei einem abweichenden Paketnamen;
- ein laufender Download endet **nicht** als "Download timeout";
- `stop()` beendet die Monitoring-Tasks.

⚠️ **Kein `fresh_import()`.** Der Handler greift über eine Modul-Referenz auf
`download_queue` zu. Ein neu importiertes Modul hätte ein anderes Dict - der
Job fehlte, die Schleife käme sofort zurück und der Test bliebe grün, ohne
etwas zu prüfen. Gefüllt wird daher genau das Dict, das der Handler sieht.
"""

import asyncio
import base64
import json

import pytest

from app.download_handler import DownloadHandler

RELEASE_ID = "3f2a1b4c-5d6e-7f80-9a1b-2c3d4e5f6a7b"
USER_ID = "9a8b7c6d-5e4f-3a2b-1c0d-9e8f7a6b5c4d"
TITEL = "Some.Release-GRP"
URL = "https://example.invalid/a.bin"
URL_2 = "https://example.invalid/b.bin"

#: The UUID JDownloader answers with the `add_links()`.
PAKET_UUID = "aaaa-bbbb-cccc-dddd-eeee-ffff00001111"


def _token(release_id: str = RELEASE_ID) -> str:
    """A download token in the format of the backend.

    The signature is irrelevant for the bridge - it does not verify it. The
    format `<base64url(nutzlast)>.<base64url(signatur)>` is what matters.
    """
    nutzlast = {"v": 1, "rid": release_id, "uid": USER_ID, "exp": 9999999999}
    body = base64.urlsafe_b64encode(json.dumps(nutzlast).encode()).decode().rstrip("=")
    signatur = base64.urlsafe_b64encode(b"signatur").decode().rstrip("=")
    return f"{body}.{signatur}"


class _Antwort:
    status_code = 200
    text = ""

    def json(self):
        return {
            "release_id": RELEASE_ID,
            "title": TITEL,
            "links": [{"hoster": "example", "url": URL}],
            "size_bytes": 1024 * 1024,
        }


class _Client:
    """The cloud endpoint - no request goes out."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        return _Antwort()


class _JDownloaderStub:
    """Stands in for the JDownloader client.

    `handler` is set by the test: the number of running monitorings is
    recorded with every handover - that is how the test tells "the second
    release waited for the monitoring of the first one" from "it did not".
    """

    def __init__(self, pakete=None, links=None):
        self.device_id = "device-1"
        self.handler = None
        self.pakete = pakete if pakete is not None else []
        self.links = links if links is not None else []
        self.uebergaben = []
        self.paket_abrufe = 0
        self.link_abrufe = 0

    async def add_links(self, **kwargs):
        self.uebergaben.append(
            {
                **kwargs,
                "monitorings": len(self.handler._monitoring) if self.handler else 0,
            }
        )
        return {"packages": [{"uuid": PAKET_UUID, "name": kwargs.get("package_name")}]}

    async def get_packages(self):
        self.paket_abrufe += 1
        return self.pakete

    async def get_links(self):
        self.link_abrufe += 1
        return self.links

    async def get_linkgrabber_packages(self):
        return []


class _Uhr:
    """A clock that lets exactly `durchlaeufe` iterations run.

    The monitoring window is 30 minutes - without the decoy the test would
    have to wait for it.
    """

    def __init__(self, durchlaeufe: int = 1):
        self._durchlaeufe = durchlaeufe
        self._erster_aufruf = True
        self._geprueft = 0

    def time(self) -> float:
        if self._erster_aufruf:
            self._erster_aufruf = False
            return 0.0
        if self._geprueft >= self._durchlaeufe:
            return 1801.0  # The deadline is exceeded - the window ends
        self._geprueft += 1
        return 0.0


class _AsyncioProxy:
    """Stands in for the `asyncio` module inside the handler.

    - `sleep()` waits at most `max_sleep` seconds: the process loop runs
      several iterations in the test instead of one per five seconds.
    - `get_event_loop()` returns the decoy clock, so that a monitoring window
      can be ended without waiting 30 minutes.
    """

    def __init__(self, echtes, max_sleep: float = 0.05, uhr=None):
        self._echtes = echtes
        self._max_sleep = max_sleep
        self._uhr = uhr
        self.schlafzeiten = []

    def __getattr__(self, name):
        return getattr(self._echtes, name)

    async def sleep(self, dauer):
        self.schlafzeiten.append(dauer)
        await self._echtes.sleep(min(dauer, self._max_sleep))

    def get_event_loop(self):
        if self._uhr is None:
            return self._echtes.get_event_loop()
        uhr = self._uhr

        class _Schleife:
            def time(self):
                return uhr.time()

        return _Schleife()


@pytest.fixture
def sab():
    """The **current** `app.sabnzbd_api` module.

    `fresh_import()` removes the module from `sys.modules` and imports it
    again. A module bound at import time would then be the old one - with
    the state path of the working tree. The queue of the bridge is therefore
    resolved per test.
    """
    import app.sabnzbd_api as modul

    return modul


@pytest.fixture
def handler_modul():
    """The **current** `app.download_handler` module - see the `sab` fixture."""
    import app.download_handler as modul

    return modul


@pytest.fixture
def leere_queue(sab):
    """The global queue of the bridge - cleared before and after the test."""
    sab.download_queue.clear()
    sab.download_history.clear()
    yield
    sab.download_queue.clear()
    sab.download_history.clear()


@pytest.fixture
def jdownloader_stub(monkeypatch, handler_modul):
    """Puts the JDownloader stub and the cloud stub into the handler."""
    stub = _JDownloaderStub()
    monkeypatch.setattr(handler_modul, "jdownloader", stub)
    monkeypatch.setattr(handler_modul.httpx, "AsyncClient", lambda *a, **k: _Client())
    return stub


@pytest.fixture
def kurzer_sleep(monkeypatch, handler_modul):
    """The handler sleeps at most 50 ms - the test does not wait for minutes."""
    proxy = _AsyncioProxy(asyncio)
    monkeypatch.setattr(handler_modul, "asyncio", proxy)
    return proxy


# --- The handover is not blocked -------------------------------------------


async def test_die_uebergabe_laeuft_weit_waehrend_ein_monitoring_laeuft(
    sab, leere_queue, jdownloader_stub, kurzer_sleep
):
    """The next release is handed over while the monitoring of the first one runs.

    Before the change the monitoring blocked the process loop for up to 30
    minutes: the queue was served one release after the other, and the next
    release only after the download of the previous one had finished.
    """
    handler = DownloadHandler()
    jdownloader_stub.handler = handler

    sab._enqueue_payload(_token(), "A.nzb", "movies")
    sab._enqueue_payload(_token(), "B.nzb", "movies")

    await handler.start()
    try:
        for _ in range(200):
            if len(jdownloader_stub.uebergaben) >= 2:
                break
            await asyncio.sleep(0.01)

        monitoring_anzahl = len(handler._monitoring)
        monitorings_aktiv = all(not aufgabe.done() for aufgabe in handler._monitoring.values())
    finally:
        await handler.stop()

    assert len(jdownloader_stub.uebergaben) == 2, "the second release was not handed over"
    assert jdownloader_stub.uebergaben[1]["monitorings"] == 1, (
        "the handover of the second release waited for the monitoring of the first one"
    )
    assert monitoring_anzahl == 2, "every handed-over release needs its own monitoring"
    assert monitorings_aktiv, "the monitoring ended before the queue was served"


async def test_ein_eintrag_hat_nur_ein_monitoring(sab, leere_queue, jdownloader_stub, kurzer_sleep):
    """The entry is handed over once - and monitored once.

    The status of the entry leaves "Queued" before the handover. An entry that
    stayed "Queued" would be taken up again by the next iteration of the
    process loop.
    """
    handler = DownloadHandler()
    jdownloader_stub.handler = handler

    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")

    await handler.start()
    try:
        # Several iterations of the process loop.
        for _ in range(20):
            await asyncio.sleep(0.02)
        monitoring_anzahl = len(handler._monitoring)
    finally:
        await handler.stop()

    assert len(jdownloader_stub.uebergaben) == 1, "the entry was handed over twice"
    assert monitoring_anzahl == 1, "the entry has more than one monitoring"
    assert eintrag.status == sab.SAB_STATUS_DOWNLOADING, (
        "the entry stayed in the state 'Queued' and would be taken up again"
    )


async def test_der_status_wird_vor_der_uebergabe_gesetzt(
    sab, leere_queue, jdownloader_stub, kurzer_sleep
):
    """The status leaves "Queued" before the links go to JDownloader."""
    handler = DownloadHandler()
    jdownloader_stub.handler = handler
    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")

    async def _add_links(**kwargs):
        # The status at the moment of the handover.
        jdownloader_stub.status_beim_handover = eintrag.status
        return await _JDownloaderStub.add_links(jdownloader_stub, **kwargs)

    jdownloader_stub.status_beim_handover = None
    jdownloader_stub.add_links = _add_links

    await handler.start()
    try:
        for _ in range(200):
            if jdownloader_stub.uebergaben:
                break
            await asyncio.sleep(0.01)
    finally:
        await handler.stop()

    assert jdownloader_stub.status_beim_handover == sab.SAB_STATUS_DOWNLOADING


async def test_stop_bricht_die_monitorings_ab(sab, leere_queue, jdownloader_stub, kurzer_sleep):
    """No monitoring outlives the shutdown."""
    handler = DownloadHandler()
    jdownloader_stub.handler = handler

    sab._enqueue_payload(_token(), "A.nzb", "movies")

    await handler.start()
    for _ in range(200):
        if jdownloader_stub.uebergaben:
            break
        await asyncio.sleep(0.01)

    assert handler._monitoring, "the monitoring did not start"
    aufgaben = list(handler._monitoring.values())

    await handler.stop()

    assert handler._monitoring == {}, "a monitoring survived the shutdown"
    assert all(aufgabe.cancelled() for aufgabe in aufgaben), "the monitoring task was not cancelled"


# --- The live progress -----------------------------------------------------


async def test_der_fortschritt_laeuft_auch_bei_abweichendem_paketnamen(
    sab, leere_queue, monkeypatch, handler_modul
):
    """The download is found although the name of the package differs.

    JDownloader names a package after the file names of its links. The bridge
    therefore finds the download through **its own links** - the URLs it has
    added - and not only through the name of the package.
    """
    stub = _JDownloaderStub(
        pakete=[{"name": "ganz.anderer.Name", "bytesLoaded": 0, "bytesTotal": 0}],
        links=[
            {
                "url": URL,
                "bytesLoaded": 750,
                "bytesTotal": 1000,
                "finished": False,
                "packageUUID": PAKET_UUID,
            }
        ],
    )
    monkeypatch.setattr(handler_modul, "jdownloader", stub)
    monkeypatch.setattr(handler_modul, "asyncio", _AsyncioProxy(asyncio, uhr=_Uhr(durchlaeufe=1)))

    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")
    auftrag = {"title": TITEL, "links": [URL], "ids": set()}

    await DownloadHandler()._monitor_jdownloader(eintrag.nzo_id, TITEL, auftrag)

    assert eintrag.percentage == 80, "the progress did not move"
    assert eintrag.status == sab.SAB_STATUS_DOWNLOADING
    assert stub.link_abrufe == 1, "the links of the bridge were not used"

    # The slot that the *arr reads.
    slot = sab._queue_slot(eintrag)
    assert slot["percentage"] == "80"
    assert slot["status"] == sab.SAB_STATUS_DOWNLOADING
    assert slot["message"] == "Downloading..."


async def test_der_paketname_abweicht_der_download_endet_nicht_als_timeout(
    sab, leere_queue, monkeypatch, handler_modul
):
    """A download that runs must not end as "Download timeout".

    The package exists in JDownloader, but under a name that does not match
    the title of the release. Before the change the entry ended after 30
    minutes in the history with "Download timeout" - although the download
    was running.
    """
    stub = _JDownloaderStub(
        pakete=[{"name": "ganz.anderer.Name", "bytesLoaded": 0, "bytesTotal": 0}],
        links=[
            {
                "url": URL,
                "bytesLoaded": 250,
                "bytesTotal": 1000,
                "finished": False,
                "packageUUID": PAKET_UUID,
            }
        ],
    )
    monkeypatch.setattr(handler_modul, "jdownloader", stub)
    monkeypatch.setattr(handler_modul, "asyncio", _AsyncioProxy(asyncio, uhr=_Uhr(durchlaeufe=1)))

    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")
    auftrag = {"title": TITEL, "links": [URL], "ids": set()}

    await DownloadHandler()._monitor_jdownloader(eintrag.nzo_id, TITEL, auftrag)

    assert eintrag.nzo_id in sab.download_queue, (
        "the entry left the queue although the download runs"
    )
    assert sab.download_history == {}, "the entry ended in the history"
    assert eintrag.status == sab.SAB_STATUS_DOWNLOADING
    assert eintrag.percentage == 40


async def test_ein_unbekanntes_paket_beendet_den_eintrag_nicht(
    sab, leere_queue, monkeypatch, handler_modul
):
    """A package that cannot be found keeps the entry visible for the *arr.

    The status stays "Downloading" and the message names the state - the
    *arr sees that the release runs, instead of a bare timeout.
    """
    stub = _JDownloaderStub(pakete=[], links=[])
    monkeypatch.setattr(handler_modul, "jdownloader", stub)
    monkeypatch.setattr(handler_modul, "asyncio", _AsyncioProxy(asyncio, uhr=_Uhr(durchlaeufe=1)))

    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")
    auftrag = {"title": TITEL, "links": [URL], "ids": set()}

    await DownloadHandler()._monitor_jdownloader(eintrag.nzo_id, TITEL, auftrag)

    assert eintrag.nzo_id in sab.download_queue
    assert sab.download_history == {}
    assert eintrag.status == sab.SAB_STATUS_DOWNLOADING
    assert "not confirmed" in eintrag.message, (
        f"the message does not name the state: {eintrag.message!r}"
    )


async def test_ein_nie_bestaetigter_eintrag_endet_nach_zwei_stunden_als_fehlgeschlagen(
    sab, leere_queue, monkeypatch, handler_modul
):
    """An entry that JDownloader never confirms ends as failed - after a bound.

    The entry stays in the queue as long as the download could still run.
    But an entry that JDownloader does not know **at all** (offline links,
    for example) would otherwise stay there forever, and the *arr would wait
    for it indefinitely.

    The bound is four windows of 30 minutes - two hours.
    """
    stub = _JDownloaderStub(pakete=[], links=[])
    monkeypatch.setattr(handler_modul, "jdownloader", stub)

    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")
    auftrag = {"title": TITEL, "links": [URL], "ids": set()}

    async def _fenster():
        """One monitoring window - with a clock of its own.

        The decoy clock is **used up** by the window it serves: the first
        call sets the deadline, the second lets the loop run, the third ends
        it. A second window needs a second clock - with the same one the
        deadline would lie in the far future and the loop would never end.
        """
        monkeypatch.setattr(
            handler_modul, "asyncio", _AsyncioProxy(asyncio, uhr=_Uhr(durchlaeufe=1))
        )
        await DownloadHandler()._monitor_jdownloader(eintrag.nzo_id, TITEL, auftrag)

    for _ in range(handler_modul.MAX_UNBESTAETIGTE_FENSTER - 1):
        await _fenster()
        assert eintrag.nzo_id in sab.download_queue, (
            "the entry was failed before the bound was reached"
        )
        assert sab.download_history == {}

    await _fenster()

    assert eintrag.nzo_id not in sab.download_queue, (
        "the entry stays in the queue although JDownloader never confirmed it"
    )
    assert len(sab.download_history) == 1, "the entry did not reach the history"
    eintrag_historie = next(iter(sab.download_history.values()))
    assert eintrag_historie.status == sab.SAB_STATUS_FAILED
    assert "never confirmed" in eintrag_historie.message


async def test_das_paket_wird_ueber_die_identitaet_gefunden(
    sab, leere_queue, monkeypatch, handler_modul
):
    """The UUID of the `add_links()` answer identifies the package.

    The identity does not depend on any name - it is the most reliable
    criterion, and it costs no extra call to JDownloader.
    """
    stub = _JDownloaderStub(
        pakete=[
            {
                "id": PAKET_UUID,
                "name": "ganz.anderer.Name",
                "bytesLoaded": 500,
                "bytesTotal": 1000,
                "finished": False,
                "saveTo": "/downloads",
            }
        ]
    )
    monkeypatch.setattr(handler_modul, "jdownloader", stub)
    monkeypatch.setattr("app.download_handler.httpx.AsyncClient", lambda *a, **k: _Client())
    monkeypatch.setattr(handler_modul, "asyncio", _AsyncioProxy(asyncio, uhr=_Uhr(durchlaeufe=1)))

    handler = DownloadHandler()
    eintrag = sab._enqueue_payload(_token(), "A.nzb", "movies")
    await handler._process_download(eintrag.nzo_id, eintrag)

    auftrag = handler._auftraege[eintrag.nzo_id]
    assert auftrag["ids"] == {PAKET_UUID}, "the identity of the package was not kept"
    assert auftrag["links"] == [URL], "the links of the release were not kept"

    await handler._monitor_jdownloader(eintrag.nzo_id, auftrag["title"], auftrag)

    assert eintrag.percentage == 60, "the package was not found by its identity"
    assert stub.link_abrufe == 0, "the link query was not necessary"
