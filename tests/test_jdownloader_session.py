"""A dead JDownloader session must not kill the download (#1175).

The session of a my.jdownloader.org connection dies after a while without a
request. The bridge stood idle for hours in that case - and the **first**
download after such a break failed with `TYPE: TOKEN_INVALID`: the links
never reached JDownloader, the download was marked as failed, and the *arr
app deleted the entry from the history again. The operator saw nothing -
neither in JDownloader nor in the bridge.

A dead session is not a broken configuration: a reconnect restores it. The
call is therefore repeated **once** after a reconnect.

What is checked is behaviour: the call reaches the device, the reconnect
happens, and the retry runs against the **new** device - the old one belongs
to the dead session.
"""

import pytest

from app.config import config
from app.jdownloader import MyJDownloaderAPI, is_session_error

TOKEN_INVALID = (
    "\n\tSOURCE: DEVICE\n\tTYPE: TOKEN_INVALID\n------\n"
    "REQUEST_URL: http://172.17.0.4:38693/linkgrabberv2/addLinks\n"
    'DATA:\n{"apiVer": 1, "url": "/linkgrabberv2/addLinks"}\n'
)

AUTH_FAILED = "\n\tSOURCE: DEVICE\n\tTYPE: AUTH_FAILED\n------\n"

LINKS = ["https://example.invalid/release.part1.rar"]


class _Linkgrabber:
    """The linkgrabber of a device."""

    def __init__(self, fehler=None):
        self._fehler = fehler
        self.aufrufe = []

    def add_links(self, params):
        self.aufrufe.append(params)
        if self._fehler is not None:
            fehler, self._fehler = self._fehler, None
            raise fehler
        return {"id": 1}


class _Downloads:
    """The downloads of a device."""

    def __init__(self, fehler=None):
        self._fehler = fehler
        self.aufrufe = []

    def query_packages(self):
        self.aufrufe.append(True)
        if self._fehler is not None:
            fehler, self._fehler = self._fehler, None
            raise fehler
        return [{"name": "Release.Name"}]


class _Geraet:
    """A device of the stub."""

    def __init__(self, fehler=None):
        self.device_id = "d1"
        self.name = "UnraidDocker"
        self.linkgrabber = _Linkgrabber(fehler)
        self.downloads = _Downloads(fehler)


class _StubClient:
    """The `myjdapi` client - the parts the bridge touches.

    Every `get_device()` hands out a **new** device; the list of errors
    decides which of them fails.
    """

    def __init__(self, fehler_liste=None):
        self.fehler_liste = list(fehler_liste or [])
        self.anmeldungen = 0
        self.geraete = []

    def set_app_key(self, key):  # pragma: no cover - not relevant
        return None

    def disconnect(self):  # pragma: no cover - not relevant
        return None

    def connect(self, email, password):
        self.anmeldungen += 1
        return None

    def update_devices(self):  # pragma: no cover - not relevant
        return None

    def get_device(self, name):
        fehler = self.fehler_liste.pop(0) if self.fehler_liste else None
        geraet = _Geraet(fehler)
        self.geraete.append(geraet)
        return geraet


@pytest.fixture
def jd(monkeypatch):
    """A JDownloader client with a stubbed `myjdapi` underneath."""
    monkeypatch.setattr(config, "MYJD_EMAIL", "a@b.invalid")
    monkeypatch.setattr(config, "MYJD_PASSWORD", "geheim")
    monkeypatch.setattr(config, "MYJD_DEVICE_NAME", "UnraidDocker")
    monkeypatch.setattr(config, "MYJD_APP_KEY", "DDLnzb")
    return MyJDownloaderAPI()


def _setze_stub(jd, monkeypatch, fehler_liste):
    stub = _StubClient(fehler_liste)
    monkeypatch.setattr(jd, "_client", stub)
    return stub


# ------------------------------------------------------------- Die Erkennung


def test_eine_tote_session_wird_erkannt():
    """`TOKEN_INVALID` ist eine tote Session - `AUTH_FAILED` ist es nicht."""
    assert is_session_error(RuntimeError(TOKEN_INVALID)) is True
    assert is_session_error(RuntimeError(AUTH_FAILED)) is False
    assert is_session_error(RuntimeError("connection reset by peer")) is False


# --------------------------------------------------------------- Das Verhalten


async def test_eine_tote_session_wird_repariert(jd, monkeypatch):
    """The download runs after a dead session - with one reconnect."""
    stub = _setze_stub(jd, monkeypatch, [RuntimeError(TOKEN_INVALID)])

    ergebnis = await jd.add_links(LINKS, package_name="Release.Name")

    assert ergebnis == {"id": 1}
    assert stub.anmeldungen == 1


async def test_der_wiederholte_aufruf_nutzt_das_neue_geraet(jd, monkeypatch):
    """The retry runs against the device of the **new** session.

    The old device belongs to the dead session - a retry against it would
    fail with the same error.
    """
    stub = _setze_stub(jd, monkeypatch, [RuntimeError(TOKEN_INVALID)])

    await jd.add_links(LINKS, package_name="Release.Name")

    assert len(stub.geraete) == 2
    # The first call went to the device of the dead session and failed there.
    assert len(stub.geraete[0].linkgrabber.aufrufe) == 1
    # The retry went to the device of the **new** session.
    assert len(stub.geraete[1].linkgrabber.aufrufe) == 1


async def test_ein_falsches_passwort_wird_nicht_wiederholt(jd, monkeypatch):
    """A wrong password is no dead session - the error is raised at once."""
    stub = _setze_stub(jd, monkeypatch, [RuntimeError(AUTH_FAILED)])

    with pytest.raises(RuntimeError):
        await jd.add_links(LINKS, package_name="Release.Name")

    assert stub.anmeldungen == 0
    assert len(stub.geraete) == 1


async def test_zwei_tote_sessions_werfen_den_fehler(jd, monkeypatch):
    """A second dead session is a real error - it is raised."""
    stub = _setze_stub(jd, monkeypatch, [RuntimeError(TOKEN_INVALID), RuntimeError(TOKEN_INVALID)])

    with pytest.raises(RuntimeError):
        await jd.add_links(LINKS, package_name="Release.Name")

    assert stub.anmeldungen == 1


async def test_die_abfrage_der_pakete_repariert_ebenso(jd, monkeypatch):
    """The monitoring is affected by the same dead session."""
    stub = _setze_stub(jd, monkeypatch, [RuntimeError(TOKEN_INVALID)])

    pakete = await jd.get_packages()

    assert pakete == [{"name": "Release.Name"}]
    assert stub.anmeldungen == 1
    assert len(stub.geraete) == 2
    assert stub.geraete[0].downloads.aufrufe == [True]
    assert stub.geraete[1].downloads.aufrufe == [True]
