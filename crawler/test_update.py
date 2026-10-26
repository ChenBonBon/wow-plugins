import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import update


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


if __name__ == "__main__":
    unittest.main()
