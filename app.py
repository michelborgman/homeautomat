from __future__ import annotations

import hmac
import ipaddress
import math
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import requests
from flask import Flask, abort, redirect, render_template, request, session, url_for
from werkzeug.serving import WSGIRequestHandler, run_simple


AUTHORIZATION_PATH = "/oauth2/authorise"
TOKEN_PATH = "/oauth2/token"
CALLBACK_PATH = "/oauth/homey/callback"
HOMEY_LOCAL_HOST_SUFFIX = ".homey.homeylocal.com"
AUTH_RECORD_TTL = 30 * 24 * 60 * 60


class HomeyError(Exception):
    """A safe-to-display Homey integration failure."""


class UpstreamUnavailable(HomeyError):
    pass


class LocalHomeyUnavailable(HomeyError):
    pass


class AuthorizationExpired(HomeyError):
    pass


class HomeySessionExpired(HomeyError):
    pass


class PermissionDenied(HomeyError):
    pass


class InvalidProviderResponse(HomeyError):
    pass


class ProviderHTTPError(HomeyError):
    def __init__(self, status_code: int, *, local: bool = False):
        self.status_code = status_code
        self.local = local
        super().__init__("Homey API request failed.")


@dataclass
class OAuthTokens:
    access_token: str
    refresh_token: str
    expires_at: float


@dataclass(frozen=True)
class Homey:
    id: str
    name: str
    platform: str | None
    local_url_secure: str | None


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    device_class: str
    available: bool | None
    ready: bool | None


@dataclass
class AuthRecord:
    tokens: OAuthTokens
    homeys: list[Homey] = field(default_factory=list)
    selected_homey_id: str | None = None
    homey_session: str | None = None
    homey_session_url: str | None = None
    last_seen: float = field(default_factory=time.time)
    lock: threading.RLock = field(default_factory=threading.RLock)


@dataclass(frozen=True)
class PendingOAuth:
    browser_id: str
    expires_at: float


class HomeyClient:
    def __init__(
        self,
        api_base_url: str,
        *,
        timeout: float = 8.0,
        test_mode: bool = False,
        http: requests.Session | None = None,
    ):
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout = timeout
        self.test_mode = test_mode
        self.http = http or requests.Session()
        self.http.trust_env = False

    def authorization_url(self, client_id: str, redirect_uri: str, state: str) -> str:
        params = urlencode({
            'authorization_type': 'code',
            'client_id': client_id,
            'redirect_uri': redirect_uri,
            'state': state,
        })
        return f"{self.api_base_url}{AUTHORIZATION_PATH}?{params}"

    def exchange_code(self, client_id: str, client_secret: str, code: str) -> OAuthTokens:
        response = self._request(
            "POST",
            f"{self.api_base_url}{TOKEN_PATH}",
            auth=(client_id, client_secret),
            data={"grant_type": "authorization_code", "authorization_code": code},
        )
        return self._parse_tokens(response, previous_refresh_token=None)

    def refresh_tokens(
        self, client_id: str, client_secret: str, refresh_token: str
    ) -> OAuthTokens:
        try:
            response = self._request(
                "POST",
                f"{self.api_base_url}{TOKEN_PATH}",
                auth=(client_id, client_secret),
                data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            )
        except ProviderHTTPError as exc:
            if exc.status_code in (400, 401):
                raise AuthorizationExpired from None
            raise
        return self._parse_tokens(response, previous_refresh_token=refresh_token)

    def get_user(self, access_token: str) -> list[Homey]:
        data = self._json(
            self._request(
                "GET",
                f"{self.api_base_url}/user/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        )
        if not isinstance(data, dict) or not isinstance(data.get("homeys"), list):
            raise InvalidProviderResponse("Homey account response was invalid.")

        homeys = []
        for item in data["homeys"]:
            if not isinstance(item, dict):
                raise InvalidProviderResponse("Homey account response was invalid.")
            homey_id = item.get("_id")
            name = item.get("name")
            local_url = item.get("localUrlSecure")
            platform = item.get("platform")
            if not isinstance(homey_id, str) or not homey_id:
                raise InvalidProviderResponse("Homey account response was invalid.")
            if name is not None and not isinstance(name, str):
                raise InvalidProviderResponse("Homey account response was invalid.")
            if local_url is not None and not isinstance(local_url, str):
                raise InvalidProviderResponse("Homey account response was invalid.")
            if platform is not None and not isinstance(platform, str):
                raise InvalidProviderResponse("Homey account response was invalid.")
            homeys.append(
                Homey(
                    id=homey_id,
                    name=name or "Unnamed Homey",
                    platform=platform,
                    local_url_secure=local_url,
                )
            )
        return homeys

    def create_delegation_token(self, access_token: str) -> str:
        response = self._request(
            "POST",
            f"{self.api_base_url}/delegation/token",
            params={"audience": "homey"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        token = self._json(response)
        if not isinstance(token, str) or not token:
            raise InvalidProviderResponse("Homey delegation response was invalid.")
        return token

    def create_homey_session(self, homey_url: str, delegation_token: str) -> str:
        base_url = self._validated_homey_url(homey_url)
        try:
            response = self._request(
                "POST",
                f"{base_url}/api/manager/users/login",
                json={"token": delegation_token},
                local=True,
            )
        except HomeySessionExpired:
            raise ProviderHTTPError(401, local=True) from None
        token = self._json(response, local=True)
        if not isinstance(token, str) or not token:
            raise InvalidProviderResponse("Homey session response was invalid.")
        return token

    def get_devices(self, homey_url: str, homey_session: str) -> list[Device]:
        base_url = self._validated_homey_url(homey_url)
        response = self._request(
            "GET",
            f"{base_url}/api/manager/devices/device",
            headers={"Authorization": f"Bearer {homey_session}"},
            local=True,
        )
        data = self._json(response, local=True)
        if not isinstance(data, dict):
            raise InvalidProviderResponse("Homey device response was invalid.")

        devices = []
        for device_id, item in data.items():
            if not isinstance(device_id, str) or not isinstance(item, dict):
                raise InvalidProviderResponse("Homey device response was invalid.")
            name = item.get("name")
            returned_id = item.get("id", device_id)
            device_class = item.get("class", "other")
            available = item.get("available")
            ready = item.get("ready")
            if (
                not isinstance(returned_id, str)
                or not isinstance(name, str)
                or not isinstance(device_class, str)
                or (available is not None and not isinstance(available, bool))
                or (ready is not None and not isinstance(ready, bool))
            ):
                raise InvalidProviderResponse("Homey device response was invalid.")
            devices.append(
                Device(
                    id=returned_id,
                    name=name,
                    device_class=device_class,
                    available=available,
                    ready=ready,
                )
            )
        return sorted(devices, key=lambda device: device.name.casefold())

    def _validated_homey_url(self, value: str) -> str:
        try:
            parsed = urlsplit(value)
            hostname = parsed.hostname
            port = parsed.port
        except (TypeError, ValueError):
            raise InvalidProviderResponse("Homey did not provide a valid secure local address.") from None

        if (
            not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise InvalidProviderResponse("Homey did not provide a valid secure local address.")

        if parsed.scheme == "https":
            if port not in (None, 443) or not hostname.lower().endswith(HOMEY_LOCAL_HOST_SUFFIX):
                raise InvalidProviderResponse("Homey did not provide a valid secure local address.")
        elif self.test_mode and parsed.scheme == "http":
            try:
                if not ipaddress.ip_address(hostname).is_loopback or port is None:
                    raise InvalidProviderResponse(
                        "Homey did not provide a valid secure local address."
                    )
            except ValueError:
                raise InvalidProviderResponse(
                    "Homey did not provide a valid secure local address."
                ) from None
        else:
            raise InvalidProviderResponse("Homey did not provide a valid secure local address.")
        return f"{parsed.scheme}://{parsed.netloc}"

    def _request(self, method: str, url: str, *, local: bool = False, **kwargs):
        try:
            response = self.http.request(
                method,
                url,
                timeout=self.timeout,
                allow_redirects=False,
                **kwargs,
            )
        except (requests.Timeout, requests.ConnectionError):
            if local:
                raise LocalHomeyUnavailable from None
            raise UpstreamUnavailable from None
        except requests.RequestException:
            if local:
                raise LocalHomeyUnavailable from None
            raise UpstreamUnavailable from None

        if response.is_redirect:
            raise ProviderHTTPError(response.status_code, local=local)
        if response.status_code == 401:
            if local:
                raise HomeySessionExpired
            raise AuthorizationExpired
        if response.status_code == 403:
            raise PermissionDenied
        if not response.ok:
            raise ProviderHTTPError(response.status_code, local=local)
        return response

    @staticmethod
    def _json(response, *, local: bool = False):
        try:
            return response.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            if local:
                raise InvalidProviderResponse("Homey returned an invalid response.") from None
            raise InvalidProviderResponse("Homey account response was invalid.") from None

    @classmethod
    def _parse_tokens(
        cls, response, *, previous_refresh_token: str | None
    ) -> OAuthTokens:
        data = cls._json(response)
        if not isinstance(data, dict):
            raise InvalidProviderResponse("Homey authorization response was invalid.")
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token") or previous_refresh_token
        token_type = data.get("token_type")
        expires_in = data.get("expires_in")
        try:
            lifetime = 0 if isinstance(expires_in, bool) else float(expires_in)
        except (TypeError, ValueError):
            lifetime = 0
        if (
            not isinstance(access_token, str)
            or not access_token
            or not isinstance(refresh_token, str)
            or not refresh_token
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or not math.isfinite(lifetime)
            or lifetime <= 0
        ):
            raise InvalidProviderResponse("Homey authorization response was invalid.")
        return OAuthTokens(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=time.time() + lifetime,
        )


def _validate_configuration(app: Flask) -> None:
    for key in ("APP_SECRET_KEY", "HOMEY_CLIENT_ID", "HOMEY_CLIENT_SECRET", "HOMEY_REDIRECT_URI"):
        if not app.config.get(key):
            raise RuntimeError(f"Required configuration is missing: {key}")
    if len(app.config["APP_SECRET_KEY"]) < 32:
        raise RuntimeError("APP_SECRET_KEY must contain at least 32 characters.")
    try:
        callback = urlsplit(app.config["HOMEY_REDIRECT_URI"])
        _ = callback.port
    except ValueError:
        raise RuntimeError("HOMEY_REDIRECT_URI is invalid.") from None
    if (
        callback.scheme != "https"
        or not callback.hostname
        or callback.username is not None
        or callback.password is not None
        or callback.path != CALLBACK_PATH
        or callback.query
        or callback.fragment
    ):
        raise RuntimeError(
            f"HOMEY_REDIRECT_URI must be an HTTPS URL ending in {CALLBACK_PATH}."
        )


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        APP_SECRET_KEY=os.environ.get("APP_SECRET_KEY"),
        HOMEY_CLIENT_ID=os.environ.get("HOMEY_CLIENT_ID"),
        HOMEY_CLIENT_SECRET=os.environ.get("HOMEY_CLIENT_SECRET"),
        HOMEY_REDIRECT_URI=os.environ.get("HOMEY_REDIRECT_URI"),
        ATHOM_API_BASE_URL="https://api.athom.com",
        HOMEY_HTTP_TIMEOUT=8.0,
        OAUTH_STATE_TTL=600,
        SESSION_COOKIE_NAME="homey_dashboard",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    )
    if config:
        app.config.update(config)
    _validate_configuration(app)
    app.config["SECRET_KEY"] = app.config["APP_SECRET_KEY"]

    client = HomeyClient(
        app.config["ATHOM_API_BASE_URL"],
        timeout=app.config["HOMEY_HTTP_TIMEOUT"],
        test_mode=app.testing,
    )
    app.extensions["homey_client"] = client
    app.extensions["homey_auth_records"] = {}
    app.extensions["homey_pending_oauth"] = {}
    app.extensions["homey_auth_lock"] = threading.RLock()
    app.extensions["homey_oauth_lock"] = threading.RLock()

    @app.after_request
    def secure_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    def get_auth_record() -> tuple[str | None, AuthRecord | None]:
        auth_id = session.get("auth_id")
        if not isinstance(auth_id, str):
            return None, None
        with app.extensions["homey_auth_lock"]:
            records = app.extensions["homey_auth_records"]
            now = time.time()
            for record_id, record in list(records.items()):
                if now - record.last_seen > AUTH_RECORD_TTL:
                    del records[record_id]
            record = records.get(auth_id)
            if record:
                record.last_seen = now
            return auth_id, record

    def access_token(record: AuthRecord) -> str:
        with record.lock:
            if record.tokens.expires_at <= time.time() + 30:
                record.tokens = client.refresh_tokens(
                    app.config["HOMEY_CLIENT_ID"],
                    app.config["HOMEY_CLIENT_SECRET"],
                    record.tokens.refresh_token,
                )
            return record.tokens.access_token

    def with_access_token(record: AuthRecord, operation):
        token = access_token(record)
        try:
            return operation(token)
        except AuthorizationExpired:
            with record.lock:
                if token == record.tokens.access_token:
                    record.tokens = client.refresh_tokens(
                        app.config["HOMEY_CLIENT_ID"],
                        app.config["HOMEY_CLIENT_SECRET"],
                        record.tokens.refresh_token,
                    )
                token = record.tokens.access_token
            return operation(token)

    def discover_homeys(record: AuthRecord) -> list[Homey]:
        record.homeys = with_access_token(record, client.get_user)
        if record.selected_homey_id and not any(
            homey.id == record.selected_homey_id for homey in record.homeys
        ):
            record.selected_homey_id = None
            record.homey_session = None
            record.homey_session_url = None
        if len(record.homeys) == 1 and record.selected_homey_id is None:
            record.selected_homey_id = record.homeys[0].id
        return record.homeys

    def selected_homey(record: AuthRecord) -> Homey | None:
        return next(
            (homey for homey in record.homeys if homey.id == record.selected_homey_id),
            None,
        )

    def ensure_homey_session(record: AuthRecord, homey: Homey) -> str:
        if not homey.local_url_secure:
            raise LocalHomeyUnavailable
        validated_url = client._validated_homey_url(homey.local_url_secure)
        if (
            record.homey_session
            and record.homey_session_url == validated_url
        ):
            return record.homey_session
        delegation_token = with_access_token(record, client.create_delegation_token)
        record.homey_session = client.create_homey_session(
            validated_url, delegation_token
        )
        record.homey_session_url = validated_url
        return record.homey_session

    def csrf_token() -> str:
        value = session.get("csrf_token")
        if not isinstance(value, str):
            value = secrets.token_urlsafe(32)
            session["csrf_token"] = value
        return value

    def valid_csrf() -> bool:
        values = request.form.getlist("csrf_token")
        expected = session.get("csrf_token")
        return (
            len(values) == 1
            and isinstance(expected, str)
            and hmac.compare_digest(values[0], expected)
        )

    def render_dashboard(
        *,
        record: AuthRecord | None,
        error: str | None = None,
        devices: list[Device] | None = None,
        status_code: int = 200,
    ):
        return (
            render_template(
                "index.html",
                authenticated=record is not None,
                homeys=record.homeys if record else [],
                selected_homey_id=record.selected_homey_id if record else None,
                selected_homey=selected_homey(record) if record else None,
                devices=devices,
                error=error,
                csrf_token=csrf_token() if record else None,
            ),
            status_code,
        )

    @app.get("/")
    def dashboard():
        auth_id, record = get_auth_record()
        if record is None:
            if auth_id:
                session.clear()
            return render_dashboard(record=None)

        try:
            homeys = discover_homeys(record)
            if not homeys:
                return render_dashboard(record=record)
            homey = selected_homey(record)
            if len(homeys) > 1 and homey is None:
                return render_dashboard(record=record)
            if homey is None:
                return render_dashboard(record=record)
            homey_session = ensure_homey_session(record, homey)
            try:
                devices = client.get_devices(homey.local_url_secure, homey_session)
            except HomeySessionExpired:
                record.homey_session = None
                record.homey_session_url = None
                homey_session = ensure_homey_session(record, homey)
                devices = client.get_devices(homey.local_url_secure, homey_session)
            return render_dashboard(record=record, devices=devices)
        except AuthorizationExpired:
            with app.extensions["homey_auth_lock"]:
                app.extensions["homey_auth_records"].pop(auth_id, None)
            session.clear()
            return render_dashboard(
                record=None,
                error="Your Homey authorization expired. Please sign in again.",
                status_code=401,
            )
        except PermissionDenied:
            return render_dashboard(
                record=record,
                error=(
                    "Homey denied read access. Verify that this Homey OAuth app "
                    "has the homey.device.readonly permission."
                ),
                status_code=403,
            )
        except HomeySessionExpired:
            return render_dashboard(
                record=record,
                error="Homey rejected its local session. Please refresh or sign in again.",
                status_code=502,
            )
        except LocalHomeyUnavailable:
            return render_dashboard(
                record=record,
                error=(
                    "Homey's secure local address is unavailable. Check that this "
                    "server can reach Homey on the local network. No remote fallback was attempted."
                ),
            )
        except (UpstreamUnavailable, ProviderHTTPError):
            return render_dashboard(
                record=record,
                error="Homey could not be reached. Please try again.",
                status_code=503,
            )
        except InvalidProviderResponse:
            return render_dashboard(
                record=record,
                error="Homey returned data this dashboard could not safely use.",
                status_code=502,
            )

    @app.get("/login")
    def login():
        browser_id = session.get("browser_id")
        if not isinstance(browser_id, str):
            browser_id = secrets.token_urlsafe(32)
            session["browser_id"] = browser_id
        session.permanent = True
        csrf_token()
        state = secrets.token_urlsafe(32)
        now = time.time()
        with app.extensions["homey_oauth_lock"]:
            pending = app.extensions["homey_pending_oauth"]
            for state_key, state_record in list(pending.items()):
                if state_record.expires_at <= now:
                    del pending[state_key]
            pending[state] = PendingOAuth(
                browser_id=browser_id,
                expires_at=now + app.config["OAUTH_STATE_TTL"],
            )
        return redirect(
            client.authorization_url(
                app.config["HOMEY_CLIENT_ID"],
                app.config["HOMEY_REDIRECT_URI"],
                state,
            )
        )

    @app.get(CALLBACK_PATH)
    def oauth_callback():
        states = request.args.getlist("state")
        if len(states) != 1 or not states[0]:
            return render_dashboard(
                record=None, error="Sign-in could not be verified. Please try again.", status_code=400
            )
        state = states[0]
        browser_id = session.get("browser_id")
        with app.extensions["homey_oauth_lock"]:
            pending = app.extensions["homey_pending_oauth"]
            pending_record = pending.get(state)
            if (
                pending_record is None
                or pending_record.expires_at <= time.time()
                or not isinstance(browser_id, str)
                or not hmac.compare_digest(pending_record.browser_id, browser_id)
            ):
                if pending_record and pending_record.expires_at <= time.time():
                    pending.pop(state, None)
                pending_record = None
            else:
                pending.pop(state, None)
        if pending_record is None:
            return render_dashboard(
                record=None, error="Sign-in could not be verified. Please try again.", status_code=400
            )
        if request.args.get("error"):
            return render_dashboard(
                record=None, error="Homey sign-in was not completed.", status_code=400
            )
        codes = request.args.getlist("code")
        if len(codes) != 1 or not codes[0]:
            return render_dashboard(
                record=None, error="Homey sign-in did not return an authorization code.", status_code=400
            )
        try:
            tokens = client.exchange_code(
                app.config["HOMEY_CLIENT_ID"],
                app.config["HOMEY_CLIENT_SECRET"],
                codes[0],
            )
            record = AuthRecord(tokens=tokens)
            record.homeys = with_access_token(record, client.get_user)
        except AuthorizationExpired:
            return render_dashboard(
                record=None, error="Homey sign-in expired. Please start again.", status_code=400
            )
        except PermissionDenied:
            return render_dashboard(
                record=None, error="Homey denied account access.", status_code=403
            )
        except (UpstreamUnavailable, ProviderHTTPError):
            return render_dashboard(
                record=None,
                error="Homey sign-in could not be completed. Please try again.",
                status_code=503,
            )
        except InvalidProviderResponse:
            return render_dashboard(
                record=None,
                error="Homey returned data this dashboard could not safely use.",
                status_code=502,
            )
        if len(record.homeys) == 1:
            record.selected_homey_id = record.homeys[0].id
        auth_id = secrets.token_urlsafe(32)
        with app.extensions["homey_auth_lock"]:
            app.extensions["homey_auth_records"][auth_id] = record
        session.clear()
        session.permanent = True
        session["auth_id"] = auth_id
        csrf_token()
        return redirect(url_for("dashboard"))

    @app.post("/homey/select")
    def select_homey():
        auth_id, record = get_auth_record()
        if record is None:
            abort(401)
        if not valid_csrf():
            abort(400)
        try:
            homeys = discover_homeys(record)
        except (HomeyError, requests.RequestException):
            return render_dashboard(
                record=record,
                error="Homey could not be reached. Please try again.",
                status_code=503,
            )
        selected_id = request.form.get("homey_id", "")
        if len(homeys) < 2 or not any(homey.id == selected_id for homey in homeys):
            abort(400)
        record.selected_homey_id = selected_id
        record.homey_session = None
        record.homey_session_url = None
        return redirect(url_for("dashboard"))

    @app.post("/logout")
    def logout():
        auth_id, _record = get_auth_record()
        if not valid_csrf():
            abort(400)
        if auth_id:
            with app.extensions["homey_auth_lock"]:
                app.extensions["homey_auth_records"].pop(auth_id, None)
        session.clear()
        return redirect(url_for("dashboard"))

    return app


class RedactingRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        path = self.path.partition("?")[0]
        self.log_message("%s %s %s", self.command, path, code)

    def log_error(self, _format, *args):
        self.log_message("Request failed.")


if __name__ == "__main__":
    application = create_app()
    bind_host = os.environ.get("APP_HOST", "127.0.0.1")
    bind_port = int(os.environ.get("APP_PORT", "8080"))
    run_simple(
        bind_host,
        bind_port,
        application,
        threaded=True,
        use_debugger=False,
        use_reloader=False,
        request_handler=RedactingRequestHandler,
    )
