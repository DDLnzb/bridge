"""The state file is written atomically.

`_persist_state()` wrote the state file with `Path.write_text()` - the file
is **truncated** before the new content is written. A crash, a full disk or a
killed process in that moment left a truncated JSON file behind:
`_load_state()` found unreadable JSON, logged a warning and started with an
**empty** queue - the jobs were lost without a trace (#1089).

The state file is written via a temporary file and `replace()` now, like the
queue file (`app/persistence.py`) and the settings file (`app/settings.py`).
"""

import importlib
import json
from pathlib import Path

import pytest

ALTER_ZUSTAND = {
    "queue": [
        {
            "nzo_id": "nzo-1",
            "filename": "Some.Release-GRP",
            "category": "movies",
            "status": "Queued",
            "release_id": "11111111-2222-3333-4444-555555555555",
            "links": ["https://example.invalid/file.bin"],
            "size_bytes": 1000,
            "sizeleft_bytes": 1000,
            "payload": "cGF5bG9hZA==",
        }
    ],
    "history": [],
}


@pytest.fixture
def sabnzbd():
    """The **current** instance of `app.sabnzbd_api`.

    The `fresh_import` fixture of the conftest replaces the module in
    `sys.modules` - a module-level import would keep the **old** instance
    with the old `STATE_PATH` (the path of the working tree). The conftest
    warns about exactly this trap: the state file of the test would land in
    `bridge/data/`.
    """
    return importlib.import_module("app.sabnzbd_api")


@pytest.fixture(autouse=True)
def leere_queue(sabnzbd):
    """The global queue must not carry entries into the next test."""
    vorher = dict(sabnzbd.download_queue)
    sabnzbd.download_queue.clear()
    yield
    sabnzbd.download_queue.clear()
    sabnzbd.download_queue.update(vorher)


def test_der_state_wird_ueber_replace_geschrieben(state_file, monkeypatch, sabnzbd):
    """The content goes into a temporary file, which then replaces the state.

    The call is observed instead of the result: a plain `write_text` delivers
    the same file - the difference lies only in the way it is written.
    """
    aufrufe = []
    original = Path.replace

    def spy(self, target):
        aufrufe.append((self, Path(target)))
        return original(self, target)

    monkeypatch.setattr(Path, "replace", spy)

    sabnzbd._persist_state()

    zustand_aufrufe = [aufruf for aufruf in aufrufe if aufruf[1] == state_file]
    assert zustand_aufrufe, "The state file was not written via replace()"
    quelle, _ziel = zustand_aufrufe[0]
    assert quelle.suffix == ".tmp", "The state must be written into a temporary file"


def test_ein_fehlschlag_beim_schreiben_zerstoert_die_alte_datei_nicht(
    state_file, monkeypatch, sabnzbd
):
    """A failed write leaves the previous state intact.

    `Path.write_text()` truncates the file **before** it writes - that is the
    behavior that made the bug visible: the old state was gone before the
    new one was complete.
    """
    state_file.write_text(json.dumps(ALTER_ZUSTAND), encoding="utf-8")

    def kaputtes_write_text(self, data, *args, **kwargs):
        # The truncation happens before the write - exactly like the real one.
        with open(self, "w", encoding="utf-8") as f:
            f.write(data[: len(data) // 2])
        raise OSError("no space left on device")

    monkeypatch.setattr(Path, "write_text", kaputtes_write_text)

    sabnzbd._persist_state()

    assert json.loads(state_file.read_text(encoding="utf-8")) == ALTER_ZUSTAND


def test_nach_dem_schreiben_bleibt_keine_tempdatei_uebrig(state_file, sabnzbd):
    """The temporary file is replaced, not left behind."""
    sabnzbd._persist_state()

    assert state_file.exists()
    assert list(state_file.parent.glob("*.tmp")) == []


def test_der_state_ist_nach_dem_schreiben_lesbar(state_file, sabnzbd):
    """The file that is left behind is valid JSON - not half of it."""
    sabnzbd.download_queue["nzo-1"] = sabnzbd.QueueItem(
        nzo_id="nzo-1",
        filename="Some.Release-GRP",
        category="movies",
        release_id="11111111-2222-3333-4444-555555555555",
        links=["https://example.invalid/file.bin"],
    )

    sabnzbd._persist_state()

    daten = json.loads(state_file.read_text(encoding="utf-8"))
    assert daten["queue"][0]["nzo_id"] == "nzo-1"
    assert daten["queue"][0]["links"] == ["https://example.invalid/file.bin"]
