# Bridge — AGENTS.md

## Purpose

A local service that presents itself to Radarr/Sonarr/Lidarr/LazyLibrarian as a
**SABnzbd-compatible download client**. It receives fake NZBs from the backend,
decodes the payloads they carry, fetches the real links from the DDLnzb API and
passes them on to My JDownloader. Without JDownloader it puts the links into the
queue.

It speaks **no** Usenet protocol and downloads **no** NZB files.

The service is configured completely via `http://<host>:6789/ui` — the setup
token is in the container log as long as no API key is stored yet.

## Ownership and reference contracts

Detailed ownership, local contracts and work guidance are maintained in [Bridge contracts](../docs/agent-reference/bridge-contracts.md).

Before changing this subtree, search the reference for the affected component, module or workflow and read only the matching section plus necessary context. Do not preload the complete reference for unrelated work.

## Verification

```bash
cd bridge && poetry run ruff check .
poetry run python -m pytest tests/ -v
```

⚠️ `tests/test_smoke.py` is a placeholder (`assert True`). The bridge tests
**run locally** — the CI job `tests` was removed on 12.11.2026, so the `bridge`
arm of the `lint` job now only runs `ruff`. The suite has 30 test files with
234 test cases (as of 14.12.2026). Covered are auth, API
dispatch, cloud links, queue transitions, state restore, the poll intervals of
`_monitor_jdownloader` (with a stubbed JDownloader, not against a real
connection), the payload format (`tests/test_payload.py`: JSON v2, legacy
format, UUID check of the release ID — see „Payload format") and the web UI
(`tests/test_webui.py`: initial setup with setup token, login and session,
saving the configuration, reset, protection of secrets) plus the SABnzbd
compatibility (`tests/test_sabnzbd_compat.py`: `value`/`name=delete`, size as
numbers, status vocabulary).

`tests/test_download_dir_contract.py` pins the two meanings of `DOWNLOAD_DIR`
(#1187): the report of `mode=get_config` carries exactly `config.DOWNLOAD_DIR`
and never a category folder, both meanings keep their places in the source,
and the documentation names the Remote Path Mapping for **all four** *arr
apps — Radarr, Sonarr, Lidarr and LazyLibrarian.

Two files came with the decoupling of the handover and the monitoring
(#1177): `test_handover_und_fortschritt.py` (the queue is served while a
monitoring runs, one monitoring per entry, the progress moves with a
differing package name, a running download does not end as "Download
timeout") and `test_progress_persistenz.py` (a change of the status is
persisted, a pure progress tick is not).

Four files came with #1175, #1176 and #1177 (the dead JDownloader session): `test_jdownloader_session.py`
(a call that fails with `TOKEN_INVALID` is repeated once after a reconnect),
`test_heartbeat_keepalive.py` (the ping runs also without an active download),
`test_package_match.py` (the name of the package in JDownloader may differ
from the title) and `test_webui_downloads.py` (the dashboard shows the queue
and the history with their titles).

Two files came with the security review of 24.10.2026: `test_settings_startup.py`
(the settings file is applied when the process starts — the key is effective
without any UI write, no setup token is generated, the file wins over the
environment) and `test_cors_policy.py` (a foreign origin receives no CORS
header, its preflight is refused, a configured origin is allowed).

`tests/test_deployment_contract.py` pins the deployment against the compose
file of the production stack and the versioned `bridge/.env`. Since 24.10.2026
it also holds the rule that **`environment` wins over `env_file`**: the API key
must not appear in the `environment` section of the bridge service, because an
empty entry there overwrites the key from `bridge/.env` with an empty string
(#716). The bridge then starts without a key and rejects every SABnzbd call.

Four files came with the batch of 30.10.2026:

- `test_default_urls.py` — one implementation, one default: `src/` must not
  exist, no host without a DNS record may appear in a shipped file, the API
  default may appear in exactly one Python file, and the live host must
  resolve (#879).
- `test_addurl_token.py` — the download token of the NZB link: the queue entry
  gets the release ID, an unreadable payload is refused instead of queued, and
  title/password/size are taken from the link endpoint (#789).
- `test_ui_reconnect.py` — the manual reconnect updates the heartbeat state in
  both directions, and a failed reconnect does not count as a failed ping
  (#681).
- `test_jdownloader_reconfigure.py` — `reconfigure()` names the **current**
  reason in every failure branch: missing credentials, a failed login, a
  missing device. A branch that returned `False` without setting `last_error`
  would leave the error of an earlier attempt standing in the status (#681).

Five files came with the two batches of November 2026 (the four bridge
findings of 18.11.2026 and the fix of 15.11.2026):

- `test_api_key_comparison.py` — the API key comparison runs over **bytes**:
  a key with a non-ASCII character is rejected with a 401 instead of
  crashing the request with a 500 (#1050). The observation of the *call* of
  `compare_digest` lives in `test_api_dispatch_auth.py` — a behaviour test
  cannot tell `!=` from `compare_digest`.
- `test_queue_persistence.py` — the queue persistence writes a file at all,
  with the field names of the dataclass (`size_bytes`, `sizeleft_bytes`,
  `added_at`), for **both** item forms — the dataclass and a plain dict
  (#1048). It also holds the two properties that only show up in the
  **restore**: the fields come back (`release_id`, size), and the queue file
  is written at every change — a file that is only written at the shutdown
  brings back jobs that were completed or deleted in the meantime.
- `test_state_location.py` — the state file lies under `DDLNZB_DATA_DIR` and
  the path is absolute; a relative path is resolved against the data
  directory, never against the working directory of the process (#1049).
- `test_history_timestamp.py` — the history timestamp is the real Unix
  timestamp, in every timezone of the container: the same moment yields the
  same value under `TZ=UTC` and `TZ=Europe/Berlin` (#1051). A naive
  timestamp — the form a state file of an older version holds — is read as
  UTC at the client boundary too.
- `test_settings_writable.py` — a data directory that cannot be written:
  `save()` reports it as `SettingsNotWritableError`, `storage_writable()`
  probes the directory with a real write, the setup route answers with a
  readable message instead of a traceback, and the dashboard shows the state
  of the directory (#935).

  ⚠️ **The fixture `in_zeitzone` restores the timezone itself.** The
  teardown of `monkeypatch` runs *after* the teardown of the fixture, so a
  `time.tzset()` in the fixture teardown would re-read the timezone of the
  test and leave the **process** in it — every following test would run in
  Berlin time without saying so.

Not tested is **`app/heartbeat.py::_heartbeat_loop`** — the heartbeat client.
The two tests with "heartbeat" in their name (`test_bridge_auth.py`) only check
that `/heartbeat/reconnect` answers with 401 without a valid key; the loop
itself runs in no test. A green bridge job says nothing about this path.

`tests/conftest.py` provides `state_file` (state file in `tmp_path`, sets
`DDLNZB_STATE_FILE`) and `fresh_import` (reloads `app.config` and
`app.sabnzbd_api` so that `STATE_PATH` is read again). New tests that touch the
state use these fixtures instead of building their own.

⚠️ **Not every test may use `fresh_import()`.** `download_handler._monitor_jdownloader()`
reaches the `download_queue` through a module reference. `fresh_import()` creates
a new dict that the handler does not see — the entry is missing, the loop
returns immediately and the test would be silently green. Such tests populate
`app.sabnzbd_api.download_queue` directly and then verify that `get_packages`
was really called.

⚠️ **Tests that go through the HTTP API must not import `app.sabnzbd_api` at
test time.** `fresh_import()` removes the module from `sys.modules` and imports
it again — but the router in `app.main` holds the **old** module instance. An
`import app.sabnzbd_api` **inside** the test function then yields a different
module: the test fills a queue the router does not see and the responses come
back empty. The import therefore belongs at **module level** of the test file —
then it binds the instance that `app.main` also uses. This affects every test
that goes through `/api` (`tests/test_sabnzbd_compat.py`).

For tests: they only start from the `bridge/` root, because the modules are
imported absolutely as `from app.…`. **Use `python -m pytest` for this, not the
`pytest` script.** The script does not put the current directory on `sys.path`;
if it puts an old installation there (e.g. a `.pth` file from an earlier
`poetry install` into a foreign directory), pytest imports `app.*` from there
instead of the working tree. That silently tests the wrong code and then fails
for reasons that do not exist in the working tree. Counter-check in case of
doubt:

```bash
python -c "import app.sabnzbd_api as m; print(m.__file__)"
```

The path must point into the working tree.

`pyproject.toml` and `poetry.lock` are the only dependency source of the
bridge. A `requirements.txt` existed until 2026-10-19, was read by no build
path and differed from the lockfile; it has been removed. **Do not create a
second declaration** — Dependabot would scan both and produce duplicate PRs, of
which only one changes the installed version.

`prometheus-client` (>=0.24.1,<0.27.0) has been a bridge dependency since
PR #210: `app/metrics.py` exports `ddlnzb_bridge_*`, and the monitoring stack
scrapes the bridge via `GET /metrics`.

## Child DOX Index

| Child | Scope |
| --- | --- |
| [`app/AGENTS.md`](app/AGENTS.md) | Production implementation with SABnzbd API and JDownloader |
