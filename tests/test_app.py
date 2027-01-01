import base64
import json
import os
import secrets
import stat
import threading
import time
import uuid
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from app import CALLBACK_PATH, create_app
from intelligence import (
    IngestConflictError,
    ObservationError,
    PostgresRepository,
    TokenStoreError,
)


RUNTIME_DIRECTORY = Path(__file__).parent / ".runtime"
INGEST_TOKEN = "test-homey-ingest-token-secret-value-0123456789"
ANALYSIS_TOKEN = "test-analysis-token-secret-value-0123456789"


def observer_event(homey_id, sequence, event_type, data, *, event_id=None, when=None):
    return {
        "event_id": event_id or str(uuid.uuid4()),
        "source_id": homey_id,
        "sequence": sequence,
        "homey_id": homey_id,
        "occurred_at": (when or datetime.now(timezone.utc)).isoformat(),
        "type": event_type,
        "data": data,
    }


def observer_device(device_id="api-device", *, name="Analysis lamp", onoff=True):
    return {
        "id": device_id,
        "attributes": {
            "id": device_id,
            "name": name,
            "class": "light",
            "available": True,
            "capabilityIds": ["onoff"],
        },
        "capabilities": {"onoff": onoff},
    }


class FakeHomeyServer:
    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.homeys = [
            {
                "_id": "homey-1",
                "name": "Kitchen <Homey>",
                "platform": "local",
                "localUrlSecure": None,
                "remoteUrl": "https://remote.example.invalid",
            }
        ]
        self.user_id = "user-1"
        self.devices = {
            "device-1": {
                "id": "device-1",
                "name": "<script>alert(1)</script>",
                "class": "light",
                "available": True,
                "ready": False,
                "zone": "living room",
                "capabilities": ["onoff", "dim"],
                "capabilitiesObj": {
                    "onoff": {"value": True, "lastUpdated": "2026-12-20T20:00:00Z"},
                    "dim": {"value": 0.5, "lastUpdated": "2026-12-20T20:00:00Z"},
                },
            }
        }
        self.capability_values = {"device-1": {"onoff": True, "dim": 0.5}}
        self.status_overrides = {}
        self.token_responses = []
        self.default_expires_in = "3600"
        self.refresh_number = 0
        self.user_me_unauthorized_remaining = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *args):
                return

            def _respond(self, status, value):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode()
                with owner.lock:
                    owner.requests.append(
                        {
                            "method": "POST",
                            "path": urlsplit(self.path).path,
                            "query": urlsplit(self.path).query,
                            "body": body,
                            "authorization": self.headers.get("Authorization"),
                        }
                    )
                path = urlsplit(self.path).path
                if path == "/oauth2/token":
                    failure_status = owner.status_overrides.get(path)
                    if failure_status:
                        self._respond(failure_status, {"error": "private provider detail"})
                        return
                    fields = parse_qs(body)
                    if fields.get("grant_type") == ["authorization_code"]:
                        if set(fields) != {"grant_type", "code"} or not fields["code"][0]:
                            self._respond(400, {"error": "invalid_request"})
                            return
                        if owner.token_responses:
                            self._respond(200, owner.token_responses.pop(0))
                        else:
                            self._respond(
                                200,
                                {
                                    "token_type": "bearer",
                                    "access_token": "access-initial",
                                    "refresh_token": "refresh-initial",
                                    "expires_in": owner.default_expires_in,
                                },
                            )
                    elif fields.get("grant_type") == ["refresh_token"]:
                        owner.refresh_number += 1
                        self._respond(
                            200,
                            {
                                "token_type": "bearer",
                                "access_token": f"access-refreshed-{owner.refresh_number}",
                                "refresh_token": f"refresh-rotated-{owner.refresh_number}",
                                "expires_in": "3600",
                            },
                        )
                    else:
                        self._respond(400, {"error": "invalid_grant"})
                elif path == "/api/manager/users/login":
                    self._respond(200, "homey-session")
                else:
                    self._respond(404, {"error": "not found"})

            def do_GET(self):
                parsed = urlsplit(self.path)
                with owner.lock:
                    owner.requests.append(
                        {
                            "method": "GET",
                            "path": parsed.path,
                            "query": parsed.query,
                            "body": "",
                            "authorization": self.headers.get("Authorization"),
                        }
                    )
                if parsed.path == "/user/me":
                    if owner.user_me_unauthorized_remaining:
                        owner.user_me_unauthorized_remaining -= 1
                        self._respond(401, {"error": "expired"})
                        return
                    self._respond(200, {"_id": owner.user_id, "homeys": owner.homeys})
                elif parsed.path == "/delegation/token":
                    self._respond(405, {"error": "wrong method"})
                elif parsed.path == "/api/manager/devices/device":
                    status = owner.status_overrides.get(parsed.path)
                    if status:
                        self._respond(status, {"error": "private provider detail"})
                    else:
                        self._respond(200, owner.devices)
                elif "/capability/" in parsed.path:
                    parts = parsed.path.split("/")
                    device_id = unquote(parts[5])
                    capability_id = unquote(parts[7])
                    device = owner.devices.get(device_id)
                    values = owner.capability_values.get(device_id, {}) if device else {}
                    if capability_id in values:
                        self._respond(200, values[capability_id])
                    else:
                        self._respond(404, {"error": "capability not found"})
                else:
                    self._respond(404, {"error": "not found"})

            def do_POST_delegation(self):
                self._respond(200, "delegation-token")

            def do_OPTIONS(self):
                self._respond(404, {})

        original_do_post = Handler.do_POST

        def do_post_with_delegation(handler):
            if urlsplit(handler.path).path == "/delegation/token":
                length = int(handler.headers.get("Content-Length", "0"))
                body = handler.rfile.read(length)
                with self.lock:
                    self.requests.append(
                        {
                            "method": "POST",
                            "path": "/delegation/token",
                            "query": urlsplit(handler.path).query,
                            "body": body.decode(),
                            "authorization": handler.headers.get("Authorization"),
                        }
                    )
                handler._respond(200, "delegation-token")
                return
            original_do_post(handler)

        Handler.do_POST = do_post_with_delegation
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def start(self):
        self.thread.start()
        self.homeys[0]["localUrlSecure"] = self.base_url

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def records(self, *, method=None, path=None):
        with self.lock:
            return [
                item.copy()
                for item in self.requests
                if (method is None or item["method"] == method)
                and (path is None or item["path"] == path)
            ]


class HomeyDashboardTests(unittest.TestCase):
    def setUp(self):
        RUNTIME_DIRECTORY.mkdir(mode=0o700, exist_ok=True)
        RUNTIME_DIRECTORY.chmod(0o700)
        self.token_path = RUNTIME_DIRECTORY / f"tokens-{secrets.token_hex(8)}.json"
        self.fake = FakeHomeyServer()
        self.fake.start()
        self.app = create_app(
            {
                "TESTING": True,
                "APP_SECRET_KEY": "test-key-not-a-production-secret-0123456789",
                "HOMEY_CLIENT_ID": "test-client-id",
                "HOMEY_CLIENT_SECRET": "test-client-secret",
                "HOMEY_REDIRECT_URI": f"https://dashboard.example{CALLBACK_PATH}",
                "HOMEY_TOKEN_FILE": str(self.token_path),
                "DATABASE_URL": os.environ.get("HOMEY_TEST_DATABASE_URL"),
                "ANALYSIS_API_TOKEN": ANALYSIS_TOKEN,
                "HOMEY_INGEST_TOKEN": INGEST_TOKEN,
                "GOOGLE_CLIENT_ID": None,
                "GOOGLE_CLIENT_SECRET": None,
                "GOOGLE_REDIRECT_URI": None,
                "GOOGLE_CALENDAR_TOKEN_FILE": None,
                "START_MAINTENANCE": False,
                "ATHOM_API_BASE_URL": self.fake.base_url,
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self.fake.stop()
        self.token_path.unlink(missing_ok=True)

    def begin_login(self):
        response = self.client.get("/login", base_url="https://dashboard.example")
        params = parse_qs(urlsplit(response.location).query)
        return response, params["state"][0]

    def complete_login(self, state, code="fake-code"):
        return self.client.get(
            f"{CALLBACK_PATH}?state={state}&code={code}",
            base_url="https://dashboard.example",
        )

    def test_controller_is_home_and_observer_remains_accessible(self):
        response = self.client.get("/", base_url="https://dashboard.example")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/login")
        observer = self.client.get("/observer", base_url="https://dashboard.example")
        self.assertIn(b"Sign in with Homey", observer.data)
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.location, "/")
        for path in ("/", "/controller"):
            page = self.client.get(path, base_url="https://dashboard.example")
            self.assertEqual(page.status_code, 200)
            header = page.data.split(b"</header>", 1)[0]
            self.assertIn(b'id="health-open"', header)
            self.assertIn(b'id="clock-time"', header)
            self.assertIn(b'id="today-label"', header)
            self.assertNotIn(b"homebase", header.lower())
            self.assertIn(b'href="/observer"', page.data)
        self.assertIn(b"Homey devices", self.client.get("/observer", base_url="https://dashboard.example").data)

    def test_health_requires_session_and_survives_database_failure(self):
        endpoint = "/api/v1/controller/health"
        self.assertEqual(self.client.get(endpoint, base_url="https://dashboard.example").status_code, 401)
        _login, state = self.begin_login()
        self.complete_login(state)

        class BrokenRepository:
            def controller_database_metrics(self):
                import psycopg
                raise psycopg.OperationalError("private database detail")

        self.app.extensions["homey_repository"] = BrokenRepository()
        with self.assertLogs("controller", level="ERROR"):
            response = self.client.get(endpoint, base_url="https://dashboard.example")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.get_json()["database"])
        self.assertIn("temperature_c", response.get_json())
        self.assertNotIn(b"private", response.data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_energy_endpoint_requires_session_and_reports_provider_failures(self):
        endpoint = "/api/v1/controller/energy"
        self.assertEqual(self.client.get(endpoint, base_url="https://dashboard.example").status_code, 401)
        _login, state = self.begin_login()
        self.complete_login(state)

        class EnergyFixture:
            errors = {"gas": "Price data is unavailable."}

            def prices(self):
                return {"hours": [{"electricity": 21, "gas": None}], "errors": self.errors}

        energy = EnergyFixture()
        self.app.extensions["energy_client"] = energy
        response = self.client.get(endpoint, base_url="https://dashboard.example")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["hours"][0]["electricity"], 21)
        self.assertIn("gas", response.json["errors"])
        energy.errors = {"gas": "Price data is unavailable.", "electricity": "Price data is unavailable."}
        self.assertEqual(self.client.get(endpoint, base_url="https://dashboard.example").status_code, 503)

    def test_play_browsed_music_requires_auth_and_csrf(self):
        body = {"location": "spotify/mytracks", "uri": "spotify:track:1", "service": "spop", "type": "song"}
        endpoint = "/api/v1/controller/volumio/play"
        self.assertEqual(self.client.post(endpoint, json=body, base_url="https://dashboard.example").status_code, 401)
        _login, state = self.begin_login()
        self.complete_login(state)

        class FakePlayer:
            calls = []

            def play_from_browse(self, *args):
                self.calls.append(args)

        player = FakePlayer()
        self.app.extensions["volumio_client"] = player
        self.assertEqual(self.client.post(endpoint, json=body, base_url="https://dashboard.example").status_code, 400)
        self.assertEqual(player.calls, [])
        self.client.get("/controller", base_url="https://dashboard.example")
        with self.client.session_transaction(base_url="https://dashboard.example") as browser:
            csrf = browser["csrf_token"]
        response = self.client.post(endpoint, json=body, headers={"X-CSRF-Token": csrf}, base_url="https://dashboard.example")
        self.assertEqual(response.get_json(), {"accepted": True})
        self.assertEqual(player.calls, [("spotify/mytracks", "spotify:track:1", "spop", "song")])

    def test_controller_registers_separate_homey_control_routes(self):
        self.app.config["HOMEY_CONTROL_CLIENT_ID"] = None
        self.assertEqual(self.client.get("/homey-control/status", base_url="https://dashboard.example").status_code, 401)
        _login, state = self.begin_login()
        self.complete_login(state)
        response = self.client.get("/homey-control/status", base_url="https://dashboard.example")
        self.assertEqual(response.get_json(), {"status": "setup_required"})
        page = self.client.get("/controller", base_url="https://dashboard.example")
        self.assertIn(b"homey-control.js", page.data)
        endpoint = "/homey-control/connect"
        self.assertEqual(self.client.post(endpoint, json={}, base_url="https://dashboard.example").status_code, 403)
        with self.client.session_transaction(base_url="https://dashboard.example") as browser:
            csrf = browser["csrf_token"]
        response = self.client.post(endpoint, json={}, headers={"X-CSRF-Token": csrf}, base_url="https://dashboard.example")
        self.assertEqual(response.status_code, 503)

    def test_controller_registers_google_calendar_routes(self):
        endpoint = "/api/v1/controller/calendar/status"
        self.assertEqual(self.client.get(endpoint, base_url="https://dashboard.example").status_code, 401)
        _login, state = self.begin_login()
        self.complete_login(state)
        response = self.client.get(endpoint, base_url="https://dashboard.example")
        self.assertTrue(response.get_json()["setup_needed"])
        self.assertFalse(response.get_json()["connected"])
        page = self.client.get("/controller", base_url="https://dashboard.example")
        self.assertIn(b"calendar.js", page.data)
        endpoint = "/api/v1/controller/calendar/authorize"
        self.assertEqual(self.client.post(endpoint, base_url="https://dashboard.example").status_code, 400)
        with self.client.session_transaction(base_url="https://dashboard.example") as browser:
            csrf = browser["csrf_token"]
        response = self.client.post(endpoint, headers={"X-CSRF-Token": csrf}, base_url="https://dashboard.example")
        self.assertEqual(response.status_code, 503)

    def test_controller_csp_allows_only_same_origin_connections(self):
        _login, state = self.begin_login()
        self.complete_login(state)
        response = self.client.get("/controller", base_url="https://dashboard.example")
        directives = {
            parts[0]: parts[1:]
            for directive in response.headers["Content-Security-Policy"].split(";")
            if (parts := directive.split())
        }
        self.assertEqual(directives["default-src"], ["'none'"])
        self.assertEqual(directives.get("connect-src"), ["'self'"])

    def test_controller_layout_requires_browser_auth_and_csrf_and_is_persisted(self):
        anonymous = self.client.put(
            "/api/v1/controller/layout",
            json={"version": 1, "blocks": []},
            base_url="https://dashboard.example",
        )
        self.assertEqual(anonymous.status_code, 401)

        _login, state = self.begin_login()
        self.assertEqual(self.complete_login(state).status_code, 302)
        refused_command = self.client.post(
            "/api/v1/controller/volumio/command",
            json={"command": "toggle"},
            base_url="https://dashboard.example",
        )
        self.assertEqual(refused_command.status_code, 400)

        class MemoryLayoutRepository:
            layout = None

            def controller_layout(self):
                return self.layout

            def save_controller_layout(self, layout):
                self.layout = layout

        repository = MemoryLayoutRepository()
        self.app.extensions["homey_repository"] = repository
        page = self.client.get("/controller", base_url="https://dashboard.example")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Arrange your home", page.data)
        self.assertIn(b"Calendar access is not connected", page.data)
        self.assertNotIn(b"movie", page.data.lower())

        layout = {
            "version": 1,
            "blocks": [{"id": "weather", "type": "weather", "size": "wide"}],
        }
        rejected = self.client.put(
            "/api/v1/controller/layout",
            json=layout,
            base_url="https://dashboard.example",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIsNone(repository.layout)
        with self.client.session_transaction(base_url="https://dashboard.example") as browser:
            csrf = browser["csrf_token"]
        saved = self.client.put(
            "/api/v1/controller/layout",
            json=layout,
            headers={"X-CSRF-Token": csrf},
            base_url="https://dashboard.example",
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(repository.layout, layout)
        self.assertEqual(
            self.client.get(
                "/api/v1/controller/layout",
                base_url="https://dashboard.example",
            ).get_json(),
            layout,
        )
        invalid = self.client.put(
            "/api/v1/controller/layout",
            json={"version": 1, "blocks": [
                {"id": "bad", "type": "flows", "size": "wide"}
            ]},
            headers={"X-CSRF-Token": csrf},
            base_url="https://dashboard.example",
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(repository.layout, layout)

    def test_oauth_discovery_delegation_and_readonly_devices(self):
        login, state = self.begin_login()
        cookie = login.headers["Set-Cookie"]
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        authorization = parse_qs(urlsplit(login.location).query)
        self.assertEqual(authorization["response_type"], ["code"])
        self.assertNotIn("authorization_type", authorization)
        self.assertEqual(authorization["client_id"], ["test-client-id"])
        self.assertEqual(authorization["redirect_uri"], [f"https://dashboard.example{CALLBACK_PATH}"])

        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 302)
        self.assertEqual(callback.location, "/")
        dashboard = self.client.get("/observer", base_url="https://dashboard.example")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Kitchen &lt;Homey&gt;", dashboard.data)
        self.assertIn(b"&lt;script&gt;alert(1)&lt;/script&gt;", dashboard.data)
        self.assertNotIn(b"<script>alert(1)</script>", dashboard.data)
        self.assertIn(b"Available: Yes", dashboard.data)
        self.assertIn(b"Ready: No", dashboard.data)
        self.assertNotIn(b"access-initial", dashboard.data)
        self.assertNotIn(b"homey-session", dashboard.data)
        self.assertEqual(dashboard.headers["Cache-Control"], "no-store")
        self.assertEqual(dashboard.headers["X-Frame-Options"], "DENY")
        self.assertEqual(dashboard.headers["Referrer-Policy"], "no-referrer")
        self.assertIn("script-src 'self'", dashboard.headers["Content-Security-Policy"])
        self.assertIn("style-src 'self' 'unsafe-inline'", dashboard.headers["Content-Security-Policy"])
        self.assertIn(b"data-refresh", dashboard.data)
        refresh_script = self.client.get(
            "/static/dashboard.js", base_url="https://dashboard.example"
        )
        try:
            self.assertEqual(refresh_script.status_code, 200)
            self.assertIn(b"Refreshing", refresh_script.data)
        finally:
            refresh_script.close()

        requests_seen = self.fake.records()
        self.assertTrue(any(item["path"] == "/user/me" for item in requests_seen))
        self.assertTrue(any(item["path"] == "/delegation/token" for item in requests_seen))
        self.assertTrue(any(item["path"] == "/api/manager/users/login" for item in requests_seen))
        self.assertTrue(any(item["path"] == "/api/manager/devices/device" for item in requests_seen))
        self.assertEqual(
            self.fake.devices["device-1"]["capabilitiesObj"]["onoff"]["value"], True
        )
        self.assertFalse(
            any(
                item["method"] in {"POST", "PUT", "PATCH", "DELETE"}
                and item["path"].startswith("/api/manager/devices/")
                for item in requests_seen
            )
        )
        self.assertEqual(
            self.fake.records(method="GET", path="/api/manager/devices/device")[0]["authorization"],
            "Bearer homey-session",
        )
        token_request = self.fake.records(method="POST", path="/oauth2/token")[0]
        self.assertEqual(
            token_request["authorization"],
            "Basic " + base64.b64encode(b"test-client-id:test-client-secret").decode(),
        )
        self.assertEqual(
            parse_qs(token_request["body"]),
            {"grant_type": ["authorization_code"], "code": ["fake-code"]},
        )
        delegation_request = self.fake.records(method="POST", path="/delegation/token")[0]
        self.assertEqual(parse_qs(delegation_request["query"]), {"audience": ["homey"]})
        self.assertEqual(delegation_request["authorization"], "Bearer access-initial")
        login_request = self.fake.records(method="POST", path="/api/manager/users/login")[0]
        self.assertEqual(json.loads(login_request["body"]), {"token": "delegation-token"})

    def test_state_mismatch_does_not_consume_valid_state_and_replay_fails(self):
        _login, state = self.begin_login()
        mismatch = self.client.get(
            f"{CALLBACK_PATH}?state=not-the-issued-state&code=fake-code",
            base_url="https://dashboard.example",
        )
        self.assertEqual(mismatch.status_code, 400)
        self.assertIn(b"could not be verified", mismatch.data)

        success = self.complete_login(state)
        self.assertEqual(success.status_code, 302)
        replay = self.complete_login(state)
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(len(self.fake.records(method="POST", path="/oauth2/token")), 1)

    def test_oauth_state_is_bound_to_the_starting_browser_session(self):
        _login, state = self.begin_login()
        other_browser = self.app.test_client()
        response = other_browser.get(
            f"{CALLBACK_PATH}?state={state}&code=fake-code",
            base_url="https://dashboard.example",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.fake.records(method="POST", path="/oauth2/token"), [])
        self.assertEqual(self.complete_login(state).status_code, 302)

    def test_reauthorization_cannot_silently_change_the_persisted_account(self):
        _login, state = self.begin_login()
        self.assertEqual(self.complete_login(state).status_code, 302)
        self.fake.user_id = "another-user"
        _login, state = self.begin_login()
        rejected = self.complete_login(state)
        self.assertEqual(rejected.status_code, 409)
        self.assertIn(b"different Homey account", rejected.data)
        saved = json.loads(self.token_path.read_text())
        self.assertEqual(saved["account_id"], "user-1")

    def test_multiple_homeys_require_explicit_selection(self):
        self.fake.homeys = [
            {**self.fake.homeys[0], "_id": "homey-1", "name": "First"},
            {**self.fake.homeys[0], "_id": "homey-2", "name": "Second"},
        ]
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
        self.assertIn(b"None is selected automatically", dashboard.data)
        self.assertIn(b"First", dashboard.data)
        self.assertIn(b"Second", dashboard.data)
        self.assertEqual(self.fake.records(method="POST", path="/delegation/token"), [])

        with self.client.session_transaction(base_url="https://dashboard.example") as browser_session:
            csrf = browser_session["csrf_token"]
        rejected = self.client.post(
            "/homey/select",
            data={"homey_id": "homey-2", "csrf_token": "invalid"},
            base_url="https://dashboard.example",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(self.fake.records(method="POST", path="/delegation/token"), [])
        selected = self.client.post(
            "/homey/select",
            data={"homey_id": "homey-2", "csrf_token": csrf},
            base_url="https://dashboard.example",
        )
        self.assertEqual(selected.status_code, 302)
        dashboard = self.client.get(selected.location, base_url="https://dashboard.example")
        self.assertIn(b"Second", dashboard.data)
        self.assertEqual(len(self.fake.records(method="POST", path="/delegation/token")), 1)

    def test_zero_homeys_has_an_explicit_empty_state(self):
        self.fake.homeys = []
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
        self.assertIn(b"No Homeys are associated", dashboard.data)
        self.assertEqual(self.fake.records(method="POST", path="/delegation/token"), [])
        self.assertEqual(self.fake.records(method="POST", path="/api/manager/users/login"), [])

    def test_expired_access_token_refreshes_and_uses_rotated_refresh_token(self):
        self.fake.default_expires_in = "1"
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 302)
        record = next(iter(self.app.extensions["homey_auth_records"].values()))
        self.assertEqual(record.tokens.refresh_token, "refresh-rotated-1")

        record.tokens.expires_at = 0
        dashboard = self.client.get("/observer", base_url="https://dashboard.example")
        self.assertEqual(dashboard.status_code, 200)
        refresh_requests = self.fake.records(method="POST", path="/oauth2/token")
        self.assertEqual(len(refresh_requests), 3)
        self.assertEqual(
            parse_qs(refresh_requests[1]["body"])["refresh_token"],
            ["refresh-initial"],
        )
        self.assertEqual(
            parse_qs(refresh_requests[2]["body"])["refresh_token"],
            ["refresh-rotated-1"],
        )
        self.assertEqual(record.tokens.refresh_token, "refresh-rotated-2")
        stored = json.loads(self.token_path.read_text())
        self.assertEqual(stored["refresh_token"], "refresh-rotated-2")
        self.assertEqual(stored["selected_homey_id"], "homey-1")
        self.assertEqual(stat.S_IMODE(self.token_path.stat().st_mode), 0o600)
        restarted = create_app(dict(self.app.config))
        restored_id = restarted.extensions["homey_persistent_auth_id"]
        restored = restarted.extensions["homey_auth_records"][restored_id]
        self.assertTrue(restored.persisted)
        self.assertEqual(restored.tokens.refresh_token, "refresh-rotated-2")
        self.assertEqual(restored.selected_homey_id, "homey-1")
        self.assertEqual(restored.account_id, "user-1")

    def test_api_401_refreshes_access_token_once(self):
        self.fake.user_me_unauthorized_remaining = 1
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 302)
        token_requests = self.fake.records(method="POST", path="/oauth2/token")
        self.assertEqual(len(token_requests), 2)
        self.assertEqual(
            parse_qs(token_requests[1]["body"])["refresh_token"],
            ["refresh-initial"],
        )
        self.assertEqual(len(self.fake.records(method="GET", path="/user/me")), 2)

    def test_expired_oauth_state_is_rejected_without_exchanging_code(self):
        self.app.config["OAUTH_STATE_TTL"] = 0.01
        _login, state = self.begin_login()
        time.sleep(0.03)
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 400)
        self.assertEqual(self.fake.records(method="POST", path="/oauth2/token"), [])

    def test_token_exchange_failure_does_not_expose_provider_body(self):
        self.fake.status_overrides["/oauth2/token"] = 500
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 503)
        self.assertIn(b"sign-in could not be completed", callback.data)
        self.assertNotIn(b"private provider detail", callback.data)

    def test_invalid_token_expiry_response_is_rejected(self):
        self.fake.token_responses = [
            {
                "token_type": "bearer",
                "access_token": "fake-access",
                "refresh_token": "fake-refresh",
                "expires_in": "NaN",
            }
        ]
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 502)
        self.assertIn(b"could not safely use", callback.data)
        self.assertEqual(self.app.extensions["homey_auth_records"], {})

    def test_insecure_persisted_token_file_is_rejected_on_restart(self):
        _login, state = self.begin_login()
        self.assertEqual(self.complete_login(state).status_code, 302)
        self.token_path.chmod(0o644)
        with self.assertRaises(TokenStoreError):
            create_app(dict(self.app.config))

    def test_local_unavailability_is_explicit_and_never_uses_remote_url(self):
        self.fake.homeys[0]["localUrlSecure"] = "http://127.0.0.1:1"
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get("/observer", base_url="https://dashboard.example")
        self.assertIn(b"No remote fallback was attempted", dashboard.data)
        self.assertNotIn(b"remote.example.invalid", dashboard.data)
        self.assertEqual(self.fake.records(path="/api/manager/devices/device"), [])

    def test_read_permission_failure_is_reported_without_upstream_body(self):
        self.fake.status_overrides["/api/manager/devices/device"] = 403
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get("/observer", base_url="https://dashboard.example")
        self.assertEqual(dashboard.status_code, 403)
        self.assertIn(b"homey.device.readonly", dashboard.data)
        self.assertNotIn(b"private provider detail", dashboard.data)

    def test_expired_homey_session_is_retried_once_then_reported(self):
        self.fake.status_overrides["/api/manager/devices/device"] = 401
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get("/observer", base_url="https://dashboard.example")
        self.assertEqual(dashboard.status_code, 502)
        self.assertIn(b"Homey rejected its local session", dashboard.data)
        self.assertEqual(len(self.fake.records(method="POST", path="/api/manager/users/login")), 2)

    def test_invalid_homey_host_is_rejected_outside_test_mode(self):
        from app import HomeyClient, InvalidProviderResponse

        client = HomeyClient("https://api.athom.com")
        for unsafe in (
            "http://192.168.1.2",
            "https://attacker.example",
            "https://user:pass@192-168-1-2.homey.homeylocal.com",
            "https://192-168-1-2.homey.homeylocal.com:444",
        ):
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(InvalidProviderResponse):
                    client._validated_homey_url(unsafe)

    def test_analysis_api_fails_closed_and_reports_database_unavailability(self):
        denied = self.client.get("/api/v1/devices")
        self.assertEqual(denied.status_code, 401)
        invalid_bearer = self.client.get(
            "/api/v1/devices",
            headers={"Authorization": "Bearer not-the-configured-token"},
        )
        self.assertEqual(invalid_bearer.status_code, 401)
        non_ascii_bearer = self.client.get(
            "/api/v1/devices",
            headers={"Authorization": "Bearer \N{LATIN SMALL LETTER E WITH ACUTE}"},
        )
        self.assertEqual(non_ascii_bearer.status_code, 401)
        configured_api_token = self.app.config["ANALYSIS_API_TOKEN"]
        self.app.config["ANALYSIS_API_TOKEN"] = None
        missing_secret = self.client.get(
            "/api/v1/devices",
            headers={
                "Authorization": "Bearer test-analysis-token-secret-value-0123456789"
            },
        )
        self.assertEqual(missing_secret.status_code, 401)
        self.app.config["ANALYSIS_API_TOKEN"] = configured_api_token
        valid_bearer = self.client.get(
            "/api/v1/devices",
            headers={
                "Authorization": "Bearer test-analysis-token-secret-value-0123456789"
            },
        )
        if self.app.extensions["homey_repository"] is None:
            self.assertEqual(valid_bearer.status_code, 503)
        else:
            self.assertEqual(valid_bearer.status_code, 200)

        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 302)
        status = self.client.get(callback.location, base_url="https://dashboard.example")
        self.assertEqual(status.status_code, 200)
        browser_api = self.client.get(
            "/api/v1/status", base_url="https://dashboard.example"
        )
        self.assertEqual(browser_api.status_code, 200)
        self.assertNotIn(b"access-initial", browser_api.data)
        self.assertNotIn(b"homey-session", browser_api.data)
        if self.app.extensions["homey_repository"] is None:
            self.assertEqual(browser_api.json["database"], "unavailable")
        else:
            repository = self.app.extensions["homey_repository"]
            homey_id = f"api-test-{secrets.token_hex(8)}"
            repository.ingest_events(
                [
                    observer_event(
                        homey_id,
                        1,
                        "snapshot",
                        {
                            "kind": "startup",
                            "devices": [observer_device()],
                        },
                    )
                ],
                retention_days=90,
            )
            response = self.client.get(
                f"/api/v1/devices?homey_id={homey_id}",
                headers={
                    "Authorization": "Bearer test-analysis-token-secret-value-0123456789"
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["total"], 1)
            item = response.json["items"][0]
            self.assertEqual(item["device_id"], "api-device")
            self.assertEqual(item["attributes"]["name"], "Analysis lamp")
            self.assertEqual(item["capabilities"], {"onoff": True})
            history = self.client.get(
                f"/api/v1/history?homey_id={homey_id}&device_id=api-device",
                headers={
                    "Authorization": "Bearer test-analysis-token-secret-value-0123456789"
                },
            )
            self.assertEqual(history.status_code, 200)
            self.assertEqual(history.json["items"][0]["event_type"], "initial")
            self.assertIn("observed_at", history.json["items"][0])
            self.assertNotIn(b"access-initial", response.data)
            self.assertEqual(
                self.client.get(
                    f"/api/v1/devices?homey_id={homey_id}&limit=501",
                    headers={
                        "Authorization": "Bearer test-analysis-token-secret-value-0123456789"
                    },
                ).status_code,
                400,
            )
            import psycopg

            with psycopg.connect(repository.dsn) as connection:
                connection.execute(
                    "DELETE FROM homey_observer_history WHERE homey_id = %s",
                    (homey_id,),
                )
                connection.execute(
                    "DELETE FROM homey_observer_current WHERE homey_id = %s",
                    (homey_id,),
                )
                connection.execute(
                    "DELETE FROM homey_observer_events WHERE homey_id = %s",
                    (homey_id,),
                )
                connection.execute(
                    "DELETE FROM homey_observer_gaps WHERE homey_id = %s",
                    (homey_id,),
                )
                connection.execute(
                    "DELETE FROM homey_observer_streams WHERE homey_id = %s",
                    (homey_id,),
                )

    def test_event_receiver_requires_private_bearer_and_validates_before_ack(self):
        repository = self.app.extensions["homey_repository"]
        database_url = self.app.config["DATABASE_URL"]
        self.app.config["DATABASE_URL"] = None
        event = observer_event(
            "receiver-test-homey",
            1,
            "snapshot",
            {"kind": "startup", "devices": [observer_device()]},
        )
        self.app.extensions["homey_repository"] = None
        denied = self.client.post(
            "/api/v1/observer/events",
            json={"events": [event]},
            headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
        )
        self.assertEqual(denied.status_code, 503)
        missing = self.client.post("/api/v1/observer/events", json={"events": [event]})
        self.assertEqual(missing.status_code, 401)
        wrong_secret = self.client.post(
            "/api/v1/observer/events",
            json={"events": [event]},
            headers={"Authorization": f"Bearer {ANALYSIS_TOKEN}"},
        )
        self.assertEqual(wrong_secret.status_code, 401)

        headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
        malformed = self.client.post(
            "/api/v1/observer/events",
            data=b'{"events":[],"events":[]}',
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(malformed.status_code, 400)
        unsupported_type = self.client.post(
            "/api/v1/observer/events",
            data=b'{"events":[]}',
            content_type="text/plain",
            headers=headers,
        )
        self.assertEqual(unsupported_type.status_code, 415)
        oversized = self.client.post(
            "/api/v1/observer/events",
            data=b'{"events":"' + b"x" * 1_050_000 + b'"}',
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(oversized.status_code, 413)

        accepted = []

        class FakeRepository:
            def ingest_events(self, events, *, retention_days):
                accepted.extend(events)
                self.retention_days = retention_days
                return [item["event_id"] for item in events]

        fake_repository = FakeRepository()
        self.app.extensions["homey_repository"] = fake_repository
        response = self.client.post(
            "/api/v1/observer/events",
            json={"events": [event]},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["acknowledged_event_ids"], [event["event_id"]])
        self.assertEqual(accepted[0]["sequence"], 1)
        self.assertEqual(fake_repository.retention_days, 90)
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)

        fake_repository.ingest_events = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("database unavailable")
        )
        failed = self.client.post(
            "/api/v1/observer/events",
            json={"events": [event]},
            headers=headers,
        )
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn("acknowledged_event_ids", failed.json)
        self.app.extensions["homey_repository"] = repository
        self.app.config["DATABASE_URL"] = database_url

    def test_event_receiver_rejects_reuse_of_analysis_secret(self):
        config = dict(self.app.config)
        config["HOMEY_INGEST_TOKEN"] = config["ANALYSIS_API_TOKEN"]
        with self.assertRaisesRegex(RuntimeError, "must be separate"):
            create_app(config)

    def test_reads_capability_values_from_documented_fallback_endpoint(self):
        from app import HomeyClient

        self.fake.devices["device-1"].pop("capabilitiesObj")
        self.fake.devices["device-1"]["capabilities"].append("not-yet-valued")
        client = HomeyClient(
            self.fake.base_url, test_mode=True
        )
        devices = client.get_devices(self.fake.base_url, "test-homey-session")
        self.assertEqual(
            devices[0].capabilities, {"onoff": True, "dim": 0.5}
        )
        capability_calls = self.fake.records(
            method="GET", path="/api/manager/devices/device/device-1/capability/onoff"
        )
        self.assertEqual(len(capability_calls), 1)
        self.assertEqual(capability_calls[0]["authorization"], "Bearer test-homey-session")
        self.assertEqual(
            len(
                self.fake.records(
                    method="GET",
                    path="/api/manager/devices/device/device-1/capability/not-yet-valued",
                )
            ),
            1,
        )

    def test_extracts_value_from_documented_capabilities_object(self):
        from app import HomeyClient

        client = HomeyClient(self.fake.base_url, test_mode=True)
        devices = client.get_devices(self.fake.base_url, "test-homey-session")
        self.assertEqual(devices[0].capabilities, {"onoff": True, "dim": 0.5})

    def test_device_without_class_keeps_dashboard_fallback(self):
        from app import HomeyClient

        self.fake.devices["device-1"].pop("class")
        client = HomeyClient(self.fake.base_url, test_mode=True)
        devices = client.get_devices(self.fake.base_url, "test-homey-session")
        self.assertEqual(devices[0].device_class, "other")
        self.assertEqual(devices[0].capabilities["onoff"], True)

    def test_multi_homey_token_file_waits_for_explicit_selection(self):
        self.fake.homeys = [
            {**self.fake.homeys[0], "_id": "homey-1", "name": "First"},
            {**self.fake.homeys[0], "_id": "homey-2", "name": "Second"},
        ]
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        self.assertEqual(callback.status_code, 302)
        stored = json.loads(self.token_path.read_text())
        self.assertIsNone(stored["selected_homey_id"])
        self.assertEqual(self.fake.records(method="GET", path="/api/manager/devices/device"), [])
        selection = self.client.get(callback.location, base_url="https://dashboard.example")
        self.assertIn(b"None is selected automatically", selection.data)

    def test_homey_signin_does_not_start_periodic_device_reads(self):
        _login, state = self.begin_login()
        self.assertEqual(self.complete_login(state).status_code, 302)
        time.sleep(0.05)
        self.assertEqual(
            self.fake.records(method="GET", path="/api/manager/devices/device"),
            [],
        )
        self.assertNotIn("homey_poll_once", self.app.extensions)
        status = self.client.get(
            "/api/v1/status",
            headers={"Authorization": f"Bearer {ANALYSIS_TOKEN}"},
        )
        self.assertEqual(status.json["observer_mode"], "event-driven")
        self.assertNotIn("poll_interval_seconds", status.json)

    def test_retention_maintenance_prunes_without_reading_homey(self):
        config = dict(self.app.config)
        config.update(
            DATABASE_URL="postgresql://unused.invalid/homeautomat",
            START_MAINTENANCE=True,
        )
        with patch("app.PostgresRepository") as repository_class:
            repository = repository_class.return_value
            repository.status.return_value = None
            restarted = create_app(config)
            worker = restarted.extensions["homey_maintenance_thread"]
            try:
                repository.prune_history.assert_called_once()
                self.assertEqual(
                    repository.prune_history.call_args.kwargs["retention_days"], 90
                )
                self.assertEqual(self.fake.records(), [])
            finally:
                restarted.extensions["homey_maintenance_stop"].set()
                worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

    def test_persisted_event_status_does_not_depend_on_dashboard_oauth(self):
        config = dict(self.app.config)
        config["DATABASE_URL"] = "postgresql://unused.invalid/homeautomat"
        with patch("app.PostgresRepository") as repository_class:
            repository_class.return_value.status.return_value = {
                "state": "ok",
                "selected_homey_id": "previous-homey",
                "last_success_at": "2026-01-01T00:00:00+00:00",
                "last_error": None,
                "updated_at": "2026-01-01T00:00:00+00:00",
                "source_id": "previous-homey",
                "last_sequence": 7,
                "last_event_at": "2026-01-01T00:00:00+00:00",
                "last_received_at": "2026-01-01T00:00:00+00:00",
                "gap_count": 1,
                "last_gap_at": None,
            }
            restarted = create_app(config)
        status = restarted.test_client().get(
            "/api/v1/status",
            headers={"Authorization": f"Bearer {config['ANALYSIS_API_TOKEN']}"},
        )
        self.assertEqual(status.json["state"], "ok")
        self.assertEqual(status.json["selected_homey_id"], "previous-homey")
        self.assertEqual(status.json["last_success_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(status.json["source_sequence"], 7)


class PostgresObserverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ.get("HOMEY_TEST_DATABASE_URL")
        if not cls.dsn:
            raise unittest.SkipTest(
                "Set HOMEY_TEST_DATABASE_URL to an isolated disposable PostgreSQL database."
            )
        cls.repository = PostgresRepository(cls.dsn)
        cls.repository.verify()

    def setUp(self):
        self.homey_id = f"observer-test-{secrets.token_hex(8)}"

    def tearDown(self):
        import psycopg

        with psycopg.connect(self.dsn) as connection:
            connection.execute(
                "DELETE FROM homey_observer_history WHERE homey_id = %s",
                (self.homey_id,),
            )
            connection.execute(
                "DELETE FROM homey_observer_current WHERE homey_id = %s",
                (self.homey_id,),
            )
            connection.execute(
                "DELETE FROM homey_observer_events WHERE homey_id = %s",
                (self.homey_id,),
            )
            connection.execute(
                "DELETE FROM homey_observer_gaps WHERE homey_id = %s",
                (self.homey_id,),
            )
            connection.execute(
                "DELETE FROM homey_observer_streams WHERE homey_id = %s",
                (self.homey_id,),
            )
            connection.execute(
                """
                UPDATE homey_observer_status
                SET selected_homey_id = NULL, last_error = NULL,
                    state = 'awaiting_events', updated_at = now()
                WHERE singleton_id = 1 AND selected_homey_id = %s
                """,
                (self.homey_id,),
            )

    def history(self):
        return self.repository.history(
            homey_id=self.homey_id,
            device_id=None,
            field=None,
            since=None,
            until=None,
            limit=500,
            offset=0,
        )[0]

    def ingest(self, *events, at=None):
        return self.repository.ingest_events(
            list(events),
            retention_days=90,
            received_at=at,
        )

    def test_controller_database_metrics_read_real_database(self):
        metrics = self.repository.controller_database_metrics()
        self.assertGreater(metrics["size_bytes"], 0)
        self.assertTrue(metrics["version"])
        self.assertGreaterEqual(metrics["estimated_rows"], 0)

    def test_ordered_events_replay_removal_return_and_reconciliation_gap(self):
        import psycopg

        now = datetime.now(timezone.utc)
        first = observer_event(
            self.homey_id,
            1,
            "snapshot",
            {
                "kind": "startup",
                "devices": [observer_device("device-1", name="Lamp", onoff=True)],
            },
            when=now,
        )
        self.assertEqual(self.ingest(first), [first["event_id"]])
        initial_history = self.history()
        self.assertGreater(len(initial_history), 0)
        self.assertTrue(all(item["event_type"] == "initial" for item in initial_history))

        self.assertEqual(self.ingest(first), [first["event_id"]])
        self.assertEqual(len(self.history()), len(initial_history))

        changed_device = observer_device("device-1", name="Lamp", onoff=False)
        changed_device["attributes"]["available"] = False
        second = observer_event(
            self.homey_id,
            2,
            "device.upsert",
            changed_device,
            when=now + timedelta(seconds=1),
        )
        self.ingest(second)
        changes = self.history()
        self.assertTrue(
            any(
                item["field"] == "capability.onoff"
                and item["old_value"] is True
                and item["new_value"] is False
                for item in changes
            )
        )
        self.assertTrue(
            any(
                item["field"] == "available"
                and item["old_value"] is True
                and item["new_value"] is False
                for item in changes
            )
        )

        with self.assertRaises(IngestConflictError):
            self.ingest(
                observer_event(
                    self.homey_id,
                    2,
                    "device.upsert",
                    observer_device("device-1", onoff=True),
                )
            )
        with self.assertRaises(IngestConflictError):
            self.ingest(
                observer_event(
                    self.homey_id,
                    4,
                    "device.upsert",
                    observer_device("device-1", onoff=True),
                )
            )

        third = observer_event(
            self.homey_id,
            3,
            "device.remove",
            {"id": "device-1"},
            when=now + timedelta(seconds=2),
        )
        self.ingest(third)
        absent = self.repository.current(
            homey_id=self.homey_id, limit=10, offset=0
        )[0][0]
        self.assertFalse(absent["present"])

        fourth = observer_event(
            self.homey_id,
            4,
            "device.upsert",
            observer_device("device-1", onoff=None),
            when=now + timedelta(seconds=3),
        )
        self.ingest(fourth)
        current = self.repository.current(
            homey_id=self.homey_id, limit=10, offset=0
        )[0][0]
        self.assertTrue(current["present"])
        self.assertIsNone(current["capabilities"]["onoff"])
        self.assertTrue(
            any(
                item["field"] == "presence"
                and item["old_value"] is False
                and item["new_value"] is True
                for item in self.history()
            )
        )

        fifth = observer_event(
            self.homey_id,
            5,
            "snapshot",
            {
                "kind": "reconnect",
                "devices": [observer_device("device-1", onoff=True)],
            },
            when=now - timedelta(days=2),
        )
        before_reconcile = len(self.history())
        self.ingest(fifth)
        after_reconcile = self.history()
        current = self.repository.current(
            homey_id=self.homey_id, limit=10, offset=0
        )[0][0]
        self.assertEqual(len(after_reconcile), before_reconcile)
        self.assertTrue(current["capabilities"]["onoff"])
        with psycopg.connect(self.dsn) as connection:
            gap_count = connection.execute(
                "SELECT gap_count FROM homey_observer_streams WHERE homey_id = %s",
                (self.homey_id,),
            ).fetchone()[0]
            sequence = connection.execute(
                "SELECT last_sequence FROM homey_observer_streams WHERE homey_id = %s",
                (self.homey_id,),
            ).fetchone()[0]
        self.assertEqual((gap_count, sequence), (1, 5))

    def test_concurrent_duplicate_delivery_is_idempotent(self):
        from concurrent.futures import ThreadPoolExecutor

        event = observer_event(
            self.homey_id,
            1,
            "snapshot",
            {"kind": "startup", "devices": [observer_device()]},
        )
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.ingest(event), range(2)))
        self.assertEqual(results, [[event["event_id"]], [event["event_id"]]])
        self.assertEqual(len(self.history()), 1 + len(observer_device()["attributes"]) + 1)

    def test_event_history_retention_remains_ninety_days(self):
        import psycopg

        now = datetime.now(timezone.utc)
        event = observer_event(
            self.homey_id,
            1,
            "snapshot",
            {"kind": "startup", "devices": [observer_device()]},
            when=now,
        )
        self.ingest(event, at=now)
        with psycopg.connect(self.dsn) as connection:
            connection.execute(
                """
                INSERT INTO homey_observer_history
                    (observed_at, homey_id, device_id, field, old_present, old_value,
                     new_present, new_value, event_type)
                VALUES (%s, %s, 'expired-device', 'presence', FALSE, NULL,
                        TRUE, 'true'::jsonb, 'initial')
                """,
                (now - timedelta(days=91), self.homey_id),
            )
        second = observer_event(
            self.homey_id,
            2,
            "device.upsert",
            observer_device(onoff=False),
            when=now + timedelta(seconds=1),
        )
        self.ingest(second, at=now + timedelta(seconds=1))
        with psycopg.connect(self.dsn) as connection:
            expired_count = connection.execute(
                """
                SELECT count(*) FROM homey_observer_history
                WHERE homey_id = %s AND device_id = 'expired-device'
                """,
                (self.homey_id,),
            ).fetchone()[0]
            status = connection.execute(
                """
                SELECT last_success_at, last_error
                FROM homey_observer_status WHERE singleton_id = 1
                """
            ).fetchone()
        self.assertEqual(expired_count, 0)
        self.assertEqual(status[0].astimezone(timezone.utc), now + timedelta(seconds=1))
        self.assertIsNone(status[1])


if __name__ == "__main__":
    unittest.main()
