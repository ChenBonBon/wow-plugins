import gzip
import http.client
import io
import json
from pathlib import Path
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import update


class FakeUrllibResponse:
    def __init__(self, body, url, headers=None):
        self._body = body
        self._url = url
        self.headers = headers or {}

    def geturl(self):
        return self._url

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeHTTPResponse:
    def __init__(self, body, status=200, reason="OK", headers=None, will_close=False):
        self._body = body
        self.status = status
        self.reason = reason
        self.headers = headers or {}
        self.will_close = will_close

    def read(self):
        return self._body


def page(ids, extra="", items=None):
    rows = items if items is not None else [
        {"id": i, "classs": 4, "quality": 3, "name": 'A [blade] with name: and "quotes"'}
        for i in ids
    ]
    return "var listviewitems = " + json.dumps(rows) + ";" + extra


def make_fake_wowhead(all_items, limit=10):
    """Simulate Wowhead's filter=161:195:8[:151[:151]] server behavior."""
    calls = []

    def fetch(url):
        calls.append(url)
        query = parse_qs(urlsplit(url).query).get("filter", [""])[0]
        f_ids, ops, vals = [part.split(":") for part in query.split(";")]
        lo, hi = 1, 10**9
        for fid, op, val in zip(f_ids, ops, vals):
            if fid == "151":
                num = int(val)
                if op == "1":
                    lo = max(lo, num + 1)
                elif op == "2":
                    lo = max(lo, num)
                elif op == "4":
                    hi = min(hi, num)
        matched = [item for item in all_items if lo <= item["id"] <= hi]
        if not matched:
            return "Your criteria did not match any items."
        if len(matched) > limit:
            shown = matched[:limit]
            note = f' new Listview({{note: "{len(matched):,} items found ({len(shown):,} displayed) - Try filtering"}});'
            return page([], extra=note, items=shown)
        return page([], items=matched)

    return fetch, calls


class UpdateTests(unittest.TestCase):
    def test_build_url_id_ranges(self):
        self.assertEqual(
            update.build_url(1, 5000),
            "https://www.wowhead.com/items/quality:2:3:4?filter=161:8:151:151;1:1:2:4;0:0:1:5000",
        )
        self.assertEqual(
            update.build_url(285877, strict_min=True),
            "https://www.wowhead.com/items/quality:2:3:4?filter=161:8:151;1:1:1;0:0:285877",
        )
        self.assertEqual(
            update.build_url(1),
            "https://www.wowhead.com/items/quality:2:3:4?filter=161:8:151;1:1:2;0:0:1",
        )
        for args in ((-1, 10), (1, 0), (10, 5), (True, 10), (1, True)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                update.build_url(*args)
        with self.assertRaises(ValueError):
            update.build_url(10, 10, strict_min=True)

    def test_js_keys_string_contents_and_equipment_filtering(self):
        parsed = update.parse_page('var listviewitems = [{id:42,name:"name: [x]"}];')
        self.assertEqual(parsed["ids"], [42])
        self.assertEqual(parsed["excludedIds"], [])
        self.assertEqual(parsed["totalFound"], 1)
        self.assertFalse(parsed["truncated"])

        mixed = page([], items=[
            {"id": 10, "classs": 2, "quality": 4},
            {"id": 20, "classs": 4, "quality": 2},
            {"id": 25, "classs": 19, "quality": 2},  # profession equipment (e.g. tailoring robe)
            {"id": 30, "classs": 15, "quality": 3},  # miscellaneous non-equipment
            {"id": 40, "classs": 4, "quality": 5},   # legendary
        ])
        parsed_mixed = update.parse_page(mixed)
        self.assertEqual(parsed_mixed["ids"], [10, 20, 25])
        self.assertEqual(parsed_mixed["excludedIds"], [30, 40])
        self.assertEqual(parsed_mixed["rawCount"], 5)
        self.assertEqual(parsed_mixed["totalFound"], 5)
        self.assertFalse(parsed_mixed["truncated"])

    def test_parse_note_items_found_and_truncation_signals(self):
        html = page([1, 2], ' new Listview({note: "1,871 items found (1,000 displayed)"});')
        parsed = update.parse_page(html)
        self.assertEqual(parsed["totalFound"], 1871)
        self.assertTrue(parsed["truncated"])

        for extra in (" totalCount: 5", " truncated: true", " truncated: 1"):
            self.assertTrue(update.parse_page(page([1], extra))["truncated"])
        with patch.object(update, "LIMIT", 2):
            self.assertTrue(update.parse_page(page([1, 2]))["truncated"])

    def test_bonus_variants_deduplicate_before_limit_check(self):
        with patch.object(update, "LIMIT", 3):
            parsed = update.parse_page(page([1, 1, 1, 2], " totalCount: 4"))
            self.assertEqual(parsed["ids"], [1, 2])
            self.assertFalse(parsed["truncated"])
            self.assertTrue(update.parse_page(page([1, 1, 2, 3]))["truncated"])

    def test_challenge_changed_format_and_invalid_ids_fail(self):
        for html in ("Just a moment", "Access denied", "<html>unexpected</html>", "var listviewitems = ["):
            with self.subTest(html=html), self.assertRaises(ValueError):
                update.parse_page(html)
        for ids in ([True], [0], [-1], ["1"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                update.parse_page(page(ids))

    def test_explicit_empty_and_non_challenge_pages(self):
        empty = update.parse_page("Your criteria did not match any items.")
        self.assertEqual(empty, {"ids": [], "excludedIds": [], "rawCount": 0, "totalFound": 0, "truncated": False})
        self.assertEqual(
            update.parse_page(page([1]) + ' recaptchaSiteKey="key"; skipCaptcha=true;')["ids"],
            [1],
        )
        html = '<title>Items - Wowhead</title>var listviewitems = [{"id": 7, "name": "Access Denied Blade - Just a Moment"}];'
        self.assertEqual(update.parse_page(html)["ids"], [7])

    def test_compact_json_cache_and_resume_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def fetch(url):
                calls.append(url)
                return page([10, 20])
            crawler = update.Crawler(directory, fetch=fetch)
            first = crawler.query_range(1, 100)
            self.assertEqual(first["ids"], [10, 20])
            self.assertEqual(len(list(Path(directory).glob("*.json"))), 1)
            self.assertEqual(len(list(Path(directory).glob("*.html"))), 0)

            with patch.object(update, "atomic_write") as write_mock:
                second = update.Crawler(directory, fetch=fetch).query_range(1, 100)
            self.assertEqual(second["ids"], [10, 20])
            self.assertEqual(len(calls), 1)
            write_mock.assert_not_called()

    def test_parse_failure_includes_title_and_saves_diagnostic_html(self):
        with tempfile.TemporaryDirectory() as directory:
            bad_html = "<html><head><title>Wowhead Maintenance</title></head><body>Oops</body></html>"
            crawler = update.Crawler(directory, fetch=lambda _: bad_html)
            with self.assertRaisesRegex(ValueError, "Wowhead Maintenance"):
                crawler.query_range(1, 100)
            self.assertEqual((Path(directory) / "last_error.html").read_text(encoding="utf-8"), bad_html)
            self.assertEqual(list(Path(directory).glob("*.json")), [])

    def test_cold_start_sliding_window_collects_all_with_sparse_gaps(self):
        items = [{"id": i, "classs": 4, "quality": 3} for i in list(range(10, 35)) + list(range(5000, 5025))]
        fetch, calls = make_fake_wowhead(items, limit=10)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(update, "LIMIT", 10), \
                patch.object(update, "WINDOW_INIT_STEP", 30), \
                patch.object(update, "WINDOW_TARGET", 7):
            crawler = update.Crawler(directory, fetch=fetch, workers=1)
            got = crawler.collect(baseline=None)
        self.assertEqual(got, [item["id"] for item in items])
        self.assertGreater(len(calls), 2)
        self.assertLess(len(calls), 40)

    def test_seeded_full_uses_bounded_workers_and_bisects_overflow(self):
        items = [{"id": i, "classs": 2, "quality": 4} for i in range(1, 31)]
        fetch, _ = make_fake_wowhead(items, limit=8)
        lock = threading.Lock()
        active, peak = 0, 0
        def tracked_fetch(url):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            try:
                return fetch(url)
            finally:
                with lock:
                    active -= 1
        baseline = {"ids": list(range(1, 25)), "excludedIds": []}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(update, "LIMIT", 8), \
                patch.object(update, "BUCKET_TARGET", 10):
            crawler = update.Crawler(directory, fetch=tracked_fetch, workers=3)
            got = crawler.collect(baseline=baseline)
        self.assertEqual(got, list(range(1, 31)))
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 3)

    def test_incremental_skips_unchanged_old_range_and_fetches_new_tail(self):
        old_items = [{"id": i, "classs": 4, "quality": 3} for i in range(1, 51)]
        new_items = [{"id": i, "classs": 2, "quality": 4} for i in (51, 52, 53)]
        fetch, calls = make_fake_wowhead(old_items + new_items, limit=10)
        baseline = {"ids": [i["id"] for i in old_items], "excludedIds": []}
        with tempfile.TemporaryDirectory() as directory, patch.object(update, "LIMIT", 10):
            crawler = update.Crawler(directory, fetch=fetch, workers=2)
            got = crawler.collect(baseline=baseline, incremental=True)
        self.assertEqual(got, list(range(1, 54)))
        # Only 2 requests total: 1 for ID > 50, 1 for [1, 50] which matched count 50!
        self.assertEqual(len(calls), 2)

    def test_incremental_catches_equal_count_swap_via_returned_ids(self):
        # Baseline has 2..51 (50 items); online has 1 and 3..51 (still 50 items!).
        # Since id=1 appears in the returned truncated rows, subset check detects the swap even with equal totalFound!
        online_items = [{"id": i, "classs": 4, "quality": 3} for i in [1] + list(range(3, 52))]
        fetch, _ = make_fake_wowhead(online_items, limit=10)
        baseline = {"ids": list(range(2, 52)), "excludedIds": []}
        with tempfile.TemporaryDirectory() as directory, patch.object(update, "LIMIT", 10):
            crawler = update.Crawler(directory, fetch=fetch, workers=2)
            got = crawler.collect(baseline=baseline, incremental=True)
        self.assertEqual(got, [1] + list(range(3, 52)))

    def test_incremental_binary_diffs_changed_old_subrange_only(self):
        # Baseline had 1..60; online removed id=5 and added id=61, plus an excluded non-equip item id=40.
        online_items = [
            {"id": i, "classs": 4, "quality": 3}
            for i in range(1, 62) if i != 5 and i != 40
        ] + [{"id": 40, "classs": 15, "quality": 3}]
        fetch, calls = make_fake_wowhead(online_items, limit=10)
        baseline = {
            "ids": [i for i in range(1, 61) if i != 40],
            "excludedIds": [40],
        }
        with tempfile.TemporaryDirectory() as directory, patch.object(update, "LIMIT", 10):
            crawler = update.Crawler(directory, fetch=fetch, workers=2)
            got = crawler.collect(baseline=baseline, incremental=True)
        expected = [i for i in range(1, 62) if i != 5 and i != 40]
        self.assertEqual(got, expected)
        self.assertEqual(crawler.last_excluded_ids, [40])
        # Right half (31..60) had exact count match (including excludedId 40) so it was skipped.
        self.assertLess(len(calls), 10)

    def test_make_seed_buckets_contiguous_no_gaps(self):
        buckets = update.make_seed_buckets([10, 20, 30, 100, 200], bucket_size=2)
        self.assertEqual(buckets, [(1, 20), (21, 100), (101, 200)])

    def test_unresolved_truncation_at_single_id_fails(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            update.Crawler(directory, fetch=lambda _: page([10], " truncated: true"))._collect_range_bisect(10, 10)

    def test_global_request_interval_and_cancellation(self):
        crawler = update.Crawler("unused", delay=2, jitter=0)
        with patch.object(update.time, "monotonic", side_effect=[10, 10.5, 12]), \
                patch.object(crawler.stop, "wait", return_value=False) as wait:
            crawler.wait_for_request()
            crawler.wait_for_request()
        self.assertEqual([call.args[0] for call in wait.call_args_list], [0, 1.5])
        crawler.stop.set()
        with self.assertRaises(ValueError):
            crawler.wait_for_request()

    def test_download_retries_transient_errors_and_adapts_delay(self):
        url = update.build_url(1, 5000)
        crawler = update.Crawler("unused", delay=1.0, retries=3, jitter=0)
        attempts = [
            URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")),
            http.client.IncompleteRead(b"partial"),
            (url, {}, b"ok"),
        ]
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.stop, "wait", return_value=False) as wait, \
                patch.object(crawler, "_send_request", side_effect=attempts) as mocked:
            self.assertEqual(crawler.download(url), "ok")
        self.assertEqual(mocked.call_count, 3)
        self.assertEqual(wait.call_count, 2)
        self.assertGreater(crawler.current_delay, 1.0)

    def test_download_does_not_retry_403_and_records_diagnostics(self):
        url = update.build_url(1, 5000)
        with tempfile.TemporaryDirectory() as directory:
            crawler = update.Crawler(directory, delay=1, retries=3)
            error = HTTPError(
                url, 403, "Forbidden",
                {"server": "cloudflare", "cf-ray": "12345-LAX"},
                io.BytesIO(b"<html>Access denied</html>"),
            )
            with patch.object(crawler, "wait_for_request"), \
                    patch.object(crawler, "_send_request", side_effect=error) as mocked:
                with self.assertRaisesRegex(ValueError, "403: Forbidden.*server=cloudflare.*cf-ray=12345-LAX"):
                    crawler.download(url)
            self.assertEqual(mocked.call_count, 1)
            self.assertEqual(crawler.last_http_error["status"], 403)
            self.assertEqual(crawler.last_http_error["headers"]["cf-ray"], "12345-LAX")
            self.assertEqual((Path(directory) / "last_error.html").read_text(encoding="utf-8"), "<html>Access denied</html>")

    def test_download_retries_http_429_and_5xx(self):
        url = update.build_url(1, 5000)
        crawler = update.Crawler("unused", delay=1, retries=2)
        attempts = [
            HTTPError(url, 429, "Too Many Requests", {"Retry-After": "12"}, None),
            HTTPError(url, 503, "Service Unavailable", {}, None),
            (url, {}, b"ok"),
        ]
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.stop, "wait", return_value=False) as wait, \
                patch.object(crawler, "_send_request", side_effect=attempts) as mocked:
            self.assertEqual(crawler.download(url), "ok")
        self.assertEqual(mocked.call_count, 3)
        self.assertGreaterEqual(wait.call_args_list[0].args[0], 12.0)

    def test_download_decompresses_gzip_response(self):
        url = update.build_url(1, 5000)
        crawler = update.Crawler("unused", delay=1, retries=0)
        payload = page([10, 20]).encode("utf-8")
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler, "_send_request",
                             return_value=(url, {"Content-Encoding": "gzip"}, gzip.compress(payload))):
            self.assertEqual(crawler.download(url), payload.decode("utf-8"))

    def test_keepalive_reuses_connection_and_sets_http_proxy_tunnel(self):
        url = update.build_url(1, 5000)
        created = []

        class FakeHTTPSConnection:
            def __init__(self, host, port, timeout=45):
                self.host = host
                self.port = port
                self.tunnel = None
                self.requests = []
                self.closed = False
                created.append(self)

            def set_tunnel(self, host, port, headers=None):
                self.tunnel = (host, port, headers)

            def request(self, method, target, headers=None):
                self.requests.append((method, target, headers))

            def getresponse(self):
                return FakeHTTPResponse(b"ok", status=200, headers={"Connection": "keep-alive"})

            def close(self):
                self.closed = True

        crawler = update.Crawler("unused", delay=1, retries=0, proxy="http://user:secret@127.0.0.1:7890")
        with patch.object(update.http.client, "HTTPSConnection", FakeHTTPSConnection):
            crawler._send_request(url)
            crawler._send_request(url)
            crawler.close()
        self.assertEqual(len(created), 1)
        conn = created[0]
        self.assertEqual((conn.host, conn.port), ("127.0.0.1", 7890))
        self.assertEqual(conn.tunnel[0], "www.wowhead.com")
        self.assertEqual(conn.tunnel[1], 443)
        self.assertIn("Proxy-Authorization", conn.tunnel[2])
        self.assertEqual(len(conn.requests), 2)
        self.assertEqual(conn.requests[0][2]["Connection"], "keep-alive")
        self.assertTrue(conn.closed)

    def test_keepalive_rejects_unexpected_redirect(self):
        url = update.build_url(1, 5000)

        class RedirectConn:
            def __init__(self, *args, **kwargs):
                pass
            def request(self, *args, **kwargs):
                pass
            def getresponse(self):
                return FakeHTTPResponse(b"", status=302, headers={"Location": "https://example.com/items"})
            def close(self):
                pass

        crawler = update.Crawler("unused", delay=1, retries=0)
        with patch.object(crawler, "_effective_proxy", return_value=None), \
                patch.object(update.http.client, "HTTPSConnection", RedirectConn):
            with self.assertRaisesRegex(ValueError, "Unexpected redirect"):
                crawler._send_request(url)

    def test_https_proxy_uses_urllib_opener(self):
        url = update.build_url(1, 5000)
        crawler = update.Crawler("unused", delay=1, retries=0, proxy="https://proxy.example.com:8443")
        with patch.object(crawler.opener, "open", return_value=FakeUrllibResponse(b"ok", url)) as opener_open:
            final_url, _, raw = crawler._send_request(url)
        self.assertEqual(final_url, url)
        self.assertEqual(raw, b"ok")
        opener_open.assert_called_once()

    def test_validate_and_sanitize_proxy(self):
        self.assertEqual(update.validate_proxy(" http://127.0.0.1:7890 "), "http://127.0.0.1:7890")
        self.assertEqual(update.sanitize_proxy("http://user:secret@127.0.0.1:7890/"), "http://127.0.0.1:7890")
        self.assertEqual(update.sanitize_proxy("HTTPS://[::1]:8443"), "https://[::1]:8443")
        for bad in (
            "", "   ", "127.0.0.1:7890", "socks5://127.0.0.1:7890", "http://",
            "http://127.0.0.1:0", "http://127.0.0.1:99999", "http://127.0.0.1:abc",
            "http://127.0.0.1:7890/path", "http://127.0.0.1:7890?a=1", "http://127.0.0.1:7890 foo",
        ):
            with self.subTest(proxy=bad), self.assertRaises(ValueError):
                update.validate_proxy(bad)

    def test_export_and_load_baseline(self):
        lua = update.render_lua([3, 1, 3], "2026-10-25T00:00:00+00:00")
        self.assertIn("local _, ns = ...", lua)
        self.assertIn("ns.disenchantData = data", lua)
        self.assertIn("_G.RapidDisenchant_SetData(data)", lua)
        self.assertIn("count = 2", lua)
        self.assertLess(lua.index("[1]"), lua.index("[3]"))
        with tempfile.TemporaryDirectory() as directory:
            lua_path = Path(directory) / "DisenchantData.lua"
            base_path = Path(directory) / "baseline.json"
            lua_path.write_text(lua, encoding="utf-8")
            base_path.write_text(json.dumps({"ids": [1, 3], "excludedIds": [99]}), encoding="utf-8")
            loaded = update.load_baseline(lua_path, base_path)
            self.assertEqual(loaded, {"ids": [1, 3], "excludedIds": [99]})

    def test_main_failure_preserves_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "Data.lua"
            output.write_text("old data", encoding="utf-8")
            with patch.object(update.Crawler, "collect", side_effect=ValueError("blocked")):
                code = update.main(["--resume", directory, "--output", str(output)])
            self.assertEqual(code, 1)
            self.assertEqual(output.read_text(encoding="utf-8"), "old data")
            self.assertFalse(json.loads((Path(directory) / "report.json").read_text())["complete"])

    def test_main_defaults_to_full_and_supports_incremental_with_sanitized_proxy(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "Data.lua"
            output.write_text(update.render_lua([1, 2], "2026-10-25T00:00:00+00:00"), encoding="utf-8")
            captured = {}
            original_init = update.Crawler.__init__

            def spy_init(self, *args, **kwargs):
                captured["proxy"] = kwargs.get("proxy")
                return original_init(self, *args, **kwargs)

            def fake_collect(self, baseline=None, incremental=False):
                captured["baseline"] = baseline
                captured["incremental"] = incremental
                return [1, 2, 3]

            with patch.object(update.Crawler, "__init__", spy_init), \
                    patch.object(update.Crawler, "collect", fake_collect):
                code_full = update.main(["--resume", directory, "--output", str(output)])
                self.assertEqual(code_full, 0)
                self.assertFalse(captured["incremental"])
                self.assertEqual(json.loads((Path(directory) / "report.json").read_text(encoding="utf-8"))["mode"], "full")

                code_inc = update.main([
                    "--resume", directory,
                    "--output", str(output),
                    "--incremental",
                    "--proxy", "http://user:secret@127.0.0.1:7890",
                ])
            self.assertEqual(code_inc, 0)
            self.assertEqual(captured["proxy"], "http://user:secret@127.0.0.1:7890")
            self.assertEqual(captured["baseline"], {"ids": [1, 2, 3], "excludedIds": []})
            self.assertTrue(captured["incremental"])
            report = json.loads((Path(directory) / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["mode"], "incremental")
            self.assertEqual(report["addedCount"], 0)
            self.assertEqual(report["removedCount"], 0)
            self.assertEqual(report["proxy"], "http://127.0.0.1:7890")
            self.assertNotIn("secret", json.dumps(report))

    def test_main_rejects_invalid_proxy(self):
        with self.assertRaises(SystemExit) as ctx:
            update.main(["--proxy", "socks5://127.0.0.1:7890"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
