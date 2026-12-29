"""Read-only, shared Google Calendar integration.

Wire register_google_calendar(app, get_auth_record, controller_csrf_valid) after
the Homey auth helpers are defined, and load static/calendar.js in the controller.
Configure GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI and
GOOGLE_CALENDAR_TOKEN_FILE (an absolute path in an existing owner-only directory).
The calendar file must not resolve to HOMEY_TOKEN_FILE.
The redirect URI must end exactly in /oauth/google/callback. HTTPS is required
except for HTTP loopback development. Enable the Calendar API and register this
exact URI on a Google web-application OAuth client. No live credentials are
needed for registration or the isolated tests.

Credentials, selections and pending authorization are shared by authenticated
Homey browsers, not tied to one browser. Only pending OAuth state is browser-
bound. The private file and its adjacent lock must never be served or committed.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
from functools import wraps
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from flask import Blueprint, jsonify, redirect, request, session


CALLBACK_PATH = "/oauth/google/callback"
API_PATH = "/api/v1/controller/calendar"
SCOPES = (
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
)
AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CALENDAR_URL = "https://www.googleapis.com/calendar/v3"
STATE_TTL = 600
MAX_CALENDARS = 20
MAX_EVENTS = 50
MAX_WINDOW = timedelta(days=43)


class CalendarError(Exception):
    """An intentionally sanitized integration error."""

    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class ReauthorizationRequired(CalendarError):
    def __init__(self):
        super().__init__("Google authorization expired; connect Google Calendar again.", 409)


def _text(value, maximum=8192):
    return (
        isinstance(value, str) and 0 < len(value) <= maximum
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _number(value):
    try:
        return (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value)
        )
    except OverflowError:
        return False


class PrivateCalendarStore:
    """Process-safe transactions and atomic, fsynced owner-only persistence."""

    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise CalendarError("Google private storage requires an absolute path.")
        self._check_parent()

    def _check_parent(self):
        try:
            parent = self.path.parent
            info = parent.stat()
            if (
                parent.resolve(strict=True) != parent
                or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise CalendarError("Google storage directory must be private and service-owned.")
        except OSError:
            raise CalendarError("Google private storage is unavailable.") from None

    def _open(self, path, flags):
        descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1
        ):
            os.close(descriptor)
            raise CalendarError("Google storage file must be private and service-owned.")
        return descriptor

    def _load(self):
        try:
            descriptor = self._open(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return {"version": 1, "tokens": None, "selected": [], "pending": {}}
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            value = json.loads(handle.read(1_000_001))
        if (
            not isinstance(value, dict) or value.get("version") != 1
            or not isinstance(value.get("selected"), list)
            or len(value["selected"]) > MAX_CALENDARS
            or not all(_text(item, 1024) for item in value["selected"])
            or not isinstance(value.get("pending"), dict)
            or len(value["pending"]) > 100
        ):
            raise CalendarError("Google private storage has an invalid format.")
        tokens = value.get("tokens")
        if tokens is not None and (
            not isinstance(tokens, dict)
            or not _text(tokens.get("access_token"))
            or not _text(tokens.get("refresh_token"))
            or not _number(tokens.get("expires_at"))
            or tokens.get("scope") != list(SCOPES)
            or not _text(tokens.get("configuration"))
        ):
            raise CalendarError("Google private storage has an invalid format.")
        for key, pending in value["pending"].items():
            if (
                not _text(key, 64) or not isinstance(pending, dict)
                or not _text(pending.get("browser"), 64)
                or not _text(pending.get("auth"), 64)
                or not _number(pending.get("expires_at"))
                or not _text(pending.get("verifier"), 128)
                or not _text(pending.get("configuration"), 64)
            ):
                raise CalendarError("Google private storage has an invalid format.")
        return value

    def _save(self, value):
        staging = self.path.with_name(f".{self.path.name}.{secrets.token_hex(16)}")
        try:
            descriptor = self._open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(value, handle, allow_nan=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(staging, self.path)
            descriptor = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            staging.unlink(missing_ok=True)

    @contextmanager
    def transaction(self):
        try:
            self._check_parent()
            descriptor = self._open(
                self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT
            )
            with os.fdopen(descriptor, "r+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                value = self._load()
                yield value
                self._save(value)
        except (OSError, ValueError, TypeError, OverflowError):
            raise CalendarError("Google private storage is unavailable or invalid.") from None


class GoogleCalendarClient:
    def __init__(self, client_id, client_secret, redirect_uri):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.configuration = _digest(client_id + "\n" + redirect_uri)
        self.http = requests.Session()
        self.http.trust_env = False

    def _request(self, method, url, **kwargs):
        try:
            response = self.http.request(
                method, url, timeout=(3.05, 8), allow_redirects=False, **kwargs
            )
        except requests.RequestException:
            raise CalendarError("Google Calendar is temporarily unreachable.", 502) from None
        if response.status_code == 401:
            raise ReauthorizationRequired()
        if response.status_code == 403:
            raise CalendarError("Google Calendar access was denied.", 403)
        if response.status_code == 404:
            raise CalendarError("A selected Google calendar is no longer available.", 409)
        if response.status_code == 429 or response.status_code >= 500:
            raise CalendarError("Google Calendar is temporarily unavailable.", 502)
        try:
            value = response.json()
        except ValueError:
            raise CalendarError("Google returned an invalid response.", 502) from None
        if not isinstance(value, dict):
            raise CalendarError("Google returned an invalid response.", 502)
        if method == "POST" and value.get("error") == "invalid_grant":
            raise ReauthorizationRequired()
        if not 200 <= response.status_code < 300:
            raise CalendarError("Google Calendar request could not be completed.", 502)
        return value

    def tokens(self, fields, previous_refresh=None):
        value = self._request("POST", TOKEN_URL, data={
            "client_id": self.client_id, "client_secret": self.client_secret,
            **fields,
        })
        expiry = value.get("expires_in")
        scope = value.get("scope", " ".join(SCOPES))
        refresh = value.get("refresh_token", previous_refresh)
        if (
            not _text(value.get("access_token")) or not _text(refresh)
            or not _number(expiry) or not 0 < expiry <= 604800
            or str(value.get("token_type", "")).lower() != "bearer"
            or not isinstance(scope, str) or set(scope.split()) != set(SCOPES)
        ):
            raise CalendarError("Google did not grant durable read-only calendar access.", 502)
        return {
            "access_token": value["access_token"], "refresh_token": refresh,
            "expires_at": time.time() + expiry, "scope": list(SCOPES),
            "configuration": self.configuration,
        }

    def _access(self, data, store, force=False):
        tokens = data["tokens"]
        if tokens is None or tokens["configuration"] != self.configuration:
            raise ReauthorizationRequired()
        if force or tokens["expires_at"] <= time.time() + 30:
            try:
                data["tokens"] = self.tokens({
                    "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                }, tokens["refresh_token"])
            except ReauthorizationRequired:
                data["tokens"] = None
                store._save(data)
                raise
            # Refresh rotation must survive even if the following API call fails.
            store._save(data)
        return data["tokens"]["access_token"]

    def get(self, path, params, data, store):
        token = self._access(data, store)
        try:
            return self._request("GET", CALENDAR_URL + path, params=params,
                                 headers={"Authorization": f"Bearer {token}"})
        except ReauthorizationRequired:
            token = self._access(data, store, force=True)
            try:
                return self._request("GET", CALENDAR_URL + path, params=params,
                                     headers={"Authorization": f"Bearer {token}"})
            except ReauthorizationRequired:
                data["tokens"] = None
                store._save(data)
                raise

    def calendars(self, data, store):
        result = []
        params = {"maxResults": 250, "minAccessRole": "reader", "showHidden": "true",
                  "fields": "items(id,summary,summaryOverride,primary),nextPageToken"}
        seen = set()
        for _ in range(20):
            value = self.get("/users/me/calendarList", params, data, store)
            items = value.get("items", [])
            if not isinstance(items, list):
                raise CalendarError("Google returned an invalid calendar list.", 502)
            for item in items:
                if (
                    not isinstance(item, dict) or not _text(item.get("id"), 1024)
                    or not _text(item.get("summaryOverride") or item.get("summary"), 1024)
                ):
                    raise CalendarError("Google returned an invalid calendar list.", 502)
                result.append({"id": item["id"],
                               "name": item.get("summaryOverride") or item["summary"],
                               "primary": item.get("primary") is True,
                               "selected": item["id"] in data["selected"]})
            next_page = value.get("nextPageToken")
            if not next_page:
                return result
            if not _text(next_page) or next_page in seen:
                break
            seen.add(next_page)
            params["pageToken"] = next_page
        raise CalendarError("Google returned too many calendar pages.", 502)

    def events(self, data, store, start=None, end=None):
        now = datetime.now(timezone.utc)
        window_start = start or now
        window_end = end or (now + timedelta(days=7))
        result = []
        truncated = False
        for calendar_id in data["selected"]:
            params = {
                "timeMin": window_start.isoformat(), "timeMax": window_end.isoformat(),
                "singleEvents": "true", "orderBy": "startTime", "showDeleted": "false",
                "maxResults": MAX_EVENTS,
                "fields": "items(id,summary,location,status,start,end),nextPageToken,timeZone",
            }
            items = []
            seen = set()
            calendar_zone = timezone.utc
            for _ in range(20):
                value = self.get(f"/calendars/{quote(calendar_id, safe='')}/events",
                                 params, data, store)
                page_items = value.get("items", [])
                if not isinstance(page_items, list):
                    raise CalendarError("Google returned invalid calendar events.", 502)
                items.extend(page_items)
                if "timeZone" in value:
                    try:
                        calendar_zone = ZoneInfo(value["timeZone"])
                    except (ZoneInfoNotFoundError, ValueError, TypeError):
                        raise CalendarError("Google returned an invalid calendar time zone.", 502) from None
                next_page = value.get("nextPageToken")
                if len(items) >= MAX_EVENTS or not next_page:
                    truncated = truncated or bool(next_page) or len(items) > MAX_EVENTS
                    break
                if not _text(next_page) or next_page in seen:
                    raise CalendarError("Google returned invalid event pagination.", 502)
                seen.add(next_page)
                params["pageToken"] = next_page
            else:
                raise CalendarError("Google returned too many event pages.", 502)
            for item in items:
                if not isinstance(item, dict):
                    raise CalendarError("Google returned invalid calendar events.", 502)
                if item.get("status") == "cancelled":
                    continue
                start, end = item.get("start"), item.get("end")
                if not isinstance(start, dict) or not isinstance(end, dict):
                    raise CalendarError("Google returned invalid calendar events.", 502)
                all_day = "dateTime" not in start
                start_value = start.get("date") if all_day else start.get("dateTime")
                end_value = end.get("date") if all_day else end.get("dateTime")
                try:
                    if all_day:
                        parsed = datetime.strptime(start_value, "%Y-%m-%d").replace(tzinfo=calendar_zone)
                        datetime.strptime(end_value, "%Y-%m-%d")
                    else:
                        parsed = datetime.fromisoformat(start_value.replace("Z", "+00:00"))
                        end_parsed = datetime.fromisoformat(end_value.replace("Z", "+00:00"))
                        if parsed.utcoffset() is None or end_parsed.utcoffset() is None:
                            raise ValueError
                except (ValueError, TypeError, AttributeError):
                    raise CalendarError("Google returned invalid event dates.", 502) from None
                summary = item.get("summary", "Busy")
                if summary == "":
                    summary = "Busy"
                location = item.get("location", "")
                if (
                    not _text(item.get("id"), 1024) or not _text(summary, 4096)
                    or not isinstance(location, str) or len(location) > 4096
                ):
                    raise CalendarError("Google returned invalid calendar events.", 502)
                result.append({"id": item["id"], "calendar_id": calendar_id,
                               "summary": summary, "location": location,
                               "start": start_value, "end": end_value,
                               "all_day": all_day, "_sort": parsed.timestamp()})
        result.sort(key=lambda item: (item["_sort"], item["calendar_id"], item["id"]))
        for item in result:
            del item["_sort"]
        return result[:MAX_EVENTS], truncated or len(result) > MAX_EVENTS


def _configuration(app):
    names = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI",
             "GOOGLE_CALENDAR_TOKEN_FILE")
    values = [app.config.get(name, os.environ.get(name)) for name in names]
    if not any(values):
        return None, None, False
    try:
        client_id, secret, uri, path = values
        if (
            not all(_text(value, 4096) for value in values)
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", client_id)
            or any(char.isspace() for char in secret + uri)
            or "\\" in uri or "%" in uri
        ):
            raise CalendarError("Invalid Google configuration.")
        parsed = urlsplit(uri)
        if (
            parsed.scheme not in ("https", "http") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path != CALLBACK_PATH
            or parsed.port == 0
            or (parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"))
            or uri != parsed.geturl()
        ):
            raise CalendarError("Invalid Google redirect URI.")
        store = PrivateCalendarStore(path)
        resolved = store.path.resolve()
        for name in ("HOMEY_TOKEN_FILE",):
            other_path = app.config.get(name, os.environ.get(name))
            if other_path and resolved == Path(other_path).resolve():
                raise CalendarError("Google private storage must not share a Homey storage file.")
        # Reject web-served files, including the app source and static trees.
        if resolved.is_relative_to(Path(app.root_path).resolve()):
            raise CalendarError("Google private storage must be outside the application source.")
        return GoogleCalendarClient(client_id, secret, uri), store, False
    except (CalendarError, OSError, ValueError, TypeError, RuntimeError):
        return None, None, True


def register_google_calendar(app, get_auth_record, csrf_valid):
    """Register routes without contacting Google or requiring configured secrets."""
    client, store, invalid = _configuration(app)
    blueprint = Blueprint("google_calendar", __name__)
    app.extensions["google_calendar_client"] = client
    app.extensions["google_calendar_store"] = store

    def guarded(mutation=False):
        def decorate(function):
            @wraps(function)
            def wrapped(*args, **kwargs):
                auth_id, record = get_auth_record()
                if record is None or not _text(auth_id, 1024):
                    return jsonify(error="Homey browser sign-in is required."), 401
                if mutation and not csrf_valid():
                    return jsonify(error="CSRF validation failed."), 400
                try:
                    return function(auth_id, *args, **kwargs)
                except CalendarError as exc:
                    return jsonify(error=str(exc),
                                   reconnect_required=isinstance(exc, ReauthorizationRequired)), exc.status
            return wrapped
        return decorate

    def configured():
        if client is None:
            raise CalendarError("Google Calendar setup is required.", 503)

    @blueprint.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @blueprint.get(API_PATH + "/status")
    @guarded()
    def status(_auth_id):
        connected = False
        selected = []
        if client is not None:
            with store.transaction() as data:
                connected = data["tokens"] is not None and (
                    data["tokens"]["configuration"] == client.configuration
                )
                selected = data["selected"] if connected else []
        return jsonify(configured=client is not None, setup_needed=client is None,
                       configuration_invalid=invalid, connected=connected,
                       selected_calendars=selected)

    @blueprint.post(API_PATH + "/authorize")
    @guarded(mutation=True)
    def authorize(auth_id):
        configured()
        browser = session.get("google_calendar_browser")
        if not _text(browser, 128):
            browser = secrets.token_urlsafe(32)
            session["google_calendar_browser"] = browser
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        with store.transaction() as data:
            data["pending"] = {
                key: value for key, value in data["pending"].items()
                if value["expires_at"] > time.time() and value["browser"] != _digest(browser)
            }
            if len(data["pending"]) >= 100:
                raise CalendarError("Too many pending Google authorizations; try again later.", 429)
            data["pending"][_digest(state)] = {
                "browser": _digest(browser), "auth": _digest(auth_id),
                "expires_at": time.time() + STATE_TTL, "verifier": verifier,
                "configuration": client.configuration,
            }
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return jsonify(authorization_url=AUTHORIZATION_URL + "?" + urlencode({
            "client_id": client.client_id, "redirect_uri": client.redirect_uri,
            "response_type": "code", "scope": " ".join(SCOPES), "state": state,
            "access_type": "offline", "prompt": "consent select_account",
            "include_granted_scopes": "false", "code_challenge": challenge,
            "code_challenge_method": "S256",
        }))

    @blueprint.get(CALLBACK_PATH)
    @guarded()
    def callback(auth_id):
        configured()
        states = request.args.getlist("state")
        browser = session.get("google_calendar_browser")
        if len(states) != 1 or not _text(states[0], 128) or not _text(browser, 128):
            raise CalendarError("Google authorization state is invalid or expired.", 400)
        with store.transaction() as data:
            pending = data["pending"].get(_digest(states[0]))
            if (
                pending is None or pending["expires_at"] <= time.time()
                or pending["configuration"] != client.configuration
                or not hmac.compare_digest(pending["browser"], _digest(browser))
                or not hmac.compare_digest(pending["auth"], _digest(auth_id))
            ):
                raise CalendarError("Google authorization state is invalid or expired.", 400)
            del data["pending"][_digest(states[0])]
            # Consume state before any failure, including provider denial/exchange failure.
            store._save(data)
            codes = request.args.getlist("code")
            if "error" in request.args:
                raise CalendarError("Google Calendar authorization was not granted.", 400)
            if len(codes) != 1 or not _text(codes[0], 4096):
                raise CalendarError("Google authorization code is missing or invalid.", 400)
            data["tokens"] = client.tokens({
                "grant_type": "authorization_code", "code": codes[0],
                "redirect_uri": client.redirect_uri, "code_verifier": pending["verifier"],
            })
            data["selected"] = []
            data["pending"] = {}
        return redirect("/controller", code=303)

    @blueprint.get(API_PATH + "/calendars")
    @guarded()
    def calendars(_auth_id):
        configured()
        with store.transaction() as data:
            result = client.calendars(data, store)
        return jsonify(calendars=result)

    @blueprint.put(API_PATH + "/calendars")
    @guarded(mutation=True)
    def select_calendars(_auth_id):
        configured()
        value = request.get_json(silent=True)
        selected = value.get("calendar_ids") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict) or set(value) != {"calendar_ids"}
            or not isinstance(selected, list) or len(selected) > MAX_CALENDARS
            or not all(_text(item, 1024) for item in selected)
            or len(set(selected)) != len(selected)
        ):
            raise CalendarError("Select at most 20 unique Google calendars.", 400)
        with store.transaction() as data:
            available = {item["id"] for item in client.calendars(data, store)}
            if not set(selected).issubset(available):
                raise CalendarError("Select only calendars available to the connected account.", 400)
            data["selected"] = selected
        return jsonify(selected_calendars=selected)

    @blueprint.get(API_PATH + "/events")
    @guarded()
    def events(_auth_id):
        configured()
        start = end = None
        if request.args:
            if (set(request.args) != {"start", "end"}
                    or any(len(request.args.getlist(key)) != 1 for key in ("start", "end"))):
                raise CalendarError("Provide one start and end timestamp.", 400)
            values = [request.args[key] for key in ("start", "end")]
            try:
                if not all(re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
                    value, flags=re.ASCII,
                ) for value in values):
                    raise ValueError
                start, end = [datetime.fromisoformat(value.replace("Z", "+00:00"))
                              for value in values]
                duration = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
                if not timedelta(0) < duration <= MAX_WINDOW:
                    raise ValueError
            except (ValueError, OverflowError):
                raise CalendarError("Invalid calendar event window (maximum 43 days).", 400) from None
        with store.transaction() as data:
            client._access(data, store)
            result, truncated = client.events(data, store, start, end)
        response = {"events": result, "limit": MAX_EVENTS, "truncated": truncated}
        if start is None:
            response["window_days"] = 7
        else:
            response.update(start=start.isoformat(), end=end.isoformat())
        return jsonify(response)

    @blueprint.delete(API_PATH + "/connection")
    @guarded(mutation=True)
    def disconnect(_auth_id):
        configured()
        with store.transaction() as data:
            data.update(tokens=None, selected=[], pending={})
        # Local disconnect intentionally makes no provider mutation or revocation.
        return jsonify(connected=False)

    app.register_blueprint(blueprint)
