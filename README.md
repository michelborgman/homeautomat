# Homey read-only device dashboard

This small Flask app signs in with Homey OAuth and displays device names, classes,
availability, and readiness. It only calls Homey's documented read APIs plus the
required OAuth and Homey-session endpoints. It contains no device-control routes;
Homey Pro remains in control of automations and devices.

## Homey API contract and permissions

The implementation uses Homey's [HTTP specification](https://api.developer.homey.app/http-and-socket.io/http-specification.md)
and [official API client](https://unpkg.com/homey-api@3.21.3/lib/AthomCloudAPI.js):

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
  response is an object keyed by device ID; device fields include `name`,
  `class`, `available`, and `ready`.

The HTTP specification currently names the authorization and token-code
parameters differently; this app uses the names in Homey's API client.

The device-read scope is `homey.device.readonly`. Homey's published HTTP spec
identifies that required scope, but does not document how a developer selects
or grants OAuth scopes for a client. Configure/approve the corresponding
read-only permission in the Homey developer app before using this dashboard;
the app reports a safe permission error if Homey denies the request. No
`scope` query parameter is added because it is not part of the documented
authorization request. The [Homey API v3 device reference](https://athombv.github.io/node-homey-api/HomeyAPIV3Local.ManagerDevices.Device.html)
documents the `available` and `ready` boolean properties shown by the UI.

Only the selected Homey's `localUrlSecure` is used. It must be HTTPS and its
host must be under `.homey.homeylocal.com`; TLS certificate verification stays
enabled. If the secure local address is missing or unreachable, the dashboard
shows an error and does not fall back to `localUrl`, `remoteUrl`, or another
host. With multiple Homeys, the user must select one explicitly.
Refreshing re-reads account and device data; the button shows a loading label
while the page reloads, and upstream requests have an eight-second timeout.

## Clean Raspberry Pi setup

These steps assume a Debian-based Raspberry Pi OS, a `pi` user, Python 3.11 or
newer, and a private home network or VPN. Adjust the username and paths if your
Pi differs. The existing PostgreSQL database is not used or changed.

The resulting layout is:

```text
/home/pi/projects/
└── homeautomat/
    ├── .venv/                 # created on the Pi
    ├── app.py
    ├── pyproject.toml
    ├── static/
    ├── templates/
    └── tests/
/etc/homey-dashboard.env       # private credentials, outside the project
/etc/systemd/system/homey-dashboard.service
/etc/caddy/Caddyfile           # existing Caddy configuration
```

### 1. Copy the application to the Pi

On the Pi, install prerequisites and create the project directory:

```sh
sudo apt update
sudo apt install git python3 python3-venv python3-pip caddy
python3 --version  # must be 3.11 or newer
mkdir -p /home/pi/projects
```

Configure the Pi's SSH access to GitHub, then clone the repository:

```sh
git clone git@github.com:michelborgman/homeautomat.git /home/pi/projects/homeautomat
```

The clone requires the application changes to be committed and pushed to
GitHub first. If `/home/pi/projects/homeautomat` already contains files, do
not overwrite them; use the existing checkout or choose another directory.

On the Pi, create the virtual environment and install the app:

```sh
cd /home/pi/projects/homeautomat
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

### 2. Configure credentials

Create or edit `/etc/homey-dashboard.env` as root. If it already exists,
preserve any values you need; do not overwrite it blindly.

```sh
sudoedit /etc/homey-dashboard.env
sudo chown root:root /etc/homey-dashboard.env
sudo chmod 600 /etc/homey-dashboard.env
```

Add these entries, replacing the placeholders with your own values:

```text
APP_SECRET_KEY=replace-with-a-random-secret
HOMEY_CLIENT_ID=replace-with-your-client-id
HOMEY_CLIENT_SECRET=replace-with-your-client-secret
HOMEY_REDIRECT_URI=https://rpisuperbrain.borgmannen.org/oauth/homey/callback
```

Generate a random `APP_SECRET_KEY` with
`python3 -c 'import secrets; print(secrets.token_hex(32))'` and paste it into
the file. Keep the output private. For values requiring spaces or special
characters, use the quoting rules in `man systemd.exec` under
`EnvironmentFile=`. Never commit or share the credentials or authorization code.

The callback must exactly match the HTTPS URL registered in Homey Developer
Tools. The app requires HTTPS and does not construct the callback from proxy
headers.

### 3. Run the application as a service

Create `/etc/systemd/system/homey-dashboard.service` with `sudoedit`:

```ini
[Unit]
Description=Homey read-only dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/projects/homeautomat
EnvironmentFile=/etc/homey-dashboard.env
Environment=APP_HOST=127.0.0.1
Environment=APP_PORT=8080
ExecStart=/home/pi/projects/homeautomat/.venv/bin/python /home/pi/projects/homeautomat/app.py
Restart=on-failure
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict

[Install]
WantedBy=multi-user.target
```

Enable the service and check its status:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now homey-dashboard.service
sudo systemctl status homey-dashboard.service
```

After changing credentials, restart with
`sudo systemctl restart homey-dashboard.service`. The app uses Flask's
development server; keep it on loopback behind the private proxy, not exposed
directly to the internet.

### 4. Configure HTTPS with Caddy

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

### 5. Verify

Open `https://rpisuperbrain.borgmannen.org`, sign in with Homey and check the
device list. A `502` from Caddy usually means the application is not reachable
on port 8080; check the service status above. A certificate warning means the
client does not trust the local CA or the hostname does not match.

The provider contract has not yet been verified against a live Homey account.
Confirm the read-only permission and that the Pi can resolve and reach Homey's
secure local URL. If Homey denies access, check its client permissions.

Tokens and OAuth state are stored only in process memory. Restarting the app
requires signing in again; run a single app process because multiple workers do
not share sessions. The session cookie is `Secure`, `HttpOnly`, and
`SameSite=Lax`, so plain HTTP cannot complete the registered OAuth flow.

## Local development and tests

From the project directory, create a Python 3.11+ virtual environment and
install the app as in step 1. Supply the four environment variables from step
2 privately, then run `.venv/bin/python app.py`. The default bind address is
`127.0.0.1:8080`; use the registered HTTPS endpoint and secured proxy to test
sign-in.

Run the focused tests with:

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use a local fake HTTP server and do not contact Homey or Athom Cloud.
