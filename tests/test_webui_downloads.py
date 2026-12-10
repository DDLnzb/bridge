"""The dashboard must show the titles of the downloads (#1176).

The web UI showed **only counters** until now - the queue and the history
were not visible at all. The *arr client was the only place with the names,
so an operator could not see in the bridge which download runs or which one
failed.

What is checked is behaviour: the title of a queue entry and of a failed
history entry appear in the HTML of the dashboard.
"""

import pytest
from fastapi.testclient import TestClient

from app.config import ENV_SOURCES, config
from app.main import app
from app.sabnzbd_api import HistoryItem, QueueItem, download_history, download_queue

KEY = "test-bridge-key"

TOKEN_INVALID = (
    "\n\tSOURCE: DEVICE\n\tTYPE: TOKEN_INVALID\n------\n"
    "REQUEST_URL: http://172.17.0.4:38693/linkgrabberv2/addLinks\n"
    'DATA:\n{"apiVer": 1}\n'
)


@pytest.fixture(autouse=True)
def settings_file(tmp_path, monkeypatch):
    """Settings file in the tmp directory - the real file stays untouched."""
    path = tmp_path / "settings.json"
    monkeypatch.setenv("DDLNZB_SETTINGS_FILE", str(path))
    return path


@pytest.fixture(autouse=True)
def restore_config():
    """Resets the global config after the test."""
    snapshot = {name: getattr(config, name) for name in ENV_SOURCES}
    yield
    for name, value in snapshot.items():
        setattr(config, name, value)


@pytest.fixture(autouse=True)
def leere_liste():
    """The global lists are emptied before and after the test."""
    download_queue.clear()
    download_history.clear()
    yield
    download_queue.clear()
    download_history.clear()


@pytest.fixture
def client(monkeypatch):
    """Test client with a configured key."""
    monkeypatch.setenv("DDLNZB_API_KEY", KEY)
    config.reload()
    return TestClient(app)


def _login(client) -> None:
    """Logs in and keeps the session cookie."""
    antwort = client.post("/ui/login", data={"key": KEY}, follow_redirects=False)
    assert antwort.status_code == 303


def test_der_titel_eines_queued_downloads_steht_in_der_uebersicht(client):
    """A queued download is visible with its title."""
    download_queue["nzo-1"] = QueueItem(
        nzo_id="nzo-1",
        filename="The.Autopsy.of.Jane.Doe.2016.German.DTS.DL.1080p",
        category="movies",
        status="Downloading",
        message="Downloading via JDownloader...",
    )

    _login(client)
    antwort = client.get("/ui")
    assert antwort.status_code == 200
    assert "The.Autopsy.of.Jane.Doe.2016" in antwort.text
    assert "Downloading via JDownloader..." in antwort.text


def test_der_fehler_eines_failed_downloads_steht_in_der_uebersicht(client):
    """A failed download is visible with its title and the reason.

    The reason of JDownloader on a dead session is a multi-line block; the
    dashboard shows the type of the error - the rest is noise there.
    """
    download_history["nzo-2"] = HistoryItem(
        nzo_id="nzo-2",
        name="The.Batman.2022.German.DL.EAC3.1080p",
        category="movies",
        status="Failed",
        message=TOKEN_INVALID,
    )

    _login(client)
    antwort = client.get("/ui")
    assert antwort.status_code == 200
    assert "The.Batman.2022" in antwort.text
    assert "TYPE: TOKEN_INVALID" in antwort.text


def test_eine_leere_liste_sagt_es(client):
    """Without downloads the list says so - it does not stay empty."""
    _login(client)
    antwort = client.get("/ui")
    assert antwort.status_code == 200
    assert "No download in the queue." in antwort.text


def test_der_absender_wird_gekuerzt():
    """The type of the error wins - not the request URL of JDownloader."""
    from app.webui import _short_message

    text = "\n\tSOURCE: DEVICE\n\tTYPE: TOKEN_INVALID\n------\nREQUEST_URL: http://172.17.0.4/x"
    assert _short_message(text) == "TYPE: TOKEN_INVALID"
    assert _short_message("") == ""
