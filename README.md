# Household home controller and Homey observer

This project keeps the existing Flask dashboard, Homey browser sign-in,
authenticated analysis API, and PostgreSQL history, and adds a local Homey Pro
Apps SDK v3 observer. The Homey app subscribes to documented device and
capability events and sends ordered observations to the Python receiver over
private HTTPS. The observer does not periodically poll Homey or send
device-control actions; Homey Pro remains in control of automations and devices.
Opening or manually refreshing the existing read-only device dashboard still
performs its on-demand Homey read.

## Homey API contract and permissions

The Homey observer is a separate local-only Node.js app in `homey-app/`.
Homey's official [`homey-api` v3 reference](https://athombv.github.io/node-homey-api/HomeyAPI.html)
documents `HomeyAPI.createAppAPI({ homey: this.homey })` and
`devices.getDevices()`. Its implementation uses the documented SDK methods:

- The manifest declares `homey:manager:api`. This permission is broad and can
  access/control Homey through the API. The reviewed observer code only calls
  read methods, device `update`/`delete` listeners,
  `makeCapabilityInstance()` listeners, and documented manager device and
  capability events; it does not call `setCapabilityValue` or other control
  actions. Review the permission and code before installing.
- `device.create`, `device.update`, and `device.delete` track inventory and
  metadata. `capability.create`, `capability.update`, and
  `capability.delete` trigger a one-off inventory reconciliation;
  `makeCapabilityInstance(capabilityId, listener)` receives capability value
  changes in real time. API socket `connect`, `disconnect`, and `reconnect`
  events drive lifecycle handling.
- A one-off inventory snapshot runs at startup and after reconnection. Event
  listeners are attached before the snapshot; durable sequence ordering and
  event-aware reconciliation protect against an older snapshot overwriting an
  event observed while that snapshot was being read. Snapshots update current
  state but do not manufacture transition history across an unknown interval.
  Failed snapshots are retried with backoff.

The existing Flask Homey sign-in and browser dashboard use the documented
Homey HTTP/API contract as an independent, user-visible workflow:

- Authorization uses `https://api.athom.com/oauth2/authorise` with
  `response_type=code`, `client_id`, `redirect_uri`, and `state`.
- The callback exchanges the one-time authorization code at
  `/oauth2/token` with HTTP Basic client authentication and
  `grant_type=authorization_code` and `code`.
- Expiring access tokens are refreshed at `/oauth2/token` with
  `grant_type=refresh_token`; a rotated refresh token replaces the old one.
- Account discovery uses `GET /user/me`; a Homey session requires a
  delegation token from `POST /delegation/token?audience=homey` and
  `POST /api/manager/users/login`.
- Device listing uses `GET /api/manager/devices/device`. The documented
  response is an object keyed by device ID. Homey's API reference documents
  device `capabilities`, `capabilitiesObj`, and status/metadata properties.
  `capabilitiesObj` entries contain a `value` and optional update metadata; the
  observer stores the actual `value`, not the containing object. If a value is
  absent from that object, the dashboard reads it using the documented
  `GET /api/manager/devices/device/:deviceId/capability/:capabilityId` endpoint;
  the event observer leaves it absent. The observer also records device `name`, `class`, `available`, `ready`,
  `zone`, `virtualClass`, `lastSeenAt`, warning/repair fields, flags, and URI
  when returned. It does not collect device settings, icons, notes, owner
  details, or provider tokens.

The HTTP specification currently names the authorization and token-code
parameters differently; this app uses the names in Homey's API client.

The device-read scope is `homey.device.readonly`. Homey's published HTTP spec
identifies that required scope, but does not document how a developer selects
or grants OAuth scopes for a client. Configure/approve the corresponding
read-only permission in the Homey developer app before using this dashboard;
the app reports a safe permission error if Homey denies the request. No
`scope` query parameter is added because it is not part of the documented
authorization request. The [Homey API v3 device reference](https://athombv.github.io/node-homey-api/HomeyAPIV3Local.ManagerDevices.Device.html)
documents `capabilities`, `capabilitiesObj`, and device properties; the
[ManagerDevices reference](https://athombv.github.io/node-homey-api/HomeyAPIV3Local.ManagerDevices.html)
documents the read-only capability-value endpoint. The published
[DeviceCapability implementation](https://unpkg.com/homey-api@3.21.3/lib/HomeyAPI/HomeyAPIV3/ManagerDevices/DeviceCapability.js)
confirms the `capabilitiesObj[id].value` shape.

Only the selected Homey's `localUrlSecure` is used. It must be HTTPS and its
host must be under `.homey.homeylocal.com`; TLS certificate verification stays
enabled. If the secure local address is missing or unreachable, the dashboard
shows an error and does not fall back to `localUrl`, `remoteUrl`, or another
host. With multiple Homeys, the user must select one explicitly.
The Flask dashboard still refreshes live device data when the signed-in user
opens or manually refreshes the page; upstream requests have an eight-second
timeout. This is not a background collector. Its Homey OAuth account and
selection remain separate from the Homey SDK app's sender secret. Signing out
ends only the browser session. To change the dashboard's connected account,
stop the Python service and remove its private OAuth token file before signing
in again; this does not remove the Homey app or its outbox.

## Household controller dashboard

The home page (`/`, also available at `/controller`) is a touch-first home overview. It includes a
shared, editable card layout stored in PostgreSQL, a read-only Buienradar
weather card, and Volumio status, browsing, and explicit playback buttons. Its
dark, responsive presentation adapts to tablet and smaller screens.
The layout supports Weather, News, Waste collection, Calendar, Energy prices, Homey, Music,
and Insights blocks.
Use **Edit layout** below the blocks to drag handles (or use arrow keys on a
focused handle), switch a block between half and full width, add or remove
blocks, then save. Two half-width blocks that follow each other sit side by
side. A half-width News block placed between two half-width blocks (for example
Weather, News, Waste collection) takes the right column, with the other two
stacked beside it. Screens narrower than 700 px show
one column. A layout saved before these options keeps its stored sizes (small
and medium are now half width) and does not gain the News or Waste collection
block until you add it. It does not add movie suggestions.

The Energy prices block compares the current hour and next 23 hours using ANWB's
public electricity and gas `allInPrijs` feed, in euro cents per kWh and per m³.
Its two axes use separate scales; the four lowest available hours for each
utility are highlighted, including all ties. Unpublished prices (including
ANWB's `null` values) are shown as missing without hiding available hours, and
provider failures are shown explicitly. Times are in Europe/Amsterdam, including
daylight-saving transitions. The server caches successful responses for five
minutes. These are public ANWB prices, not account-specific invoices; contract
conditions and fixed charges can differ. Existing saved layouts can add the
block using **Edit layout**.

The Waste collection block shows the next three ROVA collections and marks
today's and tomorrow's. Set `ROVA_POSTALCODE` (for example `1234AB`),
`ROVA_HOUSE_NUMBER`, and optionally `ROVA_ADDITION` to enable it. The server
sends that address only to ROVA and caches the calendar for one hour.

The News block shows ten front-page headlines from the public de Volkskrant
RSS feed, fetched by the server and cached for five minutes. No Volkskrant
account or password is used or stored; a headline opens on volkskrant.nl, where
your own browser sign-in applies.
Weather and news load independently, refresh every five minutes while the dashboard is visible,
and retry after 30 seconds if an update fails. A failed refresh keeps the last
reading visible and marks it as stale. Their provider requests use a 15-second
connect/read timeout; failures are logged on the server.
The read-only device view remains available at `/observer`; the observer API
and Grafana dashboard are unchanged.

The header shows local time and date alongside CPU temperature, root filesystem
usage, and database availability. Tap the health readings for host load and uptime, disk free space,
PostgreSQL size and estimated observer row count, and the installed controller
version. Measurements are taken on the machine running the controller (not
necessarily the database host); unavailable readings are shown explicitly.
The version is the installed Python package version. Database row counts are
PostgreSQL estimates, not exact counts. Metrics require a signed-in browser
session and refresh every minute while the page is visible.

Apply the updated `schema.sql` before using the shared layout. This adds the
app-owned `home_controller_layout` singleton row; every browser viewing this
service reads and updates the same layout. Layout writes require the signed-in
browser session and its CSRF token. With `DATABASE_URL` unset or the migration
not applied, the page reports that shared layout storage is unavailable rather
than saving a per-browser or per-process substitute.

Weather defaults to Blokzijl (latitude `52.726`, longitude `5.965`) and reads
only the fixed HTTPS Buienradar feed. Set `BUIENRADAR_LATITUDE` and
`BUIENRADAR_LONGITUDE` to choose another location; these are numeric
coordinates, never a caller-provided URL.

To enable Volumio, set `VOLUMIO_BASE_URL` to the server's root URL, for example
`http://192.168.1.25` or a privately resolved LAN hostname. The app rejects
URLs with credentials, paths, query strings, redirects, or public DNS
addresses; HTTP uses the default port only. Requests have a short timeout and
do not use ambient proxy settings. The dashboard can show player state, browse
Volumio navigation, and send the documented play/pause/toggle/stop/previous/
next commands only after a user presses a control. The explicit **Play**
action sends the selected Spotify or Qobuz item to Volumio's `addPlay`
endpoint, which starts playback without clearing the current queue. The server verifies that the item
is still in the selected browse listing before sending it; a timeout may mean
playback started even though the response was lost. Qobuz and Spotify listings depend on
the installed Volumio plugins and their own authorization; the dashboard does
not ask for a second Spotify login. While the dashboard is visible, the player
state refreshes every five seconds and after playback actions, without
resetting the current music-browse location. It also refreshes when the
dashboard becomes visible again. Playback progress appears when Volumio
provides a valid position and duration.

The existing Homey OAuth path remains read-only. To enable Homey controls,
create a **separate** Homey OAuth application with `homey.device.readonly`,
`homey.device.control`, `homey.flow.readonly`, and `homey.flow.start`
permissions. Configure `HOMEY_CONTROL_CLIENT_ID`,
`HOMEY_CONTROL_CLIENT_SECRET`, and `HOMEY_CONTROL_REDIRECT_URI` (an HTTPS URL
ending in `/homey-control/callback`). Control credentials, temporary login
state, and shared favorites are stored in the existing `DATABASE_URL`
PostgreSQL database. The access and refresh tokens are stored unencrypted:
restrict the control tables and database backups to trusted administrators
and the application role. Do not grant Grafana or other readers access.
Configure the exact callback URL in the Homey developer app.
Sign in to the dashboard with the same Homey account, select the Homey, and
use **Connect controls**. Choose shared favorites explicitly before operating
them. Only selected lights and sockets with supported capabilities and selected
manually triggerable Flows can be controlled. Tap a device tile to switch it;
for dimmable lights, swipe the tile sideways and release to set brightness (or
use the arrow keys on the focused brightness slider). Do not log OAuth callback query
strings in a reverse proxy or other access logs. While the dashboard is
visible, favorite device states refresh every 15 seconds, after actions, and
when returning to the dashboard. In-progress brightness changes and unsaved
favorite selections are preserved during automatic state refreshes. A failed first load is retried
on the same schedule. To respond quickly, the application reuses its Homey
session in memory for up to 10 minutes and signs in again if Homey rejects it,
so permissions revoked at Athom can take that long to apply.

For Google Calendar, enable the Google Calendar API and configure a Google
OAuth web application with the exact callback URI ending in
`/oauth/google/callback`. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`,
`GOOGLE_REDIRECT_URI`, and `GOOGLE_CALENDAR_TOKEN_FILE`. The token file must
be an absolute path outside the application source, in an existing
service-owned directory with permissions `0700`. Keep it separate from the
Homey credential stores; it contains sensitive OAuth credentials.

For example, set
`GOOGLE_CALENDAR_TOKEN_FILE=/var/lib/homey-dashboard/google-calendar.json`.
On the Pi, prepare the directory for `homey-dashboard.service` (substitute
your service name if different):

```sh
SERVICE_USER=$(systemctl show -p User --value homey-dashboard.service)
if [ -n "$SERVICE_USER" ] && id -gn "$SERVICE_USER" >/dev/null 2>&1; then
  sudo install -d -o "$SERVICE_USER" -g "$(id -gn "$SERVICE_USER")" \
    -m 0700 /var/lib/homey-dashboard &&
    stat -c '%U:%G %a %n' /var/lib/homey-dashboard
else
  echo "Service user not found; check the service name." >&2
fi
```

This adjusts ownership and permissions if the directory already exists. The
app creates the token file when Google Calendar is connected. Ensure the
service can write to the directory if systemd filesystem restrictions apply.

Configure Google's consent screen and test users as required by your Google
project, then use **Connect Google Calendar (read-only)** and choose the
calendars to share on the dashboard. Selected events are visible to signed-in
dashboard users in a two-week grid starting on the current Monday, with ISO
week numbers and a clearly marked today. Navigate by week or reset with Today;
times use the browser's local time zone. At most 50 events are shown
across the selected calendars; a warning appears if more may be missing.
The events API without query parameters still returns the next seven days.
For a custom window, supply exactly one RFC 3339 `start` and `end` timestamp
with offsets (end exclusive, maximum 43 days); the response includes
`truncated` to flag potentially omitted events. Disconnecting
removes the local credentials; revoke the grant in your Google account if
desired. No occupancy is inferred from calendar events. Do not log callback
query strings in a reverse proxy or other access logs.

## Collected data and analysis API

Observations are event-driven, not sampled. The Homey app durably queues each
supported device/capability event before sending it, batches events in source
sequence order, retries failures with backoff, and removes entries only after
the Python receiver acknowledges its committed transaction. Stable event IDs
and sequences make retries—including a committed request whose response was
lost—idempotent. Current inventory and history updates, event deduplication
metadata, stream sequence, and status are transactional in PostgreSQL.

On startup/reconnect, the app sends a one-off inventory snapshot. A
reconciliation snapshot re-bases current inventory without inventing
transitions during a period when event delivery was unknown; it records a gap
with a timestamp and reason. Capability values absent from the source remain
absent, distinct from explicit JSON `null`. Disappeared devices remain in
current inventory with `present: false`; a later observed reappearance makes
them present again. History defaults to 90 days and is pruned on ingestion and
by database-only maintenance; latest inventory and compact event-ID/sequence
deduplication metadata are retained independently.

This is not a promise that every provider transition reaches Homey: an app
stopped, Homey stopped, or disconnected source cannot report events during
that time. Reconnection snapshots can restore current state and mark a gap,
but cannot reconstruct intermediate transitions. The Homey app settings
outbox is bounded at 512 KiB / 2,048 events; capacity overflow is surfaced as
an error and an explicit gap, never treated as successfully delivered. A
snapshot too large for that capacity leaves an operator-visible terminal
overflow for remediation. Homey app settings survive ordinary process/app
restarts but are not a transactional filesystem or backup and can be lost when
the app is uninstalled, Homey storage is reset, or Homey fails. Keep the
trusted-LAN boundary and Homey storage limitations in mind.

The receiver contract is `POST /api/v1/observer/events`. It requires the
dedicated `HOMEY_INGEST_TOKEN` bearer secret (not the analysis token), accepts
only supported JSON event shapes, caps request bodies at 1 MiB and batches at
100 events, limits requests, and does not enable CORS. It logs neither bearer
tokens nor payloads. A PostgreSQL error returns `503` without acknowledging
the batch; the Homey app retains and retries it. Configure HTTPS with normal
certificate verification; for an internal Caddy CA, paste only the trusted
root certificate in Homey app settings. Never disable TLS verification.

Three read-only endpoints are available:

* `GET /api/v1/status` — event-observer state, last committed batch, source
  sequence and event times, reported reconciliation gaps, sanitized errors,
  database readiness, and retention.
* `GET /api/v1/devices` — paginated current inventory, including capabilities.
  Each item has `homey_id`, `device_id`, `observed_at`, `present`, `attributes`,
  and `capabilities`.
* `GET /api/v1/history` — timestamped changes with `homey_id`, `device_id`,
  `field`, `event_type` (`initial` or `changed`), `old_present`, `old_value`,
  `new_present`, and `new_value`.

Status responses contain `state`, `selected_homey_id`, `last_attempt_at`,
`last_success_at`, `last_error`, `database`, `observer_mode`,
`last_event_received_at`, `source_last_event_at`, `source_sequence`,
`source_gap_count`, `last_gap_at`, and `history_retention_days`. For example:

```json
{
  "state": "ok",
  "selected_homey_id": "selected-homey-id",
  "last_attempt_at": "2026-12-20T20:00:03+00:00",
  "last_success_at": "2026-12-20T20:00:03+00:00",
  "last_error": null,
  "database": "ready",
  "observer_mode": "event-driven",
  "last_event_received_at": "2026-12-20T20:00:03+00:00",
  "source_last_event_at": "2026-12-20T20:00:02+00:00",
  "source_sequence": 42,
  "source_gap_count": 0,
  "last_gap_at": null,
  "history_retention_days": 90
}
```

Example response shapes (values are illustrative):

```json
{
  "items": [{
    "homey_id": "selected-homey-id",
    "device_id": "stable-device-id",
    "observed_at": "2026-12-20T20:00:00+00:00",
    "present": true,
    "attributes": {"id": "stable-device-id", "name": "Lamp", "class": "light"},
    "capabilities": {"onoff": true, "dim": 0.5}
  }],
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

```json
{
  "items": [{
    "id": 123,
    "observed_at": "2026-12-20T20:00:00+00:00",
    "homey_id": "selected-homey-id",
    "device_id": "stable-device-id",
    "field": "capability.onoff",
    "old_present": false,
    "old_value": null,
    "new_present": true,
    "new_value": true,
    "event_type": "initial"
  }],
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

`old_present` and `new_present` distinguish a missing field from a field
whose JSON value is `null`.

All three endpoints authorize either a signed-in dashboard session or a
separately configured service bearer token. A service sends
`Authorization: Bearer <ANALYSIS_API_TOKEN>` over the private HTTPS endpoint;
the token is compared in constant time and is never returned by the API.
There is no unauthenticated API mode. Do not send the bearer token in a URL.
`devices` supports `homey_id`, `limit` (default 100, max 500), and `offset`
(max 100000). `history` additionally supports `device_id`, `field`, `since`,
and `until` (ISO-8601 timestamps with a timezone). Results are ordered
deterministically; empty results return `items: []` and `total: 0`.
Invalid filters return 400, denied access returns 401, and unavailable or
uninitialized PostgreSQL returns 503 for data endpoints. Status remains
available to authorized callers so database and observer failures are
visible. Errors do not include upstream response bodies or credentials.

Capability values and device metadata can reveal household routines. Restrict
PostgreSQL access and backups, keep the bearer token only with trusted local
services, and keep the app behind the private network/VPN boundary. The app
does not infer occupancy and does not send observations to analytics or third-party
services.

## Grafana dashboard

The [Household insights dashboard](grafana/homey-household-insights.json) is a
portable Grafana 11 export. In Grafana, choose **Dashboards → New → Import**,
upload the JSON, and select the PostgreSQL data source for the observer
database. The export retains the dashboard UID: importing it into a Grafana
instance that already has that UID may replace the existing dashboard. Choose
a different UID when importing a separate copy.

Use the `homeautomat_read` PostgreSQL role for the Grafana data source. It needs
`CONNECT` to the database, `USAGE` on the `public` schema, and `SELECT` on
`homey_observer_current`, `homey_observer_history`, `homey_observer_streams`,
and `homey_observer_gaps`. It must not be able to write or read controller
tables. No credentials in the dashboard JSON are needed.

The dashboard defaults to 30 days and uses Europe/Amsterdam for hourly
patterns; its timezone filter can be changed. With one recorded Homey, the
Homey filter displays the configured friendly label in its query. If multiple
Homeys are recorded, it falls back to their IDs to avoid assigning the wrong
name; edit the query to provide labels for those Homeys. Activity counts are observed
capability changes, not energy use. Power peaks are individual observed
readings, not total consumption. Gaps interrupt inferred device states, and
the state timeline shows up to 12 recently observed device/capability pairs;
use the device filter to focus on others. It does not create AI recommendations
or control devices.

## Clean Raspberry Pi setup

These steps assume Debian-based Raspberry Pi OS, Python 3.11 or newer, and a
private home network or VPN. Do not assume a `pi` account exists just because
an example path is `/home/pi`. Choose the actual existing service user and
group, verify them with `id -un`, `id -gn`, and `getent passwd <service-user>`,
then substitute that user's real home directory in every path and systemd
setting. The existing PostgreSQL database is not created, dropped, or replaced.
`schema.sql` creates observer and controller tables/indexes and adds nullable
event-stream columns to the existing observer current table; existing inventory
and history are preserved. Connect only through the explicitly configured
`DATABASE_URL`.

### Migration from the earlier polling observer

Before upgrading an existing deployment, make the normal operator-controlled
backup of the existing database and token/config files. Stop the old Python
service, update the application files without deleting the checkout or
database, and apply the updated `schema.sql` as the existing database/schema
owner. The SQL is idempotent and does not drop or rewrite existing
`homey_observer_*` rows. Start the updated Python service, install the Homey
app, and configure its separate inbound secret. The new event stream builds a
reconciliation snapshot; it does not invent the transitions missed while the
old poller was stopped. Existing history remains available until normal
90-day retention removes entries older than the configured horizon.

The resulting layout is:

```text
/home/<service-user>/projects/
└── homeautomat/
    ├── .venv/                 # created on the Pi
    ├── app.py
    ├── pyproject.toml
    ├── static/
    ├── templates/
    └── tests/
/etc/homey-dashboard.env       # private configuration, outside the project
/var/lib/homey-dashboard/      # private, persistent OAuth tokens
/etc/systemd/system/homey-dashboard.service
/etc/caddy/Caddyfile           # existing Caddy configuration
```

### 1. Copy the application to the Pi

On the Pi, install prerequisites and create the project directory:

```sh
sudo apt update
sudo apt install git python3 python3-venv python3-pip postgresql-client caddy
python3 --version  # must be 3.11 or newer
id -un
id -gn
getent passwd actual-service-user
mkdir -p "$HOME/projects"
```

Run these commands as the selected service account so `$HOME` resolves to the
right home directory. If you administer the Pi from a different account,
substitute the service account's actual home path instead of assuming
`/home/pi`.

Configure the Pi's SSH access to GitHub, then clone the repository:

```sh
git clone git@github.com:michelborgman/homeautomat.git "$HOME/projects/homeautomat"
```

The clone requires the application changes to be committed and pushed to
GitHub first. If `$HOME/projects/homeautomat` already contains files, do not
overwrite them; use the existing checkout or choose another directory.

On the Pi, create the virtual environment and install the app:

```sh
cd "$HOME/projects/homeautomat"
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

### 2. Prepare the observer tables and database role

Use the existing `homeautomat` database and its actual host, port, and
administrative account; this app never creates or deletes a database. Apply
`schema.sql` as the database/schema owner. It is idempotent; it creates
observer-owned tables/indexes and adds the new nullable stream columns:

```sh
cd "$HOME/projects/homeautomat"
psql -h 'your-db-host' -U 'schema-owner' -d homeautomat -f schema.sql
```

Create/use the runtime PostgreSQL role `homeautomat` according to your local
DBA policy. Grant it only `CONNECT` to the existing database, `USAGE` on the schema,
and `SELECT, INSERT, UPDATE, DELETE` on these tables:
`homey_observer_current`, `homey_observer_history`, and
`homey_observer_status`, `homey_observer_streams`, `homey_observer_events`,
and `homey_observer_gaps`. It also needs `USAGE, SELECT` on the
`homey_observer_history_id_seq` and `homey_observer_gaps_id_seq` sequences. It
does not need database creation, table creation, or access to unrelated tables.
For the controller, grant the same role access to `home_controller_layout`,
`home_controller_homey_credentials`, `home_controller_homey_pending`, and
`home_controller_homey_favorites`. The control credentials table contains unencrypted
write-capable OAuth tokens. The migration revokes access from `PUBLIC`; review
existing explicit and inherited grants and default privileges as well. A direct
`REVOKE` cannot remove privileges inherited through another role or `PUBLIC`;
ensure Grafana and other untrusted roles cannot access controller tables.
Protect database backups accordingly. Use your existing PostgreSQL
authentication policy; do not put a password in shell commands or command-line
arguments. For the existing `homeautomat` database and roles:

```sql
GRANT CONNECT ON DATABASE homeautomat TO homeautomat;
GRANT USAGE ON SCHEMA public TO homeautomat;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    homey_observer_current, homey_observer_history, homey_observer_status,
    homey_observer_streams, homey_observer_events, homey_observer_gaps,
    home_controller_layout, home_controller_homey_credentials,
    home_controller_homey_pending, home_controller_homey_favorites
    TO homeautomat;
GRANT USAGE, SELECT ON SEQUENCE
    homey_observer_history_id_seq, homey_observer_gaps_id_seq
    TO homeautomat;

GRANT CONNECT ON DATABASE homeautomat TO homeautomat_read;
GRANT USAGE ON SCHEMA public TO homeautomat_read;
REVOKE ALL ON TABLE
    homey_observer_current, homey_observer_history, homey_observer_status,
    homey_observer_streams, homey_observer_events, homey_observer_gaps,
    home_controller_layout, home_controller_homey_credentials,
    home_controller_homey_pending, home_controller_homey_favorites
    FROM homeautomat_read;
GRANT SELECT ON TABLE
    homey_observer_current, homey_observer_history, homey_observer_streams,
    homey_observer_gaps TO homeautomat_read;
```

### 3. Configure credentials and private state

Create a service-owned token directory and a private runtime configuration file:

```sh
sudo install -d -o actual-service-user -g actual-service-group -m 700 /var/lib/homey-dashboard
sudo touch /etc/homey-dashboard.env
sudo chown root:root /etc/homey-dashboard.env
sudo chmod 600 /etc/homey-dashboard.env
sudoedit /etc/homey-dashboard.env
```

Replace `actual-service-user` and `actual-service-group` above with the
existing account and group selected for this service.

Add these entries to `/etc/homey-dashboard.env`, replacing the placeholders
with your own values. For password authentication, PostgreSQL's client library
reads `PGPASSWORD`; omit it if the database uses another authentication method.
Keep the password out of the URL and shell command history:

```text
APP_SECRET_KEY=replace-with-a-random-secret
HOMEY_CLIENT_ID=replace-with-your-client-id
HOMEY_CLIENT_SECRET=replace-with-your-client-secret
HOMEY_REDIRECT_URI=https://rpisuperbrain.borgmannen.org/oauth/homey/callback
HOMEY_TOKEN_FILE=/var/lib/homey-dashboard/homey-tokens.json
DATABASE_URL=postgresql://homeautomat@<database-host>:5432/homeautomat
PGPASSWORD=replace-with-your-database-password
ANALYSIS_API_TOKEN=replace-with-a-random-private-bearer-token
HOMEY_INGEST_TOKEN=replace-with-a-different-random-private-bearer-token
HISTORY_RETENTION_DAYS=90
```

Generate a random `APP_SECRET_KEY` with
`python3 -c 'import secrets; print(secrets.token_hex(32))'` and paste it into
the file. Keep the output private. For values requiring spaces or special
characters, use the quoting rules in `man systemd.exec` under
`EnvironmentFile=`. Never commit or share the credentials or authorization code.
Environment variables can be visible to privileged processes and inherited by
child processes, even when the environment file itself is root-only.

Generate `ANALYSIS_API_TOKEN` using the same private-output procedure and
configure it in the root-owned environment file. Generate a second,
independent `HOMEY_INGEST_TOKEN` for the Homey SDK sender; never reuse or
expose the analysis API token to the Homey app or browser. Both bearer tokens
must be at least 32 characters and are sent only in Authorization headers. A
local service client must keep its analysis token private. OAuth
access/refresh tokens are instead stored atomically in
`/var/lib/homey-dashboard/homey-tokens.json` with owner-only permissions. They
survive process restarts; refresh-token rotation is persisted before continued
use. Back up or remove this token file only through the service owner's
controlled maintenance procedure.

The callback must exactly match the HTTPS URL registered in Homey Developer
Tools. The app requires HTTPS and does not construct the callback from proxy
headers.

### 4. Run the application as a service

Create `/etc/systemd/system/homey-dashboard.service` with `sudoedit`:
replace every `actual-service-user` placeholder with the selected account's
actual name and home directory before enabling the unit.

```ini
[Unit]
Description=Homey read-only dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=actual-service-user
Group=actual-service-group
WorkingDirectory=/home/actual-service-user/projects/homeautomat
EnvironmentFile=/etc/homey-dashboard.env
Environment=APP_HOST=127.0.0.1
Environment=APP_PORT=8080
ExecStart=/home/actual-service-user/projects/homeautomat/.venv/bin/python /home/actual-service-user/projects/homeautomat/app.py
Restart=on-failure
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/homey-dashboard

[Install]
WantedBy=multi-user.target
```

For an existing service configured with `PGPASSFILE`, remove its
`Environment=PGPASSFILE=...` line after adding `PGPASSWORD` to the environment
file. Keep the existing password file until the updated service has been
verified; do not delete it automatically.

Enable the service and check its status:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now homey-dashboard.service
sudo systemctl status homey-dashboard.service
```

For a service that is already running, restart it after updating the unit or
environment file so it picks up the new credentials:

```sh
sudo systemctl daemon-reload
sudo systemctl restart homey-dashboard.service
sudo systemctl status homey-dashboard.service
```

After changing credentials, restart with
`sudo systemctl restart homey-dashboard.service`. The app uses Flask's
development server; keep it on loopback behind the private proxy, not exposed
directly to the internet.

### 5. Configure HTTPS with Caddy

Keep the existing `/etc/caddy/Caddyfile` content. If the following site block
is not already present, append it:

```caddyfile
rpisuperbrain.borgmannen.org {
    tls internal
    reverse_proxy 127.0.0.1:8080
}
```

Validate and reload:

```sh
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

Devices opening the dashboard must resolve `rpisuperbrain.borgmannen.org` to
the Pi and trust Caddy's local root certificate. For the standard Caddy Linux
service the certificate is typically
`/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`, after Caddy
has started with this configuration. Verify the location if your installation
differs. Transfer the **certificate only**, over a trusted channel, and install
it as a trusted root on each client; never copy or share the CA private key.
Trusting this root allows it to authenticate other sites too, so install it
only on devices you control.

The browser must be able to reach the HTTPS callback, but the Pi does not need
to be publicly exposed for the redirect. Restrict access to a private network
or VPN, or use strong proxy authentication plus network restrictions; TLS
alone is not an access boundary. Ensure the intended browser can reach the
callback through that boundary. Do not enable arbitrary `X-Forwarded-*` header
trust. Configure any proxy access logs to omit query strings so authorization
codes and state are not logged.

### 6. Install the local Homey Pro observer

The observer requires Homey firmware 12.9.0 or newer, which runs apps on
Node.js 22; its pinned `homey-api` dependency requires Node.js 22 or newer.
On a development computer with Node.js 24+ and the Homey CLI, use the app
directory from this checkout. Install dependencies and validate the local app,
then select the intended Homey Pro and run `homey app install`:

```sh
cd homey-app
npm install
homey app validate --level debug
homey app install
```

The local build uses Homey's `debug` validation level, which does not require
app-store images. The included small (250 x 175) and large (500 x 350) images
meet the App Store's size requirements; publication also requires additional
store metadata and review.

`homey app install` installs the development app on the selected Homey Pro;
it does not publish to the App Store. This command has **not** been run as
part of this change. In the app's settings, enter
`https://rpisuperbrain.borgmannen.org/api/v1/observer/events`, the dedicated
`HOMEY_INGEST_TOKEN`, and (if needed) the Caddy internal root **certificate**
only. Keep TLS verification enabled. Do not copy the Caddy private key, put
the secret in the URL, or send observations to an endpoint outside the trusted
LAN/VPN. The app asks for broad API permission; its code is read-only.

### 7. Verify

Open `https://rpisuperbrain.borgmannen.org`, sign in with Homey and check the
device list and observer status. The Homey app settings show its sender-side
queue, last acknowledgement, errors, and overflow. If the account has several
Homeys, choose one explicitly for the existing browser sign-in. Check that
`/api/v1/status` reports committed event time and source sequence. A `502`
from Caddy usually means the application is not reachable
on port 8080; check the service status above. A certificate warning means the
client does not trust the local CA or the hostname does not match.

The SDK event methods and event names are checked against Homey's official
Apps SDK/API references, and automated tests use fake SDK emitters and local
HTTP/TLS servers. No real Homey, Pi, or existing database was contacted. Verify
the app's broad permission, local network reachability, internal CA trust, and
receiver secret on the actual Homey before relying on it; an app stopped or
disconnected cannot capture events from that period.

Browser OAuth state remains process-local, short-lived, and one-use; run one
Python app process because the browser session/auth registry is
process-local. The cookie is `Secure`, `HttpOnly`, and `SameSite=Lax`, so plain
HTTP cannot complete the registered OAuth flow. After a Python process restart
the dashboard may require browser sign-in again; the Homey SDK outbox and its
source identity live separately in Homey app settings.

## Local development and tests

From the project directory, create a Python 3.11+ virtual environment and
install the app as in step 1. Supply the private configuration from step 3,
including the token path, database URL, and bearer token, then run
`.venv/bin/python app.py`. The default bind address is
`127.0.0.1:8080`; use the registered HTTPS endpoint and secured proxy to test
sign-in.

Run the focused tests with:

```sh
.venv/bin/python -m unittest discover -s tests -v
node --test tests/test_controller_ui.js tests/test_homey_control_ui.js
cd homey-app && npm test
```

Python tests use a local fake Homey HTTP server; Node tests use fake browser
responses, SDK emitters and local HTTP/TLS receivers. They do not contact Homey
or Athom Cloud.
The PostgreSQL change-history, retention, recovery, and API-payload tests need a
disposable isolated PostgreSQL database with `schema.sql` applied. Set
`HOMEY_TEST_DATABASE_URL` (using private libpq credentials as needed) only for
that test database; never point it at the production or existing live database.
