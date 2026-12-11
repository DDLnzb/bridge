"""
DDLnzb Bridge - Download Handler

Handles the download flow: fetch links from cloud, send to JDownloader.
"""

import asyncio
import logging
import re
from urllib.parse import quote, unquote

import httpx

from app.config import config
from app.jdownloader import jdownloader
from app.sabnzbd_api import (
    SAB_STATUS_DOWNLOADING,
    SAB_STATUS_QUEUED,
    complete_download,
    decode_payload,
    download_queue,
    fail_download,
    set_item_size,
    update_progress,
)

logger = logging.getLogger("ddlnzb.bridge")

#: Minimum length of a normalized name for the package match. Below that
#: value a match says nothing - a package called "Movie" would match every
#: release with "Movie" in the title.
_MIN_MATCH_LENGTH = 8

#: The fields under which JDownloader reports the identity of a package.
_PAKET_ID_FELDER = ("uuid", "id", "packageUUID", "packageId")

#: The fields under which a link names the package it belongs to.
_LINK_PAKET_FELDER = ("packageUUID", "packageId", "packageUUIDs")

#: How many monitoring windows an entry may pass through **without ever being
#: confirmed** before it is moved to the history as failed. One window is 30
#: minutes, so four windows are two hours.
#:
#: A download that was seen in JDownloader is never failed this way - it may
#: run for as long as it wants. Only an entry that JDownloader does not know
#: at all (offline links, for example) ends up here. Without this bound such
#: an entry would stay in the queue forever and the *arr would wait for it
#: indefinitely.
MAX_UNBESTAETIGTE_FENSTER = 4


def _normalize_title(name: str) -> str:
    """Reduce a name to its letters and digits, in lower case.

    JDownloader drops the suffix of a release title in parentheses - `(DDL)`
    for example - when it builds the name of a package. The suffix therefore
    disappears here as well, so that the two names can be compared.
    """
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def package_matches(expected: str, actual: str) -> bool:
    """Does the package in JDownloader belong to the expected title?

    The check runs in **both** directions. JDownloader sometimes takes over
    the name of the release and sometimes builds it from the file names of
    the links - and it truncates long names. The name in JDownloader is
    therefore either contained in the expected name or the other way round.
    """
    left = _normalize_title(expected)
    right = _normalize_title(actual)
    if len(left) < _MIN_MATCH_LENGTH or len(right) < _MIN_MATCH_LENGTH:
        return False
    return left in right or right in left


def _uuid_ahnlich(wert) -> str | None:
    """A value that can stand for the identity of a package - or `None`.

    Only UUID-shaped values are accepted. The numeric `id` of a package
    lives in **its own** id space: the id of a linkgrabber package would
    otherwise match an unrelated package of the download list that happens
    to carry the same number.
    """
    if wert is None or isinstance(wert, bool):
        return None
    text = str(wert).strip()
    if len(text) >= 8 and "-" in text:
        return text
    return None


def _paket_kennzeichen(paket: dict) -> set[str]:
    """The identity of a package - the UUID it carries, if it carries one."""
    ids = set()
    if not isinstance(paket, dict):
        return ids
    for feld in _PAKET_ID_FELDER:
        uuid = _uuid_ahnlich(paket.get(feld))
        if uuid:
            ids.add(uuid)
    return ids


def _link_paket_kennzeichen(link: dict) -> set[str]:
    """The identity of the package a link belongs to."""
    ids = set()
    if not isinstance(link, dict):
        return ids
    for feld in _LINK_PAKET_FELDER:
        wert = link.get(feld)
        if isinstance(wert, (list, tuple, set)):
            for eintrag in wert:
                uuid = _uuid_ahnlich(eintrag)
                if uuid:
                    ids.add(uuid)
        else:
            uuid = _uuid_ahnlich(wert)
            if uuid:
                ids.add(uuid)
    return ids


def _ids_aus_add_links(antwort) -> set[str]:
    """The identity of the packages that JDownloader built for our links.

    `add_links()` answers with the packages of the linkgrabber - each of
    them with its UUID. That UUID is the most reliable way to find the
    package again: the **name** of a package is built by JDownloader from
    the file names of the links and therefore often differs from the title
    of the release.
    """
    ids = set()
    if not isinstance(antwort, dict):
        return ids

    pakete = antwort.get("packages")
    if isinstance(pakete, dict):
        pakete = [pakete]
    for paket in pakete or []:
        ids |= _paket_kennzeichen(paket)

    links = antwort.get("links")
    if isinstance(links, dict):
        links = [links]
    for link in links or []:
        ids |= _link_paket_kennzeichen(link)

    return ids


def _paket_suchen(packages, ids: set[str], name: str) -> dict | None:
    """The package of this release in the list of JDownloader.

    Two criteria, in this order:

    1. the **identity** that JDownloader answered with the `add_links()` -
       the most reliable one, it does not depend on any name at all;
    2. the **name** of the package - the fallback of #1177.
    """
    pakete = [paket for paket in (packages or []) if isinstance(paket, dict)]

    if ids:
        for paket in pakete:
            if _paket_kennzeichen(paket) & ids:
                return paket

    for paket in pakete:
        if package_matches(name, paket.get("name", "")):
            return paket

    return None


def _speicherpfad(packages, ids: set[str]) -> str:
    """Where the finished files are - the destination of the package."""
    for paket in packages or []:
        if not isinstance(paket, dict):
            continue
        if _paket_kennzeichen(paket) & ids:
            return paket.get("saveTo") or config.DOWNLOAD_DIR
    return config.DOWNLOAD_DIR


def _url_norm(url: str) -> str:
    """A comparable form of a URL: decoded, in lower case."""
    return unquote(url or "").strip().lower()


def _url_ohne_query(url: str) -> str:
    """The URL without its query - JDownloader may append a parameter."""
    return _url_norm(url).split("?")[0]


def _url_mengen(urls) -> tuple[set[str], set[str]]:
    """The URLs of the bridge in two comparable forms."""
    voll = {_url_norm(url) for url in urls if url}
    ohne = {_url_ohne_query(url) for url in voll}
    return voll, ohne


class DownloadHandler:
    """Handles download processing."""

    def __init__(self):
        self.running = False
        self._task: asyncio.Task | None = None

        #: The monitoring task per `nzo_id` - **one** monitoring per entry.
        #: The handover of the next release must not wait for it.
        self._monitoring: dict[str, asyncio.Task] = {}

        #: What the handover produced per `nzo_id`: the title of the release,
        #: the links that were added and the identity of the package that
        #: JDownloader built for them.
        self._auftraege: dict[str, dict] = {}

    async def start(self):
        """Start the download handler."""
        if self.running:
            logger.debug("Download handler already running")
            return

        self.running = True
        self._task = asyncio.create_task(self._process_loop())
        logger.info("Download handler loop started")

    async def stop(self):
        """Stop the download handler - including every monitoring task."""
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._monitorings_stoppen()
        logger.info("Download handler loop stopped")

    async def _monitorings_stoppen(self):
        """Cancels the monitoring tasks and waits for them.

        A monitoring that outlives the shutdown would keep a connection to
        JDownloader open and would write into a queue that belongs to a
        process that is gone.
        """
        tasks = list(self._monitoring.values())
        self._monitoring.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Monitoring task failed during the shutdown: %s", exc)

    async def _process_loop(self):
        """Main processing loop.

        Two things happen here, and they are **not** the same:

        - the **handover**: the links of a release are fetched and handed over
          to JDownloader. That happens **sequentially** - one release after
          the other.
        - the **monitoring**: the progress of a handed-over release. It runs
          as a background task and therefore does not hold up the handover of
          the next release.

        The status of the entry is set to "Downloading" **before** the
        handover. The handler only takes entries with the status "Queued" -
        an entry that stays "Queued" would be taken up again immediately.
        """
        while self.running:
            try:
                self._auftraege_aufräumen()

                for nzo_id in list(download_queue.keys()):
                    if nzo_id in self._monitoring:
                        # One monitoring per entry - never a second one.
                        continue

                    eintrag = download_queue.get(nzo_id)
                    if eintrag is None:
                        continue

                    if eintrag.status == SAB_STATUS_QUEUED:
                        logger.debug("Starting processing for %s (%s)", nzo_id, eintrag.filename)
                        update_progress(nzo_id, 0, "Starting download...")
                        await self._process_download(nzo_id, eintrag)
                        eintrag = download_queue.get(nzo_id)

                    if (
                        eintrag is not None
                        and eintrag.status == SAB_STATUS_DOWNLOADING
                        and nzo_id in self._auftraege
                    ):
                        # The handover is done - the monitoring runs in the
                        # background. The same happens again when a
                        # monitoring window has ended.
                        self._monitoring_starten(nzo_id)

                await asyncio.sleep(5)
            except Exception as e:
                logger.exception("Download handler error: %s", e)
                await asyncio.sleep(10)

    def _auftraege_aufräumen(self):
        """Drops the orders of the entries that left the queue."""
        for nzo_id in list(self._auftraege.keys()):
            if nzo_id not in download_queue:
                del self._auftraege[nzo_id]

    def _monitoring_starten(self, nzo_id: str) -> None:
        """Starts the background monitoring of a handed-over release."""
        auftrag = self._auftraege.get(nzo_id)
        if not auftrag or nzo_id in self._monitoring:
            return

        task = asyncio.create_task(
            self._monitor_jdownloader(nzo_id, auftrag.get("title", ""), auftrag)
        )
        self._monitoring[nzo_id] = task
        task.add_done_callback(lambda t, nzo_id=nzo_id: self._monitoring_ende(nzo_id, t))

    def _monitoring_ende(self, nzo_id: str, task: asyncio.Task) -> None:
        """Cleans up after a monitoring task."""
        if self._monitoring.get(nzo_id) is task:
            self._monitoring.pop(nzo_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.warning("Monitoring of %s failed: %s", nzo_id, exc)

    async def _process_download(self, nzo_id: str, item):
        """Process a single download.

        The function ends with the **handover** - the links are in
        JDownloader. The monitoring of the download is a background task
        (`_monitoring_starten()`); it must not block the handover of the
        next release.
        """
        try:
            update_progress(nzo_id, 5, "Fetching links...")

            # Parse payload to get release info
            payload_source = item.payload or item.filename
            info = decode_payload(payload_source)
            if not info:
                fail_download(nzo_id, "Invalid payload")
                logger.warning("Invalid payload for %s", nzo_id)
                return

            # The payload carries the release UUID - not the portal URL.
            # The decoder is the only place that knows the format; it also
            # checks the ID as a UUID before it goes into a path.
            item.release_id = info.release_id
            logger.debug(
                "Parsed payload for %s: release=%s mirror=%s",
                nzo_id,
                info.release_id,
                info.mirror,
            )

            update_progress(nzo_id, 10, "Getting download links...")

            # Fetch actual download links from DDLnzb Cloud
            release = await self._fetch_release_data(item.release_id)
            if not release:
                fail_download(nzo_id, "No links available")
                logger.warning("No release data for %s (%s)", nzo_id, info.release_id)
                return

            links = [link["url"] for link in release.get("links", []) if link.get("url")]
            if not links:
                fail_download(nzo_id, "No links available")
                logger.warning("No links available for %s (%s)", nzo_id, info.release_id)
                return

            # Title, password and size: the bridge payload carries them, the
            # download token of the NZB link does not (#789). In that case
            # they stand in the answer of the link endpoint.
            title = info.title or release.get("title") or item.filename
            password = info.password or release.get("password")
            size_bytes = info.size_bytes or int(release.get("size_bytes") or 0)
            if size_bytes > 0:
                set_item_size(item, size_bytes)
            logger.debug(
                "Resolved %s: title=%s size=%s",
                nzo_id,
                title,
                size_bytes,
            )

            update_progress(nzo_id, 20, "Sending to JDownloader...")
            logger.debug("Fetched %s links for %s", len(links), nzo_id)

            # Determine destination folder based on category
            dest_folder = config.CATEGORY_MAPPING.get(item.category, config.DOWNLOAD_DIR)

            # Send to JDownloader
            if jdownloader.device_id:
                antwort = await jdownloader.add_links(
                    links=links,
                    package_name=title,
                    destination_folder=dest_folder,
                    extract_password=password,
                    auto_start=True,
                )

                update_progress(nzo_id, 50, "Downloading via JDownloader...")
                logger.info("Sent package %s to JDownloader", title)

                # What the monitoring needs: the title, the links of the
                # release and the identity of the package that JDownloader
                # built for them.
                self._auftraege[nzo_id] = {
                    "title": title,
                    "links": list(links),
                    "ids": _ids_aus_add_links(antwort),
                }
            else:
                # No JDownloader - just store links for manual usage
                item.links = links
                update_progress(nzo_id, 100, "Links ready")
                logger.info("Stored links for %s; no JDownloader configured", nzo_id)
                # No JDownloader, so there is no storage location - the text
                # belongs into the plain-text field, not into `storage` (#659).
                complete_download(nzo_id, "", f"Links available ({len(links)} URLs)")

        except Exception as e:
            logger.exception("Processing error for %s: %s", nzo_id, e)
            fail_download(nzo_id, str(e))

    async def _fetch_release_data(
        self,
        release_id: str | None,
        max_retries: int = 3,
    ) -> dict | None:
        """Fetch the release data from the DDLnzb Cloud API with retries.

        `release_id` is the release UUID. The backend knows exactly one
        endpoint: `GET /api/v1/links/{release_id}` - there is no `by-source`
        path, the former mirror filter was dead code.

        The answer carries more than the links: `title`, `password` and
        `size_bytes` belong to the release. The bridge needs them when the
        payload is the **download token** of the NZB link - that token
        carries the release ID only (#789).

        `None` means: no data, no links, or the API was unreachable.
        """
        if not release_id:
            logger.error("Payload contains no release ID - cloud fetch skipped")
            return None

        backoff = 1
        # Encode the path segment: the ID comes from a base64 payload and is
        # interpolated into the path without validation.
        endpoint = quote(release_id, safe="")

        headers = {}
        if config.DDLNZB_API_KEY:
            headers["X-API-Key"] = config.DDLNZB_API_KEY

        logger.info(
            "Connecting to DDLnzb API for links: base_url=%s endpoint=%s",
            config.DDLNZB_API_URL,
            endpoint,
        )
        logger.debug(
            "DDLnzb API request details: url=%s api_key_configured=%s",
            f"{config.DDLNZB_API_URL}/api/v1/links/{endpoint}",
            bool(config.DDLNZB_API_KEY),
        )

        for attempt in range(1, max_retries + 1):
            try:
                url = f"{config.DDLNZB_API_URL}/api/v1/links/{endpoint}"
                async with httpx.AsyncClient() as client:
                    response = await client.get(
                        url,
                        headers=headers,
                        timeout=30,
                    )

                if response.status_code == 200:
                    data = response.json()
                    links = [link["url"] for link in data.get("links", []) if link.get("url")]
                    if links:
                        logger.info(
                            "DDLnzb API returned %s links for %s",
                            len(links),
                            release_id,
                        )
                        logger.debug(
                            "Received %s links from cloud (release=%s attempt=%s)",
                            len(links),
                            release_id,
                            attempt,
                        )
                        return data
                    logger.warning(
                        "Cloud returned no links for release %s",
                        release_id,
                    )
                    return None
                elif response.status_code in (404, 410):
                    logger.warning("Release not found for %s", release_id)
                    return None
                else:
                    logger.error(
                        "Cloud error %s for %s: %s",
                        response.status_code,
                        release_id,
                        response.text,
                    )
            except httpx.RequestError as e:
                logger.warning(
                    "Cloud request failed (attempt %s) for %s: %s",
                    attempt,
                    release_id,
                    e,
                )
            except Exception as e:
                logger.exception(
                    "Unexpected cloud error (attempt %s) for %s: %s",
                    attempt,
                    release_id,
                    e,
                )
            await asyncio.sleep(backoff)
            backoff *= 2
        logger.error(
            "DDLnzb API unreachable after %s attempts: %s",
            max_retries,
            config.DDLNZB_API_URL,
        )
        return None

    async def _linkgrabber_state(
        self, package_name: str, ids: set[str] | None = None
    ) -> str | None:
        """State of the package in the linkgrabber of JDownloader.

        `None` means: JDownloader does not know the package at all. A text
        describes the state otherwise - e.g. "0 online, 7 offline".

        The linkgrabber holds the links that JDownloader has collected but
        has **not** moved into the download list. That is the state of a
        download whose links are offline: the download never starts, and
        without this query the only sign of it would be the timeout 30
        minutes later.

        The package is found by its **identity** first and by its name
        second - the name of a package in the linkgrabber is built from the
        file names of the links as well.
        """
        try:
            packages = await jdownloader.get_linkgrabber_packages()
        except Exception as exc:
            logger.warning("JDownloader linkgrabber error: %s", exc)
            return None

        for pkg in packages or []:
            if not isinstance(pkg, dict):
                continue
            if ids and (_paket_kennzeichen(pkg) & ids):
                return f"{pkg.get('onlineCount')} online, {pkg.get('offlineCount')} offline"
            if package_matches(package_name, pkg.get("name", "")):
                return f"{pkg.get('onlineCount')} online, {pkg.get('offlineCount')} offline"
        return None

    async def _link_stand(self, urls_voll: set[str], urls_ohne: set[str]) -> dict | None:
        """The state of **our own** links in the download list of JDownloader.

        JDownloader builds the name of a package from the file names of its
        links - the name therefore often differs from the title of the
        release, and a download that runs is then not found at all. The
        links themselves are unambiguous: the bridge knows the URLs it has
        added, and JDownloader reports them with their byte counts.

        `None` means: JDownloader does not know our links (yet).
        """
        if not urls_voll:
            return None

        try:
            links = await jdownloader.get_links()
        except Exception as exc:
            logger.warning("JDownloader link query error: %s", exc)
            return None

        eigene = []
        for link in links or []:
            if not isinstance(link, dict):
                continue
            url = link.get("url")
            if not url:
                continue
            if _url_norm(url) in urls_voll or _url_ohne_query(url) in urls_ohne:
                eigene.append(link)

        if not eigene:
            return None

        ids = set()
        for link in eigene:
            ids |= _link_paket_kennzeichen(link)

        return {
            "links": eigene,
            "bytes_loaded": sum(int(link.get("bytesLoaded") or 0) for link in eigene),
            "bytes_total": sum(int(link.get("bytesTotal") or 0) for link in eigene),
            "finished": all(bool(link.get("finished")) for link in eigene),
            "ids": ids,
        }

    async def _monitor_jdownloader(
        self,
        nzo_id: str,
        package_name: str,
        auftrag: dict | None = None,
    ):
        """Monitor JDownloader download progress.

        The monitoring runs in the **background** - it must not hold up the
        handover of the next release.

        The window is 30 minutes. When it ends, the process loop starts a
        new one for the same entry as long as the entry is still in the
        queue.

        The package of the release is found by

        1. its **identity** - the UUID that JDownloader answered with the
           `add_links()`;
        2. its **name** - the fallback of #1177;
        3. the **links of the bridge** - the URLs the bridge has added.
           They identify the download even when the name of the package
           differs completely from the title of the release.

        ⚠️ **A window that ends without a confirmed package does not fail the
        entry.** A release that runs in JDownloader must not end as
        "Download timeout" in the history just because the title differs
        from the name of the package. The entry stays in the queue with the
        status "Downloading" and a message that names the state.
        """
        max_duration = 30 * 60  # 30 minutes per window
        active_interval = 5
        idle_interval = 300  # 5 minutes
        deadline = asyncio.get_event_loop().time() + max_duration

        if auftrag is None:
            auftrag = self._auftraege.get(nzo_id) or {}
        urls_voll, urls_ohne = _url_mengen(auftrag.get("links") or [])
        ids = set(auftrag.get("ids") or set())

        # The window counter: how many windows the entry has already been
        # watched in. It is the bound for the fallback below - an entry that
        # was never confirmed at all must not stay in the queue forever.
        auftrag["fenster"] = int(auftrag.get("fenster") or 0) + 1
        fenster = auftrag["fenster"]

        # `matched` is a state of the **monitoring**, not of the single poll
        # call, and therefore lives outside the loop. It says that the
        # download is **visible** - either as a package or through the links
        # of the bridge.
        #
        # Until 2026-10-19 the `except` branch always slept 300 s, even while
        # a download was running. A single unresponsive JDownloader froze the
        # progress display for five minutes and burned the rest of the
        # 30-minute deadline (#477).
        #
        # The state is only reset when JDownloader answered **successfully**
        # and the download was no longer contained in it. A failure during the
        # fetch says nothing about the package state - that is the difference
        # that justifies the 300 s here.
        matched = False

        # `confirmed` says that the download **exists** in JDownloader - the
        # package was seen or the links of the bridge were found. It is not
        # reset: a package that disappears from the list does not prove that
        # the download does not run any more.
        confirmed = False

        # Whether the linkgrabber knows the package - the links are collected
        # but the download did not start.
        gesammelt = False

        while asyncio.get_event_loop().time() < deadline:
            if nzo_id not in download_queue:
                return  # Download was cancelled

            try:
                packages = await jdownloader.get_packages()
                # The query succeeded: the state is now known.
                matched = False
                paket = _paket_suchen(packages, ids, package_name)

                if paket is not None:
                    matched = True
                    confirmed = True
                    # Calculate progress. JDownloader reports bytesTotal = 0
                    # as long as the total size of the package is not known -
                    # progress then stays at 0 instead of dividing by zero
                    # and breaking the monitoring loop.
                    bytes_loaded = paket.get("bytesLoaded") or 0
                    bytes_total = paket.get("bytesTotal") or 0
                    if bytes_total > 0:
                        progress = min(100, max(0, int((bytes_loaded / bytes_total) * 100)))
                    else:
                        progress = 0

                    # Pass the real bytes along: `update_progress` derives
                    # the remaining size (`sizeleft`) from them. Without
                    # them `sizeleft` would stay at the initial value
                    # (#658).
                    update_progress(
                        nzo_id,
                        20 + int(progress * 0.8),
                        "Downloading...",
                        bytes_loaded=bytes_loaded,
                        bytes_total=bytes_total,
                    )

                    # Check if complete
                    if paket.get("finished", False):
                        complete_download(nzo_id, paket.get("saveTo", config.DOWNLOAD_DIR))
                        return

                else:
                    # The package was neither found by its identity nor by
                    # its name: the **links of the bridge** identify the
                    # download.
                    linkstand = await self._link_stand(urls_voll, urls_ohne)

                    if linkstand:
                        confirmed = True
                        # The download is visible - the links are the proof.
                        matched = True
                        # The identity of the package is known now - the next
                        # poll finds it without the link query.
                        ids |= linkstand["ids"]

                        bytes_loaded = linkstand["bytes_loaded"]
                        bytes_total = linkstand["bytes_total"]
                        if bytes_total > 0:
                            progress = min(100, max(0, int((bytes_loaded / bytes_total) * 100)))
                        else:
                            progress = 0

                        update_progress(
                            nzo_id,
                            20 + int(progress * 0.8),
                            "Downloading...",
                            bytes_loaded=bytes_loaded,
                            bytes_total=bytes_total,
                        )

                        if linkstand["finished"]:
                            complete_download(nzo_id, _speicherpfad(packages, linkstand["ids"]))
                            return

                    else:
                        # JDownloader can collect the links without moving them
                        # into the download list - the links are offline then.
                        # The state is written into the message, so that the
                        # reason is visible instead of a bare timeout.
                        state = await self._linkgrabber_state(package_name, ids)
                        if state:
                            gesammelt = True
                            text = f"Collected in JDownloader, not started ({state})"
                            eintrag = download_queue.get(nzo_id)
                            if eintrag is None or getattr(eintrag, "message", "") != text:
                                update_progress(nzo_id, 20, text)

                await asyncio.sleep(active_interval if matched else idle_interval)
            except Exception as e:
                logger.warning("JDownloader monitoring error: %s", e)
                # `matched` deliberately sits outside the `try` - see the
                # explanation at the loop head. A poll error during a running
                # download must not extend the wait to 300 s.
                await asyncio.sleep(active_interval if matched else idle_interval)

        # The window ends. The entry **stays** in the queue: a release that
        # runs in JDownloader must not end as "Download timeout" in the
        # history just because the name of the package differs from the
        # title of the release. The process loop starts a new window for the
        # same entry.
        if not confirmed and not gesammelt:
            eintrag = download_queue.get(nzo_id)
            if eintrag is not None:
                if fenster >= MAX_UNBESTAETIGTE_FENSTER:
                    # Neither the package nor our own links were ever seen in
                    # JDownloader - the download did not start at all (the
                    # links are offline, for example). The entry has been
                    # watched for hours without a single sign of life; it is
                    # moved to the history as failed so that the *arr stops
                    # waiting for it. A download that **was** seen is never
                    # failed here - that is the case this change is about.
                    fail_download(
                        nzo_id,
                        "JDownloader never confirmed the package after "
                        f"{MAX_UNBESTAETIGTE_FENSTER * 30} minutes - "
                        "the download did not start",
                    )
                    return
                text = "Handed over to JDownloader - package not confirmed yet"
                if getattr(eintrag, "message", "") != text:
                    update_progress(nzo_id, getattr(eintrag, "percentage", 0), text)


# Global instance
download_handler = DownloadHandler()
