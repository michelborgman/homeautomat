from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import math
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode, urlsplit

import requests
from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from werkzeug.serving import WSGIRequestHandler, run_simple

from intelligence import (
    IngestConflictError,
    IngestValidationError,
    ObservationError,
    PostgresRepository,
    PrivateTokenStore,
    TokenStoreError,
    json_safe,
    validate_ingest_events,
)
from controller import (
    BuienradarClient,
    DEFAULT_LAYOUT,
    EnergyClient,
    IntegrationUnavailable,
    InvalidIntegrationInput,
    NewsClient,
    WasteClient,
    VolumioClient,
    system_health,
    validate_layout,
)
from homey_control import register_homey_control
from google_calendar import register_google_calendar


AUTHORIZATION_PATH = "/oauth2/authorise"
TOKEN_PATH = "/oauth2/token"
CALLBACK_PATH = "/oauth/homey/callback"
HOMEY_LOCAL_HOST_SUFFIX = ".homey.homeylocal.com"
AUTH_RECORD_TTL = 30 * 24 * 60 * 60
LOGGER = logging.getLogger(__name__)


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
    attributes: dict = field(default_factory=dict)
    capabilities: dict = field(default_factory=dict)


@dataclass
class AuthRecord:
    tokens: OAuthTokens
    homeys: list[Homey] = field(default_factory=list)
    account_id: str | None = None
    selected_homey_id: str | None = None
    homey_session: str | None = None
    homey_session_url: str | None = None
    persisted: bool = False
    tokens_dirty: bool = False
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
            'response_type': 'code',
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
            data={"grant_type": "authorization_code", "code": code},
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

    def get_user_profile(self, access_token: str) -> tuple[str, list[Homey]]:
        data = self._json(
            self._request(
                "GET",
                f"{self.api_base_url}/user/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        )
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("_id"), str)
            or not data["_id"]
            or not isinstance(data.get("homeys"), list)
        ):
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
        return data["_id"], homeys

    def get_user(self, access_token: str) -> list[Homey]:
        return self.get_user_profile(access_token)[1]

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
        response = self._request(
            "POST",
            f"{base_url}/api/manager/users/login",
            json={"token": delegation_token},
            local=True,
        )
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
            capability_ids = item.get("capabilities")
            capability_values = item.get("capabilitiesObj")
            if (
                not isinstance(returned_id, str)
                or returned_id != device_id
                or not isinstance(name, str)
                or not isinstance(device_class, str)
                or (available is not None and not isinstance(available, bool))
                or (ready is not None and not isinstance(ready, bool))
                or (
                    capability_ids is not None
                    and (
                        not isinstance(capability_ids, list)
                        or any(not isinstance(value, str) or not value for value in capability_ids)
                    )
                )
                or (capability_values is not None and not isinstance(capability_values, dict))
            ):
                raise InvalidProviderResponse("Homey device response was invalid.")
            resolved_capabilities = {}
            if capability_values is not None:
                if not all(
                    isinstance(key, str) and key
                    for key in capability_values
                ):
                    raise InvalidProviderResponse("Homey device response was invalid.")
                try:
                    for capability_id, capability in capability_values.items():
                        if not isinstance(capability, dict):
                            raise ObservationError(
                                "Homey capability did not have an object value."
                            )
                        if "value" in capability:
                            resolved_capabilities[capability_id] = json_safe(
                                capability["value"]
                            )
                except ObservationError:
                    raise InvalidProviderResponse(
                        "Homey device response was invalid."
                    ) from None
            capability_ids = list(
                dict.fromkeys(
                    (capability_ids or []) + list(capability_values or {})
                )
            )
            missing_capabilities = [
                capability_id
                for capability_id in capability_ids
                if capability_id not in resolved_capabilities
            ]
            for capability_id in missing_capabilities:
                try:
                    resolved_capabilities[capability_id] = self.get_capability_value(
                        homey_url, homey_session, returned_id, capability_id
                    )
                except ProviderHTTPError as exc:
                    if not exc.local or exc.status_code != 404:
                        raise
            capability_values = resolved_capabilities

            attributes = {}
            for key in (
                "id",
                "name",
                "class",
                "available",
                "ready",
                "zone",
                "virtualClass",
                "lastSeenAt",
                "repair",
                "warningMessage",
                "unavailableMessage",
                "uiIndicator",
                "flags",
                "uri",
            ):
                if key in item:
                    try:
                        attributes[key] = json_safe(item[key])
                    except ObservationError:
                        raise InvalidProviderResponse(
                            "Homey device response was invalid."
                        ) from None
            devices.append(
                Device(
                    id=returned_id,
                    name=name,
                    device_class=device_class,
                    available=available,
                    ready=ready,
                    attributes=attributes,
                    capabilities=capability_values,
                )
            )
        return sorted(devices, key=lambda device: device.name.casefold())

    def get_capability_value(
        self, homey_url: str, homey_session: str, device_id: str, capability_id: str
    ):
        base_url = self._validated_homey_url(homey_url)
        response = self._request(
            "GET",
            f"{base_url}/api/manager/devices/device/{quote(device_id, safe='')}"
            f"/capability/{quote(capability_id, safe='')}",
            headers={"Authorization": f"Bearer {homey_session}"},
            local=True,
        )
        try:
            return json_safe(response.json())
        except (ValueError, requests.exceptions.JSONDecodeError, ObservationError):
            raise InvalidProviderResponse("Homey returned an invalid capability value.") from None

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
    for key in (
        "APP_SECRET_KEY",
        "HOMEY_CLIENT_ID",
        "HOMEY_CLIENT_SECRET",
        "HOMEY_REDIRECT_URI",
        "HOMEY_TOKEN_FILE",
    ):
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
    api_token = app.config.get("ANALYSIS_API_TOKEN")
    if api_token is not None and len(api_token) < 32:
        raise RuntimeError("ANALYSIS_API_TOKEN must contain at least 32 characters.")
    ingest_token = app.config.get("HOMEY_INGEST_TOKEN")
    if ingest_token is not None and len(ingest_token) < 32:
        raise RuntimeError("HOMEY_INGEST_TOKEN must contain at least 32 characters.")
    if (
        isinstance(api_token, str)
        and isinstance(ingest_token, str)
        and hmac.compare_digest(api_token.encode(), ingest_token.encode())
    ):
        raise RuntimeError("HOMEY_INGEST_TOKEN must be separate from ANALYSIS_API_TOKEN.")
    if not isinstance(app.config["HISTORY_RETENTION_DAYS"], int) or (
        app.config["HISTORY_RETENTION_DAYS"] < 1
    ):
        raise RuntimeError("HISTORY_RETENTION_DAYS must be a positive integer.")
    try:
        latitude = float(app.config["BUIENRADAR_LATITUDE"])
        longitude = float(app.config["BUIENRADAR_LONGITUDE"])
    except (TypeError, ValueError):
        raise RuntimeError("Buienradar coordinates must be valid latitude/longitude values.") from None
    if not (
        math.isfinite(latitude)
        and -90 <= latitude <= 90
        and math.isfinite(longitude)
        and -180 <= longitude <= 180
    ):
        raise RuntimeError("Buienradar coordinates must be valid latitude/longitude values.")
    app.config["BUIENRADAR_LATITUDE"] = latitude
    app.config["BUIENRADAR_LONGITUDE"] = longitude


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        APP_SECRET_KEY=os.environ.get("APP_SECRET_KEY"),
        HOMEY_CLIENT_ID=os.environ.get("HOMEY_CLIENT_ID"),
        HOMEY_CLIENT_SECRET=os.environ.get("HOMEY_CLIENT_SECRET"),
        HOMEY_REDIRECT_URI=os.environ.get("HOMEY_REDIRECT_URI"),
        HOMEY_TOKEN_FILE=os.environ.get("HOMEY_TOKEN_FILE"),
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        ANALYSIS_API_TOKEN=os.environ.get("ANALYSIS_API_TOKEN"),
        HOMEY_INGEST_TOKEN=os.environ.get("HOMEY_INGEST_TOKEN"),
        ATHOM_API_BASE_URL="https://api.athom.com",
        HOMEY_HTTP_TIMEOUT=8.0,
        CONTROLLER_FEED_HTTP_TIMEOUT=15.0,
        OAUTH_STATE_TTL=600,
        HISTORY_RETENTION_DAYS=int(os.environ.get("HISTORY_RETENTION_DAYS", "90")),
        BUIENRADAR_LATITUDE=float(os.environ.get("BUIENRADAR_LATITUDE", "52.726")),
        BUIENRADAR_LONGITUDE=float(os.environ.get("BUIENRADAR_LONGITUDE", "5.965")),
        VOLUMIO_BASE_URL=os.environ.get("VOLUMIO_BASE_URL"),
        ROVA_POSTALCODE=os.environ.get("ROVA_POSTALCODE"),
        ROVA_HOUSE_NUMBER=os.environ.get("ROVA_HOUSE_NUMBER"),
        ROVA_ADDITION=os.environ.get("ROVA_ADDITION"),
        HOMEY_CONTROL_CLIENT_ID=os.environ.get("HOMEY_CONTROL_CLIENT_ID"),
        HOMEY_CONTROL_CLIENT_SECRET=os.environ.get("HOMEY_CONTROL_CLIENT_SECRET"),
        HOMEY_CONTROL_REDIRECT_URI=os.environ.get("HOMEY_CONTROL_REDIRECT_URI"),
        GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_CLIENT_ID"),
        GOOGLE_CLIENT_SECRET=os.environ.get("GOOGLE_CLIENT_SECRET"),
        GOOGLE_REDIRECT_URI=os.environ.get("GOOGLE_REDIRECT_URI"),
        GOOGLE_CALENDAR_TOKEN_FILE=os.environ.get("GOOGLE_CALENDAR_TOKEN_FILE"),
        START_MAINTENANCE=None,
        MAX_CONTENT_LENGTH=1_048_576,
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
    if not app.config["ANALYSIS_API_TOKEN"] and not app.testing:
        LOGGER.error(
            "Analysis bearer access is disabled (ANALYSIS_API_TOKEN is not configured)."
        )
    if not app.config["HOMEY_INGEST_TOKEN"] and not app.testing:
        LOGGER.error(
            "Homey event ingestion is disabled (HOMEY_INGEST_TOKEN is not configured)."
        )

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
    app.extensions["homey_token_store"] = PrivateTokenStore(app.config["HOMEY_TOKEN_FILE"])
    app.extensions["homey_repository"] = None
    app.extensions["homey_database_error"] = None
    app.extensions["homey_status_lock"] = threading.RLock()
    app.extensions["homey_collector_status"] = {
        "state": "awaiting_authorization",
        "selected_homey_id": None,
        "last_attempt_at": None,
        "last_success_at": None,
        "last_error": None,
    }
    app.extensions["homey_maintenance_stop"] = threading.Event()
    app.extensions["homey_ingest_rate_lock"] = threading.Lock()
    app.extensions["homey_ingest_rate"] = {}
    app.extensions["buienradar_client"] = BuienradarClient(
        timeout=app.config["CONTROLLER_FEED_HTTP_TIMEOUT"]
    )
    app.extensions["news_client"] = NewsClient(
        timeout=app.config["CONTROLLER_FEED_HTTP_TIMEOUT"]
    )
    app.extensions["energy_client"] = EnergyClient(timeout=app.config["HOMEY_HTTP_TIMEOUT"])
    app.extensions["waste_client"] = None
    app.extensions["waste_client_error"] = None
    if app.config["ROVA_POSTALCODE"] or app.config["ROVA_HOUSE_NUMBER"]:
        try:
            app.extensions["waste_client"] = WasteClient(
                app.config["ROVA_POSTALCODE"],
                app.config["ROVA_HOUSE_NUMBER"],
                app.config["ROVA_ADDITION"],
                timeout=app.config["HOMEY_HTTP_TIMEOUT"],
            )
        except InvalidIntegrationInput as exc:
            app.extensions["waste_client_error"] = str(exc)
    app.extensions["volumio_client"] = None
    app.extensions["volumio_client_error"] = None
    if app.config["VOLUMIO_BASE_URL"]:
        try:
            app.extensions["volumio_client"] = VolumioClient(
                app.config["VOLUMIO_BASE_URL"], timeout=4.0
            )
        except InvalidIntegrationInput as exc:
            app.extensions["volumio_client_error"] = str(exc)

    if app.config["DATABASE_URL"]:
        try:
            repository = PostgresRepository(app.config["DATABASE_URL"])
            repository.verify()
            app.extensions["homey_repository"] = repository
        except Exception as exc:
            app.extensions["homey_database_error"] = type(exc).__name__
            if not app.testing:
                LOGGER.error(
                    "Observer database initialization failed (%s).", type(exc).__name__
                )
    else:
        app.extensions["homey_database_error"] = "DATABASE_URL is not configured."
        if not app.testing:
            LOGGER.error(
                "Observer database initialization failed (DATABASE_URL is not configured)."
            )

    saved_credentials = app.extensions["homey_token_store"].load()
    if saved_credentials:
        persisted_record = AuthRecord(
            tokens=OAuthTokens(
                access_token=saved_credentials["access_token"],
                refresh_token=saved_credentials["refresh_token"],
                expires_at=float(saved_credentials["expires_at"]),
            ),
            account_id=saved_credentials["account_id"],
            selected_homey_id=saved_credentials["selected_homey_id"],
            persisted=True,
        )
        persisted_auth_id = secrets.token_urlsafe(32)
        app.extensions["homey_auth_records"][persisted_auth_id] = persisted_record
        app.extensions["homey_persistent_auth_id"] = persisted_auth_id
        app.extensions["homey_collector_status"]["state"] = "awaiting_events"
        app.extensions["homey_collector_status"]["selected_homey_id"] = (
            persisted_record.selected_homey_id
        )
    else:
        app.extensions["homey_persistent_auth_id"] = None

    @app.after_request
    def secure_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self'; "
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
                if not record.persisted and now - record.last_seen > AUTH_RECORD_TTL:
                    del records[record_id]
            record = records.get(auth_id)
            if record:
                record.last_seen = now
            return auth_id, record

    def persist_record(record: AuthRecord) -> None:
        if not record.account_id:
            return
        with record.lock:
            app.extensions["homey_token_store"].save(
                {
                    "access_token": record.tokens.access_token,
                    "refresh_token": record.tokens.refresh_token,
                    "expires_at": record.tokens.expires_at,
                    "account_id": record.account_id,
                    "selected_homey_id": record.selected_homey_id,
                }
            )
            record.persisted = True
            record.tokens_dirty = False

    def access_token(record: AuthRecord) -> str:
        with record.lock:
            if record.tokens.expires_at <= time.time() + 30:
                record.tokens = client.refresh_tokens(
                    app.config["HOMEY_CLIENT_ID"],
                    app.config["HOMEY_CLIENT_SECRET"],
                    record.tokens.refresh_token,
                )
                record.tokens_dirty = True
            if record.persisted and record.tokens_dirty:
                persist_record(record)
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
                    record.tokens_dirty = True
                    if record.persisted:
                        persist_record(record)
                token = record.tokens.access_token
            return operation(token)

    def discover_homeys(record: AuthRecord) -> list[Homey]:
        account_id, homeys = with_access_token(record, client.get_user_profile)
        with record.lock:
            if record.account_id and account_id != record.account_id:
                raise InvalidProviderResponse("Homey account identity changed.")
            record.account_id = account_id
            record.homeys = homeys
            if len(record.homeys) == 1 and record.selected_homey_id is None:
                record.selected_homey_id = record.homeys[0].id
                if record.persisted:
                    persist_record(record)
            return list(record.homeys)

    def selected_homey(record: AuthRecord) -> Homey | None:
        with record.lock:
            return next(
                (homey for homey in record.homeys if homey.id == record.selected_homey_id),
                None,
            )

    def ensure_homey_session(record: AuthRecord, homey: Homey) -> str:
        with record.lock:
            if not homey.local_url_secure:
                raise LocalHomeyUnavailable
            validated_url = client._validated_homey_url(homey.local_url_secure)
            if record.homey_session and record.homey_session_url == validated_url:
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
                collection_status=collector_status(),
                error=error,
                csrf_token=csrf_token() if record else None,
            ),
            status_code,
        )

    def collector_status() -> dict:
        with app.extensions["homey_status_lock"]:
            status = dict(app.extensions["homey_collector_status"])
        repository = app.extensions["homey_repository"]
        if repository is not None:
            try:
                stored_status = repository.status()
                if stored_status:
                    status.update(
                        {
                            "last_event_received_at": stored_status["last_received_at"],
                            "source_last_event_at": stored_status["last_event_at"],
                            "source_sequence": stored_status["last_sequence"],
                            "source_gap_count": stored_status["gap_count"],
                            "last_gap_at": stored_status["last_gap_at"],
                        }
                    )
            except Exception as exc:
                if is_database_error(exc):
                    app.extensions["homey_database_error"] = type(exc).__name__
                LOGGER.error("Observer status query failed (%s).", type(exc).__name__)
        return status

    def is_database_error(error: Exception) -> bool:
        return type(error).__module__.split(".", 1)[0] == "psycopg"

    def get_repository():
        repository = app.extensions["homey_repository"]
        if repository is None:
            if app.config["DATABASE_URL"]:
                try:
                    repository = PostgresRepository(app.config["DATABASE_URL"])
                    repository.verify()
                    app.extensions["homey_repository"] = repository
                    app.extensions["homey_database_error"] = None
                except Exception as exc:
                    app.extensions["homey_database_error"] = type(exc).__name__
                    LOGGER.error(
                        "Observer database retry failed (%s).", type(exc).__name__
                    )
        return repository

    def prune_history_once() -> None:
        repository = get_repository()
        if repository is None:
            return
        try:
            repository.prune_history(
                at=datetime.now(timezone.utc),
                retention_days=app.config["HISTORY_RETENTION_DAYS"],
            )
            app.extensions["homey_database_error"] = None
        except Exception as exc:
            if is_database_error(exc):
                app.extensions["homey_database_error"] = type(exc).__name__
            LOGGER.error("Observer retention cleanup failed (%s).", type(exc).__name__)

    def maintenance_loop() -> None:
        stop = app.extensions["homey_maintenance_stop"]
        while not stop.wait(24 * 60 * 60):
            prune_history_once()

    @app.get("/observer")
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
            if not record.persisted:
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
            record.account_id, record.homeys = with_access_token(
                record, client.get_user_profile
            )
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
        account_conflict = False
        try:
            with app.extensions["homey_auth_lock"]:
                existing_auth_id = app.extensions.get("homey_persistent_auth_id")
                existing_record = app.extensions["homey_auth_records"].get(
                    existing_auth_id
                )
                if existing_record and existing_record.account_id != record.account_id:
                    account_conflict = True
                elif existing_record:
                    with existing_record.lock:
                        previous_tokens = existing_record.tokens
                        previous_homeys = existing_record.homeys
                        previous_selection = existing_record.selected_homey_id
                        previous_dirty = existing_record.tokens_dirty
                        existing_record.tokens = record.tokens
                        existing_record.tokens_dirty = True
                        existing_record.homeys = record.homeys
                        if (
                            existing_record.selected_homey_id is None
                            and len(existing_record.homeys) == 1
                        ):
                            existing_record.selected_homey_id = existing_record.homeys[0].id
                        record = existing_record
                        try:
                            persist_record(record)
                        except TokenStoreError:
                            record.tokens = previous_tokens
                            record.homeys = previous_homeys
                            record.selected_homey_id = previous_selection
                            record.tokens_dirty = previous_dirty
                            raise
                    auth_id = existing_auth_id
                else:
                    if len(record.homeys) == 1:
                        record.selected_homey_id = record.homeys[0].id
                    auth_id = secrets.token_urlsafe(32)
                    persist_record(record)
                    app.extensions["homey_auth_records"][auth_id] = record
                    app.extensions["homey_persistent_auth_id"] = auth_id
        except TokenStoreError:
            return render_dashboard(
                record=None,
                error="Private Homey token storage is unavailable; sign-in was not saved.",
                status_code=503,
            )
        if account_conflict:
            return render_dashboard(
                record=None,
                error=(
                    "This service is already connected to a different Homey account. "
                    "Remove its private token file before changing accounts."
                ),
                status_code=409,
            )
        session.clear()
        session.permanent = True
        session["auth_id"] = auth_id
        csrf_token()
        with app.extensions["homey_status_lock"]:
            app.extensions["homey_collector_status"]["selected_homey_id"] = (
                record.selected_homey_id
            )
            app.extensions["homey_collector_status"]["state"] = (
                "awaiting_homey_selection"
                if record.homeys and record.selected_homey_id is None
                else "awaiting_events"
            )
            app.extensions["homey_collector_status"]["last_error"] = None
        return redirect(url_for("controller_dashboard") if record.selected_homey_id else url_for("dashboard"))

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
        if not homeys or not any(homey.id == selected_id for homey in homeys):
            abort(400)
        try:
            with record.lock:
                previous_selection = record.selected_homey_id
                record.selected_homey_id = selected_id
                record.homey_session = None
                record.homey_session_url = None
                try:
                    if record.persisted:
                        persist_record(record)
                except TokenStoreError:
                    record.selected_homey_id = previous_selection
                    raise
        except TokenStoreError:
            return render_dashboard(
                record=record,
                error="Private Homey token storage failed; the selection was not saved.",
                status_code=503,
            )
        with app.extensions["homey_status_lock"]:
            app.extensions["homey_collector_status"].update(
                {
                    "state": "awaiting_events",
                    "selected_homey_id": selected_id,
                    "last_error": None,
                }
            )
        return redirect(url_for("dashboard"))

    @app.post("/logout")
    def logout():
        auth_id, record = get_auth_record()
        if not valid_csrf():
            abort(400)
        if auth_id and record and not record.persisted:
            with app.extensions["homey_auth_lock"]:
                app.extensions["homey_auth_records"].pop(auth_id, None)
        session.clear()
        return redirect(url_for("dashboard"))

    def analysis_authorized() -> bool:
        authorization = request.headers.getlist("Authorization")
        if authorization:
            if len(authorization) != 1:
                return False
            parts = authorization[0].split()
            configured = app.config.get("ANALYSIS_API_TOKEN")
            return bool(
                len(parts) == 2
                and parts[0].lower() == "bearer"
                and isinstance(configured, str)
                and hmac.compare_digest(parts[1].encode(), configured.encode())
            )
        _auth_id, record = get_auth_record()
        return record is not None

    def api_denied():
        return jsonify({"error": "unauthorized"}), 401

    def controller_repository():
        return get_repository()

    def controller_csrf_valid():
        expected = session.get("csrf_token")
        supplied = request.headers.getlist("X-CSRF-Token")
        return (
            len(supplied) == 1
            and isinstance(expected, str)
            and hmac.compare_digest(supplied[0], expected)
        )

    register_homey_control(app, get_auth_record, controller_csrf_valid)
    register_google_calendar(app, get_auth_record, controller_csrf_valid)

    @app.get("/controller")
    @app.get("/")
    def controller_dashboard():
        _auth_id, record = get_auth_record()
        if record is None:
            return redirect(url_for("login"))
        repository = controller_repository()
        layout = DEFAULT_LAYOUT
        warning = None
        if repository is None:
            warning = "Shared layout storage is unavailable. Apply schema.sql and check the database."
        else:
            try:
                layout = repository.controller_layout() or DEFAULT_LAYOUT
                layout = validate_layout(layout)
            except Exception as exc:
                LOGGER.error("Controller layout query failed (%s).", type(exc).__name__)
                layout = DEFAULT_LAYOUT
                warning = "Saved layout could not be read; showing the default layout."
        return render_template(
            "controller.html",
            csrf_token=csrf_token(),
            layout=layout,
            warning=warning,
            volumio_configured=app.extensions["volumio_client"] is not None,
            volumio_invalid=app.extensions["volumio_client_error"] is not None,
        )

    @app.get("/api/v1/controller/health")
    def controller_health():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        return jsonify(system_health(controller_repository()))

    @app.get("/api/v1/controller/layout")
    def controller_get_layout():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        repository = controller_repository()
        if repository is None:
            return jsonify({"error": "shared layout storage unavailable"}), 503
        try:
            saved_layout = repository.controller_layout() or DEFAULT_LAYOUT
        except Exception as exc:
            LOGGER.error("Controller layout query failed (%s).", type(exc).__name__)
            return jsonify({"error": "shared layout storage unavailable"}), 503
        try:
            layout = validate_layout(saved_layout)
        except InvalidIntegrationInput:
            return jsonify({"error": "saved layout is invalid"}), 503
        return jsonify(layout)

    @app.put("/api/v1/controller/layout")
    def controller_save_layout():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        if not controller_csrf_valid():
            return jsonify({"error": "csrf validation failed"}), 400
        try:
            layout = validate_layout(request.get_json(silent=False))
        except (InvalidIntegrationInput, TypeError, ValueError):
            return jsonify({"error": "invalid layout"}), 400
        repository = controller_repository()
        if repository is None:
            return jsonify({"error": "shared layout storage unavailable"}), 503
        try:
            repository.save_controller_layout(layout)
        except Exception as exc:
            if is_database_error(exc):
                app.extensions["homey_database_error"] = type(exc).__name__
            LOGGER.error("Controller layout save failed (%s).", type(exc).__name__)
            return jsonify({"error": "shared layout storage unavailable"}), 503
        return jsonify(layout)

    @app.get("/api/v1/controller/weather")
    def controller_weather():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        try:
            data = app.extensions["buienradar_client"].current(
                app.config["BUIENRADAR_LATITUDE"],
                app.config["BUIENRADAR_LONGITUDE"],
            )
        except IntegrationUnavailable as exc:
            LOGGER.warning("Weather update failed: %s", exc)
            return jsonify({"error": "weather service unavailable"}), 503
        return jsonify(data)

    @app.get("/api/v1/controller/news")
    def controller_news():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        try:
            data = app.extensions["news_client"].headlines()
        except IntegrationUnavailable as exc:
            LOGGER.warning("News update failed: %s", exc)
            return jsonify({"error": "news service unavailable"}), 503
        return jsonify(data)

    @app.get("/api/v1/controller/energy")
    def controller_energy():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        data = app.extensions["energy_client"].prices()
        return jsonify(data), 503 if len(data["errors"]) == 2 else 200

    @app.get("/api/v1/controller/waste")
    def controller_waste():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        calendar = app.extensions["waste_client"]
        if calendar is None:
            error = app.extensions["waste_client_error"] or "Waste collection address not configured."
            return jsonify({"error": error}), 503
        try:
            data = calendar.upcoming()
        except IntegrationUnavailable:
            return jsonify({"error": "Waste calendar is unavailable right now."}), 503
        return jsonify(data)

    @app.get("/api/v1/controller/volumio/state")
    def controller_volumio_state():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        player = app.extensions["volumio_client"]
        if player is None:
            return jsonify({"error": "Volumio is not configured"}), 503
        try:
            return jsonify(player.state())
        except IntegrationUnavailable:
            return jsonify({"error": "Volumio is unavailable"}), 503

    @app.get("/api/v1/controller/volumio/browse")
    def controller_volumio_browse():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        uris = request.args.getlist("uri")
        if len(uris) > 1:
            return jsonify({"error": "invalid browse location"}), 400
        player = app.extensions["volumio_client"]
        if player is None:
            return jsonify({"error": "Volumio is not configured"}), 503
        try:
            return jsonify(player.browse(uris[0] if uris else ""))
        except InvalidIntegrationInput:
            return jsonify({"error": "invalid browse location"}), 400
        except IntegrationUnavailable:
            return jsonify({"error": "Volumio is unavailable"}), 503

    @app.post("/api/v1/controller/volumio/command")
    def controller_volumio_command():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        if not controller_csrf_valid():
            return jsonify({"error": "csrf validation failed"}), 400
        player = app.extensions["volumio_client"]
        if player is None:
            return jsonify({"error": "Volumio is not configured"}), 503
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"command"}:
            return jsonify({"error": "invalid playback command"}), 400
        try:
            result = player.command(body["command"])
        except InvalidIntegrationInput:
            return jsonify({"error": "playback command is not allowed"}), 400
        except IntegrationUnavailable:
            return jsonify({"error": "Volumio is unavailable"}), 503
        return jsonify({"result": result})

    @app.post("/api/v1/controller/volumio/play")
    def controller_volumio_play():
        _auth_id, record = get_auth_record()
        if record is None:
            return api_denied()
        if not controller_csrf_valid():
            return jsonify({"error": "csrf validation failed"}), 400
        player = app.extensions["volumio_client"]
        if player is None:
            return jsonify({"error": "Volumio is not configured"}), 503
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"location", "uri", "service", "type"}:
            return jsonify({"error": "invalid music selection"}), 400
        try:
            player.play_from_browse(body["location"], body["uri"], body["service"], body["type"])
        except InvalidIntegrationInput:
            return jsonify({"error": "music selection is invalid or no longer available"}), 400
        except IntegrationUnavailable:
            return jsonify({"error": "Playback could not be confirmed; check the player before retrying."}), 503
        return jsonify({"accepted": True})

    def api_database_unavailable():
        return jsonify({"error": "analysis database unavailable"}), 503

    def query_value(name: str) -> str | None:
        values = request.args.getlist(name)
        if len(values) > 1:
            raise ValueError(f"{name} must appear once.")
        return values[0] if values else None

    def pagination() -> tuple[int, int]:
        limit_value = query_value("limit")
        offset_value = query_value("offset")
        try:
            limit = int(limit_value) if limit_value is not None else 100
            offset = int(offset_value) if offset_value is not None else 0
        except ValueError:
            raise ValueError("limit and offset must be integers.") from None
        if not 1 <= limit <= 500 or not 0 <= offset <= 100_000:
            raise ValueError("limit must be 1..500 and offset must be 0..100000.")
        return limit, offset

    def query_timestamp(name: str) -> datetime | None:
        value = query_value(name)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"{name} must be an ISO-8601 timestamp.") from None
        if parsed.tzinfo is None:
            raise ValueError(f"{name} must include a timezone.") from None
        return parsed.astimezone(timezone.utc)

    def ingest_authorized() -> bool:
        supplied = request.headers.getlist("Authorization")
        configured = app.config.get("HOMEY_INGEST_TOKEN")
        if len(supplied) != 1 or not isinstance(configured, str):
            return False
        parts = supplied[0].split()
        return bool(
            len(parts) == 2
            and parts[0].lower() == "bearer"
            and hmac.compare_digest(parts[1].encode(), configured.encode())
        )

    def ingest_rate_limited() -> bool:
        address = request.remote_addr or "unknown"
        now = time.monotonic()
        with app.extensions["homey_ingest_rate_lock"]:
            buckets = app.extensions["homey_ingest_rate"]
            recent = [item for item in buckets.get(address, []) if now - item < 60]
            if len(recent) >= 120:
                buckets[address] = recent
                return True
            recent.append(now)
            buckets[address] = recent
            if len(buckets) > 1024:
                oldest_address = next(iter(buckets))
                if oldest_address != address:
                    buckets.pop(oldest_address, None)
            return False

    def reject_duplicate_json_keys(pairs):
        parsed = {}
        for key, value in pairs:
            if key in parsed:
                raise ValueError("duplicate JSON key")
            parsed[key] = value
        return parsed

    def reject_json_constant(_value):
        raise ValueError("non-standard JSON number")

    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify({"error": "request too large"}), 413

    @app.post("/api/v1/observer/events")
    def receive_observer_events():
        if not app.config.get("HOMEY_INGEST_TOKEN"):
            return jsonify({"error": "event ingestion is not configured"}), 503
        if not ingest_authorized():
            return api_denied()
        if ingest_rate_limited():
            return jsonify({"error": "rate limit exceeded"}), 429
        if request.mimetype != "application/json":
            return jsonify({"error": "application/json is required"}), 415
        if (
            request.content_length is not None
            and request.content_length > app.config["MAX_CONTENT_LENGTH"]
        ):
            return jsonify({"error": "request too large"}), 413
        try:
            raw_body = request.get_data(cache=False)
            body = json.loads(
                raw_body.decode("utf-8"),
                object_pairs_hook=reject_duplicate_json_keys,
                parse_constant=reject_json_constant,
            )
            events = validate_ingest_events(body)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return jsonify({"error": "invalid observer event"}), 400

        repository = get_repository()
        if repository is None:
            return api_database_unavailable()
        try:
            acknowledged = repository.ingest_events(
                events,
                retention_days=app.config["HISTORY_RETENTION_DAYS"],
            )
        except IngestValidationError:
            return jsonify({"error": "invalid observer event"}), 400
        except IngestConflictError:
            return jsonify({"error": "event stream conflict"}), 409
        except Exception as exc:
            if is_database_error(exc):
                app.extensions["homey_database_error"] = type(exc).__name__
            LOGGER.error("Observer event transaction failed (%s).", type(exc).__name__)
            return api_database_unavailable()
        app.extensions["homey_database_error"] = None
        accepted_at = datetime.now(timezone.utc).isoformat()
        with app.extensions["homey_status_lock"]:
            app.extensions["homey_collector_status"].update(
                {
                    "state": "ok",
                    "selected_homey_id": events[-1]["homey_id"],
                    "last_attempt_at": accepted_at,
                    "last_success_at": accepted_at,
                    "last_error": None,
                }
            )
        return jsonify({"acknowledged_event_ids": acknowledged})

    @app.get("/api/v1/status")
    def observer_status_api():
        if not analysis_authorized():
            return api_denied()
        status = collector_status()
        status.update(
            {
                "database": (
                    "ready"
                    if app.extensions["homey_repository"] is not None
                    and app.extensions["homey_database_error"] is None
                    else "unavailable"
                ),
                "observer_mode": "event-driven",
                "history_retention_days": app.config["HISTORY_RETENTION_DAYS"],
            }
        )
        return jsonify(status)

    @app.get("/api/v1/devices")
    def current_devices_api():
        if not analysis_authorized():
            return api_denied()
        repository = app.extensions["homey_repository"]
        if repository is None:
            return api_database_unavailable()
        try:
            homey_id = query_value("homey_id")
            if homey_id is not None and len(homey_id) > 256:
                raise ValueError("homey_id is too long.")
            limit, offset = pagination()
            items, total = repository.current(
                homey_id=homey_id, limit=limit, offset=offset
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            if is_database_error(exc):
                app.extensions["homey_database_error"] = type(exc).__name__
            LOGGER.error("Current inventory query failed (%s).", type(exc).__name__)
            return api_database_unavailable()
        return jsonify(
            {"items": items, "total": total, "limit": limit, "offset": offset}
        )

    @app.get("/api/v1/history")
    def device_history_api():
        if not analysis_authorized():
            return api_denied()
        repository = app.extensions["homey_repository"]
        if repository is None:
            return api_database_unavailable()
        try:
            homey_id = query_value("homey_id")
            device_id = query_value("device_id")
            field_name = query_value("field")
            if any(value is not None and len(value) > 256 for value in (homey_id, device_id)):
                raise ValueError("A device or Homey filter is too long.")
            if field_name is not None and len(field_name) > 512:
                raise ValueError("field is too long.")
            since = query_timestamp("since")
            until = query_timestamp("until")
            if since and until and since > until:
                raise ValueError("since must not be later than until.")
            limit, offset = pagination()
            items, total = repository.history(
                homey_id=homey_id,
                device_id=device_id,
                field=field_name,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            if is_database_error(exc):
                app.extensions["homey_database_error"] = type(exc).__name__
            LOGGER.error("History query failed (%s).", type(exc).__name__)
            return api_database_unavailable()
        return jsonify(
            {"items": items, "total": total, "limit": limit, "offset": offset}
        )

    if app.extensions["homey_repository"]:
        try:
            saved_status = app.extensions["homey_repository"].status()
            if saved_status:
                app.extensions["homey_collector_status"].update(
                    {
                        "last_attempt_at": saved_status["updated_at"],
                        "last_success_at": saved_status["last_success_at"],
                        "selected_homey_id": saved_status["selected_homey_id"],
                        "state": saved_status["state"],
                    }
                )
        except Exception as exc:
            if is_database_error(exc):
                app.extensions["homey_database_error"] = type(exc).__name__
            LOGGER.error("Observer status initialization failed (%s).", type(exc).__name__)

    should_start_maintenance = app.config["START_MAINTENANCE"]
    if should_start_maintenance is None:
        should_start_maintenance = not app.testing
    if should_start_maintenance:
        prune_history_once()
        worker = threading.Thread(
            target=maintenance_loop,
            name="homey-observer-retention",
            daemon=True,
        )
        app.extensions["homey_maintenance_thread"] = worker
        worker.start()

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
