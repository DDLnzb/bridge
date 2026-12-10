"""The web UI compares the secrets over bytes - and has no own copy of it.

The web UI had **four** own copies of the secret comparison, all of them with
two `str` arguments (#1087). `secrets.compare_digest` refuses such a pair
with a `TypeError` as soon as one of the values contains a non-ASCII
character - the request ended as an HTTP 500 instead of a 401. The four
places were the login, the initial setup, the session check and the access
protection of the writing routes.

All four use `app/api_key.py::key_matches()` now - the one comparison of the
bridge. The tests below check the **behaviour**: a rejection, never a crash.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import webui
from app.config import config
from app.main import app

KEY = "test-bridge-key"
TOKEN = "test-setup-token"

#: A value with a character outside ASCII - `secrets.compare_digest` refuses
#: it as a `str` pair. Written as an escape, so that the file stays pure
#: ASCII: the test only needs *a* non-ASCII character, not a specific one.
NON_ASCII = "mit-umlaut-\u00e4"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DDLNZB_API_KEY", KEY)
    return TestClient(app)


@pytest.fixture
def client_ohne_key(monkeypatch):
    monkeypatch.setattr(config, "DDLNZB_API_KEY", "")
    return TestClient(app)


def test_login_mit_nicht_ascii_key_wird_abgewiesen(client):
    """The login answers with the rejection, not with a crash."""
    antwort = client.post("/ui/login", data={"key": NON_ASCII}, follow_redirects=False)

    assert antwort.status_code == 401
    assert "Invalid API key" in antwort.text


def test_setup_mit_nicht_ascii_token_wird_abgewiesen(client_ohne_key, monkeypatch):
    """The setup token is compared the same way."""
    monkeypatch.setattr(webui, "_SETUP_TOKEN", TOKEN)

    antwort = client_ohne_key.post(
        "/ui/setup",
        data={"setup_token": NON_ASCII, "api_key": KEY},
        follow_redirects=False,
    )

    assert antwort.status_code == 401
    assert "Invalid setup token" in antwort.text


def test_nicht_ascii_session_cookie_wird_abgewiesen(client):
    """The session check survives a cookie with a non-ASCII character.

    The cookie is sent as raw bytes: a header value with a non-ASCII
    character cannot be encoded as a `str` - the client would raise before
    the request even leaves.
    """
    antwort = client.get("/ui", headers=[("Cookie", b"ddlnzb_ui=\xe4")])

    assert antwort.status_code == 200
    assert "Login" in antwort.text


def test_nicht_ascii_key_an_einem_schreibenden_endpunkt_wird_abgewiesen(client):
    """The access protection of the writing routes compares the key too."""
    antwort = client.post("/ui/settings", params={"apikey": NON_ASCII}, follow_redirects=False)

    assert antwort.status_code == 401


def test_das_web_ui_hat_keine_eigene_vergleichskopie():
    """The comparison lives in `app/api_key.py` - and nowhere else.

    Two copies of the comparison are the trap from #405: they drift apart,
    and the one that drifts compares the secret in a way that can be timed or
    that crashes. The web UI had four of them (#1087).
    """
    quelle = Path(webui.__file__).read_text(encoding="utf-8")

    assert "compare_digest" not in quelle, (
        "The web UI must not compare secrets itself - use key_matches() from app/api_key.py"
    )
