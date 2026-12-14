# Bridge `app/` — AGENTS.md

Production implementation — the **only** one. The former second tree `src/`
was removed on 30.10.2026 (#879); see the parent doc.

## Purpose

SABnzbd-compatible API surface, queue management, JDownloader integration and the polling of the DDLnzb cloud API.

## Local Contracts

### Prometheus metrics of the bridge

`metrics.py` defines four metrics with the prefix `ddlnzb_bridge_`: HTTP requests
(label `service="bridge"`), request duration, requests in flight and the queue
depth (`state` = `total`/`queued`/`downloading`).

The counters are filled via the HTTP middleware in `main.py`, the queue depth via
the endpoint `GET /metrics` — there the gauges are set fresh before the export,
because otherwise they only show the state of the last scrape. The alert rules in
`monitoring/prometheus/rules/ddlnzb-alerts.yml` use exactly these names.

The `endpoint` label carries the **route template** (`_route_template()`), not
the raw path — otherwise every link title and every scanner hit produces its own
series and the TSDB grows without bounds. Requests without a route match end up
in `unmatched`.

### Global instances instead of dependency injection

Four module globals that are created once at import time: `jdownloader`, `download_handler`, `jd_heartbeat`, `queue_persistence`, plus the queue lists `download_queue` and `download_history` in `sabnzbd_api.py`.

The lifespan in `main.py` initializes them in a fixed order: health check of the API → JDownloader connect → state restore → start of the background tasks. Anyone adding a module that needs one of these instances must respect the order.

### Dispatch via the `mode` parameter

`sabnzbd_api.py` uses **one** endpoint (`GET /api` and `POST /api`) with dispatch via `mode=`. Supported modes: `auth`, `version`, `get_cats`, `get_config`, `queue`, `history`, `addurl`, `addfile`, `ddlnzb_links`, `delete`, `retry`, `fullstatus`.

Add new modes here, do not put them alongside as their own route — otherwise the *arr clients do not understand the endpoint.

### The reported download path and the Remote Path Mapping

`mode=get_config` reports `misc.complete_dir = config.DOWNLOAD_DIR`, and the *arr apps build the download path from it: `<complete_dir>/<category dir>/<nzb name>`. That path is the path **inside the JDownloader container** — the *arr apps resolve it in their own container, where the same host directory usually has a different name.

⚠️ **Every *arr app that uses the bridge needs a Remote Path Mapping for this** — **Radarr**, **Sonarr**, **Lidarr** and **LazyLibrarian**. They share one bridge client and therefore one mapping; a mapping that is only corrected in Sonarr leaves the other three apps with the same broken import. On the Unraid host the JDownloader writes to `/output`, while Sonarr sees the same host directory as `/mnt/downloads`. The mapping is the intended mechanism — host `192.168.178.5`, remote path `/output/`, local path `/mnt/downloads/`. **No extra mount is needed**: the mapping translates the container path of the JDownloader into the container path of the *arr app.

⚠️ **The mapping points at the reported path.** The remote path of the mapping is the `complete_dir` from `mode=get_config` — the JDownloader-side path. It is **not** the path the *arr app sees in its own container (that one is the **local** path of the mapping) and **not** the internal fallback folder of the download handler. A mapping with an outdated remote path never fires: with `remotePath: /downloads/TV/` every completed download stayed in the queue with "No files found are eligible for import in /output/TV/…" while the files were right there — all 46 entries, cleared on 11.12.2026 by correcting the mapping alone (#1187). Whoever changes `DOWNLOAD_DIR` has to change the Remote Path Mapping of every *arr app along with it.

⚠️ **The nesting of the files is not a problem.** Sonarr imports packages whose files sit one level below the package folder, and deeper as well — the 46 queued packages were imported with the mapping fix alone.

⚠️ **`DOWNLOAD_DIR` carries two different meanings.** It is the reported path (`sabnzbd_api.py`, `mode=get_config`) **and** the fallback destination folder for JDownloader (`download_handler.py`: `dest_folder = CATEGORY_MAPPING.get(item.category, config.DOWNLOAD_DIR)` — the fallback for a category that is not in the mapping). A path that is valid in the JDownloader container is not necessarily valid in the *arr container, so the two must not be changed as one.

The reported path must be the path under which JDownloader actually stores the packages — the *arr apps translate it to their own container path with their Remote Path Mapping.

The contract is pinned in `tests/test_download_dir_contract.py`: the report carries exactly `config.DOWNLOAD_DIR` (never a category folder), the two meanings keep their own places in the source, and the documentation names the mapping for all four *arr apps. The user-facing part stands in `../README.md`.

### API key check

There are **two** separate checks, both against `config.DDLNZB_API_KEY`:

| Location | Form | Behavior on mismatch |
| --- | --- | --- |
| `sabnzbd_api.py`, dispatch at the `/api` endpoint | query parameter `apikey` | `{"status": false, "error": "Invalid API key"}` |
| `main.py`, dependency `require_bridge_key` | header `X-API-Key`, query parameter `apikey` **or** `Authorization: Bearer <key>` | `HTTPException(401, "Invalid API key")` |

`require_bridge_key` is attached to `@app.get("/")`, `@app.get("/status")`, `@app.get("/metrics")` and `@app.post("/heartbeat/reconnect")`. **New routes in `main.py` need this dependency explicitly** — FastAPI protects nothing automatically. `/health` is the only deliberately open route: the Docker HEALTHCHECK and the load balancer must be able to reach it without credentials.

The **bearer** path exists for Prometheus: it cannot set a free-form header, only `bearer_token_file`. Without this path a protected `/metrics` could not be queried. It must not be removed as long as the monitoring stack scrapes the bridge via `bridge:6789/metrics`.

Three properties that must not get lost in changes:

- **An empty configuration closes everything.** If `DDLNZB_API_KEY` is empty, no call is valid (`not config.DDLNZB_API_KEY or ...`). Otherwise a bridge without a key could be switched off.
- **`secrets.compare_digest`, not `==`.** Constant-time comparison. As of 2026-10-19 that was only true for `main.py`; the dispatch in `sabnzbd_api.py` compared with `!=` (#478).
- **The comparison runs over bytes.** `secrets.compare_digest` raises a `TypeError` when it compares two `str` arguments and one of them contains a non-ASCII character. The key arrives as an unauthenticated query parameter, so `?apikey=<non-ascii>` produced an HTTP 500 instead of a 401 (#1050).

  ⚠️ **The comparison lives in `app/api_key.py` — `key_matches()` — and nowhere else.** Two copies of the comparison are the trap from #405: they drift apart, and the one that drifts compares the key in a way that can be timed or that crashes. Every call site imports it from that module: the dispatch (`sabnzbd_api.py`), the dependency of the app (`main.py`) and the **web UI** (`webui.py`).

  ⚠️ **The web UI had four own copies of the comparison** — the login, the setup, the session check and the access protection of the writing routes. All of them compared two `str` arguments, so a value with a non-ASCII character raised a `TypeError` and the request ended as an HTTP 500 instead of a 401 (#1087). `webui.py` imports `key_matches()` now; `tests/test_webui_key_comparison.py` pins that the file carries no own copy anymore.

  ⚠️ **Behavior tests do not distinguish this.** Both comparisons deliver the same answer, the difference lies only in the runtime. `tests/test_api_dispatch_auth.py` therefore observes the *call* of `compare_digest` via a dummy — confirmed with a mutation test that the remaining tests stay green on a return to `!=`. Anyone switching the check must maintain the spy, otherwise the protection is ineffective.

`mode=auth` returns `{"auth": "ok"}` — **no** key hash is compared, only equality.

**The key gate stands in front of the mode dispatch, not inside it.** That is what makes the unsigned download token harmless: the token names a release, the key authorizes the call. A mode that accepted a token without a key would turn it into a bearer credential. `tests/test_api_dispatch_auth.py` pins that for `mode=addurl` — the mode the *arr apps use for the NZB link.

### Missing configuration is not an abort

If `DDLNZB_API_KEY` is missing, the lifespan only logs `logger.warning("DDLnzb API key not configured")` and starts anyway. The process therefore starts, but is functionally unusable: `/api` and all routes except `/health` reject every call. Changing this to fail-fast is a deliberate decision, not a bug fix.

Since 23.10.2026 there is a way out: the web UI `/ui` shows the setup form in this state and accepts the API key there (with the setup token from the log). The process therefore still starts, but can be brought **via the UI** into a working state without touching the `.env`.

Since 24.10.2026 the settings file is applied **at startup** as well (see below): a bridge whose key was entered in the UI does not lose that key with the next restart - it comes back from `data/settings.json`, and no setup token is generated.

### The config is changeable at runtime

`BridgeConfig` is a module global that is read in many places **at call time** (`config.DDLNZB_API_KEY` in `sabnzbd_api.py` and `main.py`, `config.DOWNLOAD_DIR` in `download_handler.py`). Therefore a change takes effect immediately, without a restart.

Two prerequisites for this:

1. **`ENV_SOURCES` in `config.py` is the only source of truth** for field name, env name and default. The dataclass fields therefore no longer have their own defaults — `__post_init__` resolves them from the environment. Anyone adding a field must enter it there; otherwise the value never takes effect.
2. **`config.reload()`** reads the environment anew and layers the overrides of the settings file on top. It is the common entry point for the **startup** (the lifespan calls it as its first statement) and for the **web UI** (after a save).

Exceptions that need a restart: `LOG_LEVEL` (only effective in the `logging.basicConfig` in the lifespan) and `STATE_FILE`/`DATA_DIR` (the paths are formed in module constants at module import time, among others `sabnzbd_api.STATE_PATH`).

### The settings file applies at startup, not only after a UI write

Until 24.10.2026 the settings file was read **only** by the write routes of the web UI. After a restart of the container the bridge started with the environment alone: the API key was empty, a setup token went into the log and every call of the *arr apps was answered with 401 — although the file was mounted and the documentation promised the opposite (#715).

The file is applied in two places:

| Place | When | Why |
| --- | --- | --- |
| `BridgeConfig.__post_init__` | at import time | a freshly created config already carries the file |
| `config.reload()` | as the first statement of the lifespan | the **first** decision that depends on the configuration — the health check of the API, the connection to JDownloader and the setup token — sees the file |

`settings.load()` filters the content to `settings.FIELD_TYPES`: a broken file is logged and ignored, it never prevents the start. The precedence stays `settings file > environment > default`.

⚠️ **`CORS_ORIGINS` is environment-only.** The settings file only carries the fields from `FIELD_TYPES` — the CORS allowlist is not among them, so it can only be set via `BRIDGE_CORS_ORIGINS`. That is deliberate: the allowlist decides which browser origins may talk to the bridge at all, and a web form must not be able to widen it.

### The settings file needs a writable directory

The file is written into `DDLNZB_DATA_DIR` (in the image `/app/data`). A
**bind mount** shadows the ownership that the image sets up — the mounted host
directory belongs to whoever owns it on the host, and the container process
(UID 99 / GID 100) then cannot write there.

`settings.save()` therefore reports the failure as **`SettingsNotWritableError`**
(a subclass of `OSError`, so the existing handlers keep working) and names the
path, the missing rights and the way out. `settings.not_writable_hint()` is the
**one** source of that text — the startup warning and the error of the web UI
use the same wording.

`settings.storage_writable()` answers the question with a **real write**: it
creates a probe file and removes it again. `os.access` is no proof — as the
root user it answers "writable" for every directory.

The two write routes react differently:

| Route | Reaction |
| --- | --- |
| `POST /ui/setup` | HTTP 500 with the message on the setup page; the setup token **stays valid** — the form can be sent again after the rights have been corrected |
| `POST /ui/settings` | Redirect with the flash `not-writable` |

⚠️ **The dashboard probes the directory on every page view.** That is the
price of showing the state (`badge` `writable` / `not writable` next to the
settings file) — a configuration that cannot be saved would otherwise be lost
with the next restart of the container, without any notice.

### The web UI (`webui.py`)

| File | Content |
| --- | --- |
| `webui.py` | Router, auth, setup flow, saving, connection tests |
| `webui_templates.py` | Markup, built server-side in Python |
| `static/bridge.css` | Color tokens from `frontend/src/app/globals.css` |
| `static/bridge.js` | Password display, loading states, dirty indicator |

**The auth of the UI is its own path** and not `require_bridge_key`: session cookie (`HttpOnly`, `SameSite=Strict`, `Path=/ui`) with an HMAC derivation of the key, alternatively the key directly in the header. The cookie does **not** contain the key, only `HMAC(key, "ddlnzb-bridge-ui-session-v1")`.

**The comparison of the session cookie, the setup token and the key runs through `key_matches()`** from `app/api_key.py` — the same function as everywhere else, and over bytes. The UI had four own copies of the comparison with two `str` arguments; a value with a non-ASCII character raised a `TypeError` and the request ended as an HTTP 500 instead of a 401 (#1087).

Why its own path: `require_bridge_key` only knows header and query parameter. A browser cannot set a header without JavaScript — the login would have ended up in the address bar via the SABnzbd query parameter variant and the key would be in the history. The cookie avoids that.

**`SameSite=Strict` is the CSRF protection.** There is no CSRF token: a foreign origin cannot send the cookie along, so a cross-site POST arrives without a session and is rejected with 401.

**No new dependency.** The HTML is built in Python (no template engine), the forms are read from the raw body — `python-multipart` stays out, just like `mode=addfile` in the SABnzbd dispatcher does without it. Anyone adding a form here must use `webui._form_values()`, not `await request.form()`.

**New fields need three places:** `settings.FIELD_TYPES` (type), `settings.FORM_FIELDS` (form name → field name) and the form in `webui_templates.py`. The keys in `FIELD_TYPES` are the **field names** from `BridgeConfig`, not the env names — for `LOG_LEVEL` the two differ (`BRIDGE_LOG_LEVEL`), and mixing them would resolve to nothing on reload.

⚠️ **`DDLNZB_API_URL` is deliberately not in `FIELD_TYPES`.** The bridge ships the API URL; it is only overridable via env. A click in the UI must not redirect the bridge to an arbitrary host.

**Secrets are never mirrored back.** A set password appears as a placeholder, not as a value. In the form an empty field means "leave unchanged", not "delete" — only the reset button (`POST /ui/reset`) empties the configuration. Unchecked checkboxes on the other hand are a value (`false`), not an empty field.

**`jdownloader.reconfigure()`** is the only way to take over new credentials: the `myjdapi` client keeps the old values until the restart. The method reconnects and returns `True` only if the configured device was found as well.

### One transition point queue → history

`_move_to_history()` in `sabnzbd_api.py` is the **only** way on which an entry moves from `download_queue` to `download_history`. `complete_download()`, `fail_download()` and `mark_manual_download()` are thin wrappers around it.

⚠️ **`queue_item_from_dict()` and `history_item_from_dict()` are the only deserializers.** They turn a stored record back into an entry — with the timezone of a naive timestamp restored as UTC and the size of an older text form converted. The restore of the queue file in `app/main.py::restore_persisted_queue()` uses `queue_item_from_dict()` as well: a second deserializer would read a different set of fields and lose the release ID and the size.

Two properties are deliberately in it:

- **Persisting.** Before the merge the three call sites did it differently — `fail_download` and `mark_manual_download` lost their entry on every restart. New transition: call `_move_to_history`, do not write into both dicts by hand.
- **Take the links along.** `links=item.links` goes into the `HistoryItem`. Without them `mode=retry` cannot queue the job again.

`mode=retry` rejects entries with `status == "Completed"`: the package no longer exists in the JDownloader extraction folder.

### `status` carries only the SABnzbd vocabulary, the text is in `message`

The `status` of every queue and history slot is a value from `SAB_STATUSES` — the
set from Sonarr's `SabnzbdDownloadStatus`
(`src/NzbDrone.Core/Download/Clients/Sabnzbd/SabnzbdDownloadStatus.cs`).

**Newtonsoft aborts the deserialization of the entire queue or history response
as soon as a slot carries a foreign value** — not just that one entry. The
download client is then completely dead for the *arr app (#659).** Until
23.10.2026 the slot carried free texts like `"Fetching links..."` or
`"Failed: Hoster down"`.

The division of labor follows from that:

- `status` — **only** a value from `SAB_STATUSES`.
- `message` (queue) respectively `fail_message` (history) — the detailed text.
- `_sab_status(text)` translates the free texts of the download handler
  (`_STATUS_TEXT_MAP`). Unknown texts land in `Downloading` and are logged; the
  original text is not lost, it is in `message`.

**"Starting download..." must not become "Queued".** The download handler only
accepts entries with the status `Queued` — a `Queued` at this point would pick
the entry up again immediately.

### The size is kept in bytes, not as text

`QueueItem.size_bytes` / `sizeleft_bytes` and `HistoryItem.size_bytes` are the
**only** source. `size`, `sizeleft`, `mb`, `mbleft` and `bytes` are derived from
them.

Sonarr/Radarr compute `TotalSize = mb * 1024 * 1024` (queue) and read the
history size from `bytes`. Without these fields they show every file as 0 MB
(#658). Two separately maintained values (text **and** bytes) are the reason why
`sizeleft` permanently stayed at the initial value: there was no place where the
remaining size was written.

`set_item_size()` and `_set_sizeleft()` are the only places that change the
size. `_set_sizeleft()` takes the real byte counts from JDownloader
(`bytes_loaded`/`bytes_total`); if they are unknown, the remaining size is
derived from the progress.

### The nzo_id comes in the parameter `value`, deletion happens with `name=delete`

Sonarr/Radarr call the dispatch like this:

| Call | Effect |
| --- | --- |
| `mode=queue&name=delete&value=<nzo_id>` | Remove the entry from the queue |
| `mode=history&name=delete&value=<nzo_id>` | Remove the entry from the history |
| `mode=delete&value=<nzo_id>` | Remove the entry from the queue |
| `mode=retry&value=<nzo_id>` | Queue the failed download again |

`value` is the standard SABnzbd name; `nzo_id` remains supported as the
bridge-native form. **Without `value` the bridge does not know the nzo_id** —
until 23.10.2026 `value` was not declared, a `name=delete` ran into the void
(#657).

Two traps:

- `mode=queue` **without** `name=delete` remains the listing. An empty `name`
  must not empty the queue.
- `mode=delete` only knows the **queue**. A history entry is deleted via
  `mode=history&name=delete`.

### CORS: an explicit allowlist, no reflection of the request origin

`main.py` registers `CORSMiddleware` with `allow_origins=list(config.CORS_ORIGINS)`, `allow_credentials=False` and a restricted method and header list.

Until 24.10.2026 it was `allow_origins=["*"]` **together with** `allow_credentials=True`. That combination is unsafe in Starlette: the origin of the request is **reflected** — no allowlist takes place. The only thing that still protected the web UI was the `SameSite=Strict` attribute of its session cookie (#720).

The bridge needs **no** CORS at all: the *arr apps are not browsers, and the web UI is served from the same origin as the API. The default is therefore an **empty** allowlist — then a foreign origin receives neither `access-control-allow-origin` nor `access-control-allow-credentials`, and its preflight ends with 400.

`BRIDGE_CORS_ORIGINS` (comma separated) is the explicit way to open the list for a deployment that operates the UI from another origin. The field `CORS_ORIGINS` is in `ENV_SOURCES` with the default `()`.

⚠️ **The allowlist is read when the module builds the app.** A change of the environment therefore needs a restart of the process — and a test that changes it has to reload `app.main` afterwards.

### The persistent state lives in the data directory

Two mechanisms write the state of the bridge, and **both** write into
`DDLNZB_DATA_DIR` — the mounted volume:

| Mechanism | File | Content |
| --- | --- | --- |
| `sabnzbd_api._persist_state()` | `<DATA_DIR>/state.json` | queue **and** history, atomic write via `.tmp` + `replace()` |
| `persistence.QueuePersistence` | `<DATA_DIR>/queue.json` | queue only, atomic write via `.tmp` + `replace()` |

⚠️ **The state file is written atomically.** The content goes into a temporary
file (`<DATA_DIR>/state.tmp`), which then replaces the state file in one step
(`os.replace`). A plain `write_text()` truncates the file **before** it writes:
a crash, a full disk or a killed process in that moment left a truncated JSON
file behind — `_load_state()` then found unreadable JSON, logged a warning and
started with an **empty** queue, and the jobs were gone without a trace
(#1089). The queue file and the settings file use the same pattern.

⚠️ **Both are written at the same moment.** `_persist_state()` writes the
state file **and** the queue file, and it runs on every change of the queue
or the history. A queue file that is only written at the shutdown brings
back jobs that were completed or deleted in the meantime — once the
process dies without a clean shutdown (#1048).

⚠️ **A change of the status is a change of the queue.** `update_progress()`
persists when the status or the message of the entry changes — a **pure
progress tick does not**. The monitoring writes the progress every five
seconds; a full state file on every tick would hammer the data directory
without adding anything. An interrupted entry would otherwise come back
with a stale status after a restart.

⚠️ **A relative path is resolved against `DATA_DIR`, never against the
working directory of the process.** The working directory in the container
is `/app` — its writable layer is thrown away with every rollout
(`docker compose up -d --force-recreate`, the way Coolify restarts a
service). The state file was written there and queue and history were
empty again after every restart (#1049). The resolution happens in
`BridgeConfig._resolve_paths()`; `app/settings.py::settings_path()` applies
the same rule for the settings file, without importing `app.config` (that
would be a cycle).

⚠️ **The path is absolute.** A relative `DATA_DIR` is resolved against the
base directory of the bridge — the directory the code lives in. That is
stable, whatever the working directory of the process happens to be.

⚠️ **The field names are the names of the dataclass.** `QueueItem` knows
`size_bytes`, `sizeleft_bytes` and `added_at` — not `size` and
`created_at`. The persistence layer reads a field with the helper `_feld()`,
which handles **both** item forms (the dataclass of the queue and a plain
dict). The old `getattr(item, name, item.get(name, default))` did not: the
default of `getattr` is evaluated **eagerly**, so `item.get(...)` ran even
for a dataclass — which has no `.get()` at all. The call died with an
`AttributeError`, the broad `except Exception` swallowed it, and this
persistence never wrote a single file (#1048).

⚠️ **The restore reads the fields the persistence writes.** Without the
release ID the restored entry is a hollow shell: the download handler needs
it to resolve the links, and the *arr apps read the size from the queue.
The restore builds the item with `queue_item_from_dict()` — the same
deserializer the state file uses.

⚠️ **The restore sets every active entry back to "Queued".**
`sabnzbd_api._load_state()` runs at the **import** of the module and has
therefore already put the persisted entries into `download_queue` before the
lifespan of the app starts. The restore in `app/main.py::restore_persisted_queue()`
must therefore not work with "the jobs that are **not** in the queue yet" —
that condition was always false for every entry of the state file, and an
entry persisted with the status "Downloading" kept that status. The download
handler only takes entries with the status "Queued", so such an entry hung in
the queue forever (#1088). Every entry with an active status ("Queued" or
"Downloading") goes back to "Queued" — the download of a job that the restart
interrupted is retried — and the entry stays **complete**: the release ID,
the byte counts, the links and the payload are kept. The jobs of the queue
file that are not in the queue yet are added as complete items.

### Timestamps are aware UTC

Every timestamp of the bridge is an **aware** UTC datetime
(`datetime.now(timezone.utc)`), never a naive one.

⚠️ **`datetime.utcnow()` returns a naive datetime, and `datetime.timestamp()`
reads a naive datetime as local time.** The difference fell away: with
`TZ=Europe/Berlin` a download that had just finished appeared an hour in
the past (#1051). The *arr apps compute their times from the Unix
timestamp — they do not know the timezone of the container.

The timezone information survives the round trip through the state file:
`_als_utc_lesen()` reads a timestamp without a timezone as **UTC** — a
state file of an older version was written with `datetime.utcnow()`, so it
*is* UTC.

⚠️ **The conversion to the Unix timestamp is hardened at the client
boundary.** `_history_slot()` uses `_als_unix_timestamp()` instead of
`datetime.timestamp()`: the latter reads a naive value as local time, and
this is exactly the value the *arr apps compute their times from.

### Time limits are hardcoded

- Cloud calls: timeout 30s, 3 attempts, exponential backoff
- JDownloader monitoring: 5s polling active / 300s idle, `max_duration = 30*60` (30 minutes) **per window** - the process loop starts the next window for the same entry as long as it is still in the queue
- Heartbeat: `HEARTBEAT_INTERVAL = 60`, `IDLE_HEARTBEAT_INTERVAL = 300` (without an active download), `MAX_RECONNECT_ATTEMPTS = 3`, backoff `[5, 15, 30]`. The ping runs in the idle case as well - the session of JDownloader dies otherwise unnoticed (#1175)

### Error handling in the download loop

`_fetch_release_data()` catches `httpx.RequestError` so that the retry is not broken. Unexpected errors abort the retry. Keep both in mind when changing it — catching too broadly hides errors, catching too narrowly wastes repetitions.

The `release_id` is encoded into the path segment with `quote(..., safe="")`. It comes from a base64 payload and is checked as a UUID **before** it is interpolated into `GET /api/v1/links/{release_id}`. The former `by-source` branch (with the `source_url`/`hoster` parameter) has been removed — this path does not exist in the backend, see `../AGENTS.md`.

### The link endpoint delivers more than links

`_fetch_release_data()` returns the **complete** answer of
`GET /api/v1/links/{release_id}` — not only the list of URLs. The answer
carries `title`, `password` and `size_bytes` as well, and the bridge needs
them when the payload is the **download token** of the NZB link: that token
carries the release ID only (#789).

The precedence is: what the payload carries wins, the answer of the endpoint
fills the gap:

```text
title      = info.title     or release["title"]      or item.filename
password   = info.password  or release["password"]
size_bytes = info.size_bytes or release["size_bytes"]
```

A payload that cannot be decoded is **not** queued — `mode=addurl` and
`mode=addfile` answer with `"Unreadable DDLnzb payload"` and the queue stays
empty. Before that the entry went into the queue without a release ID and the
download ended later with "Invalid payload".

### The download token is read, not verified

`_decode_download_token()` in `sabnzbd_api.py` reads the signed token of the
NZB link (`<base64url(payload)>.<base64url(signature)>`) and returns the
release ID out of it. **The signature is not checked** — the bridge does not
know the secret of the backend and does not need it: it authorizes itself
against the API with its own service key.

⚠️ **The missing signature check is not an authorization bypass.** The
boundary of this hop is the **API key of the bridge**, not the token:

| Fact | Where |
| --- | --- |
| Every mode of the dispatch — `addurl` included — is gated by `secrets.compare_digest(apikey, config.DDLNZB_API_KEY)` | `sabnzbd_api.py` |
| The bridge resolves the release with that **same** key (`X-API-Key`) | `download_handler.py` |
| `GET /api/v1/links/{release_id}` selects the release by UUID **without an ownership check** — the only limit is the daily quota of the key's user | `backend/app/api/links.py` |

A caller who could forge a token therefore **already holds a key that
resolves any release directly**. A signature check in the bridge would grant
no further permission.

The signature is verified where it protects something: the backend checks the
token in `/api/download` (`verify_download_token()`), and only that path hands
out the NZB file. Copying the signing secret into the bridge would put it on a
second host — and this directory is mirrored into a public repository.

⚠️ **The dot is detected before the base64 decode.** `.` is not a base64url
character, and `urlsafe_b64decode` **silently discards** characters outside the
alphabet. A decode first would build a nonsense string out of body and
signature — the release ID would never be found and the download would end
with "Invalid payload".

### The heartbeat state follows the manual reconnect

`POST /ui/reconnect` in `webui.py` updates the heartbeat state via
`jd_heartbeat.mark_connected()` / `jd_heartbeat.mark_failed(detail)` (#681).
Before that the state was only cleaned up in `_ping()`, and `_ping()` runs
**only with active downloads** — without a download a stale error stood in
`/status` forever.

- `mark_connected()` clears the error and the counter of failed pings.
- `mark_failed(message)` takes over the **current** reason — the JDownloader
  error text, "credentials are not configured" or "device not found" — and
  leaves the counter untouched on purpose: it belongs to the ping attempts, and
  a counter pushed over `MAX_RECONNECT_ATTEMPTS` would stop the automatic
  reconnect for good.

`jdownloader.reconfigure()` sets `last_error` itself in every failure branch;
the web UI prefers that text over its generic hint.

### The session of JDownloader dies - and the bridge repairs it (#1175)

The session of a my.jdownloader.org connection is **not** permanent. The
device API answers a call with an invalid session with `TYPE: TOKEN_INVALID`
- the credentials are still correct, only the session has to be renewed.

The bridge stood idle for hours in that case and the **first** download
after the break died with that error: the links never reached JDownloader,
the download was marked as failed, and the *arr app removed the entry from
the history again. The operator saw nothing - neither in JDownloader nor in
the bridge.

Two mechanisms keep the session alive now:

| Place | What it does |
| --- | --- |
| `jdownloader._device_call()` | A call against the device that fails with `TOKEN_INVALID` is repeated **once** after a reconnect. `is_session_error()` tells a dead session (`TOKEN_INVALID`) from a wrong password (`AUTH_FAILED`) - the second one is not repairable and is raised at once. |
| `heartbeat._heartbeat_loop()` | The ping runs **also without an active download** (`IDLE_HEARTBEAT_INTERVAL`, 300 s instead of 60 s). The ping used to be skipped in the idle case - and the dead session was noticed only when a download came in. |

⚠️ **The retry runs against the device of the **new** session.** The call is
therefore handed to the device as a callable and not as a bound method: the
device object of the dead session belongs to that session and would fail
with the same error.

⚠️ **A wrong password is not a dead session.** `AUTH_FAILED` is raised
without a reconnect - a reconnect with wrong credentials only wastes a
login.

`/status` and the web UI show `jdownloader.last_error`. Without it the
status said "connected" while the session was long dead - the connection
was there, the session was not.

### The package of a release is found by identity, by name and by its links (#1177)

JDownloader builds the name of a package from the file names of its links
and takes over the name of the release only sometimes; it also truncates
long names. The title of a release carries a suffix in parentheses - `(DDL)`
for example - that JDownloader drops when it groups the links.

The monitoring therefore looks for the package in **three** steps
(`download_handler._paket_suchen()`, `download_handler._link_stand()`):

| Criterion | Where it comes from | Cost |
| --- | --- | --- |
| **Identity** - the UUID that JDownloader answered with the `add_links()` | `_ids_aus_add_links()` | none - no extra call |
| **Name** - the name of the package | `package_matches()` | none - the package list is polled anyway |
| **Links** - the URLs the bridge has added itself | `_link_stand()` | one `queryLinks` call |

The identity is the most reliable criterion: it does not depend on any name
at all. The links are the fallback that also works when JDownloader builds a
**new** UUID while it moves the package from the linkgrabber into the
download list - the URLs of the release belong to exactly one download.

The name match stays the cheap way in between. `package_matches()`
normalizes both names (letters and digits only, lower case) and compares
them **in both directions**. A one-sided substring check missed the package:
the download ran, but the bridge did not see it and ended the job in a
timeout after 30 minutes.

⚠️ **Only UUID-shaped values count as an identity** (`_uuid_ahnlich()`). The
numeric `id` of a package lives in its **own** id space: the id of a
linkgrabber package would otherwise match an unrelated package of the
download list that carries the same number.

⚠️ **The link query answers with the links of the whole device.** It runs
only while the package was found neither by its identity nor by its name -
and it is the reason why the progress of such a release moves at all.

### The handover and the monitoring are decoupled (#1177)

The process loop of the download handler does **two** different things:

| Step | Where | Blocks the queue |
| --- | --- | --- |
| **Handover** - the links of a release are fetched and given to JDownloader | `_process_download()` | **yes** - the releases go over to JDownloader one after the other |
| **Monitoring** - the progress of a handed-over release | `_monitor_jdownloader()` as a background task | **no** |

Before the change the monitoring was awaited **inside** the handover: as
long as one release was watched (up to 30 minutes), no other release got its
links. The queue stood still, the remaining entries stayed on "Queued" at
0 %.

The rules:

- The status of the entry leaves `Queued` **before** the handover
  ("Starting download..." → `Downloading`). The handler only takes entries
  with the status `Queued` - an entry that stayed `Queued` would be taken up
  again immediately.
- **One monitoring per `nzo_id`** (`DownloadHandler._monitoring`). An entry
  is neither handed over twice nor monitored twice.
- `stop()` cancels the monitoring tasks. A monitoring that outlives the
  shutdown would keep a connection to JDownloader open and would write into
  the queue of a process that is gone.

The monitoring runs in a **window** of 30 minutes. When the window ends,
the process loop starts a new one for the same entry as long as it is still
in the queue (`_auftraege`). A download that runs longer than 30 minutes is
therefore still watched - and still completed.

⚠️ **A window that ends without a confirmed package does not fail the
entry.** A release that runs in JDownloader must not end as "Download
timeout" in the history just because the name of the package differs from
the title of the release. The entry stays in the queue with the status
`Downloading` and a message that names the state ("Handed over to
JDownloader - package not confirmed yet"). The *arr apps see that the
release runs, and they can delete the entry there.

⚠️ **But an entry that was never confirmed at all does end - after a
bound.** `MAX_UNBESTAETIGTE_FENSTER` (4 windows of 30 minutes, two hours)
is the limit for an entry that JDownloader has **never** shown: neither as
a package nor through the links of the bridge. Such an entry is moved to
the history as failed ("JDownloader never confirmed the package after 120
minutes - the download did not start") - the links are offline, the
download will never start, and an entry that stays in the queue forever
makes the *arr wait for it indefinitely.

A download that **was** seen is never failed this way. It may run for as
long as it wants.

### The linkgrabber says why a download did not start (#1177)

JDownloader collects the links first and moves them into the download list
later. If the links are offline, they stay in the linkgrabber - and the
download never starts. `jdownloader.get_linkgrabber_packages()` reads that
state; the monitoring writes it into the message of the queue entry
("Collected in JDownloader, not started (0 online, 7 offline)") instead of
leaving only the timeout 30 minutes later.

The package of the linkgrabber is found by its **identity** first and by its
name second - the name of a package in the linkgrabber is built from the
file names of the links as well.

### The dashboard shows the queue and the history (#1176)

The web UI showed **only counters** until now - the titles of the downloads
were not visible at all, and the *arr client was the only place with the
names. The dashboard has the queue and the history as a list with the title,
the status and the reason of a failure.

The reason of JDownloader on a dead session is a multi-line block (the type
of the error, the URL of the request, the payload of the request).
`webui._short_message()` reduces it to the type of the error - the rest is
noise on a dashboard.

### One decoder, two callers (#729)

`decode_payload()` in `sabnzbd_api.py` is the **only** decoder of the payload
format. `download_handler.py` imports it (`from app.sabnzbd_api import
decode_payload`) and calls it — there is no second copy.

Until 24.10.2026 the decode logic existed twice (`decode_payload` and
`_parse_payload`); the copies could drift apart without a test noticing.
Whoever changes the format changes **one** place.

Three formats are read (the token is described above):

| Format | Condition |
| --- | --- |
| JSON (`{"v":2,…}`) | the current state; `v` must be `PAYLOAD_VERSION` |
| Legacy (`title\|source\|…`) | only with exactly `LEGACY_FIELD_COUNT` fields **and** a UUID in field 1 |
| Download token | `<base64url(payload)>.<base64url(signature)>` with `v == DOWNLOAD_TOKEN_VERSION` |

A payload that is none of them yields `None` — the download aborts instead of
loading a wrong release. **Nothing is guessed.**

The release ID is checked as a UUID in **all** formats (`_is_uuid()`): the
backend knows no other IDs, and the ID travels in the path of
`GET /api/v1/links/{release_id}`.

⚠️ **The title determines nothing any more.** In the legacy format a `|` in
the release title shifted the fields — and thereby determined which release
was loaded and with which password it was unpacked. That was the finding
#729.

### Division in the sleep

`_monitor_jdownloader()` chooses between `active_interval` (5s) and `idle_interval` (300s) via the flag `matched`. That is a **state of the monitoring**, not the result of the single poll call, and therefore lives outside the `while` loop.

The rule behind it: **a poll error says nothing about the package state.** Until 2026-10-19 the `except` branch always slept 300s, even while a download was running — a single unresponsive JDownloader froze the progress display for five minutes and consumed the rest of the 30-minute deadline (#477). Both branches now choose the interval from the same `matched`.

`matched` is only reset when `get_packages()` was **successful** and the package was no longer contained in it. An error during the fetch must not delete the state. Anyone resetting the flag at the start of every iteration builds exactly the old error in another form — the last known view of the package is then lost at the first poll error.

`matched` means that the download is **visible** — either as a package or through the **links of the bridge** (`_link_stand()`). A release whose package carries a different name is polled every 5 s as well; otherwise its progress would move only every 5 minutes.

### Division in the progress

`_monitor_jdownloader()` computes `(bytesLoaded / bytesTotal) * 100`. JDownloader reports `bytesTotal: 0` as long as the total size of the package is not known — the value is therefore **normal**, not just an edge case. Without the `if bytes_total > 0` guard a `ZeroDivisionError` arises, which is swallowed by the broad `except Exception` further down in the loop; the handler then waits until the next poll, so with a running download 5s instead of 300s.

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

## Child DOX Index

No lower bound.
