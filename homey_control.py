"""Separate, opt-in Homey control client for the shared controller."""

import hashlib
import ipaddress
import json
import re
import secrets
import threading
import time
from contextlib import contextmanager
from functools import wraps
from urllib.parse import quote, urlencode, urlsplit

import psycopg
import requests
from flask import jsonify, redirect, request, session


class ControlError(Exception):
    def __init__(self, message, status=502):
        self.message, self.status = message, status


class HomeyControlStore:
    """Control credentials and shared choices in the application database."""

    def __init__(self, app):
        self.app = app
        self.connection = None

    @contextmanager
    def locked(self):
        with psycopg.connect(self.app.config["DATABASE_URL"], connect_timeout=5, autocommit=True) as connection:
            connection.execute("SET lock_timeout = '10s'")
            connection.execute("SELECT pg_advisory_lock(%s, %s)", (1213156681, 1129599564))
            self.connection = connection
            try:
                yield
            finally:
                self.connection = None

    def load(self):
        row = self.connection.execute(
            "SELECT data FROM home_controller_homey_credentials WHERE singleton_id = 1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, data):
        self.connection.execute(
            """INSERT INTO home_controller_homey_credentials (singleton_id, data)
               VALUES (1, %s) ON CONFLICT (singleton_id)
               DO UPDATE SET data = EXCLUDED.data""",
            (json.dumps(data),),
        )

    def add_pending(self, state, browser, auth, expires):
        with self.connection.transaction():
            self.connection.execute("DELETE FROM home_controller_homey_pending WHERE expires < %s", (time.time(),))
            self.connection.execute(
                "INSERT INTO home_controller_homey_pending (state, browser, auth, expires) VALUES (%s, %s, %s, %s)",
                (state, browser, auth, expires),
            )

    def consume_pending(self, state):
        row = self.connection.execute(
            "DELETE FROM home_controller_homey_pending WHERE state = %s RETURNING browser, auth, expires",
            (state,),
        ).fetchone()
        return row

    def favorites(self, homey):
        row = self.connection.execute(
            "SELECT data FROM home_controller_homey_favorites WHERE homey = %s", (homey,)
        ).fetchone()
        return json.loads(row[0]) if row else {"devices": [], "flows": []}

    def save_favorites(self, homey, data):
        self.connection.execute(
            """INSERT INTO home_controller_homey_favorites (homey, data)
               VALUES (%s, %s) ON CONFLICT (homey)
               DO UPDATE SET data = EXCLUDED.data""",
            (homey, json.dumps(data)),
        )


def register_homey_control(app, get_auth_record, csrf_valid):
    """Register routes. Configure HOMEY_CONTROL_CLIENT_ID, _CLIENT_SECRET,
    _REDIRECT_URI and DATABASE_URL; the redirect URI must end in
    /homey-control/callback.
    """
    lock = threading.RLock()
    store = HomeyControlStore(app)
    http = requests.Session()
    http.trust_env = False

    def configured():
        keys = ("HOMEY_CONTROL_CLIENT_ID", "HOMEY_CONTROL_CLIENT_SECRET",
                "HOMEY_CONTROL_REDIRECT_URI", "DATABASE_URL")
        if not all(isinstance(app.config.get(k), str) and app.config[k] for k in keys):
            return False
        if app.config["HOMEY_CONTROL_CLIENT_ID"] == app.config.get("HOMEY_CLIENT_ID"):
            return False
        try:
            uri = urlsplit(app.config["HOMEY_CONTROL_REDIRECT_URI"])
            return (uri.scheme == "https" and bool(uri.hostname)
                    and not uri.username and not uri.password
                    and uri.path == "/homey-control/callback"
                    and not uri.query and not uri.fragment)
        except (TypeError, ValueError):
            return False

    def cloud():
        if app.testing and app.config.get("HOMEY_CONTROL_TEST_CLOUD_URL"):
            value = app.config["HOMEY_CONTROL_TEST_CLOUD_URL"]
            p = urlsplit(value)
            if p.scheme != "http" or p.hostname != "127.0.0.1" or not p.port or p.path not in ("", "/"):
                raise ControlError("Invalid test endpoint.", 503)
            return value.rstrip("/")
        return "https://api.athom.com"

    def local(value):
        try:
            p = urlsplit(value)
            host = p.hostname or ""
            if p.username is not None or p.password is not None or p.path not in ("", "/") or p.query or p.fragment:
                raise ValueError()
            if (app.testing and p.scheme == "http" and p.port is not None
                    and ipaddress.ip_address(host).is_loopback):
                return value.rstrip("/")
            if (p.scheme != "https" or p.port not in (None, 443)
                    or not host.endswith(".homey.homeylocal.com")):
                raise ValueError()
            return f"{p.scheme}://{p.netloc}"
        except (ValueError, TypeError):
            raise ControlError("Homey has no valid secure local address.", 503) from None

    def call(method, url, **kwargs):
        try:
            response = http.request(method, url, timeout=8, allow_redirects=False, **kwargs)
            if response.status_code == 403:
                raise ControlError("Homey denied permission; check control client scopes.", 403)
            if response.status_code == 401:
                raise ControlError("Homey authorization expired; reconnect controls.", 401)
            if not 200 <= response.status_code < 300:
                raise ControlError("Homey did not confirm the request; an action may have completed. Check its state before retrying.", 502)
            if not response.content:
                return None
            return response.json()
        except (requests.RequestException, ValueError):
            raise ControlError("Homey did not confirm the request; an action may have completed. Check its state before retrying.", 502) from None

    def tokens(data, previous_refresh_token=None):
        if not isinstance(data, dict):
            raise ControlError("Invalid Homey token response.")
        access, refresh, expires = data.get("access_token"), data.get("refresh_token") or previous_refresh_token, data.get("expires_in")
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise ControlError("Invalid Homey token response.")
        try:
            seconds = int(expires)
        except (TypeError, ValueError, OverflowError):
            raise ControlError("Invalid Homey token response.") from None
        if seconds <= 0:
            raise ControlError("Invalid Homey token response.")
        return {"access": access, "refresh": refresh, "expires": time.time() + seconds}

    def token_request(body, previous_refresh_token=None):
        return tokens(call("POST", cloud() + "/oauth2/token", data=body,
                           auth=(app.config["HOMEY_CONTROL_CLIENT_ID"], app.config["HOMEY_CONTROL_CLIENT_SECRET"])),
                      previous_refresh_token)

    def access(data):
        if data["tokens"]["expires"] <= time.time() + 30:
            previous_refresh_token = data["tokens"]["refresh"]
            data["tokens"] = token_request({"grant_type": "refresh_token", "refresh_token": previous_refresh_token},
                                           previous_refresh_token)
            store.save(data)
        return data["tokens"]["access"]

    def profile(data):
        result = call("GET", cloud() + "/user/me", headers={"Authorization": "Bearer " + access(data)})
        if not isinstance(result, dict) or not isinstance(result.get("_id"), str) or not isinstance(result.get("homeys"), list):
            raise ControlError("Invalid Homey account response.")
        return result

    # Signing in to Homey takes three round trips, so reuse the session briefly.
    homey_session = {}

    def connection(record):
        data = store.load()
        if not data:
            raise ControlError("Connect a separate Homey control client first.", 409)
        if not record.account_id or record.account_id != data.get("account"):
            raise ControlError("Control account does not match the signed-in Homey account.", 403)
        if not record.selected_homey_id:
            raise ControlError("Select a Homey in the read-only dashboard first.", 409)
        key = (data["account"], record.selected_homey_id, data["tokens"]["access"])
        if (homey_session.get("key") == key and homey_session["until"] > time.monotonic()
                and data["tokens"]["expires"] > time.time() + 30):
            return homey_session["base"], homey_session["headers"], True
        homey_session.clear()
        user = profile(data)
        if user["_id"] != data["account"]:
            raise ControlError("Control account identity changed; reconnect controls.", 403)
        matches = [h for h in user["homeys"] if isinstance(h, dict) and h.get("_id") == record.selected_homey_id]
        if len(matches) != 1:
            raise ControlError("Selected Homey is unavailable to the control account.", 409)
        base = local(matches[0].get("localUrlSecure"))
        delegation = call("POST", cloud() + "/delegation/token?audience=homey",
                          headers={"Authorization": "Bearer " + access(data)})
        if not isinstance(delegation, str) or not delegation:
            raise ControlError("Invalid Homey delegation response.")
        homey_token = call("POST", base + "/api/manager/users/login", json={"token": delegation})
        if not isinstance(homey_token, str) or not homey_token:
            raise ControlError("Invalid Homey session response.")
        headers = {"Authorization": "Bearer " + homey_token}
        homey_session.update(key=(data["account"], record.selected_homey_id, data["tokens"]["access"]),
                             base=base, headers=headers, until=time.monotonic() + 600)
        return base, headers, False

    def read(record, *readers):
        """Run Homey reads, signing in again once if a reused session was rejected."""
        base, headers, reused = connection(record)
        try:
            return base, headers, [reader(base, headers) for reader in readers]
        except ControlError as exc:
            homey_session.clear()
            if not reused or exc.status != 401:
                raise
        return read(record, *readers)

    def write(method, url, **kwargs):
        try:
            call(method, url, **kwargs)
        except ControlError:
            homey_session.clear()
            raise

    def read_devices(base, headers):
        devices = call("GET", base + "/api/manager/devices/device", headers=headers)
        if not isinstance(devices, dict):
            raise ControlError("Invalid Homey catalog response.")
        clean_devices = {}
        for key, item in devices.items():
            if (not valid_id(key) or not isinstance(item, dict) or item.get("id") != key
                    or item.get("class") not in ("light", "socket")
                    or not isinstance(item.get("name"), str)
                    or not isinstance(item.get("capabilities"), list)
                    or "onoff" not in item["capabilities"]):
                continue
            caps = item.get("capabilitiesObj")
            caps = caps if isinstance(caps, dict) else {}
            values = {}
            for name in ("onoff", "dim"):
                obj = caps.get(name)
                if name in item["capabilities"] and isinstance(obj, dict) and obj.get("setable") is not False:
                    val = obj.get("value")
                    if name == "onoff" and type(val) is bool:
                        values[name] = val
                    elif name == "dim" and type(val) in (int, float) and 0 <= val <= 1:
                        values[name] = val
            clean_devices[key] = {"id": key, "name": item["name"], "values": values,
                                  "available": item.get("available") is not False}
        return clean_devices

    def read_flows(base, headers):
        flows = call("GET", base + "/api/manager/flow/flow", headers=headers)
        advanced = call("GET", base + "/api/manager/flow/advancedflow", headers=headers)
        if not all(isinstance(x, dict) for x in (flows, advanced)):
            raise ControlError("Invalid Homey catalog response.")
        clean_flows = {}
        for kind, entries in (("flow", flows), ("advancedflow", advanced)):
            for key, item in entries.items():
                if (valid_id(key) and isinstance(item, dict) and item.get("id") == key
                        and isinstance(item.get("name"), str) and item.get("enabled") is True
                        and item.get("triggerable") is True):
                    clean_flows[kind + ":" + key] = {"id": key, "kind": kind, "name": item["name"]}
        return clean_flows

    def valid_id(value):
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None

    def route(mutation=False):
        def decorate(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                auth_id, record = get_auth_record()
                if not auth_id or record is None:
                    return jsonify(error="Browser authentication required."), 401
                if mutation and not csrf_valid():
                    return jsonify(error="Invalid CSRF token."), 403
                if not configured():
                    return jsonify(error="Homey control setup required."), 503
                try:
                    with lock, store.locked():
                        return fn(auth_id, record, *args, **kwargs)
                except ControlError as exc:
                    return jsonify(error=exc.message), exc.status
                except (psycopg.Error, KeyError, TypeError, json.JSONDecodeError):
                    return jsonify(error="Homey control store unavailable or invalid."), 503
            return wrapped
        return decorate

    @app.after_request
    def control_response_headers(response):
        if request.path.startswith("/homey-control/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/homey-control/status")
    def control_status():
        auth_id, record = get_auth_record()
        if not auth_id or record is None:
            return jsonify(error="Browser authentication required."), 401
        if not configured():
            return jsonify(status="setup_required")
        try:
            with lock, store.locked():
                data = store.load()
            if not data:
                return jsonify(status="disconnected")
            if not record.account_id or record.account_id != data.get("account"):
                return jsonify(status="account_mismatch")
            return jsonify(status="connected")
        except (psycopg.Error, ValueError, TypeError, ControlError):
            return jsonify(error="Homey control store unavailable or invalid."), 503

    @app.post("/homey-control/connect")
    @route(mutation=True)
    def control_connect(auth_id, record):
        state = secrets.token_urlsafe(32)
        browser = session.get("homey_control_browser")
        if not isinstance(browser, str):
            browser = secrets.token_urlsafe(32)
            session["homey_control_browser"] = browser
        store.add_pending(hashlib.sha256(state.encode()).hexdigest(), browser, auth_id, time.time() + 300)
        url = cloud() + "/oauth2/authorise?" + urlencode({
            "response_type": "code", "client_id": app.config["HOMEY_CONTROL_CLIENT_ID"],
            "redirect_uri": app.config["HOMEY_CONTROL_REDIRECT_URI"], "state": state})
        return jsonify(url=url)

    @app.get("/homey-control/callback")
    @route()
    def control_callback(auth_id, record):
        state, code = request.args.get("state"), request.args.get("code")
        if len(request.args.getlist("state")) != 1 or not state or len(state) > 512:
            raise ControlError("Invalid or expired control authorization.", 400)
        digest = hashlib.sha256(state.encode()).hexdigest()
        row = store.consume_pending(digest)
        if (not row or row[0] != session.get("homey_control_browser") or row[1] != auth_id
                or row[2] <= time.time() or not code or len(request.args.getlist("code")) != 1):
            raise ControlError("Invalid or expired control authorization.", 400)
        data = {"tokens": token_request({"grant_type": "authorization_code", "code": code})}
        user = profile(data)
        if not record.account_id or user["_id"] != record.account_id:
            raise ControlError("Control account does not match the signed-in Homey account.", 403)
        data["account"] = user["_id"]
        old = store.load()
        if old and old.get("account") != data["account"]:
            raise ControlError("Control store belongs to a different account.", 403)
        store.save(data)
        homey_session.clear()
        return redirect("/controller", code=303)

    @app.get("/homey-control/catalog")
    @route()
    def control_catalog(auth_id, record):
        _, _, (devices, flows) = read(record, read_devices, read_flows)
        selected = store.favorites(record.selected_homey_id)
        return jsonify(devices=list(devices.values()), flows=list(flows.values()), favorites=selected)

    @app.get("/homey-control/devices")
    @route()
    def control_devices(auth_id, record):
        _, _, (devices,) = read(record, read_devices)
        return jsonify(devices=list(devices.values()))

    @app.post("/homey-control/favorites")
    @route(mutation=True)
    def control_favorites(auth_id, record):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"devices", "flows"}:
            raise ControlError("Invalid favorites.", 400)
        if any(not isinstance(body[k], list) or len(body[k]) > 200
               or any(not isinstance(x, str) for x in body[k]) or len(set(body[k])) != len(body[k])
               for k in ("devices", "flows")):
            raise ControlError("Invalid favorites.", 400)
        _, _, (devices, flows) = read(record, read_devices, read_flows)
        if not set(body["devices"]) <= devices.keys() or not set(body["flows"]) <= flows.keys():
            raise ControlError("Favorites contain unsupported or unavailable items.", 400)
        store.save_favorites(record.selected_homey_id, body)
        return jsonify(ok=True)

    @app.post("/homey-control/device/<device_id>")
    @route(mutation=True)
    def control_device(auth_id, record, device_id):
        body = request.get_json(silent=True)
        if not valid_id(device_id) or not isinstance(body, dict) or set(body) != {"capability", "value"}:
            raise ControlError("Invalid device action.", 400)
        cap, value = body["capability"], body["value"]
        if not ((cap == "onoff" and type(value) is bool)
                or (cap == "dim" and type(value) in (int, float) and 0 <= value <= 1)):
            raise ControlError("Invalid device action.", 400)
        if device_id not in store.favorites(record.selected_homey_id)["devices"]:
            raise ControlError("Device is not an allowed favorite.", 403)
        base, headers, (devices,) = read(record, read_devices)
        device = devices.get(device_id)
        if not device or not device["available"] or cap not in device["values"]:
            raise ControlError("Device or capability is no longer available.", 409)
        write("PUT", base + "/api/manager/devices/device/" + quote(device_id, safe="") + "/capability/" + cap,
              headers=headers, json={"value": value})
        return jsonify(ok=True)

    @app.post("/homey-control/flow/<kind>/<flow_id>")
    @route(mutation=True)
    def control_flow(auth_id, record, kind, flow_id):
        if kind not in ("flow", "advancedflow") or not valid_id(flow_id):
            raise ControlError("Invalid Flow.", 400)
        key = kind + ":" + flow_id
        if key not in store.favorites(record.selected_homey_id)["flows"]:
            raise ControlError("Flow is not an allowed favorite.", 403)
        base, headers, (flows,) = read(record, read_flows)
        if key not in flows:
            raise ControlError("Flow is no longer runnable.", 409)
        write("POST", base + "/api/manager/flow/" + kind + "/" + quote(flow_id, safe="") + "/trigger", headers=headers)
        return jsonify(ok=True)
