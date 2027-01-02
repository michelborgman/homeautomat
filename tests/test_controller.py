import json
import threading
import unittest
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import psycopg
import requests

from controller import (
    BuienradarClient,
    DEFAULT_LAYOUT,
    EnergyClient,
    IntegrationUnavailable,
    InvalidIntegrationInput,
    NewsClient,
    VolumioClient,
    WasteClient,
    system_health,
    validate_layout,
)


class FakeResponse:
    def __init__(self, value, *, status=200, redirect=False):
        self.value = value
        self.status_code = status
        self.is_redirect = redirect

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("HTTP failure")

    def json(self):
        return self.value


class FakeFeed(FakeResponse):
    def iter_content(self, _size):
        yield self.value

    def close(self):
        pass


class FakeHTTP:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.trust_env = True

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse({"response": "success"})


class ControllerClientTests(unittest.TestCase):
    def test_energy_prices_use_all_in_values_and_preserve_missing_hours(self):
        class EnergyHTTP:
            trust_env = True

            def __init__(self):
                self.calls = []

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                entries = (
                    [{"date": "2027-01-01T20:00:00+01:00",
                      "values": {"marktprijs": 99, "allInPrijs": -2}},
                     {"date": "2027-01-01T21:00:00+01:00",
                       "values": {"allInPrijs": None}},
                      {"date": "2027-01-01T22:00:00+01:00",
                       "values": {"allInPrijs": 17}}]
                    if url.endswith("/electricity") else
                    [{"date": "2027-01-01T20:00:00+01:00",
                       "values": {"allInPrijs": 157}},
                      {"date": "2027-01-01T21:00:00+01:00",
                       "values": {"allInPrijs": None}}]
                )
                return FakeFeed(json.dumps({"data": entries}).encode())

        http = EnergyHTTP()
        ticks = [0]
        client = EnergyClient(http=http, clock=lambda: ticks[0],
                              now=lambda: datetime(2027, 1, 1, 19, 24, tzinfo=timezone.utc))
        data = client.prices()
        self.assertEqual(len(data["hours"]), 24)
        self.assertEqual(data["hours"][0],
                         {"start": "2027-01-01T19:00:00Z", "electricity": -2, "gas": 157})
        self.assertIsNone(data["hours"][1]["electricity"])
        self.assertIsNone(data["hours"][1]["gas"])
        self.assertEqual(data["hours"][2]["electricity"], 17)
        self.assertEqual(data["errors"], {})
        self.assertEqual(http.calls[0][1]["params"], {
            "startDate": "2027-01-01T19:00:00.000Z",
            "endDate": "2027-01-02T19:00:00.000Z", "interval": "HOUR",
        })
        self.assertFalse(http.calls[0][1]["allow_redirects"])
        self.assertFalse(http.trust_env)
        client.prices()
        self.assertEqual(len(http.calls), 2)
        ticks[0] = 301
        client.prices()
        self.assertEqual(len(http.calls), 4)

    def test_energy_prices_distinguish_repeated_dst_hours_and_partial_failure(self):
        class EnergyHTTP:
            trust_env = True

            def get(self, url, **kwargs):
                if url.endswith("/gas"):
                    return FakeFeed(b"bad json")
                return FakeFeed(json.dumps({"data": [
                    {"date": "2026-10-25T02:00:00+02:00", "values": {"allInPrijs": 10}},
                    {"date": "2026-10-25T02:00:00+01:00", "values": {"allInPrijs": 20}},
                ]}).encode())

        client = EnergyClient(http=EnergyHTTP(),
                              now=lambda: datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc))
        with self.assertLogs("controller", level="WARNING"):
            result = client.prices()
        self.assertEqual([hour["electricity"] for hour in result["hours"][:2]], [10, 20])
        self.assertEqual([hour["start"] for hour in result["hours"][:2]],
                         ["2026-10-25T00:00:00Z", "2026-10-25T01:00:00Z"])
        self.assertTrue(all(hour["gas"] is None for hour in result["hours"]))
        self.assertIn("gas", result["errors"])

    def test_energy_rejects_duplicate_and_invalid_values(self):
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        end = datetime(2027, 1, 2, tzinfo=timezone.utc)
        for entries in (
            [{"date": "2027-01-01T00:00:00Z", "values": {"allInPrijs": True}}],
            [{"date": "2027-01-01T00:00:00", "values": {"allInPrijs": 10}}],
            [{"date": "2027-01-01T00:00:00Z", "values": {"allInPrijs": 10}}] * 2,
            [{"date": "2027-01-01T00:00:00Z", "values": {"allInPrijs": None}}] * 2,
            [{"date": "2027-01-01T00:00:00Z", "values": {"allInPrijs": "10"}}],
            [{"date": "2027-01-01T00:00:00Z", "values": {"allInPrijs": float("nan")}}],
        ):
            with self.subTest(entries=entries), self.assertRaises(IntegrationUnavailable):
                EnergyClient._parse(json.dumps({"data": entries}).encode(), start, end)

    def test_energy_client_reads_real_http_and_reports_partial_failure(self):
        requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *args):
                return

            def do_GET(self):
                parsed = urlsplit(self.path)
                requests_seen.append((parsed.path, parse_qs(parsed.query)))
                if parsed.path.endswith("/gas"):
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{
                    "date": "2027-01-01T20:00:00+01:00",
                    "values": {"allInPrijs": 24},
                }, {
                    "date": "2027-01-01T21:00:00+01:00",
                    "values": {"allInPrijs": None},
                }]}).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with patch("controller.ENERGY_URL", f"http://127.0.0.1:{server.server_port}"):
                client = EnergyClient(now=lambda: datetime(2027, 1, 1, 19, 30, tzinfo=timezone.utc))
                with self.assertLogs("controller", level="WARNING"):
                    data = client.prices()
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        self.assertEqual([path for path, _params in requests_seen], ["/electricity", "/gas"])
        self.assertEqual(requests_seen[0][1]["startDate"], ["2027-01-01T19:00:00.000Z"])
        self.assertEqual(requests_seen[0][1]["interval"], ["HOUR"])
        self.assertEqual(data["hours"][0]["electricity"], 24)
        self.assertIsNone(data["hours"][1]["electricity"])
        self.assertNotIn("electricity", data["errors"])
        self.assertIn("gas", data["errors"])

    def test_system_health_reports_measurements_and_isolates_database_failure(self):
        class Repository:
            def controller_database_metrics(self):
                return {"size_bytes": 2048, "version": "16.2", "estimated_rows": 42}

        def read(path):
            return "41500" if str(path).endswith("/temp") else "90061.0 0"

        with patch("pathlib.Path.read_text", read), \
             patch("controller.shutil.disk_usage", return_value=SimpleNamespace(total=100, free=25)), \
             patch("controller.os.getloadavg", return_value=(0.5, 1.0, 1.5)), \
             patch("controller.version", return_value="1.2.3"):
            result = system_health(Repository())
            self.assertEqual(result["temperature_c"], 41.5)
            self.assertEqual(result["disk"]["used_percent"], 75)
            self.assertEqual(result["uptime_seconds"], 90061)
            self.assertEqual(result["load_average"], [0.5, 1.0, 1.5])
            self.assertEqual(result["version"], "1.2.3")
            self.assertEqual(result["database"]["estimated_rows"], 42)

            with patch.object(Repository, "controller_database_metrics", side_effect=psycopg.OperationalError("private")):
                with self.assertLogs("controller", level="ERROR") as logs:
                    failed = system_health(Repository())
            self.assertIsNone(failed["database"])
            self.assertEqual(failed["temperature_c"], 41.5)
            self.assertNotIn("private", " ".join(logs.output))

        with patch("pathlib.Path.read_text", side_effect=OSError), \
             patch("controller.shutil.disk_usage", side_effect=OSError), \
             patch("controller.os.getloadavg", side_effect=OSError), \
             patch("controller.version", return_value="1.2.3"):
            unavailable = system_health(None)
        self.assertIsNone(unavailable["temperature_c"])
        self.assertIsNone(unavailable["disk"])
        self.assertIsNone(unavailable["uptime_seconds"])
        self.assertIsNone(unavailable["load_average"])
        self.assertIsNone(unavailable["database"])

    def test_layout_validation_rejects_duplicate_and_unknown_blocks(self):
        self.assertEqual(validate_layout(DEFAULT_LAYOUT), DEFAULT_LAYOUT)
        with self.assertRaises(InvalidIntegrationInput):
            validate_layout(
                {"version": 1, "blocks": [
                    {"id": "weather", "type": "weather", "size": "medium"},
                    {"id": "other", "type": "weather", "size": "large"},
                ]}
            )
        with self.assertRaises(InvalidIntegrationInput):
            validate_layout({"version": 1, "blocks": [
                {"id": "calendar", "type": ["calendar"], "size": "large"}
            ]})

    def test_weather_selects_nearest_station_and_limits_forecast(self):
        http = FakeHTTP(FakeResponse({
            "actual": {"stationmeasurements": [
                {"lat": 52.0, "lon": 5.0, "stationname": "Far"},
                {"lat": 52.7, "lon": 5.9, "stationname": "Near"},
            ]},
            "forecast": {"fivedayforecast": [{"day": str(day)} for day in range(7)]},
        }))
        result = BuienradarClient(http=http).current(52.71, 5.91)
        self.assertEqual(result["station"]["stationname"], "Near")
        self.assertEqual(len(result["forecast"]), 5)
        self.assertFalse(http.trust_env)
        self.assertFalse(http.calls[0][1]["allow_redirects"])

    def test_volumio_requests_disallow_redirects_and_allow_only_playback_commands(self):
        http = FakeHTTP(FakeResponse({"status": "play", "title": "Test"}))
        client = VolumioClient("http://192.168.1.25", http=http, resolve=False)
        self.assertEqual(client.state()["status"], "play")
        client.command("pause")
        self.assertEqual(http.calls[0][0], "http://192.168.1.25/api/v1/getState")
        self.assertEqual(http.calls[1][1]["params"], {"cmd": "pause"})
        self.assertFalse(http.calls[1][1]["allow_redirects"])
        with self.assertRaises(InvalidIntegrationInput):
            client.command(["play"])
        with self.assertRaises(InvalidIntegrationInput):
            client.browse("https://example.invalid/")

    def test_volumio_rejects_redirect_and_non_private_resolution(self):
        http = FakeHTTP(FakeResponse({}, redirect=True))
        client = VolumioClient("http://192.168.1.25", http=http, resolve=False)
        with self.assertRaises(IntegrationUnavailable):
            client.state()
        with self.assertRaises(InvalidIntegrationInput):
            VolumioClient("http://public.example", resolve=True)

    def test_play_uses_the_selected_provider_item_and_rejects_forged_items(self):
        item = {
            "uri": "spotify:track:example",
            "service": "spop",
            "type": "song",
            "title": "Example track",
        }
        http = FakeHTTP(FakeResponse({"navigation": {"lists": [{"items": [item]}]}}))
        client = VolumioClient("http://192.168.1.25", http=http, resolve=False)
        client.play_from_browse("spotify/mytracks", item["uri"], "spop", "song")
        self.assertEqual(http.calls[1][0], "http://192.168.1.25/api/v1/addPlay")
        self.assertEqual(http.calls[1][1]["json"], item)
        self.assertFalse(http.calls[1][1]["allow_redirects"])
        with self.assertRaises(InvalidIntegrationInput):
            client.play_from_browse("spotify/mytracks", "spotify:track:forged", "spop", "song")
        with self.assertRaises(InvalidIntegrationInput):
            client.play_from_browse("spotify/mytracks", "http://example.invalid/", "spop", "song")
        self.assertEqual(len(http.calls), 3)

        album = {"uri": "qobuz://album/123", "service": "qobuz", "type": "folder-with-favourites", "title": "Album"}
        http = FakeHTTP(FakeResponse({"navigation": {"lists": [{"items": [album]}]}}))
        client = VolumioClient("http://192.168.1.25", http=http, resolve=False)
        client.play_from_browse("qobuz://myalbums", album["uri"], "qobuz", album["type"])
        self.assertEqual(http.calls[1][1]["json"], album)

    def test_play_rejects_provider_error_and_does_not_retry(self):
        item = {"uri": "qobuz://track/123", "service": "qobuz", "type": "song"}

        class ErrorOnPost(FakeHTTP):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return FakeResponse({"error": "could not play"})

        http = ErrorOnPost(FakeResponse({"navigation": {"lists": [{"items": [item]}]}}))
        client = VolumioClient("http://192.168.1.25", http=http, resolve=False)
        with self.assertRaises(IntegrationUnavailable):
            client.play_from_browse("qobuz://mytracks", item["uri"], "qobuz", "song")
        self.assertEqual(len(http.calls), 2)

        class TimeoutOnPost(FakeHTTP):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                raise requests.Timeout("timeout after a possible write")

        http = TimeoutOnPost(FakeResponse({"navigation": {"lists": [{"items": [item]}]}}))
        client = VolumioClient("http://192.168.1.25", http=http, resolve=False)
        with self.assertRaises(IntegrationUnavailable):
            client.play_from_browse("qobuz://mytracks", item["uri"], "qobuz", "song")
        self.assertEqual(len(http.calls), 2)

    def test_play_sends_selected_item_over_http(self):
        item = {"uri": "spotify:track:1", "service": "spop", "type": "song", "title": "Track"}
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *args):
                return

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"navigation": {"lists": [{"items": [item]}]}}).encode())

            def do_POST(self):
                received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"response": "success"}')

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with patch.object(VolumioClient, "_validated_base_url", side_effect=lambda url, **_: url):
                client = VolumioClient(f"http://127.0.0.1:{server.server_port}", resolve=False)
                client.play_from_browse("spotify/mytracks", item["uri"], "spop", "song")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        self.assertEqual(received, [("/api/v1/addPlay", item)])

    def test_news_returns_ten_trusted_headlines_and_caches_them(self):
        item = (
            "<item><title><![CDATA[Story {0}]]></title>"
            "<link>https://www.volkskrant.nl/a~{0}</link>"
            "<pubDate>Wed, 07 Jan 2026 10:0{0}:00 GMT</pubDate></item>"
        )
        foreign = "<item><title>Bad</title><link>javascript:alert(1)</link></item>"
        feed = f"<rss><channel>{foreign}{''.join(item.format(n % 10) for n in range(12))}</channel></rss>"
        http = FakeHTTP(FakeFeed(feed.encode()))
        now = [0]
        client = NewsClient(http=http, clock=lambda: now[0])
        items = client.headlines()["items"]
        self.assertEqual([entry["title"] for entry in items], [f"Story {n}" for n in range(10)])
        self.assertEqual(items[0]["published"], "2026-01-07T10:00:00+00:00")
        client.headlines()
        self.assertEqual(len(http.calls), 1)
        now[0] = 301
        client.headlines()
        self.assertEqual(len(http.calls), 2)
        self.assertFalse(http.calls[0][1]["allow_redirects"])

    def test_news_rejects_entities_oversized_and_failed_feeds(self):
        for response in (
            FakeFeed(b'<!DOCTYPE r [<!ENTITY a "a">]><rss/>'),
            FakeFeed(b"x" * 1_000_001),
            FakeFeed(b"<rss>"),
            FakeFeed(b"<rss/>"),
            FakeFeed(b"<rss/>", status=503),
            FakeFeed(b"<rss/>", redirect=True),
        ):
            with self.assertRaises(IntegrationUnavailable):
                NewsClient(http=FakeHTTP(response)).headlines()

    def test_weather_and_news_http_failures_and_recovery_are_independent(self):
        requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *args):
                return

            def do_GET(self):
                requests_seen.append(self.path)
                if self.path == "/news" and requests_seen.count("/news") == 1:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/weather":
                    body = json.dumps({
                        "actual": {"stationmeasurements": [{"lat": 52.7, "lon": 5.9, "temperature": 12}]},
                        "forecast": {"fivedayforecast": []},
                    }).encode()
                else:
                    body = (b"<rss><channel><item><title>News</title>"
                            b"<link>https://www.volkskrant.nl/test</link></item></channel></rss>")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with patch("controller.WEATHER_URL", base + "/weather"), patch("controller.NEWS_URL", base + "/news"):
                weather, news = BuienradarClient(timeout=2), NewsClient(timeout=2)
                self.assertEqual(weather.current(52.7, 5.9)["station"]["temperature"], 12)
                with self.assertRaises(IntegrationUnavailable):
                    news.headlines()
                self.assertEqual(weather.current(52.7, 5.9)["station"]["temperature"], 12)
                self.assertEqual(news.headlines()["items"][0]["title"], "News")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        self.assertEqual(requests_seen, ["/weather", "/news", "/weather", "/news"])

    def test_waste_returns_next_three_collections_from_today(self):
        def entry(day, code):
            return {"date": f"{day}T00:00:00Z", "wasteType": {"code": code, "title": code.title()}}

        http = FakeHTTP(FakeFeed(json.dumps([
            entry("2027-01-15", "PAP"), entry("2026-12-28", "PMD"), entry("2027-01-07", "GFT"),
            entry("2026-12-29", "REST"), entry("2027-01-19", "PMD"),
        ]).encode()))
        today = [date(2026, 12, 29)]
        client = WasteClient("1234 ab", "6", http=http, today=lambda: today[0])
        items = client.upcoming()["items"]
        self.assertEqual(
            [(item["date"], item["type"]) for item in items],
            [("2026-12-29", "other"), ("2027-01-07", "gft"), ("2027-01-15", "paper")],
        )
        # A cached calendar still drops collections once their day has passed.
        today[0] = date(2026, 12, 30)
        self.assertEqual(client.upcoming()["items"][0]["date"], "2027-01-07")
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0][1]["params"]["postalcode"], "1234AB")

    def test_waste_rejects_invalid_address_and_provider_data(self):
        with self.assertRaises(InvalidIntegrationInput):
            WasteClient("1234AB", "6&take=99")
        for body in (b"not json", b'{"error": "x"}', b'[{"date": "soon"}]'):
            with self.assertRaises(IntegrationUnavailable):
                WasteClient("1234AB", "6", http=FakeHTTP(FakeFeed(body))).upcoming()

    def test_weather_failure_is_reported_without_provider_details(self):
        http = FakeHTTP(FakeResponse({}, status=503))
        with self.assertRaises(IntegrationUnavailable):
            BuienradarClient(http=http).current(52.7, 5.9)
        http.response = FakeResponse({"actual": [], "forecast": {}})
        with self.assertRaises(IntegrationUnavailable):
            BuienradarClient(http=http).current(52.7, 5.9)


if __name__ == "__main__":
    unittest.main()
