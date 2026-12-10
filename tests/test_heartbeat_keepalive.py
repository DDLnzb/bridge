"""The heartbeat must keep the session alive in the idle case (#1175).

The heartbeat pinged **only** with an active download in the queue. The
session of the my.jdownloader.org connection dies after a while without a
request - and nothing noticed it: the first download after such an idle
period failed with `TYPE: TOKEN_INVALID` and never reached JDownloader.

The ping therefore runs in the idle case as well - only less frequently.

What is checked is behaviour: the ping happens without an active download,
and the idle interval is the longer one.
"""

import pytest

import app.heartbeat as heartbeat_modul
from app.heartbeat import HEARTBEAT_INTERVAL, IDLE_HEARTBEAT_INTERVAL, jd_heartbeat


class _Stop(BaseException):
    """Beendet die Endlosschleife des Heartbeats.

    `BaseException` and not `Exception`: the loop catches `Exception` and
    would continue forever.
    """


@pytest.fixture
def heartbeat(monkeypatch):
    """The heartbeat with a recorded ping and a staged sleep."""
    aufrufe = []
    wartezeiten = []

    async def fake_ping():
        aufrufe.append(True)
        return True

    async def fake_sleep(seconds):
        wartezeiten.append(seconds)
        if len(wartezeiten) > 1:
            raise _Stop

    monkeypatch.setattr(jd_heartbeat, "_ping", fake_ping)
    monkeypatch.setattr(heartbeat_modul.asyncio, "sleep", fake_sleep)
    # The loop only runs while the heartbeat is started.
    monkeypatch.setattr(jd_heartbeat, "running", True)
    return aufrufe, wartezeiten


async def test_der_ping_laeuft_auch_ohne_download(heartbeat, monkeypatch):
    """Without a download in the queue the ping runs anyway."""
    aufrufe, _ = heartbeat
    monkeypatch.setattr(jd_heartbeat, "_has_active_downloads", lambda: False)

    with pytest.raises(_Stop):
        await jd_heartbeat._heartbeat_loop()

    assert aufrufe == [True]


async def test_ohne_download_gilt_der_laengere_abstand(heartbeat, monkeypatch):
    """The idle interval is the longer one - the ping only maintains."""
    _, wartezeiten = heartbeat
    monkeypatch.setattr(jd_heartbeat, "_has_active_downloads", lambda: False)

    with pytest.raises(_Stop):
        await jd_heartbeat._heartbeat_loop()

    assert wartezeiten[0] == IDLE_HEARTBEAT_INTERVAL
    assert IDLE_HEARTBEAT_INTERVAL > HEARTBEAT_INTERVAL


async def test_mit_download_gilt_der_kurze_abstand(heartbeat, monkeypatch):
    """With a running download the ping stays frequent."""
    _, wartezeiten = heartbeat
    monkeypatch.setattr(jd_heartbeat, "_has_active_downloads", lambda: True)

    with pytest.raises(_Stop):
        await jd_heartbeat._heartbeat_loop()

    assert wartezeiten[0] == HEARTBEAT_INTERVAL
