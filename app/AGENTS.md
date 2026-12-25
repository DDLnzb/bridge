# Bridge `app/` — AGENTS.md

Production implementation — the **only** one. The former second tree `src/`
was removed on 30.10.2026 (#879); see the parent doc.

## Purpose

SABnzbd-compatible API surface, queue management, JDownloader integration and the polling of the DDLnzb cloud API.

## Ownership and reference contracts

Detailed ownership, local contracts and work guidance are maintained in [Bridge application contracts](../../docs/agent-reference/bridge-app-contracts.md).

Before changing this subtree, search the reference for the affected component, module, route or workflow and read only the matching section plus necessary context. Do not preload the complete reference for unrelated work.

## Verification

```bash
cd bridge && poetry run ruff check app/
poetry run python -m pytest tests/ -q
```

⚠️ **`python -m pytest`, not the `pytest` script** — see the sys.path trap in the parent doc. Counter-check:

```bash
python -c "import app.sabnzbd_api as m; print(m.__file__)"
```

For a real connection diagnostic: `jd_test.py` (manual JDownloader connect smoke, calls `asyncio.run()` at import — not pytest-capable).

Covered by `tests/`:

| File | Area |
| --- | --- |
| `test_bridge_auth.py` | `require_bridge_key`: all routes except `/health` |
| `test_api_dispatch_auth.py` | Key check at the `/api` dispatch, including the `compare_digest` call and the gate in front of `mode=addurl` |
| `test_queue_transitions.py` | `_move_to_history`, persistence across a restart, `mode=retry` |
| `test_cloud_links.py` | URL construction from `release_id`, progress calculation |
| `test_state_restore.py` | State restore across module import, roundtrip |
| `test_monitor_intervals.py` | Sleep choice in `_monitor_jdownloader` (5s/300s, error branch, disappearing package) |
| `test_webui.py` | UI: setup token, login, session, saving, reset, secrets |
| `test_settings_startup.py` | The settings file is applied at startup: key effective without a UI write, no setup token, precedence against the environment, broken file |
| `test_cors_policy.py` | CORS policy: a foreign origin gets no header, a preflight is refused, a configured origin is allowed |
| `test_default_urls.py` | One implementation, one default: no `src/`, no host without DNS in a shipped file, the API default in exactly one Python file, the live host resolves |
| `test_addurl_token.py` | The download token of the NZB link: release ID in the queue entry, unreadable payload refused, title/password/size from the link endpoint |
| `test_ui_reconnect.py` | The manual reconnect updates the heartbeat state in both directions; a failed reconnect does not count as a failed ping |
| `test_settings_writable.py` | A data directory that cannot be written: `save()` reports it as `SettingsNotWritableError`, `storage_writable()` probes it, the setup route answers with a readable message instead of a traceback, the dashboard shows the state |
| `test_jdownloader_reconfigure.py` | `reconfigure()` names the current reason in every failure branch: missing credentials, failed login, missing device |
| `test_api_key_comparison.py` | The key comparison runs over **bytes** — a key with a non-ASCII character is rejected with a 401 instead of crashing the request with a 500 (#1050) |
| `test_webui_key_comparison.py` | The web UI has no own copy of the comparison: login, setup, session cookie and the writing routes reject a non-ASCII value with a 401 instead of a 500 (#1087) |
| `test_queue_restore.py` | The restore sets every entry with an active status back to "Queued" — the download handler takes the interrupted job up again; the entry stays complete (#1088) |
| `test_state_atomic_write.py` | The state file is written via `.tmp` + `replace()`: a failed write leaves the previous state intact, no temporary file stays behind (#1089) |
| `test_jdownloader_session.py` | A dead session (`TOKEN_INVALID`) is repaired: the call is repeated once after a reconnect and runs against the **new** device; a wrong password (`AUTH_FAILED`) is not repeated (#1175) |
| `test_heartbeat_keepalive.py` | The ping runs also without an active download - with the longer idle interval (#1175) |
| `test_package_match.py` | The name of the package in JDownloader may differ from the title: the match runs in both directions and ignores a name that says nothing (#1177) |
| `test_handover_und_fortschritt.py` | The handover is not blocked by a running monitoring; one monitoring per entry; the progress moves with a differing package name; a running download does not end as "Download timeout"; `stop()` cancels the monitorings (#1177) |
| `test_progress_persistenz.py` | A change of the status is persisted, a pure progress tick is not (#1177) |
| `test_webui_downloads.py` | The dashboard shows the queue and the history with their titles; the reason of a failure is reduced to the type of the error (#1176) |
| `test_queue_persistence.py` | The queue persistence writes a file with the field names of the dataclass, for both item forms; the restore gets the fields back; the file is written at every change (#1048) |
| `test_state_location.py` | The state file lies under `DDLNZB_DATA_DIR` and the path is absolute (#1049) |
| `test_history_timestamp.py` | The history timestamp is the real Unix timestamp in every timezone of the container; a naive value is read as UTC (#1051) |
| `test_smoke.py` | Placeholder (`assert True`) |

`test_monitor_intervals.py` fills `app.sabnzbd_api.download_queue` **directly** and replaces neither `asyncio.sleep` nor the time source of the handler permanently — see the `fresh_import()` warning in the parent doc. The 30-minute deadline is set via a context manager that replaces `asyncio.get_event_loop()` only during the handler call: a dummy on `loop.time` alone is not enough, because the event loop calls `self.time()` itself and the count would be off by one iteration.

`test_handover_und_fortschritt.py` resolves `app.sabnzbd_api` and `app.download_handler` **per test** (a fixture, not a module-level import): `fresh_import()` removes the modules from `sys.modules` and imports them again — a module bound at import time would then be the old one, with the state path of the working tree. The handler is replaced by a proxy for the `asyncio` module in the same way: its `sleep()` waits at most 50 ms and its `get_event_loop()` carries the decoy clock, so that neither the process loop nor a monitoring window needs minutes of real time.

Still **without** tests: the JDownloader connection against the real
service. The heartbeat loop itself has a test since #1175 — the loop is
staged with a replaced `asyncio.sleep`, the ping is a stub.

## Remote Path Mapping

`mode=get_config` reports `misc.complete_dir` — the path **inside** the
JDownloader container (on the Unraid host `/output`). It is not the path an
*arr app sees in its own container.

The *arr apps build the download path from it (`<complete_dir>/<category
dir>/<nzb name>`) and resolve that path in their own container, where the same
host directory usually has a different name (`/mnt/downloads`). Every *arr app
that imports from the bridge therefore needs a **Remote Path Mapping**:

| Setting | Value |
| --- | --- |
| Host | the host the bridge runs on (e.g. `192.168.178.5`) |
| Remote Path | `/output/` — the path the bridge reports as `complete_dir` |
| Local Path | `/mnt/downloads/` — the path the same directory has in the *arr container |

⚠️ **The mapping points at the reported path.** The remote path is the
`complete_dir` from `mode=get_config` — the JDownloader-side path. The path
the *arr app sees in its own container is the **local** path of the mapping.
A mapping with an outdated remote path never fires: the finished download stays
in the queue with "No files found are eligible for import in …" while the files
are right there (#1187).

⚠️ **This applies to every *arr app that uses the bridge** — **Radarr**,
**Sonarr**, **Lidarr** and **LazyLibrarian**. They share one bridge client and
therefore one mapping. A mapping that is only corrected in Sonarr leaves the
other three in `importPending`.

The README carries the same section for the users; this one is the contract for
the code in this directory.

## Child DOX Index

No lower bound.
