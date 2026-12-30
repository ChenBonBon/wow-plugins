import gzip
import http.client
import json
from pathlib import Path
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import update


class FakeResponse:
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


def page(ids, extra=""):
    return "var listviewitems = " + json.dumps([
        {"id": i, "name": 'A [blade] with name: and "quotes"'} for i in ids
    ]) + ";" + extra


class UpdateTests(unittest.TestCase):
    def test_collect_uses_bounded_parallel_workers(self):
        crawler = update.Crawler("unused", workers=3)
        lock = threading.Lock()
        active, peak = 0, 0
        def query(category, quality):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return {quality + (10 if category == "armor" else 20)}
        with patch.object(crawler, "query", side_effect=query):
            self.assertEqual(crawler.collect(), [12, 13, 14, 22, 23, 24])
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 3)

    def test_global_request_interval_and_cancellation(self):
        crawler = update.Crawler("unused", delay=2)
        with patch.object(update.time, "monotonic", side_effect=[10, 10.5, 12]), \
                patch.object(crawler.stop, "wait", return_value=False) as wait:
            crawler.wait_for_request()
            crawler.wait_for_request()
        self.assertEqual([call.args[0] for call in wait.call_args_list], [0, 1.5])
        crawler.stop.set()
        with self.assertRaises(ValueError):
            crawler.wait_for_request()

    def test_worker_failure_stops_crawl(self):
        crawler = update.Crawler("unused", workers=1)
        with patch.object(crawler, "query", side_effect=ValueError("blocked")):
            with self.assertRaisesRegex(ValueError, "blocked"):
                crawler.collect()
        self.assertTrue(crawler.stop.is_set())

    def test_weapon_mapping_includes_observed_spear_subclass(self):
        self.assertIn(17, update.TYPES["weapons"])

    def test_url_is_retail_and_requires_disenchantable(self):
        self.assertEqual(update.build_url("armor", 2, -2, 11),
                         "https://www.wowhead.com/items/armor/quality:2/type:-2/slot:11?filter=161:195:8;1:1:1;0:0:0")

    def test_js_keys_and_string_contents(self):
        ids, truncated = update.parse_page('var listviewitems = [{id:42,name:"name: [x]"}];')
        self.assertEqual(ids, [42])
        self.assertFalse(truncated)
        self.assertEqual(update.parse_page(page([1, 2]))[0], [1, 2])

    def test_challenge_and_changed_format_fail(self):
        for html in ("Just a moment", "Access denied", "<html>unexpected</html>", "var listviewitems = ["):
            with self.subTest(html=html), self.assertRaises(ValueError):
                update.parse_page(html)

    def test_explicit_empty(self):
        self.assertEqual(update.parse_page("Your criteria did not match any items."), ([], False))

    def test_normal_site_captcha_configuration_is_not_a_challenge(self):
        self.assertEqual(update.parse_page(page([1]) + ' recaptchaSiteKey="key"; skipCaptcha=true;'), ([1], False))

    def test_item_name_with_challenge_phrase_is_not_false_positive(self):
        html = '<title>Armor - Wowhead</title>var listviewitems = [{"id": 7, "name": "Access Denied Blade - Just a Moment"}];'
        self.assertEqual(update.parse_page(html), ([7], False))

    def test_parse_failure_includes_title_and_saves_diagnostic_html(self):
        with tempfile.TemporaryDirectory() as directory:
            bad_html = "<html><head><title>Wowhead Maintenance</title></head><body>Oops</body></html>"
            crawler = update.Crawler(directory, fetch=lambda _: bad_html)
            with self.assertRaisesRegex(ValueError, "Wowhead Maintenance"):
                crawler.query("armor", 2)
            self.assertEqual((Path(directory) / "last_error.html").read_text(encoding="utf-8"), bad_html)
            # Failed page must not be cached under the URL hash.
            html_files = sorted(p.name for p in Path(directory).glob("*.html"))
            self.assertEqual(html_files, ["last_error.html"])

    def test_invalid_ids_fail(self):
        for ids in ([True], [0], [-1], ["1"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                update.parse_page(page(ids))

    def test_bonus_variants_deduplicate_before_limit_check(self):
        with patch.object(update, "LIMIT", 3):
            self.assertEqual(update.parse_page(page([1, 1, 1, 2], " totalCount: 4")), ([1, 2], False))
            self.assertEqual(update.parse_page(page([1, 1, 2, 3]))[1], True)

    def test_truncation_signals(self):
        for extra in (" totalCount: 5", " truncated: true", " truncated: 1"):
            self.assertTrue(update.parse_page(page([1], extra))[1])
        with patch.object(update, "LIMIT", 2):
            self.assertTrue(update.parse_page(page([1, 2]))[1])

    def test_split_and_resume_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def fetch(url):
                calls.append(url)
                if "type:" not in url:
                    return page([1], " truncated: true")
                return page([1] if "type:1?" in url else [2])
            with patch.dict(update.TYPES, {"armor": (1, 2)}):
                self.assertEqual(update.Crawler(directory, fetch=fetch).query("armor", 2), {1, 2})
                count = len(calls)
                self.assertEqual(update.Crawler(directory, fetch=fetch).query("armor", 2), {1, 2})
                self.assertEqual(len(calls), count)

    def test_unresolved_truncation_fails(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            update.Crawler(directory, fetch=lambda _: page([1], " truncated: true")).query("armor", 2, 1, 1, (10, 10))

    def test_item_level_split(self):
        with tempfile.TemporaryDirectory() as directory:
            def fetch(url):
                if "min-level:" not in url:
                    return page([1, 2], " truncated: true")
                return page([1] if "min-level:0/" in url else [2])
            crawler = update.Crawler(directory, fetch=fetch)
            self.assertEqual(crawler.query("armor", 2, -6, 16), {1, 2})
            self.assertIn("min-level:0/max-level:4999", crawler.report[1]["url"])
            self.assertIn("min-level:5000/max-level:9999", crawler.report[2]["url"])

    def test_split_must_preserve_parent_items(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(update.TYPES, {"armor": (1,)}):
            def fetch(url):
                return page([99], " truncated: true") if "type:" not in url else page([1])
            with self.assertRaises(ValueError):
                update.Crawler(directory, fetch=fetch).query("armor", 2)

    def test_export_is_sorted_and_uses_private_namespace(self):
        lua = update.render_lua([3, 1, 3], "2026-10-25T00:00:00+00:00")
        self.assertIn("local _, ns = ...", lua)
        self.assertIn("ns.disenchantData = data", lua)
        self.assertIn("_G.RapidDisenchant_SetData(data)", lua)
        self.assertIn("count = 2", lua)
        self.assertLess(lua.index("[1]"), lua.index("[3]"))

    def test_failure_preserves_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "Data.lua"
            output.write_text("old data", encoding="utf-8")
            with patch.object(update.Crawler, "collect", side_effect=ValueError("blocked")):
                code = update.main(["--resume", directory, "--output", str(output)])
            self.assertEqual(code, 1)
            self.assertEqual(output.read_text(encoding="utf-8"), "old data")
            self.assertFalse(json.loads((Path(directory) / "report.json").read_text())["complete"])

    def test_success_publishes(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "Data.lua"
            with patch.object(update.Crawler, "collect", return_value=[1, 2]):
                code = update.main(["--resume", directory, "--output", str(output)])
            self.assertEqual(code, 0)
            self.assertIn("ready = true", output.read_text(encoding="utf-8"))
            self.assertTrue(json.loads((Path(directory) / "report.json").read_text())["complete"])

    def test_download_retries_transient_ssl_and_network_errors(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=3)
        attempts = [
            URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")),
            http.client.IncompleteRead(b"partial"),
            FakeResponse(b"ok", url),
        ]
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.stop, "wait", return_value=False) as wait, \
                patch.object(update, "urlopen", side_effect=attempts) as mocked:
            self.assertEqual(crawler.download(url), "ok")
        self.assertEqual(mocked.call_count, 3)
        self.assertEqual(wait.call_count, 2)

    def test_download_does_not_retry_permanent_http_4xx(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=3)
        error = HTTPError(url, 403, "Forbidden", {}, None)
        with patch.object(crawler, "wait_for_request"), \
                patch.object(update, "urlopen", side_effect=error) as mocked:
            with self.assertRaises(HTTPError) as ctx:
                crawler.download(url)
        ctx.exception.close()
        self.assertEqual(mocked.call_count, 1)

    def test_download_retries_http_429_and_5xx(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=2)
        attempts = [
            HTTPError(url, 429, "Too Many Requests", {"Retry-After": "12"}, None),
            HTTPError(url, 503, "Service Unavailable", {}, None),
            FakeResponse(b"ok", url),
        ]
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.stop, "wait", return_value=False) as wait, \
                patch.object(update, "urlopen", side_effect=attempts) as mocked:
            self.assertEqual(crawler.download(url), "ok")
        self.assertEqual(mocked.call_count, 3)
        self.assertGreaterEqual(wait.call_args_list[0].args[0], 12.0)

    def test_download_raises_after_retries_exhausted(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=1)
        errors = [
            URLError(ssl.SSLEOFError(8, "EOF")),
            URLError(ssl.SSLEOFError(8, "EOF")),
        ]
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.stop, "wait", return_value=False), \
                patch.object(update, "urlopen", side_effect=errors) as mocked:
            with self.assertRaises(URLError):
                crawler.download(url)
        self.assertEqual(mocked.call_count, 2)

    def test_download_decompresses_gzip_response(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=0)
        payload = page([10, 20]).encode("utf-8")
        response = FakeResponse(gzip.compress(payload), url, {"Content-Encoding": "gzip"})
        seen_headers = {}
        def fake_urlopen(request, timeout=45):
            seen_headers.update(dict(request.header_items()))
            return response
        with patch.object(crawler, "wait_for_request"), \
                patch.object(update, "urlopen", side_effect=fake_urlopen):
            self.assertEqual(crawler.download(url), payload.decode("utf-8"))
        self.assertEqual(seen_headers.get("Accept-encoding"), "gzip")

    def test_download_rejects_unexpected_redirect_without_retry(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=3)
        response = FakeResponse(b"ok", "https://example.com/items/armor")
        with patch.object(crawler, "wait_for_request"), \
                patch.object(update, "urlopen", return_value=response) as mocked:
            with self.assertRaisesRegex(ValueError, "Unexpected redirect"):
                crawler.download(url)
        self.assertEqual(mocked.call_count, 1)

    def test_resume_cache_hit_does_not_rewrite_file(self):
        with tempfile.TemporaryDirectory() as directory:
            update.Crawler(directory, fetch=lambda _: page([1])).query("armor", 2)
            with patch.object(update, "atomic_write") as write_mock:
                self.assertEqual(update.Crawler(directory, fetch=lambda _: page([2])).query("armor", 2), {1})
            write_mock.assert_not_called()

    def test_validate_and_sanitize_proxy(self):
        self.assertEqual(update.validate_proxy(" http://127.0.0.1:7890 "), "http://127.0.0.1:7890")
        self.assertEqual(update.sanitize_proxy("http://user:secret@127.0.0.1:7890/"), "http://127.0.0.1:7890")
        self.assertEqual(update.sanitize_proxy("HTTPS://[::1]:8443"), "https://[::1]:8443")
        for bad in (
            "",
            "   ",
            "127.0.0.1:7890",
            "socks5://127.0.0.1:7890",
            "http://",
            "http://127.0.0.1:0",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:abc",
            "http://127.0.0.1:7890/path",
            "http://127.0.0.1:7890?a=1",
            "http://127.0.0.1:7890 foo",
        ):
            with self.subTest(proxy=bad), self.assertRaises(ValueError):
                update.validate_proxy(bad)

    def test_crawler_with_proxy_uses_proxy_opener(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=0, proxy="http://127.0.0.1:7890")
        self.assertIsNotNone(crawler.opener)
        proxy_handlers = [h for h in crawler.opener.handlers if isinstance(h, update.ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        })
        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.opener, "open", return_value=FakeResponse(b"ok", url)) as opener_open, \
                patch.object(update, "urlopen") as default_urlopen:
            self.assertEqual(crawler.download(url), "ok")
        opener_open.assert_called_once()
        default_urlopen.assert_not_called()

    def test_download_creates_fresh_request_per_retry(self):
        url = update.build_url("armor", 2)
        crawler = update.Crawler("unused", delay=1, retries=1, proxy="http://127.0.0.1:7890")
        seen_requests = []

        def fake_open(request, timeout=45):
            seen_requests.append(request)
            request.set_proxy("127.0.0.1:7890", "http")
            if len(seen_requests) == 1:
                raise URLError("temporary failure")
            return FakeResponse(b"ok", url)

        with patch.object(crawler, "wait_for_request"), \
                patch.object(crawler.stop, "wait", return_value=False), \
                patch.object(crawler.opener, "open", side_effect=fake_open):
            self.assertEqual(crawler.download(url), "ok")
        self.assertEqual(len(seen_requests), 2)
        self.assertIsNot(seen_requests[0], seen_requests[1])

    def test_main_proxy_flag_passed_and_sanitized_in_report(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "Data.lua"
            captured = {}
            original_init = update.Crawler.__init__

            def spy_init(self, *args, **kwargs):
                captured["proxy"] = kwargs.get("proxy")
                return original_init(self, *args, **kwargs)

            with patch.object(update.Crawler, "__init__", spy_init), \
                    patch.object(update.Crawler, "collect", return_value=[1, 2]):
                code = update.main([
                    "--resume", directory,
                    "--output", str(output),
                    "--proxy", "http://user:secret@127.0.0.1:7890",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(captured["proxy"], "http://user:secret@127.0.0.1:7890")
            report = json.loads((Path(directory) / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["proxy"], "http://127.0.0.1:7890")
            self.assertNotIn("secret", json.dumps(report))

    def test_main_rejects_invalid_proxy(self):
        with self.assertRaises(SystemExit) as ctx:
            update.main(["--proxy", "socks5://127.0.0.1:7890"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
