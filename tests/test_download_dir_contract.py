"""The two meanings of `DOWNLOAD_DIR` in the bridge (#1187).

`DOWNLOAD_DIR` is used in two places, and they are not the same thing:

- `mode=get_config` **reports** it as `misc.complete_dir` — the path the *arr
  apps build the download path from (`<complete_dir>/<category>/<nzb name>`).
  That value is resolved in the **JDownloader container**.
- `download_handler.py` uses it as the **fallback destination folder** for
  JDownloader — the folder for a category that is not in `CATEGORY_MAPPING`.

The two must not be changed as one: a path that is valid in the JDownloader
container need not be valid in the *arr container. The *arr apps translate the
reported path with their **Remote Path Mapping** — and that mapping has to
point at the **reported** path.

What went wrong on 11.12.2026: the bridge reported `/output`, Sonarr saw the
same host directory as `/mnt/downloads`, and the Remote Path Mapping pointed
at `/downloads/TV/` — a path that never fires. All 46 completed downloads
stayed in the queue with "No files found are eligible for import in
`/output/TV/<title>`" although the files were right there. The mapping alone
cleared the queue (#1187).

This test pins three things:

1. **The reported path is the configured `DOWNLOAD_DIR`** — not a category
   folder, not some other path. The *arr apps append the category directory
   themselves.
2. **The two meanings stay as they are** — the report and the fallback both
   name `config.DOWNLOAD_DIR`, and neither is renamed behind the other's
   back. The check is on the source, because the fallback is an expression
   inside the handover and has no API surface of its own.
3. **The documentation names the Remote Path Mapping for every *arr app** —
   Radarr, Sonarr, Lidarr and LazyLibrarian share one bridge client and
   therefore one mapping. A mapping that is only fixed in Sonarr leaves the
   other three apps broken.

No behaviour changes here — the test describes the state that is correct.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# `app.sabnzbd_api` is bound **once at module level** here, like in
# `test_sabnzbd_compat.py` — a re-import inside a test would be a different
# module than the one the router of `app.main` uses.
import app.sabnzbd_api as sab
from app.config import config
from app.main import app

BRIDGE_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BRIDGE_DIR / "app"

KEY = "test-bridge-key"

#: The *arr apps that use the bridge. They share one bridge client and one
#: Remote Path Mapping.
ARR_APPS = ("Radarr", "Sonarr", "Lidarr", "LazyLibrarian")

#: The files that have to name the mapping.
DOC_FILES = ("README.md", APP_DIR / "AGENTS.md")


@pytest.fixture
def client(monkeypatch, tmp_path):
    """TestClient with an API key and a state path in the tmp directory."""
    monkeypatch.setattr(config, "DDLNZB_API_KEY", KEY)
    monkeypatch.setattr(sab, "STATE_PATH", tmp_path / "bridge_state.json")
    sab.download_queue.clear()
    sab.download_history.clear()
    yield TestClient(app)
    sab.download_queue.clear()
    sab.download_history.clear()


def _get_config(client) -> dict:
    """The `config` object of `mode=get_config`."""
    antwort = client.get("/api", params={"mode": "get_config", "apikey": KEY})
    return antwort.json()["config"]


def _section(text: str, keyword: str) -> str:
    """The markdown section whose heading contains `keyword`.

    An empty string when there is no such section — the caller asserts on
    the content, not on the section existing.
    """
    zeilen = text.splitlines()
    start = None

    for index, zeile in enumerate(zeilen):
        if zeile.startswith("#") and keyword.lower() in zeile.lower():
            start = index
            break

    if start is None:
        return ""

    ende = len(zeilen)
    for index in range(start + 1, len(zeilen)):
        if zeilen[index].startswith("#"):
            ende = index
            break

    return "\n".join(zeilen[start:ende])


# --- the reported path ------------------------------------------------------


def test_get_config_meldet_den_download_dir(client, monkeypatch):
    """The report carries the configured `DOWNLOAD_DIR` — nothing else."""
    monkeypatch.setattr(config, "DOWNLOAD_DIR", "/output")

    config_objekt = _get_config(client)

    assert config_objekt["misc"]["complete_dir"] == "/output", (
        "mode=get_config meldet nicht den konfigurierten DOWNLOAD_DIR. Die "
        "*arr apps bauen den Download-Pfad daraus - ein anderer Wert zeigt "
        "auf einen Ordner, in dem JDownloader nicht schreibt (#1187)."
    )


def test_get_config_meldet_keinen_kategorieordner(client, monkeypatch):
    """The category directory is appended by the *arr app — not reported."""
    monkeypatch.setattr(config, "DOWNLOAD_DIR", "/output")
    monkeypatch.setattr(
        config,
        "CATEGORY_MAPPING",
        {"movies": "Movies", "tv": "TV"},
    )

    complete_dir = _get_config(client)["misc"]["complete_dir"]

    assert complete_dir not in {"Movies", "TV"}, (
        "mode=get_config meldet einen Kategorieordner. Die *arr apps haengen "
        "die Kategorie selbst an - der gemeldete Pfad ist der Basisordner."
    )


def test_der_gemeldete_pfad_ist_der_download_dir():
    """The report names `config.DOWNLOAD_DIR` — the JDownloader-side path."""
    quelle = (APP_DIR / "sabnzbd_api.py").read_text(encoding="utf-8")

    assert '"complete_dir": config.DOWNLOAD_DIR' in quelle, (
        "sabnzbd_api.py meldet nicht mehr `config.DOWNLOAD_DIR` als "
        "`complete_dir`. Die gemeldete Bedeutung (der Pfad im "
        "JDownloader-Container) und der Fallback-Zielordner in "
        "download_handler.py sind zwei Bedeutungen - sie duerfen nicht "
        "gegeneinander ausgetauscht werden (#1187)."
    )


def test_der_fallback_bleibt_der_download_dir():
    """The fallback for a category outside the mapping stays what it is."""
    quelle = (APP_DIR / "download_handler.py").read_text(encoding="utf-8")

    treffer = re.search(
        r"CATEGORY_MAPPING\.get\(\s*item\.category\s*,\s*config\.DOWNLOAD_DIR\s*\)",
        quelle,
    )

    assert treffer, (
        "download_handler.py nutzt nicht mehr `config.DOWNLOAD_DIR` als "
        "Rueckfall-Zielordner fuer eine Kategorie ausserhalb der Zuordnung. "
        "Das ist die zweite Bedeutung von DOWNLOAD_DIR - sie faellt nicht mit "
        "der gemeldeten zusammen (#1187)."
    )


# --- the documentation ------------------------------------------------------


class TestDokuNenntDieZuordnung:
    """README and `app/AGENTS.md` name the mapping — for every *arr app."""

    @pytest.mark.parametrize("datei", DOC_FILES)
    def test_die_datei_nennt_complete_dir(self, datei):
        text = Path(datei).read_text(encoding="utf-8")

        assert "complete_dir" in text, (
            f"{datei} nennt `complete_dir` nicht. Das ist der Pfad, den der "
            "Bridge meldet und aus dem die *arr apps den Download-Pfad bauen."
        )

    @pytest.mark.parametrize("datei", DOC_FILES)
    def test_die_datei_nennt_die_remote_path_mapping(self, datei):
        text = Path(datei).read_text(encoding="utf-8")

        assert "Remote Path Mapping" in text, (
            f"{datei} nennt die Remote Path Mapping nicht. Ohne sie findet der "
            "*arr die Dateien nicht - der Import bleibt auf importPending "
            "stehen (#1187)."
        )

    @pytest.mark.parametrize("datei", DOC_FILES)
    def test_der_abschnitt_nennt_alle_arr_apps(self, datei):
        """Radarr, Sonarr, Lidarr and LazyLibrarian share one mapping."""
        text = Path(datei).read_text(encoding="utf-8")
        abschnitt = _section(text, "Remote Path Mapping")

        assert abschnitt, f"{datei} hat keinen Abschnitt mit der Remote Path Mapping."

        fehlend = [app for app in ARR_APPS if app not in abschnitt]

        assert fehlend == [], (
            f"Der Abschnitt der Remote Path Mapping in {datei} nennt die Apps "
            f"{fehlend} nicht. Alle vier nutzen denselben Bridge-Client und "
            "damit dieselbe Zuordnung - eine nur in Sonarr korrigierte "
            "Zuordnung laesst die anderen drei im ImportPending stehen."
        )

    @pytest.mark.parametrize("datei", DOC_FILES)
    def test_der_abschnitt_zeigt_auf_den_gemeldeten_pfad(self, datei):
        """The mapping points at the reported path, not at the *arr path."""
        text = Path(datei).read_text(encoding="utf-8")
        abschnitt = _section(text, "Remote Path Mapping").lower()

        assert "complete_dir" in abschnitt, (
            f"Der Abschnitt der Remote Path Mapping in {datei} nennt nicht den "
            "gemeldeten Pfad (`complete_dir`). Die Zuordnung muss auf den "
            "gemeldeten Pfad zeigen - nicht auf den Pfad, den die *arr app in "
            "ihrem eigenen Container sieht (#1187)."
        )
