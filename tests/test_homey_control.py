import copy
import hashlib
import json
import os
import re
import secrets
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import psycopg
import requests
from flask import Flask, request, session
from psycopg import sql
from psycopg.conninfo import make_conninfo

from homey_control import HomeyControlStore, register_homey_control


class MemoryControlStore:
    def __init__(self):
        self.data = None
        self.pending = {}
        self.choices = {}

    @contextmanager
    def locked(self):
        yield

    def load(self):
        return copy.deepcopy(self.data)

    def save(self, data):
        self.data = copy.deepcopy(data)

    def add_pending(self, state, browser, auth, expires):
        self.pending = {key: value for key, value in self.pending.items() if value[2] >= time.time()}
        self.pending[state] = (browser, auth, expires)

    def consume_pending(self, state):
        return self.pending.pop(state, None)

    def favorites(self, homey):
        return copy.deepcopy(self.choices.get(homey, {"devices": [], "flows": []}))

    def save_favorites(self, homey, data):
        self.choices[homey] = copy.deepcopy(data)


class Provider(BaseHTTPRequestHandler):
    calls = []
    deny = None
    local_url = None
    redirect_path = None
    omit_refresh = False
    invalid_write_response = False
    reject_once = None

    def log_message(self, *args):
        pass

    def respond(self):
        size = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(size).decode()
        self.calls.append((self.command, self.path, self.headers.get("Authorization"), body))
        if self.redirect_path and self.redirect_path in self.path:
            self.send_response(302)
            self.send_header("Location", self.server.base + "/unexpected")
            self.end_headers()
            return
        if self.reject_once and self.reject_once in self.path:
            Provider.reject_once = None
            self.send_response(401)
            self.end_headers()
            return
        if self.deny and self.deny in self.path:
            self.send_response(403)
            self.end_headers()
            return
        path = urlsplit(self.path).path
        if self.command == "PUT" and self.invalid_write_response:
            data = b"not-json"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/oauth2/token":
            form = parse_qs(body)
            grant = form.get("grant_type")
            valid = (grant == ["authorization_code"] and set(form) == {"grant_type", "code"}
                     and len(form["code"]) == 1) or (
                         grant == ["refresh_token"] and set(form) == {"grant_type", "refresh_token"}
                         and len(form["refresh_token"]) == 1)
            if not valid:
                self.send_response(400)
                self.end_headers()
                return
        responses = {
            "/oauth2/token": {"access_token": "write-access", "refresh_token": "write-refresh", "expires_in": 3600},
            "/user/me": {"_id": "account", "homeys": [{"_id": "house", "localUrlSecure": self.local_url or self.server.base}]},
            "/delegation/token": "delegation",
            "/api/manager/users/login": "write-session",
            "/api/manager/devices/device": {
                "lamp": {"id": "lamp", "name": "<lamp>", "class": "light", "available": True,
                         "capabilities": ["onoff", "dim"], "capabilitiesObj": {"onoff": {"value": True}, "dim": {"value": 0.5}}},
                "lock": {"id": "lock", "name": "Lock", "class": "lock", "capabilities": ["onoff"]},
            },
            "/api/manager/flow/flow": {
                "run": {"id": "run", "name": "Run", "enabled": True, "triggerable": True},
                "disabled": {"id": "disabled", "name": "Disabled", "enabled": False, "triggerable": True},
            },
            "/api/manager/flow/advancedflow": {},
        }
        if path == "/oauth2/token" and self.omit_refresh and form.get("grant_type") == ["refresh_token"]:
            del responses[path]["refresh_token"]
        data = json.dumps(responses.get(path, None)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = respond
    do_POST = respond
    do_PUT = respond


class ControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        cls.server.base = "http://127.0.0.1:" + str(cls.server.server_port)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def setUp(self):
        Provider.calls = []
        Provider.deny = None
        Provider.local_url = None
        Provider.redirect_path = None
        Provider.omit_refresh = False
        Provider.invalid_write_response = False
        Provider.reject_once = None
        self.store = MemoryControlStore()
        store_patch = patch("homey_control.HomeyControlStore", return_value=self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        app = Flask(__name__, root_path=os.path.join(os.getcwd(), "static"))
        app.secret_key = "test-key"
        app.config.update(TESTING=True, HOMEY_CLIENT_ID="read-client",
                          HOMEY_CONTROL_CLIENT_ID="write-client",
                          HOMEY_CONTROL_CLIENT_SECRET="write-secret",
                          HOMEY_CONTROL_REDIRECT_URI="https://dashboard.example/homey-control/callback",
                          DATABASE_URL="postgresql://test.invalid/homeautomat",
                          HOMEY_CONTROL_TEST_CLOUD_URL=self.server.base)
        self.record = SimpleNamespace(account_id="account", selected_homey_id="house",
                                      tokens=SimpleNamespace(access_token="read-token"))
        register_homey_control(app, lambda: ("browser-auth", self.record) if session.get("signed") else (None, None),
                               lambda: bool(session.get("csrf")) and session["csrf"] == request.headers.get("X-CSRF-Token"))
        self.app, self.client = app, app.test_client()
        self.headers = {"X-CSRF-Token": "csrf"}
        with self.client.session_transaction() as s:
            s["signed"], s["csrf"] = True, "csrf"

    def connect_start(self):
        response = self.client.post("/homey-control/connect", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        url = urlsplit(response.json["url"])
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("http", urlsplit(self.server.base).netloc, "/oauth2/authorise"))
        params = parse_qs(url.query)
        self.assertEqual(set(params), {"response_type", "client_id", "redirect_uri", "state"})
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["client_id"], ["write-client"])
        self.assertEqual(params["redirect_uri"], ["https://dashboard.example/homey-control/callback"])
        self.assertEqual(len(params["state"]), 1)
        return params["state"][0]

    def connect(self):
        state = self.connect_start()
        result = self.client.get("/homey-control/callback", query_string={"state": state, "code": "code"})
        self.assertEqual(result.status_code, 303)
        return state

    def select(self):
        return self.client.post("/homey-control/favorites", headers=self.headers,
                                json={"devices": ["lamp"], "flows": ["flow:run"]})

    def test_setup_auth_csrf_and_client_isolation(self):
        with self.client.session_transaction() as s:
            s.clear()
        self.assertEqual(self.client.get("/homey-control/status").status_code, 401)
        self.assertEqual(self.client.get("/homey-control/callback").status_code, 401)
        with self.client.session_transaction() as s:
            s["signed"], s["csrf"] = True, "csrf"
        self.assertEqual(self.client.post("/homey-control/connect").status_code, 403)
        self.app.config["HOMEY_CONTROL_CLIENT_ID"] = "read-client"
        self.assertEqual(self.client.get("/homey-control/status").json["status"], "setup_required")
        self.app.config["HOMEY_CONTROL_CLIENT_ID"] = "write-client"
        self.connect()
        token_call = next(call for call in Provider.calls if call[1] == "/oauth2/token")
        self.assertEqual(parse_qs(token_call[3]), {"grant_type": ["authorization_code"], "code": ["code"]})
        self.assertTrue(token_call[2].startswith("Basic "))
        self.assertEqual(self.client.get("/homey-control/status").json["status"], "connected")
        self.assertTrue(all(call[2] != "Bearer read-token" for call in Provider.calls))
        self.assertEqual(self.store.data["tokens"]["refresh"], "write-refresh")
        response = self.client.get("/homey-control/catalog")
        self.assertNotIn(b"write-session", response.data)
        self.assertNotIn(b"write-access", response.data)
        self.assertEqual([x["id"] for x in response.json["devices"]], ["lamp"])
        self.assertEqual([x["id"] for x in response.json["flows"]], ["run"])

    def test_state_single_use_browser_binding_and_expiry(self):
        state = self.connect_start()
        other = self.app.test_client()
        with other.session_transaction() as s:
            s["signed"], s["csrf"] = True, "csrf"
        self.assertEqual(other.get("/homey-control/callback", query_string={"state": state, "code": "x"}).status_code, 400)
        self.assertEqual(self.client.get("/homey-control/callback", query_string={"state": state, "code": "x"}).status_code, 400)
        state = self.connect_start()
        digest = hashlib.sha256(state.encode()).hexdigest()
        browser, auth, _ = self.store.pending[digest]
        self.store.pending[digest] = (browser, auth, time.time() - 1)
        self.assertEqual(self.client.get("/homey-control/callback", query_string={"state": state, "code": "x"}).status_code, 400)
        state = self.connect()
        self.assertEqual(self.client.get("/homey-control/callback", query_string={"state": state, "code": "x"}).status_code, 400)

    def test_allowlist_actions_requests_and_input_validation(self):
        self.connect()
        self.assertEqual(self.client.post("/homey-control/device/lamp", headers=self.headers, json={"capability": "onoff", "value": False}).status_code, 403)
        self.assertEqual(self.select().status_code, 200)
        for body in ({"capability": "onoff", "value": 1}, {"capability": "dim", "value": True},
                     {"capability": "dim", "value": 1.1}, {"capability": "locked", "value": False}):
            self.assertEqual(self.client.post("/homey-control/device/lamp", headers=self.headers, json=body).status_code, 400)
        self.assertEqual(self.client.post("/homey-control/device/lamp", json={"capability": "onoff", "value": False}).status_code, 403)
        self.assertEqual(self.client.post("/homey-control/device/lamp", headers=self.headers, json={"capability": "onoff", "value": False}).status_code, 200)
        write = [x for x in Provider.calls if x[0] == "PUT"][-1]
        self.assertEqual(write[1:], ("/api/manager/devices/device/lamp/capability/onoff", "Bearer write-session", '{"value": false}'))
        self.assertEqual(self.client.post("/homey-control/flow/flow/run", headers=self.headers, json={}).status_code, 200)
        self.assertIn(("POST", "/api/manager/flow/flow/run/trigger", "Bearer write-session", ""), Provider.calls)
        self.assertEqual(self.client.post("/homey-control/flow/flow/disabled", headers=self.headers, json={}).status_code, 403)
        self.assertEqual(self.client.post("/homey-control/favorites", headers=self.headers,
                                          json={"devices": ["lock"], "flows": []}).status_code, 400)

    def test_permission_identity_and_local_url_fail_closed(self):
        self.connect()
        self.record.account_id = "other"
        self.assertEqual(self.client.get("/homey-control/catalog").status_code, 403)
        self.record.account_id = "account"
        Provider.deny = "/api/manager/devices/device"
        self.assertEqual(self.client.get("/homey-control/catalog").status_code, 403)
        Provider.deny = None
        Provider.local_url = "https://evil.example"
        self.assertEqual(self.client.get("/homey-control/catalog").status_code, 503)
        Provider.local_url = None
        Provider.redirect_path = "/api/manager/devices/device"
        self.assertEqual(self.client.get("/homey-control/catalog").status_code, 502)
        self.assertFalse(any(call[1] == "/unexpected" for call in Provider.calls))

    def test_homey_session_is_reused_and_renewed_when_rejected(self):
        self.connect()
        self.assertEqual(self.client.get("/homey-control/catalog").status_code, 200)
        Provider.calls.clear()
        self.assertEqual(self.client.get("/homey-control/devices").status_code, 200)
        self.assertEqual([call[1] for call in Provider.calls], ["/api/manager/devices/device"])
        Provider.calls.clear()
        Provider.reject_once = "/api/manager/devices/device"
        self.assertEqual(self.client.get("/homey-control/devices").status_code, 200)
        self.assertEqual(sum(call[1] == "/api/manager/users/login" for call in Provider.calls), 1)
        self.record.account_id = "other"
        self.assertEqual(self.client.get("/homey-control/devices").status_code, 403)

    def test_expired_control_access_is_refreshed_and_favorites_persist(self):
        self.connect()
        self.assertEqual(self.select().status_code, 200)
        self.store.data["tokens"]["expires"] = time.time() - 1
        Provider.calls.clear()
        response = self.client.get("/homey-control/catalog")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["favorites"], {"devices": ["lamp"], "flows": ["flow:run"]})
        refresh = [x for x in Provider.calls if x[1] == "/oauth2/token"]
        self.assertEqual(len(refresh), 1)
        self.assertEqual(parse_qs(refresh[0][3]), {"grant_type": ["refresh_token"], "refresh_token": ["write-refresh"]})

    def test_secure_local_host_validation(self):
        self.connect()
        original_request = requests.Session.request
        captured = []

        def fake_request(http, method, url, **kwargs):
            if url.startswith(self.server.base + "/"):
                return original_request(http, method, url, **kwargs)
            captured.append(url)
            return SimpleNamespace(status_code=403)

        with patch.object(requests.Session, "request", fake_request):
            for address in ("https://192-168-1-100.homey.homeylocal.com",
                            "https://my-homey.homey.homeylocal.com",
                            "https://my-homey.homey.homeylocal.com:443/",
                            "http://127.0.0.2:1234"):
                with self.subTest(address=address):
                    Provider.local_url = address
                    captured.clear()
                    self.assertEqual(self.client.get("/homey-control/catalog").status_code, 403)
                    self.assertEqual(len(captured), 1)
                    self.assertEqual(urlsplit(captured[0]).hostname, urlsplit(address).hostname)
            for address in ("http://my-homey.homey.homeylocal.com",
                            "https://my-homey.homey.homeylocal.com.evil.example",
                            "https://@my-homey.homey.homeylocal.com",
                            "https://my-homey.homey.homeylocal.com:444",
                            "https://my-homey.homey.homeylocal.com/path",
                            "https://my-homey.homey.homeylocal.com?query=x"):
                with self.subTest(address=address):
                    Provider.local_url = address
                    captured.clear()
                    self.assertEqual(self.client.get("/homey-control/catalog").status_code, 503)
                    self.assertFalse(captured)

    def test_refresh_response_can_omit_new_refresh_token(self):
        self.connect()
        self.store.data["tokens"]["expires"] = time.time() - 1
        Provider.omit_refresh = True
        self.assertEqual(self.client.get("/homey-control/catalog").status_code, 200)
        tokens = self.store.data["tokens"]
        self.assertEqual(tokens["refresh"], "write-refresh")

    def test_unconfirmed_write_does_not_claim_failure(self):
        self.connect()
        self.assertEqual(self.select().status_code, 200)
        Provider.invalid_write_response = True
        response = self.client.post("/homey-control/device/lamp", headers=self.headers,
                                    json={"capability": "onoff", "value": False})
        self.assertEqual(response.status_code, 502)
        self.assertIn("may have completed", response.json["error"])
        self.assertNotIn("failed", response.json["error"].lower())

    def test_missing_and_unavailable_database_fail_closed(self):
        self.app.config["DATABASE_URL"] = None
        self.assertEqual(self.client.get("/homey-control/status").json["status"], "setup_required")
        self.assertEqual(self.client.post("/homey-control/connect", headers=self.headers).status_code, 503)
        self.app.config["DATABASE_URL"] = "postgresql://test.invalid/homeautomat"
        with patch.object(self.store, "load", side_effect=psycopg.OperationalError("private database detail")):
            response = self.client.get("/homey-control/status")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"private database detail", response.data)


class PostgresControlStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ.get("HOMEY_TEST_DATABASE_URL")
        if not dsn:
            raise unittest.SkipTest("Set HOMEY_TEST_DATABASE_URL to an isolated disposable PostgreSQL database.")
        cls.admin_dsn = dsn
        cls.schema = "homey_control_test_" + secrets.token_hex(8)
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.dsn = make_conninfo(dsn, options=f"-c search_path={cls.schema}")
        try:
            with psycopg.connect(cls.dsn) as connection:
                connection.execute((Path(__file__).parent.parent / "schema.sql").read_text())
        except Exception:
            with psycopg.connect(dsn, autocommit=True) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema)))
            raise

    @classmethod
    def tearDownClass(cls):
        with psycopg.connect(cls.admin_dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema)))

    def setUp(self):
        with psycopg.connect(self.dsn) as connection:
            connection.execute(
                "TRUNCATE home_controller_homey_credentials, home_controller_homey_pending, home_controller_homey_favorites"
            )
        self.app = SimpleNamespace(config={"DATABASE_URL": self.dsn})

    def test_persistence_single_use_and_restricted_public_access(self):
        credentials = {"account": "account", "tokens": {"access": "fixture", "refresh": "fixture-refresh", "expires": 123}}
        selections = {"devices": ["lamp"], "flows": ["flow:run"]}
        first = HomeyControlStore(self.app)
        with first.locked():
            first.save(credentials)
            first.add_pending("hash", "browser", "auth", time.time() + 300)
            first.save_favorites("house", selections)
        second = HomeyControlStore(self.app)
        with second.locked():
            self.assertEqual(second.load(), credentials)
            self.assertEqual(second.favorites("house"), selections)
            self.assertEqual(second.favorites("other"), {"devices": [], "flows": []})
            self.assertEqual(second.consume_pending("hash")[:2], ("browser", "auth"))
            self.assertIsNone(second.consume_pending("hash"))
        with psycopg.connect(self.dsn) as connection:
            public_access = connection.execute(
                """SELECT c.relname, a.privilege_type
                   FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                   CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
                   WHERE n.nspname = current_schema() AND a.grantee = 0
                     AND c.relname = ANY(%s)""",
                (["home_controller_homey_credentials", "home_controller_homey_pending", "home_controller_homey_favorites"],),
            ).fetchall()
        self.assertEqual(public_access, [])

    def test_controller_tables_use_consistent_names(self):
        schema = (Path(__file__).parent.parent / "schema.sql").read_text()
        with psycopg.connect(self.dsn) as connection:
            connection.execute(schema)
            rows = connection.execute(
                """SELECT table_name FROM information_schema.tables
                   WHERE table_schema = current_schema()
                   AND (table_name LIKE 'home_controller_%' OR table_name LIKE 'homey_control_%')"""
            ).fetchall()
        self.assertEqual({row[0] for row in rows}, {
            "home_controller_layout", "home_controller_homey_credentials",
            "home_controller_homey_pending", "home_controller_homey_favorites",
        })

    def test_documented_roles_restrict_controller_tables(self):
        readme = (Path(__file__).parent.parent / "README.md").read_text()
        match = re.search(
            r"```sql\n(GRANT CONNECT ON DATABASE homeautomat TO homeautomat;.*?)```",
            readme, re.DOTALL,
        )
        self.assertIsNotNone(match, "Missing database-role SQL in README.md")
        role_sql = match.group(1)
        reader = "homeautomat_reader_test_" + secrets.token_hex(6)
        writer = "homeautomat_writer_test_" + secrets.token_hex(6)
        with psycopg.connect(self.dsn, autocommit=True) as connection:
            is_superuser, database = connection.execute(
                "SELECT rolsuper, current_database() FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if not is_superuser:
                self.skipTest("Temporary role test requires a superuser on the disposable database.")
            role_sql = role_sql.replace("DATABASE homeautomat ", 'DATABASE "' + database.replace('"', '""') + '" ')
            role_sql = role_sql.replace("SCHEMA public ", 'SCHEMA "' + self.schema + '" ')
            role_sql = re.sub(r"\bhomeautomat_read\b", reader, role_sql)
            role_sql = re.sub(r"\bhomeautomat\b", writer, role_sql)
            created = []
            try:
                for role in (writer, reader):
                    connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
                    created.append(role)
                connection.execute(role_sql)
                for table in (
                    "home_controller_layout", "home_controller_homey_credentials",
                    "home_controller_homey_pending", "home_controller_homey_favorites",
                ):
                    self.assertFalse(connection.execute(
                        "SELECT has_table_privilege(%s, %s, 'SELECT')", (reader, table)
                    ).fetchone()[0], table)
                    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                        self.assertTrue(connection.execute(
                            "SELECT has_table_privilege(%s, %s, %s)", (writer, table, privilege)
                        ).fetchone()[0], (table, privilege))
                for table in ("homey_observer_current", "homey_observer_history",
                              "homey_observer_streams", "homey_observer_gaps"):
                    self.assertTrue(connection.execute(
                        "SELECT has_table_privilege(%s, %s, 'SELECT')", (reader, table)
                    ).fetchone()[0], table)
                    for privilege in ("INSERT", "UPDATE", "DELETE"):
                        self.assertFalse(connection.execute(
                            "SELECT has_table_privilege(%s, %s, %s)", (reader, table, privilege)
                        ).fetchone()[0], (table, privilege))
                writer_dsn = make_conninfo(
                    self.dsn, options=f"-c search_path={self.schema} -c role={writer}"
                )
                writer_store = HomeyControlStore(SimpleNamespace(config={"DATABASE_URL": writer_dsn}))
                with writer_store.locked():
                    writer_store.save({"tokens": {"refresh": "fixture"}})
                    self.assertEqual(writer_store.load()["tokens"]["refresh"], "fixture")
                connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(reader)))
                try:
                    connection.execute("SELECT * FROM homey_observer_current").fetchall()
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        connection.execute("DELETE FROM homey_observer_current WHERE false")
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        connection.execute("SELECT * FROM home_controller_homey_credentials")
                finally:
                    connection.execute("RESET ROLE")
            finally:
                for role in created:
                    connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                    connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))

    def test_separate_instances_serialize_token_updates(self):
        first, second = HomeyControlStore(self.app), HomeyControlStore(self.app)
        started, acquired = threading.Event(), threading.Event()
        errors = []

        def worker():
            try:
                started.set()
                with second.locked():
                    acquired.set()
            except Exception as exc:
                errors.append(exc)

        with first.locked():
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(acquired.wait(0.2))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(acquired.is_set())

    def test_writes_remain_committed_if_later_operation_fails(self):
        store = HomeyControlStore(self.app)
        with self.assertRaisesRegex(RuntimeError, "provider unavailable"):
            with store.locked():
                store.save({"tokens": {"refresh": "rotated"}})
                raise RuntimeError("provider unavailable")
        other = HomeyControlStore(self.app)
        with other.locked():
            self.assertEqual(other.load()["tokens"]["refresh"], "rotated")

    def test_routes_use_postgres_and_survive_app_restart(self):
        Provider.calls = []
        Provider.deny = None
        Provider.local_url = None
        Provider.redirect_path = None
        Provider.omit_refresh = False
        Provider.invalid_write_response = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        server.base = "http://127.0.0.1:" + str(server.server_port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def browser():
            app = Flask(__name__)
            app.secret_key = "fixture"
            app.config.update(
                TESTING=True, DATABASE_URL=self.dsn, HOMEY_CLIENT_ID="read-client",
                HOMEY_CONTROL_CLIENT_ID="write-client", HOMEY_CONTROL_CLIENT_SECRET="write-secret",
                HOMEY_CONTROL_REDIRECT_URI="https://dashboard.example/homey-control/callback",
                HOMEY_CONTROL_TEST_CLOUD_URL=server.base,
            )
            record = SimpleNamespace(account_id="account", selected_homey_id="house")
            register_homey_control(app, lambda: ("browser-auth", record),
                                   lambda: request.headers.get("X-CSRF-Token") == "fixture")
            return app.test_client()

        client = browser()
        headers = {"X-CSRF-Token": "fixture"}
        response = client.post("/homey-control/connect", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)
        state = parse_qs(urlsplit(response.json["url"]).query)["state"][0]
        response = client.get("/homey-control/callback", query_string={"state": state, "code": "code"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(client.get("/homey-control/callback", query_string={"state": state, "code": "code"}).status_code, 400)
        choices = {"devices": ["lamp"], "flows": ["flow:run"]}
        self.assertEqual(client.post("/homey-control/favorites", headers=headers, json=choices).status_code, 200)
        restarted = browser()
        self.assertEqual(restarted.get("/homey-control/status").json["status"], "connected")
        catalog = restarted.get("/homey-control/catalog")
        self.assertEqual(catalog.status_code, 200)
        self.assertEqual(catalog.json["favorites"], choices)
        self.assertNotIn(b"write-refresh", catalog.data)


if __name__ == "__main__":
    unittest.main()
