"""
DDLnzb Bridge - JDownloader Integration

My JDownloader API wrapper using the official myjdapi client.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from myjdapi import Myjdapi

from app.config import config

logger = logging.getLogger("ddlnzb.bridge.jdownloader")

#: Markers of a **dead session** in the answer of the device API.
#:
#: The login of a my.jdownloader.org connection does not live forever: the
#: session token of the connection dies after a while without a request. The
#: device then answers with `TYPE: TOKEN_INVALID` - the credentials are still
#: correct, only the session has to be renewed. myjdapi builds the answer of
#: the device into the text of the exception, so the marker is searched there.
SESSION_INVALID_MARKERS = ("TOKEN_INVALID", "INVALID_SESSION", "SESSION_EXPIRED")


def is_session_error(exc: BaseException) -> bool:
    """Is the error a dead session - and not e.g. a wrong password?

    A wrong password answers `TYPE: AUTH_FAILED`, a dead session
    `TYPE: TOKEN_INVALID`. Only the second one is repairable by a
    reconnect; the first one would just fail again.
    """
    text = str(exc).upper()
    return any(marker in text for marker in SESSION_INVALID_MARKERS)


class MyJDownloaderAPI:
    """Async wrapper around myjdapi."""

    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        device_name: str | None = None,
    ):
        self.email = email or config.MYJD_EMAIL
        self.password = password or config.MYJD_PASSWORD
        self.device_name = device_name or config.MYJD_DEVICE_NAME

        self._client = Myjdapi()
        self._client.set_app_key(config.MYJD_APP_KEY)
        self._device = None

        self.device_id: str | None = None
        self.connected_device: str | None = None
        self.last_error: str | None = None

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _ensure_device(self, force_reconnect: bool = False):
        """The device of the configured name - connected on demand.

        `force_reconnect` renews the session of the connection first. It is
        the way out of a dead session: the credentials are still correct,
        only the session token has expired.
        """
        if force_reconnect:
            if not await self.reconfigure():
                raise RuntimeError(self.last_error or "JDownloader reconnect failed")
            return self._device

        if not self._device:
            device = await self.get_device()
            if not device:
                raise ValueError(f"Device '{self.device_name}' not found")
        return self._device

    async def _device_call(self, call: Callable[[Any], Any]):
        """Run a call against the device - a dead session is repaired once.

        The session of a my.jdownloader.org connection dies after a while
        without a request. A bridge that stood idle for hours therefore
        failed on the **first** download after the break: `add_links` died
        with `TOKEN_INVALID`, the download was marked as failed and never
        reached JDownloader (#1175).

        `call` receives the device and is therefore always executed against
        the **current** one - after a reconnect that is a new object.

        A dead session is not a broken configuration: a reconnect restores
        it, so the call is repeated **once**. A second failure is a real
        error and is raised.
        """
        device = await self._ensure_device()
        try:
            return await self._run(call, device)
        except Exception as exc:
            if not is_session_error(exc):
                raise
            logger.warning(
                "JDownloader session is not valid any more (%s) - reconnecting",
                str(exc).splitlines()[0] if str(exc) else exc,
            )
            device = await self._ensure_device(force_reconnect=True)
            return await self._run(call, device)

    async def connect(self) -> bool:
        """Connect to My JDownloader API."""
        if not self.email or not self.password:
            self.last_error = "Email and password required"
            raise ValueError(self.last_error)

        logger.debug(
            "Connecting to MyJDownloader appkey=%s email_configured=%s device=%s",
            config.MYJD_APP_KEY,
            bool(self.email),
            self.device_name,
        )
        try:
            await self._run(self._client.connect, self.email, self.password)
        except Exception as exc:
            self.last_error = f"MyJD login failed: {exc}"
            logger.error(self.last_error)
            raise RuntimeError(self.last_error) from exc

        self.last_error = None
        return True

    async def get_devices(self) -> dict[str, list[dict[str, Any]]]:
        """Get list of connected devices."""
        await self._run(self._client.update_devices)
        devices = await self._run(self._client.list_devices) or []
        return {"list": devices}

    async def get_device(self, name: str | None = None) -> dict[str, Any] | None:
        """Get device by name and cache it."""
        await self._run(self._client.update_devices)
        device_name = name or self.device_name
        try:
            device = await self._run(self._client.get_device, device_name)
        except Exception:
            return None

        self._device = device
        self.device_id = getattr(device, "device_id", None)
        self.connected_device = getattr(device, "name", None)

        return {
            "name": getattr(device, "name", ""),
            "id": getattr(device, "device_id", ""),
            "type": getattr(device, "device_type", ""),
        }

    async def add_links(
        self,
        links: list[str],
        package_name: str | None = None,
        destination_folder: str | None = None,
        extract_password: str | None = None,
        auto_start: bool = True,
    ) -> dict[str, Any]:
        """Add links to JDownloader."""
        params = {
            "autostart": auto_start,
            "links": "\n".join(links),
            "packageName": package_name,
            "extractPassword": extract_password,
            "destinationFolder": destination_folder,
            "priority": "DEFAULT",
            "downloadPassword": None,
            "overwritePackagizerRules": False,
        }

        return await self._device_call(lambda dev: dev.linkgrabber.add_links([params]))

    async def get_packages(self) -> list[dict[str, Any]]:
        """Get download packages."""
        return await self._device_call(lambda dev: dev.downloads.query_packages())

    async def get_linkgrabber_packages(self) -> list[dict[str, Any]]:
        """Get the packages of the linkgrabber.

        Those are the links that JDownloader has collected but has **not**
        moved into the download list - because the links are offline, for
        example. The download handler uses them to tell "the download did
        not start" apart from "the download runs".
        """
        return await self._device_call(lambda dev: dev.linkgrabber.query_packages())

    async def get_links(self, package_ids: list[int] | None = None) -> list[dict[str, Any]]:
        """Get download links."""
        if package_ids:
            params = [{"packageUUIDs": package_ids}]
            return await self._device_call(lambda dev: dev.downloads.query_links(params))
        return await self._device_call(lambda dev: dev.downloads.query_links())

    async def start_downloads(self) -> bool:
        """Start all downloads."""
        await self._device_call(lambda dev: dev.downloadcontroller.start_downloads())
        return True

    async def stop_downloads(self) -> bool:
        """Stop all downloads."""
        await self._device_call(lambda dev: dev.downloadcontroller.stop_downloads())
        return True

    async def disconnect(self) -> bool:
        """Disconnect from API."""
        try:
            await self._run(self._client.disconnect)
        except Exception:
            pass

        self._device = None
        self.device_id = None
        self.connected_device = None
        return True

    async def reconfigure(self) -> bool:
        """Reconnect with the current configuration values.

        Called after saving the configuration via the web UI: the credentials
        may have changed, and the existing `myjdapi` client keeps the old
        values until a restart.

        Returns `True` if the connection is up **and** the configured device was
        found - the web UI shows both as "connected".

        On failure `last_error` carries the **current** reason - the login
        error of JDownloader or the missing device. The web UI shows it
        instead of a generic hint, so that "wrong password" and "device not
        found" can be told apart (#681).
        """
        await self.disconnect()

        self.email = config.MYJD_EMAIL
        self.password = config.MYJD_PASSWORD
        self.device_name = config.MYJD_DEVICE_NAME
        self._client.set_app_key(config.MYJD_APP_KEY)
        self.last_error = None

        if not self.email or not self.password:
            logger.warning("JDownloader credentials not configured - no connection")
            self.last_error = "JDownloader credentials are not configured"
            return False

        try:
            await self.connect()
            device = await self.get_device()
        except Exception as exc:
            logger.error("JDownloader reconnect failed: %s", exc)
            if not self.last_error:
                self.last_error = str(exc)
            return False

        if not device:
            logger.warning("JDownloader device '%s' not found", config.MYJD_DEVICE_NAME)
            self.last_error = f"device '{config.MYJD_DEVICE_NAME}' not found"
            return False

        logger.info("JDownloader neu verbunden: %s", device.get("name"))
        self.last_error = None
        return True

    async def debug_snapshot(self) -> dict[str, Any]:
        """Return diagnostic information about the current JD connection."""
        snapshot: dict[str, Any] = {
            "email_configured": bool(self.email),
            "device_name": self.device_name,
            "device_id_cached": self.device_id,
            "last_error": self.last_error,
        }
        try:
            devices = await self.get_devices()
        except Exception as exc:  # pragma: no cover - debug helper
            snapshot["device_list_error"] = str(exc)
        else:
            snapshot["available_devices"] = [
                device.get("name") for device in devices.get("list", [])
            ]
        return snapshot


# Global instance
jdownloader = MyJDownloaderAPI()
