"""Provider clients and validation for the household controller."""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import psycopg
import requests


WEATHER_URL = "https://data.buienradar.nl/2.0/feed/json"
NEWS_URL = "https://www.volkskrant.nl/voorpagina/rss.xml"
NEWS_MAX_BYTES = 1_000_000
WASTE_URL = "https://www.rova.nl/api/waste-calendar/upcoming"
WASTE_MAX_BYTES = 100_000
ENERGY_URL = "https://api.anwb.nl/energy/energy-services/v3/tarieven"
ENERGY_MAX_BYTES = 100_000
_WASTE_TYPES = {"PMD": "pmd", "GFT": "gft", "PAP": "paper"}
BLOCK_TYPES = {"weather", "news", "waste", "calendar", "homey", "volumio", "grafana", "energy"}
BLOCK_SIZES = {"small", "medium", "large", "wide"}
_BLOCK_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_PLAYER_COMMANDS = {"play", "pause", "toggle", "stop", "prev", "next"}
_PLAYABLE_TYPES = {"song", "song-with-favourites", "track", "playlist", "album", "folder", "folder-with-favourites"}
_PLAYABLE_SERVICES = {"spop": "spotify:", "qobuz": "qobuz://"}
LOGGER = logging.getLogger(__name__)


def system_health(repository):
    """Return local host measurements and aggregate database statistics."""
    try:
        temperature = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000
    except (OSError, ValueError):
        temperature = None
    try:
        disk = shutil.disk_usage("/")
        disk_data = {"total_bytes": disk.total, "free_bytes": disk.free,
                     "used_percent": round((disk.total - disk.free) / disk.total * 100, 1)}
    except (OSError, ZeroDivisionError):
        disk_data = None
    try:
        load = list(os.getloadavg())
    except (OSError, AttributeError):
        load = None
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    try:
        app_version = version("homey-readonly-dashboard")
    except PackageNotFoundError:
        app_version = None
    except OSError as exc:
        LOGGER.warning("Controller package version is unavailable (%s).", type(exc).__name__)
        app_version = None
    database = None
    if repository is not None:
        try:
            database = repository.controller_database_metrics()
        except psycopg.Error as exc:
            LOGGER.error("Controller database metrics failed (%s).", type(exc).__name__)
    return {
        "temperature_c": temperature,
        "disk": disk_data,
        "load_average": load,
        "uptime_seconds": uptime,
        "version": app_version,
        "database": database,
    }


class IntegrationUnavailable(Exception):
    """A provider is unreachable or returned an unusable response."""


class InvalidIntegrationInput(ValueError):
    """A dashboard-provided value is outside the provider contract."""


def validate_layout(value):
    if not isinstance(value, dict) or set(value) != {"version", "blocks"}:
        raise InvalidIntegrationInput("Layout must contain version and blocks.")
    if value["version"] != 1 or not isinstance(value["blocks"], list):
        raise InvalidIntegrationInput("Unsupported layout version.")
    if len(value["blocks"]) > 12:
        raise InvalidIntegrationInput("Layout can contain at most 12 blocks.")
    blocks, seen, seen_types = [], set(), set()
    for item in value["blocks"]:
        if not isinstance(item, dict) or set(item) != {"id", "type", "size"}:
            raise InvalidIntegrationInput("Each block needs id, type, and size.")
        block_id, block_type, size = item["id"], item["type"], item["size"]
        if (
            not isinstance(block_id, str)
            or not _BLOCK_ID.fullmatch(block_id)
            or block_id in seen
            or not isinstance(block_type, str)
            or block_type not in BLOCK_TYPES
            or block_type in seen_types
            or not isinstance(size, str)
            or size not in BLOCK_SIZES
        ):
            raise InvalidIntegrationInput("Layout contains an invalid block.")
        seen.add(block_id)
        seen_types.add(block_type)
        blocks.append({"id": block_id, "type": block_type, "size": size})
    return {"version": 1, "blocks": blocks}


DEFAULT_LAYOUT = {
    "version": 1,
    "blocks": [
        {"id": "weather", "type": "weather", "size": "medium"},
        {"id": "news", "type": "news", "size": "medium"},
        {"id": "waste", "type": "waste", "size": "small"},
        {"id": "calendar", "type": "calendar", "size": "large"},
        {"id": "energy", "type": "energy", "size": "large"},
        {"id": "homey", "type": "homey", "size": "wide"},
        {"id": "music", "type": "volumio", "size": "large"},
    ],
}


def _download_limited(http, url, *, timeout, max_bytes, label, params=None):
    try:
        response = http.get(
            url, params=params, timeout=timeout, allow_redirects=False, stream=True
        )
        try:
            if response.is_redirect:
                raise IntegrationUnavailable(f"{label} service redirected the request.")
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content) > max_bytes:
                    raise IntegrationUnavailable(f"{label} response is too large.")
        finally:
            response.close()
    except requests.RequestException:
        raise IntegrationUnavailable(f"{label} service is unavailable.") from None
    return bytes(content)


class EnergyClient:
    """Public ANWB all-in hourly electricity and gas prices in euro cents."""

    def __init__(self, *, timeout=6.0, http=None, clock=time.monotonic, now=None):
        self.timeout = timeout
        self.http = http or requests.Session()
        self.http.trust_env = False
        self.clock = clock
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._cached = {}

    def prices(self):
        start = self.now().astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=24)
        params = {
            "startDate": start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "endDate": end.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "interval": "HOUR",
        }
        series, errors = {}, {}
        for utility in ("electricity", "gas"):
            cached = self._cached.get(utility)
            if cached and cached[0] == start and self.clock() < cached[1]:
                series[utility] = cached[2]
                continue
            try:
                content = _download_limited(
                    self.http, f"{ENERGY_URL}/{utility}", params=params, timeout=self.timeout,
                    max_bytes=ENERGY_MAX_BYTES, label=f"ANWB {utility}",
                )
                series[utility] = self._parse(content, start, end)
                self._cached[utility] = (start, self.clock() + 300, series[utility])
            except IntegrationUnavailable as exc:
                LOGGER.warning("ANWB %s prices unavailable: %s", utility, exc)
                errors[utility] = "Price data is unavailable."
                series[utility] = {}
        hours = []
        for offset in range(24):
            instant = start + timedelta(hours=offset)
            hours.append({
                "start": instant.isoformat().replace("+00:00", "Z"),
                "electricity": series["electricity"].get(instant),
                "gas": series["gas"].get(instant),
            })
        return {"hours": hours, "errors": errors}

    @staticmethod
    def _parse(content, start, end):
        try:
            data = json.loads(content)
            entries = data["data"]
            if not isinstance(entries, list) or len(entries) > 200:
                raise ValueError
            result = {}
            for entry in entries:
                instant = datetime.fromisoformat(entry["date"])
                value = entry["values"]["allInPrijs"]
                if instant.utcoffset() is None:
                    raise ValueError
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                ):
                    raise ValueError
                instant = instant.astimezone(timezone.utc)
                if instant.minute or instant.second or instant.microsecond:
                    raise ValueError
                if start <= instant < end:
                    if instant in result:
                        raise ValueError
                    result[instant] = value
            return result
        except (ValueError, TypeError, KeyError, OverflowError):
            raise IntegrationUnavailable("ANWB returned invalid price data.") from None


class WasteClient:
    """Upcoming household waste collections from the ROVA calendar."""

    def __init__(
        self, postalcode, house_number, addition="", *, timeout=6.0, http=None,
        clock=time.monotonic, today=None,
    ):
        postalcode = str(postalcode or "").replace(" ", "").upper()
        house_number = str(house_number or "").strip()
        addition = str(addition or "").strip()
        if not (
            re.fullmatch(r"[1-9][0-9]{3}[A-Z]{2}", postalcode)
            and re.fullmatch(r"[1-9][0-9]{0,4}", house_number)
            and re.fullmatch(r"[A-Za-z0-9-]{0,10}", addition)
        ):
            raise InvalidIntegrationInput("Waste collection address is invalid.")
        self.params = {
            "postalcode": postalcode, "houseNumber": house_number,
            "addition": addition, "take": 8,
        }
        self.timeout = timeout
        self.http = http or requests.Session()
        self.http.trust_env = False
        self.clock = clock
        self.today = today or (lambda: datetime.now(ZoneInfo("Europe/Amsterdam")).date())
        self._cached = None

    def upcoming(self):
        now = self.clock()
        if not self._cached or now >= self._cached[0]:
            content = _download_limited(
                self.http, WASTE_URL, params=self.params, timeout=self.timeout,
                max_bytes=WASTE_MAX_BYTES, label="Waste calendar",
            )
            self._cached = (now + 3600, self._parse(content))
        today = self.today().isoformat()
        return {"items": [item for item in self._cached[1] if item["date"] >= today][:3]}

    @staticmethod
    def _parse(content):
        try:
            entries = json.loads(content)
            items = [
                {
                    "date": date.fromisoformat(entry["date"][:10]).isoformat(),
                    "type": _WASTE_TYPES.get(entry["wasteType"]["code"], "other"),
                    "title": str(entry["wasteType"]["title"]),
                }
                for entry in entries
            ]
        except (ValueError, TypeError, KeyError):
            raise IntegrationUnavailable("Waste calendar returned invalid data.") from None
        return sorted(items, key=lambda item: item["date"])


class NewsClient:
    """Front-page headlines from the public de Volkskrant RSS feed."""

    def __init__(self, *, timeout=6.0, http=None, clock=time.monotonic):
        self.timeout = timeout
        self.http = http or requests.Session()
        self.http.trust_env = False
        self.clock = clock
        self._cached = None

    def headlines(self):
        now = self.clock()
        if self._cached and now < self._cached[0]:
            return self._cached[1]
        data = {"items": self._parse(self._download())}
        self._cached = (now + 300, data)
        return data

    def _download(self):
        return _download_limited(
            self.http, NEWS_URL, timeout=self.timeout, max_bytes=NEWS_MAX_BYTES, label="News"
        )

    @staticmethod
    def _parse(content):
        try:
            text = content.decode("utf-8-sig")
            # Refuse DTDs so the feed cannot define expanding entities.
            if "<!DOCTYPE" in text or "<!ENTITY" in text:
                raise IntegrationUnavailable("News service returned invalid data.")
            root = ElementTree.fromstring(text)
        except (UnicodeDecodeError, ElementTree.ParseError):
            raise IntegrationUnavailable("News service returned invalid data.") from None
        items = []
        for node in root.iter("item"):
            title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            if not title or not link.startswith("https://www.volkskrant.nl/"):
                continue
            try:
                published = parsedate_to_datetime(node.findtext("pubDate") or "").isoformat()
            except (TypeError, ValueError):
                published = None
            items.append({"title": title, "link": link, "published": published})
            if len(items) == 10:
                break
        if not items:
            raise IntegrationUnavailable("News service returned no headlines.")
        return items


class BuienradarClient:
    def __init__(self, *, timeout=6.0, http=None):
        self.timeout = timeout
        self.http = http or requests.Session()
        self.http.trust_env = False

    def current(self, latitude, longitude):
        try:
            response = self.http.get(
                WEATHER_URL, timeout=self.timeout, allow_redirects=False
            )
            if response.is_redirect:
                raise IntegrationUnavailable("Weather service redirected the request.")
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError):
            raise IntegrationUnavailable("Weather service is unavailable.") from None
        if not isinstance(payload, dict):
            raise IntegrationUnavailable("Weather service returned invalid data.")
        actual = payload.get("actual")
        forecast = payload.get("forecast")
        measurements = actual.get("stationmeasurements") if isinstance(actual, dict) else None
        forecasts = forecast.get("fivedayforecast") if isinstance(forecast, dict) else None
        if not isinstance(measurements, list) or not isinstance(forecasts, list):
            raise IntegrationUnavailable("Weather service returned invalid data.")
        stations = [
            item
            for item in measurements
            if isinstance(item, dict)
            and isinstance(item.get("lat"), (float, int))
            and isinstance(item.get("lon"), (float, int))
        ]
        nearest = min(
            stations,
            key=lambda item: (item["lat"] - latitude) ** 2
            + (item["lon"] - longitude) ** 2,
            default=None,
        )
        return {
            "station": nearest,
            "forecast": [item for item in forecasts[:5] if isinstance(item, dict)],
        }


class VolumioClient:
    """HTTP-only LAN client; the base URL is trusted server configuration."""

    def __init__(self, base_url, *, timeout=4.0, http=None, resolve=True):
        self.resolve = resolve
        self.base_url = self._validated_base_url(base_url, resolve=resolve)
        self.timeout = timeout
        self.http = http or requests.Session()
        self.http.trust_env = False

    @staticmethod
    def _validated_base_url(value, *, resolve):
        try:
            parsed = urlsplit(value)
            host = parsed.hostname
            port = parsed.port
        except (TypeError, ValueError):
            raise InvalidIntegrationInput("Volumio address is invalid.") from None
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise InvalidIntegrationInput("Volumio address is invalid.")
        expected_port = 80 if parsed.scheme == "http" else 443
        if port not in (None, expected_port):
            raise InvalidIntegrationInput("Volumio must use its standard port.")
        if resolve:
            try:
                addresses = {
                    ipaddress.ip_address(info[4][0])
                    for info in socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80))
                }
                if not addresses or any(
                    (not address.is_private and not address.is_loopback)
                    or address.is_link_local
                    or address.is_multicast
                    or address.is_unspecified
                    or address.is_reserved
                    for address in addresses
                ):
                    raise InvalidIntegrationInput("Volumio must resolve to a private LAN address.")
            except (OSError, ValueError):
                raise InvalidIntegrationInput("Volumio must resolve to a private LAN address.") from None
        return f"{parsed.scheme}://{parsed.netloc}"

    def _get(self, path, *, expect_json=True, **params):
        if self.resolve:
            self._validated_base_url(self.base_url, resolve=True)
        try:
            response = self.http.get(
                f"{self.base_url}{path}",
                params=params,
                timeout=self.timeout,
                allow_redirects=False,
            )
            if response.is_redirect or 300 <= response.status_code < 400:
                raise IntegrationUnavailable("Volumio redirected the request.")
            response.raise_for_status()
            try:
                return response.json()
            except ValueError:
                if expect_json:
                    raise IntegrationUnavailable("Volumio returned invalid data.") from None
                return {}
        except (requests.RequestException, ValueError):
            raise IntegrationUnavailable("Volumio is unavailable.") from None

    def state(self):
        data = self._get("/api/v1/getState")
        if not isinstance(data, dict):
            raise IntegrationUnavailable("Volumio returned invalid player state.")
        return data

    def browse(self, uri=""):
        if not isinstance(uri, str) or len(uri) > 512 or any(ord(char) < 32 for char in uri):
            raise InvalidIntegrationInput("Browse location is invalid.")
        if uri.startswith(("http:", "https:", "//")) or "\\" in uri:
            raise InvalidIntegrationInput("Browse location is invalid.")
        data = self._get("/api/v1/browse", **({"uri": uri} if uri else {}))
        if not isinstance(data, dict) or not isinstance(data.get("navigation"), dict):
            raise IntegrationUnavailable("Volumio returned invalid browse data.")
        return data

    def command(self, command):
        if not isinstance(command, str) or command not in _PLAYER_COMMANDS:
            raise InvalidIntegrationInput("Playback command is not allowed.")
        return self._get("/api/v1/commands/", expect_json=False, cmd=command)

    def play_from_browse(self, location, uri, service, item_type):
        if (
            not isinstance(uri, str)
            or not isinstance(service, str)
            or not isinstance(item_type, str)
            or service not in _PLAYABLE_SERVICES
            or item_type not in _PLAYABLE_TYPES
            or not uri.startswith(_PLAYABLE_SERVICES[service])
            or len(uri) > 512
            or any(ord(char) < 32 for char in uri)
        ):
            raise InvalidIntegrationInput("Selected music is not playable.")

        navigation = self.browse(location)["navigation"]
        lists = navigation.get("lists")
        if not isinstance(lists, list):
            raise IntegrationUnavailable("Volumio returned invalid browse data.")
        selected = next(
            (
                item
                for group in lists
                if isinstance(group, dict) and isinstance(group.get("items"), list)
                for item in group["items"]
                if isinstance(item, dict)
                and item.get("uri") == uri
                and item.get("service") == service
                and item.get("type") == item_type
            ),
            None,
        )
        if selected is None:
            raise InvalidIntegrationInput("Selected music is no longer in this list.")
        if self.resolve:
            self._validated_base_url(self.base_url, resolve=True)
        try:
            response = self.http.post(
                f"{self.base_url}/api/v1/addPlay",
                json=selected,
                timeout=self.timeout,
                allow_redirects=False,
            )
            if response.is_redirect or 300 <= response.status_code < 400:
                raise IntegrationUnavailable("Volumio redirected the request.")
            response.raise_for_status()
            try:
                result = response.json()
            except ValueError:
                raise IntegrationUnavailable("Volumio returned an invalid playback response.") from None
            if not isinstance(result, dict) or result.get("response") != "success":
                raise IntegrationUnavailable("Volumio did not accept playback.")
        except requests.RequestException:
            raise IntegrationUnavailable("Playback could not be confirmed.") from None
