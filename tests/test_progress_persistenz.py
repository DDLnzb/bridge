"""Der Fortschritt wird persistent geschrieben - aber nicht bei jedem Tick.

Das Monitoring schreibt den Fortschritt alle fünf Sekunden. Ein
Volltext-Zustandsdatei-Schreibvorgang auf **jedem** Tick würde das
Datenverzeichnis zuschlagen, ohne etwas hinzuzufügen. Ein **Übergang** -
"Queued" zu "Downloading", "Sending to JDownloader..." zu "Downloading..." -
ist dagegen eine Änderung der Queue und gehört in die Datei: ein Eintrag, der
unterbrochen wird, käme sonst mit einem veralteten Status zurück.

Geprüft wird der **Inhalt der Datei** - nicht die Uhrzeit und nicht ein
Aufrufzähler.

⚠️ **Das Modul wird pro Test aufgelöst.** `fresh_import()` entfernt
`app.sabnzbd_api` aus `sys.modules` und importiert es neu. Ein zur Importzeit
gebundenes Modul wäre danach das **alte** - mit dem Zustandsdateipfad des
Arbeitsverzeichnisses.
"""

import json

import pytest


@pytest.fixture
def sab():
    """The current `app.sabnzbd_api` module - see the module docstring."""
    import app.sabnzbd_api as modul

    return modul


NZO_ID = "nzo-persistenz"


def _eintrag(sab):
    """A queue entry in exactly the dict that the bridge sees."""
    sab.download_queue.clear()
    sab.download_history.clear()
    item = sab.QueueItem(nzo_id=NZO_ID, filename="Some.Release-GRP", category="movies")
    sab.download_queue[NZO_ID] = item
    return item


def test_ein_statuswechsel_wird_persistiert(sab, state_file):
    """A change of the status reaches the state file."""
    _eintrag(sab)

    sab.update_progress(NZO_ID, 20, "Sending to JDownloader...")

    assert state_file.exists(), "the state file was not written"
    daten = json.loads(state_file.read_text())
    slot = daten["queue"][0]
    assert slot["status"] == sab.SAB_STATUS_DOWNLOADING
    assert slot["message"] == "Sending to JDownloader..."
    assert slot["percentage"] == 20


def test_ein_reiner_prozent_tick_wird_nicht_persistiert(sab, state_file):
    """A pure progress tick does not write the file again."""
    eintrag = _eintrag(sab)
    sab.update_progress(NZO_ID, 20, "Sending to JDownloader...")
    vorher = state_file.read_text()

    # The monitoring writes the progress without a new text - the status and
    # the message stay the same.
    sab.update_progress(NZO_ID, 42)
    nachher = state_file.read_text()

    assert eintrag.percentage == 42, "the progress was not updated"
    assert nachher == vorher, "the state file was written on every progress tick"


def test_ein_statuswechsel_nach_einem_tick_wird_persistiert(sab, state_file):
    """A transition after a pure tick still reaches the file."""
    _eintrag(sab)
    sab.update_progress(NZO_ID, 20, "Sending to JDownloader...")
    sab.update_progress(NZO_ID, 42)

    sab.update_progress(NZO_ID, 45, "Downloading...")

    daten = json.loads(state_file.read_text())
    slot = daten["queue"][0]
    assert slot["status"] == sab.SAB_STATUS_DOWNLOADING
    assert slot["message"] == "Downloading..."
    assert slot["percentage"] == 45
