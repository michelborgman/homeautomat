import base64
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from app import CALLBACK_PATH, create_app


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
        self.devices = {
            "device-1": {
                "id": "device-1",
                "name": "<script>alert(1)</script>",
                "class": "light",
                "available": True,
                "ready": False,
            }
        }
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
                    self._respond(200, {"_id": "user-1", "homeys": owner.homeys})
                elif parsed.path == "/delegation/token":
                    self._respond(405, {"error": "wrong method"})
                elif parsed.path == "/api/manager/devices/device":
                    status = owner.status_overrides.get(parsed.path)
                    if status:
                        self._respond(status, {"error": "private provider detail"})
                    else:
                        self._respond(200, owner.devices)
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
        self.fake = FakeHomeyServer()
        self.fake.start()
        self.app = create_app(
            {
                "TESTING": True,
                "APP_SECRET_KEY": "test-key-not-a-production-secret-0123456789",
                "HOMEY_CLIENT_ID": "test-client-id",
                "HOMEY_CLIENT_SECRET": "test-client-secret",
                "HOMEY_REDIRECT_URI": f"https://dashboard.example{CALLBACK_PATH}",
                "ATHOM_API_BASE_URL": self.fake.base_url,
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self.fake.stop()

    def begin_login(self):
        response = self.client.get("/login", base_url="https://dashboard.example")
        params = parse_qs(urlsplit(response.location).query)
        return response, params["state"][0]

    def complete_login(self, state, code="fake-code"):
        return self.client.get(
            f"{CALLBACK_PATH}?state={state}&code={code}",
            base_url="https://dashboard.example",
        )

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
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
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
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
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

    def test_local_unavailability_is_explicit_and_never_uses_remote_url(self):
        self.fake.homeys[0]["localUrlSecure"] = "http://127.0.0.1:1"
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
        self.assertIn(b"No remote fallback was attempted", dashboard.data)
        self.assertNotIn(b"remote.example.invalid", dashboard.data)
        self.assertEqual(self.fake.records(path="/api/manager/devices/device"), [])

    def test_read_permission_failure_is_reported_without_upstream_body(self):
        self.fake.status_overrides["/api/manager/devices/device"] = 403
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
        self.assertEqual(dashboard.status_code, 403)
        self.assertIn(b"homey.device.readonly", dashboard.data)
        self.assertNotIn(b"private provider detail", dashboard.data)

    def test_expired_homey_session_is_retried_once_then_reported(self):
        self.fake.status_overrides["/api/manager/devices/device"] = 401
        _login, state = self.begin_login()
        callback = self.complete_login(state)
        dashboard = self.client.get(callback.location, base_url="https://dashboard.example")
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


if __name__ == "__main__":
    unittest.main()
