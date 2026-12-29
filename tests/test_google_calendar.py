import hmac
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid

from flask import Flask, request, session
import requests

from google_calendar import (
    API_PATH, CALLBACK_PATH, SCOPES, GoogleCalendarClient, register_google_calendar,
)


class FakeGoogleHTTP:
    """Only the documented Google OAuth and read-only Calendar endpoints."""

    def __init__(self):
        self.calls = []
        self.responses = []
        self.access_number = 0
        self.refresh_number = 0
        self.calendars = [
            {"id": "family@example.invalid", "summary": "<script>Family</script>", "primary": True},
            {"id": "other/+?#@example.invalid", "summary": "Other"},
        ]
        self.event_items = [
            {"id": "event-1", "summary": "<img src=x onerror=alert(1)>",
             "location": "<b>Kitchen</b>", "status": "confirmed",
             "start": {"dateTime": "2026-12-24T09:00:00+01:00"},
             "end": {"dateTime": "2026-12-24T10:00:00+01:00"}},
            {"id": "event-2", "summary": "Holiday",
             "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-25"}},
            {"id": "cancelled", "status": "cancelled"},
        ]

    @staticmethod
    def response(status, value):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(value).encode()
        response.headers["Content-Type"] = "application/json"
        return response

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.responses:
            result = self.responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        if url == "https://oauth2.googleapis.com/token" and method == "POST":
            self.access_number += 1
            value = {"access_token": f"fixture-access-{self.access_number}",
                     "token_type": "Bearer", "expires_in": 3600, "scope": " ".join(SCOPES)}
            if kwargs["data"]["grant_type"] == "authorization_code":
                value["refresh_token"] = "fixture-refresh"
            else:
                self.refresh_number += 1
            return self.response(200, value)
        if url == "https://www.googleapis.com/calendar/v3/users/me/calendarList" and method == "GET":
            return self.response(200, {"items": self.calendars})
        if url.startswith("https://www.googleapis.com/calendar/v3/calendars/") and method == "GET":
            return self.response(200, {"items": self.event_items})
        raise AssertionError("Unexpected provider endpoint or mutation.")


class GoogleCalendarTests(unittest.TestCase):
    def setUp(self):
        # Project-local, unique and cleaned: never use the system temp directory.
        self.runtime = Path(__file__).parent / f".google-runtime-{uuid.uuid4().hex}"
        self.runtime.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.runtime)
        self.token_path = self.runtime.resolve() / "google-calendar.json"
        self.config = {
            "TESTING": True, "SECRET_KEY": "calendar-fixture-cookie-signing-secret",
            "GOOGLE_CLIENT_ID": "123-fixture.apps.googleusercontent.com",
            "GOOGLE_CLIENT_SECRET": "fixture-client-secret",
            "GOOGLE_REDIRECT_URI": "https://dashboard.example.invalid/oauth/google/callback",
            "GOOGLE_CALENDAR_TOKEN_FILE": str(self.token_path),
        }
        self.google = FakeGoogleHTTP()
        self.app = self.make_app()
        self.client = self.browser()

    def make_app(self, overrides=None):
        app = Flask("google_calendar_test", root_path=str(Path.cwd() / "static"))
        app.config.update(self.config)
        app.config.update(overrides or {})

        def auth():
            auth_id = session.get("auth_id")
            return (auth_id, object() if auth_id else None)

        def csrf():
            expected = session.get("csrf_token")
            values = request.headers.getlist("X-CSRF-Token")
            return (
                isinstance(expected, str) and len(values) == 1
                and hmac.compare_digest(values[0], expected)
            )

        register_google_calendar(app, auth, csrf)
        provider = app.extensions["google_calendar_client"]
        if provider:
            provider.http = self.google
        return app

    def browser(self, app=None, auth_id="homey-browser-1"):
        client = (app or self.app).test_client()
        with client.session_transaction() as cookie:
            cookie["auth_id"] = auth_id
            cookie["csrf_token"] = "fixture-csrf"
        return client

    def authorize(self, client=None):
        response = (client or self.client).post(
            API_PATH + "/authorize", headers={"X-CSRF-Token": "fixture-csrf"}
        )
        self.assertEqual(response.status_code, 200)
        return parse_qs(urlsplit(response.json["authorization_url"]).query)

    def connect(self, client=None):
        params = self.authorize(client)
        response = (client or self.client).get(
            CALLBACK_PATH, query_string={"state": params["state"][0], "code": "fixture-code"}
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/controller")
        return params

    def selected(self, ids=None):
        return self.client.put(API_PATH + "/calendars",
                               json={"calendar_ids": ids or ["family@example.invalid"]},
                               headers={"X-CSRF-Token": "fixture-csrf"})

    def disk(self):
        return json.loads(self.token_path.read_text())

    def save_disk(self, data):
        self.token_path.write_text(json.dumps(data))

    def test_every_route_requires_homey_browser_auth(self):
        anonymous = self.app.test_client()
        for method, path in [
            ("get", "/status"), ("get", "/calendars"), ("put", "/calendars"),
            ("get", "/events"), ("post", "/authorize"), ("delete", "/connection"),
        ]:
            with self.subTest(method=method, path=path):
                response = getattr(anonymous, method)(API_PATH + path)
                self.assertEqual(response.status_code, 401)
        self.assertEqual(anonymous.get(CALLBACK_PATH).status_code, 401)
        self.assertFalse(self.google.calls)
        self.assertFalse(self.token_path.exists())

    def test_mutations_require_csrf(self):
        for method, path in [
            ("post", "/authorize"), ("put", "/calendars"), ("delete", "/connection"),
        ]:
            for headers in ({}, {"X-CSRF-Token": "wrong"}):
                with self.subTest(method=method, path=path, headers=headers):
                    self.assertEqual(getattr(self.client, method)(API_PATH + path,
                                                                 headers=headers).status_code, 400)
        self.assertFalse(self.google.calls)
        self.assertFalse(self.token_path.exists())
        self.assertEqual(self.client.get(API_PATH + "/authorize").status_code, 405)

    def test_absent_configuration_is_setup_needed_without_network(self):
        absent = self.make_app({name: None for name in self.config if name.startswith("GOOGLE")})
        browser = self.browser(absent)
        response = browser.get(API_PATH + "/status")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["setup_needed"])
        self.assertFalse(response.json["configuration_invalid"])
        self.assertEqual(browser.post(API_PATH + "/authorize",
                                      headers={"X-CSRF-Token": "fixture-csrf"}).status_code, 503)
        self.assertFalse(self.google.calls)

    def test_invalid_configuration_is_sanitized_and_fail_closed(self):
        for override in [
            {"GOOGLE_REDIRECT_URI": "http://dashboard.example.invalid" + CALLBACK_PATH},
            {"GOOGLE_REDIRECT_URI": "https://user:password@example.invalid" + CALLBACK_PATH},
            {"GOOGLE_REDIRECT_URI": "https://example.invalid" + CALLBACK_PATH + "?next=https://evil.invalid"},
            {"GOOGLE_REDIRECT_URI": "https://example.invalid" + CALLBACK_PATH + "/"},
            {"GOOGLE_REDIRECT_URI": "https://example.invalid:99999" + CALLBACK_PATH},
            {"GOOGLE_REDIRECT_URI": "https://example.invalid" + CALLBACK_PATH + "#fragment"},
            {"GOOGLE_REDIRECT_URI": "https://example.invalid/%6fauth/google/callback"},
            {"GOOGLE_CLIENT_ID": "not-a-google-client"},
            {"GOOGLE_CLIENT_SECRET": "secret\ninjection"},
            {"GOOGLE_CLIENT_SECRET": None},
            {"GOOGLE_CALENDAR_TOKEN_FILE": "relative-private-file.json"},
            {"GOOGLE_CALENDAR_TOKEN_FILE": str(Path.cwd() / "static" / "tokens.json")},
        ]:
            with self.subTest(override=override):
                response = self.browser(self.make_app(override)).get(API_PATH + "/status")
                self.assertTrue(response.json["configuration_invalid"])
                self.assertTrue(response.json["setup_needed"])
                self.assertNotIn("fixture-client-secret", response.get_data(as_text=True))
        self.assertFalse(self.google.calls)

    def test_loopback_redirect_is_allowed(self):
        for host in ("localhost", "127.0.0.1", "[::1]"):
            app = self.make_app({"GOOGLE_REDIRECT_URI": f"http://{host}:5000{CALLBACK_PATH}"})
            self.assertTrue(self.browser(app).get(API_PATH + "/status").json["configured"])

    def test_google_storage_rejects_resolved_homey_store_collisions(self):
        alias = self.runtime / "homey-store-alias"
        alias.symlink_to(self.token_path.name)
        for name in ("HOMEY_TOKEN_FILE",):
            for path in (
                str(self.token_path),
                str(self.runtime.resolve() / ".." / self.runtime.name / self.token_path.name),
                str(alias.resolve().parent / alias.name),
            ):
                for from_environment in (False, True):
                    with self.subTest(name=name, path=path, from_environment=from_environment):
                        overrides = {} if from_environment else {name: path}
                        environment = {name: path} if from_environment else {}
                        with patch.dict(os.environ, environment):
                            browser = self.browser(self.make_app(overrides))
                            response = browser.get(API_PATH + "/status")
                            self.assertTrue(response.json["configuration_invalid"])
                            self.assertTrue(response.json["setup_needed"])
                            self.assertEqual(browser.post(API_PATH + "/authorize",
                                                          headers={"X-CSRF-Token": "fixture-csrf"}
                                                          ).status_code, 503)
        self.assertFalse(self.token_path.exists())
        self.assertFalse(self.google.calls)

    def test_google_storage_allows_distinct_homey_store_paths(self):
        app = self.make_app({
            "HOMEY_TOKEN_FILE": str(self.runtime / "homey-tokens.json"),
        })
        self.assertTrue(self.browser(app).get(API_PATH + "/status").json["configured"])

    def test_oauth_contract_state_pkce_and_no_browser_tokens(self):
        params = self.connect()
        self.assertEqual(set(params["scope"][0].split()), set(SCOPES))
        self.assertEqual(params["access_type"], ["offline"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["redirect_uri"], [self.config["GOOGLE_REDIRECT_URI"]])
        self.assertEqual(params["include_granted_scopes"], ["false"])
        method, url, fields = self.google.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://oauth2.googleapis.com/token")
        self.assertEqual(fields["data"]["redirect_uri"], self.config["GOOGLE_REDIRECT_URI"])
        self.assertEqual(fields["data"]["client_secret"], "fixture-client-secret")
        self.assertGreaterEqual(len(fields["data"]["code_verifier"]), 43)
        self.assertFalse(fields["allow_redirects"])
        self.assertEqual(fields["timeout"], (3.05, 8))
        self.assertEqual(stat.S_IMODE(self.token_path.stat().st_mode), 0o600)
        self.assertEqual(self.disk()["pending"], {})
        self.assertEqual(self.disk()["tokens"]["refresh_token"], "fixture-refresh")
        with self.client.session_transaction() as cookie:
            serialized = json.dumps(dict(cookie))
        self.assertNotIn("fixture-access", serialized)
        self.assertNotIn("fixture-refresh", serialized)
        self.assertNotIn("code_verifier", serialized)
        for path in ("/status", "/calendars", "/events"):
            response = self.client.get(API_PATH + path)
            self.assertNotIn("fixture-access", response.get_data(as_text=True))
            self.assertNotIn("fixture-refresh", response.get_data(as_text=True))
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")

    def test_state_bound_to_browser_and_homey_auth_and_single_use(self):
        params = self.authorize()
        query = {"state": params["state"][0], "code": "fixture-code"}
        other = self.browser(auth_id="homey-browser-1")
        self.assertEqual(other.get(CALLBACK_PATH, query_string=query).status_code, 400)
        with self.client.session_transaction() as cookie:
            cookie["auth_id"] = "different-homey-record"
        self.assertEqual(self.client.get(CALLBACK_PATH, query_string=query).status_code, 400)
        with self.client.session_transaction() as cookie:
            cookie["auth_id"] = "homey-browser-1"
        self.assertEqual(self.client.get(CALLBACK_PATH, query_string=query).status_code, 303)
        self.assertEqual(self.client.get(CALLBACK_PATH, query_string=query).status_code, 400)
        self.assertEqual(len(self.google.calls), 1)

    def test_state_expiry_duplicate_arguments_denial_and_exchange_failure(self):
        params = self.authorize()
        data = self.disk()
        for pending in data["pending"].values():
            pending["expires_at"] = time.time() - 1
        self.save_disk(data)
        self.assertEqual(self.client.get(CALLBACK_PATH,
                                        query_string={"state": params["state"][0],
                                                      "code": "fixture-code"}).status_code, 400)
        params = self.authorize()
        state = params["state"][0]
        self.assertEqual(self.client.get(CALLBACK_PATH,
                                        query_string=[("state", state), ("state", state),
                                                      ("code", "fixture-code")]).status_code, 400)
        response = self.client.get(CALLBACK_PATH, query_string={
            "state": state, "error": "private provider detail", "error_description": "secret",
        })
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("private provider detail", response.get_data(as_text=True))
        self.assertEqual(self.disk()["pending"], {})
        self.assertFalse(self.google.calls)
        params = self.authorize()
        self.google.responses = [requests.ConnectionError("private request and credentials")]
        query = {"state": params["state"][0], "code": "fixture-code"}
        response = self.client.get(CALLBACK_PATH, query_string=query)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("private request", response.get_data(as_text=True))
        self.assertEqual(self.client.get(CALLBACK_PATH, query_string=query).status_code, 400)

    def test_calendar_selection_shared_and_persistent_across_registration(self):
        self.connect()
        self.assertEqual(self.selected().status_code, 200)
        recreated = self.make_app()
        another = self.browser(recreated, auth_id="other-household-browser")
        self.assertEqual(another.get(API_PATH + "/status").json["selected_calendars"],
                         ["family@example.invalid"])
        listed = another.get(API_PATH + "/calendars").json["calendars"]
        self.assertEqual(listed[0]["name"], "<script>Family</script>")
        self.assertTrue(listed[0]["selected"])
        self.assertEqual(self.google.calls[-1][2]["params"]["minAccessRole"], "reader")

    def test_selection_rejects_unknown_duplicate_unbounded_and_wrong_shape(self):
        self.connect()
        for payload in [
            {"calendar_ids": ["unknown"]}, {"calendar_ids": ["family@example.invalid"] * 2},
            {"calendar_ids": [str(number) for number in range(21)]},
            {"calendar_ids": "family@example.invalid"}, {"calendar_ids": [None]},
            {"calendar_ids": [""]}, {"calendar_ids": [], "extra": True}, [],
        ]:
            with self.subTest(payload=payload):
                response = self.client.put(API_PATH + "/calendars", json=payload,
                                           headers={"X-CSRF-Token": "fixture-csrf"})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.disk()["selected"], [])
        self.assertEqual(self.selected().status_code, 200)
        response = self.client.put(API_PATH + "/calendars", json={"calendar_ids": []},
                                   headers={"X-CSRF-Token": "fixture-csrf"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(API_PATH + "/events").json["events"], [])

    def test_events_read_only_query_all_day_timezone_cancelled_and_encoded_id(self):
        self.connect()
        self.assertEqual(self.selected(["other/+?#@example.invalid"]).status_code, 200)
        response = self.client.get(API_PATH + "/events")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json["events"]], ["event-2", "event-1"])
        self.assertTrue(response.json["events"][0]["all_day"])
        self.assertEqual(response.json["events"][0]["end"], "2026-12-25")
        self.assertEqual(response.json["events"][1]["summary"], "<img src=x onerror=alert(1)>")
        method, url, kwargs = self.google.calls[-1]
        self.assertEqual(method, "GET")
        self.assertIn("other%2F%2B%3F%23%40example.invalid/events", url)
        params = kwargs["params"]
        self.assertEqual(params["singleEvents"], "true")
        self.assertEqual(params["orderBy"], "startTime")
        self.assertEqual(params["showDeleted"], "false")
        self.assertIn("timeMin", params)
        self.assertIn("timeMax", params)

    def test_refresh_persists_and_retains_refresh_when_google_omits_it(self):
        self.connect()
        data = self.disk()
        data["tokens"]["expires_at"] = 0
        self.save_disk(data)
        self.assertEqual(self.client.get(API_PATH + "/calendars").status_code, 200)
        self.assertEqual(self.disk()["tokens"]["access_token"], "fixture-access-2")
        self.assertEqual(self.disk()["tokens"]["refresh_token"], "fixture-refresh")
        self.assertEqual(self.google.refresh_number, 1)
        self.assertEqual(self.client.get(API_PATH + "/calendars").status_code, 200)
        self.assertEqual(self.google.refresh_number, 1)

    def test_rotated_refresh_persisted_even_when_followup_api_fails(self):
        self.connect()
        data = self.disk()
        data["tokens"]["expires_at"] = 0
        self.save_disk(data)
        self.google.responses = [
            self.google.response(200, {"access_token": "rotated-access",
                                      "refresh_token": "rotated-refresh",
                                      "token_type": "Bearer", "expires_in": 3600}),
            self.google.response(503, {"error": "private provider detail"}),
        ]
        self.assertEqual(self.client.get(API_PATH + "/calendars").status_code, 502)
        self.assertEqual(self.disk()["tokens"]["refresh_token"], "rotated-refresh")

    def test_api_unauthorized_refreshes_once_and_revoked_grant_requires_reconnect(self):
        self.connect()
        self.google.responses = [self.google.response(401, {})]
        self.assertEqual(self.client.get(API_PATH + "/calendars").status_code, 200)
        self.assertEqual(self.google.refresh_number, 1)
        self.google.responses = [
            self.google.response(401, {}),
            self.google.response(400, {"error": "invalid_grant", "detail": "private"}),
        ]
        response = self.client.get(API_PATH + "/calendars")
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json["reconnect_required"])
        self.assertIsNone(self.disk()["tokens"])
        self.assertFalse(self.client.get(API_PATH + "/status").json["connected"])

    def test_missing_refresh_or_non_readonly_scope_never_replaces_connection(self):
        self.connect()
        original = self.disk()["tokens"]
        for extra in [
            {"scope": "https://www.googleapis.com/auth/calendar"},
            {"refresh_token": None},
            {"expires_in": True},
            {"expires_in": "3600"},
        ]:
            params = self.authorize()
            value = {"access_token": "new-fixture-access", "refresh_token": "new-fixture-refresh",
                     "token_type": "Bearer", "expires_in": 3600, "scope": " ".join(SCOPES), **extra}
            self.google.responses = [self.google.response(200, value)]
            response = self.client.get(CALLBACK_PATH,
                                       query_string={"state": params["state"][0], "code": "fixture-code"})
            self.assertEqual(response.status_code, 502)
            self.assertEqual(self.disk()["tokens"], original)
            self.assertEqual(self.disk()["pending"], {})

    def test_provider_failures_sanitized_redirects_not_followed(self):
        self.connect()
        for status, expected in [(302, 502), (403, 403), (404, 409), (429, 502), (500, 502)]:
            with self.subTest(status=status):
                self.google.responses = [self.google.response(status, {"error": "private provider detail"})]
                response = self.client.get(API_PATH + "/calendars")
                self.assertEqual(response.status_code, expected)
                self.assertNotIn("private provider detail", response.get_data(as_text=True))
                self.assertFalse(self.google.calls[-1][2]["allow_redirects"])
        response = requests.Response()
        response.status_code = 200
        response._content = b"not json"
        self.google.responses = [response]
        self.assertEqual(self.client.get(API_PATH + "/calendars").status_code, 502)

    def test_calendar_pagination_and_malformed_provider_data(self):
        self.connect()
        self.google.responses = [
            self.google.response(200, {"items": [self.google.calendars[0]], "nextPageToken": "next"}),
            self.google.response(200, {"items": [self.google.calendars[1]]}),
        ]
        response = self.client.get(API_PATH + "/calendars")
        self.assertEqual(len(response.json["calendars"]), 2)
        self.assertEqual(self.google.calls[-1][2]["params"]["pageToken"], "next")
        for value in ([], {"items": "not-a-list"}, {"items": [{"id": None, "summary": "Bad"}]}):
            self.google.responses = [self.google.response(200, value)]
            self.assertEqual(self.client.get(API_PATH + "/calendars").status_code, 502)

    def test_event_pagination_and_all_day_calendar_timezone(self):
        self.connect()
        self.selected()
        self.google.responses = [
            self.google.response(200, {"items": [self.google.event_items[0]],
                                      "nextPageToken": "events-next", "timeZone": "Pacific/Honolulu"}),
            self.google.response(200, {"items": [self.google.event_items[1]],
                                      "timeZone": "Pacific/Honolulu"}),
        ]
        response = self.client.get(API_PATH + "/events")
        self.assertEqual(response.status_code, 200)
        # 09:00 +01:00 precedes midnight in Honolulu on that calendar date.
        self.assertEqual([item["id"] for item in response.json["events"]], ["event-1", "event-2"])
        self.assertEqual(self.google.calls[-1][2]["params"]["pageToken"], "events-next")
        self.google.responses = [
            self.google.response(200, {"items": [], "nextPageToken": "repeat"}),
            self.google.response(200, {"items": [], "nextPageToken": "repeat"}),
        ]
        self.assertEqual(self.client.get(API_PATH + "/events").status_code, 502)

    def test_event_global_limit_and_invalid_dates(self):
        self.connect()
        self.selected([item["id"] for item in self.google.calendars])
        self.google.event_items = [
            {**self.google.event_items[0], "id": f"event-{index:02}"} for index in range(50)
        ]
        response = self.client.get(API_PATH + "/events")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json["events"]), 50)
        self.assertTrue(response.json["truncated"])
        for invalid_start in ({"dateTime": "2026-12-24T09:00:00"}, {"date": "not-a-date"}, None):
            self.google.event_items = [
                {**self.google.event_items[0], "start": invalid_start},
            ]
            self.assertEqual(self.client.get(API_PATH + "/events").status_code, 502)

    def test_event_window_validation_and_provider_bounds(self):
        self.connect()
        self.selected()
        response = self.client.get(API_PATH + "/events", query_string={
            "start": "2026-03-30T00:00:00+02:00", "end": "2026-05-04T00:00:00+02:00",
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["truncated"])
        params = self.google.calls[-1][2]["params"]
        self.assertEqual(params["timeMin"], "2026-03-30T00:00:00+02:00")
        self.assertEqual(params["timeMax"], "2026-05-04T00:00:00+02:00")
        response = self.client.get(API_PATH + "/events")
        self.assertEqual(response.json["window_days"], 7)
        for query in (
            "start=2026-01-01T00:00:00Z",
            "start=2026-01-01T00:00:00Z&end=2026-01-01T00:00:00Z",
            "start=2026-01-01T00:00:00Z&end=2026-03-01T00:00:00Z",
            "start=2026-01-01&end=2026-01-02",
            "start=2026-01-01T00:00:00&end=2026-01-02T00:00:00Z",
            "start=2026-02-30T00:00:00Z&end=2026-03-01T00:00:00Z",
            "start=2026-01-01T00:00:00Z&start=2026-01-02T00:00:00Z&end=2026-01-03T00:00:00Z",
            "start=2026-01-01T00:00:00Z&end=2026-01-02T00:00:00Z&extra=1",
        ):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(API_PATH + "/events?" + query).status_code, 400)

    def test_event_cap_signals_provider_next_page(self):
        self.connect()
        self.selected()
        self.google.responses = [self.google.response(200, {
            "items": [{**self.google.event_items[0], "id": str(i)} for i in range(50)],
            "nextPageToken": "more",
        })]
        response = self.client.get(API_PATH + "/events")
        self.assertEqual(len(response.json["events"]), 50)
        self.assertTrue(response.json["truncated"])

    def test_empty_event_summary_is_busy_without_discarding_other_events(self):
        self.connect()
        self.selected()
        self.google.event_items[0]["summary"] = ""
        response = self.client.get(API_PATH + "/events")
        self.assertEqual(response.status_code, 200)
        summaries = {event["id"]: event["summary"] for event in response.json["events"]}
        self.assertEqual(summaries, {"event-1": "Busy", "event-2": "Holiday"})
        self.google.event_items[0]["summary"] = None
        self.assertEqual(self.client.get(API_PATH + "/events").status_code, 502)

    def test_private_file_permissions_symlink_and_corruption_fail_closed(self):
        self.connect()
        original = self.token_path.read_text()
        self.token_path.chmod(0o644)
        self.assertEqual(self.client.get(API_PATH + "/status").status_code, 503)
        self.token_path.chmod(0o600)
        self.token_path.write_text("not json secret")
        response = self.client.get(API_PATH + "/status")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret", response.get_data(as_text=True))
        self.token_path.write_text(original)
        target = self.runtime / "target.json"
        self.token_path.rename(target)
        self.token_path.symlink_to(target.name)
        self.assertEqual(self.client.get(API_PATH + "/status").status_code, 503)
        self.assertEqual(target.read_text(), original)
        self.runtime.chmod(0o755)
        self.assertEqual(self.client.get(API_PATH + "/status").status_code, 503)
        self.runtime.chmod(0o700)

    def test_disconnect_clears_shared_credentials_selection_and_pending_without_google_write(self):
        self.connect()
        self.selected()
        self.authorize()
        before = len(self.google.calls)
        response = self.client.delete(API_PATH + "/connection",
                                      headers={"X-CSRF-Token": "fixture-csrf"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.google.calls), before)
        data = self.disk()
        self.assertIsNone(data["tokens"])
        self.assertEqual(data["selected"], [])
        self.assertEqual(data["pending"], {})
        self.assertFalse(self.browser(auth_id="other-browser").get(API_PATH + "/status").json["connected"])

    def test_configuration_change_requires_reauthorization(self):
        self.connect()
        app = self.make_app({"GOOGLE_CLIENT_ID": "other-fixture.apps.googleusercontent.com"})
        browser = self.browser(app)
        self.assertFalse(browser.get(API_PATH + "/status").json["connected"])
        self.assertEqual(browser.get(API_PATH + "/calendars").status_code, 409)

    def test_real_transport_disables_environment_proxy_and_has_fixed_google_hosts(self):
        client = GoogleCalendarClient("fixture", "fixture", self.config["GOOGLE_REDIRECT_URI"])
        self.assertFalse(client.http.trust_env)
        with patch.object(client.http, "request", side_effect=requests.Timeout("private token URL")) as call:
            with self.assertRaisesRegex(Exception, "temporarily unreachable"):
                client.tokens({"grant_type": "authorization_code", "code": "fixture"})
        self.assertEqual(call.call_args.args[:2], ("POST", "https://oauth2.googleapis.com/token"))
        self.assertFalse(call.call_args.kwargs["allow_redirects"])

    @unittest.skipUnless(shutil.which("node"), "Node is required for isolated UI execution")
    def test_ui_renders_untrusted_text_and_csrf_and_rejects_unsafe_authorization_url(self):
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
global.setTimeout = () => 1;
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : ["2026-12-29T12:00:00"])); }
};
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, handler) { this.listeners[key] = handler; }
  querySelector() { return null; }
  set innerHTML(value) { throw new Error("Unsafe HTML rendering"); }
}
const card = new Element("article");
global.document = {
  body: { dataset: { csrf: "ui-fixture-csrf" } },
  querySelector: () => card,
  createElement: (tag) => new Element(tag),
  addEventListener() {},
};
let connected = true;
let selected = ["family"];
let authorization = "https://evil.example.invalid/authorize";
let destination = null;
const calls = [];
global.window = { location: { assign: (url) => { destination = url; } } };
global.fetch = async (url, options) => {
  calls.push({ url, options });
  let data;
  if (url.endsWith("/status")) data = { connected, selected_calendars: selected };
  if (url.endsWith("/calendars")) data = { calendars: [
    { id: "family", name: "<script>calendar</script>", selected: true },
  ] };
  if (url.includes("/events?")) data = { events: [
    { summary: "<img src=x onerror=alert(1)>", location: "<b>location</b>",
      start: "2026-12-29", end: "2026-12-30", all_day: true },
  ] };
  if (url.endsWith("/connection")) { connected = false; data = { connected: false }; }
  if (url.endsWith("/authorize")) data = { authorization_url: authorization };
  assert.ok(data, "Unexpected UI route");
  return { ok: true, json: async () => data };
};
const nodes = () => {
  const result = [];
  const visit = (node) => {
    result.push(node);
    for (const child of node.children || []) visit(child);
  };
  visit(card);
  return result;
};
const button = (label) => nodes().find((node) => node.tag === "button" && node.textContent === label);
(async () => {
  eval(fs.readFileSync("static/calendar.js", "utf8"));
  await new Promise((resolve) => setImmediate(resolve));
  assert.ok(nodes().some((node) => node.textContent === "<script>calendar</script>"));
  assert.ok(nodes().some((node) => node.textContent === "<img src=x onerror=alert(1)>"));
  assert.ok(nodes().some((node) => node.textContent === "<b>location</b>"));
  const disclosure = nodes().find((node) => node.tag === "details");
  assert.equal(disclosure.open, false);
  assert.equal(disclosure.children[0].tag, "summary");
  assert.ok(disclosure.children.includes(button("Save shared calendars")));
  assert.ok(disclosure.children.includes(button("Disconnect from dashboard")));
  assert.ok(!disclosure.children.includes(button("Refresh events")));
  assert.ok(card.children.indexOf(card.children.find((node) => node.className === "calendar-scroll")) <
    card.children.indexOf(card.children.find((node) => node.children.includes(disclosure))));
  await button("Save shared calendars").listeners.click();
  const save = calls.find((call) => call.options.method === "PUT");
  assert.equal(save.options.headers["X-CSRF-Token"], "ui-fixture-csrf");
  assert.deepEqual(JSON.parse(save.options.body), { calendar_ids: ["family"] });
  assert.equal(save.options.credentials, "same-origin");
  await button("Disconnect from dashboard").listeners.click();
  await button("Connect Google Calendar (read-only)").listeners.click();
  assert.equal(destination, null);
  assert.ok(nodes().some((node) => node.textContent === "Google authorization address is invalid."));
  authorization = "https://accounts.google.com/o/oauth2/v2/auth?state=fixture";
  await button("Connect Google Calendar (read-only)").listeners.click();
  assert.equal(destination, authorization);
  for (const call of calls.filter((call) => call.options.method)) {
    assert.equal(call.options.headers["X-CSRF-Token"], "ui-fixture-csrf");
  }
  connected = true;
  selected = [];
  eval(fs.readFileSync("static/calendar.js", "utf8"));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(nodes().find((node) => node.tag === "details").open, true);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                                cwd=Path(__file__).resolve().parent.parent, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node is required for isolated UI execution")
    def test_ui_three_weeks_local_boundaries_navigation_and_stale_responses(self):
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const RealDate = Date;
let now = "2026-12-29T12:00:00";
let dateTimer;
global.setTimeout = (callback) => { dateTimer = callback; return 1; };
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [now])); }
};
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, handler) { this.listeners[key] = handler; }
  querySelector() { return null; }
  set innerHTML(value) { throw new Error("Unsafe HTML rendering"); }
}
const card = new Element("article");
global.document = { body: { dataset: {} }, querySelector: () => card,
  createElement: (tag) => new Element(tag), addEventListener() {} };
global.window = { location: { assign() {} } };
const requests = [];
const result = (data) => ({ ok: true, json: async () => data });
global.fetch = async (url) => {
  if (url.endsWith("/status")) return result({ connected: true, selected_calendars: ["family"] });
  if (url.endsWith("/calendars")) return result({ calendars: [] });
  if (url.includes("/events?")) return new Promise((resolve) => requests.push({ url, resolve }));
  throw new Error(url);
};
const tick = () => new Promise((resolve) => setImmediate(resolve));
const nodes = () => {
  const all = [];
  const visit = (n) => { all.push(n); for (const child of n.children || []) visit(child); };
  visit(card); return all;
};
const button = (label) => nodes().find((n) => n.tag === "button" && n.textContent === label);
const day = (label) => nodes().find((n) => n.className && n.className.startsWith("calendar-day") &&
  n.children[0].textContent === label);
const text = (node) => [node.textContent, ...(node.children || []).flatMap(text)].filter(Boolean);
const respond = (index, events = [], truncated = false) =>
  requests[index].resolve(result({ events, truncated, limit: 50 }));
(async () => {
  eval(fs.readFileSync("static/calendar.js", "utf8"));
  await tick();
  const query = new URL(requests[0].url, "http://localhost").searchParams;
  assert.equal(query.get("start"), new RealDate(2026, 11, 28).toISOString());
  assert.equal(query.get("end"), new RealDate(2027, 0, 18).toISOString());
  assert.equal(nodes().filter((n) => n.className === "calendar-week").length, 3);
  assert.equal(nodes().filter((n) => n.className && n.className.startsWith("calendar-day")).length, 21);
  assert.ok(day("Tuesday 29 Dec"));
  assert.equal(day("Tuesday 29 Dec")["aria-current"], "date");
  assert.ok(text(day("Tuesday 29 Dec")).includes("Today"));
  assert.ok(nodes().some((n) => n.textContent === "Week 53"));
  assert.ok(nodes().some((n) => n.textContent === "Week 1"));
  const next = button("Next week").listeners.click();
  await tick();
  respond(1, [{ summary: "January", start: "2027-01-05", end: "2027-01-06", all_day: true }], true);
  await next;
  respond(0, [{ summary: "Stale", start: "2026-12-29", end: "2026-12-30", all_day: true }]);
  await tick();
  assert.ok(nodes().some((n) => n.textContent === "January"));
  assert.ok(!nodes().some((n) => n.textContent === "Stale"));
  assert.ok(nodes().some((n) => n.textContent && n.textContent.includes("more events may be missing")));
  const today = button("Today").listeners.click();
  await tick();
  respond(2, [
    { summary: "Holiday", start: "2026-12-29", end: "2026-12-31", all_day: true },
    { summary: "Overnight", start: new RealDate(2026, 11, 30, 23).toISOString(),
      end: new RealDate(2026, 11, 31, 0).toISOString(), all_day: false },
  ]);
  await today;
  assert.ok(text(day("Tuesday 29 Dec")).includes("Holiday"));
  assert.ok(text(day("Wednesday 30 Dec")).includes("Holiday"));
  assert.ok(!text(day("Thursday 31 Dec")).includes("Holiday"));
  assert.ok(text(day("Wednesday 30 Dec")).includes("Overnight"));
  assert.ok(!text(day("Thursday 31 Dec")).includes("Overnight"));
  assert.equal(day("Monday 28 Dec").children[1].children.length, 0);
  now = "2024-02-15T12:00:00";
  const leap = button("Today").listeners.click();
  await tick();
  respond(3);
  await leap;
  assert.ok(day("Thursday 29 Feb"));
  assert.ok(nodes().some((n) => n.textContent === "Week 9"));
  const leapQuery = new URL(requests[3].url, "http://localhost").searchParams;
  assert.equal(leapQuery.get("start"), new RealDate(2024, 1, 12).toISOString());
  assert.equal(leapQuery.get("end"), new RealDate(2024, 2, 4).toISOString());
  now = "2024-03-15T12:00:00";
  const dst = button("Today").listeners.click();
  await tick();
  respond(4, [{ summary: "Spans days", start: new RealDate(2024, 2, 30, 23).toISOString(),
    end: new RealDate(2024, 3, 1, 1).toISOString(), all_day: false }]);
  await dst;
  const dstQuery = new URL(requests[4].url, "http://localhost").searchParams;
  assert.equal(dstQuery.get("start"), new RealDate(2024, 2, 11).toISOString());
  assert.equal(dstQuery.get("end"), new RealDate(2024, 3, 1).toISOString());
  assert.ok(text(day("Saturday 30 Mar")).includes("Spans days"));
  assert.ok(text(day("Sunday 31 Mar")).includes("Spans days"));
  now = "2024-03-18T00:01:00";
  dateTimer();
  await tick();
  const rollover = new URL(requests[5].url, "http://localhost").searchParams;
  assert.equal(rollover.get("start"), new RealDate(2024, 2, 18).toISOString());
  respond(5);
  await tick();
  assert.equal(day("Monday 18 Mar")["aria-current"], "date");
  assert.ok(!day("Friday 15 Mar"));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        for zone in ("Europe/Amsterdam", "America/Los_Angeles", "Pacific/Kiritimati"):
            with self.subTest(zone=zone):
                result = subprocess.run(
                    ["node", "-e", script], capture_output=True, text=True,
                    cwd=Path(__file__).resolve().parent.parent, timeout=10,
                    env={**os.environ, "TZ": zone},
                )
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
