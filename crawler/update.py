"""Fetch retail Wowhead disenchantable equipment; Python 3.10+, standard library only."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from urllib.request import Request, urlopen

BASE = "https://www.wowhead.com"
ROOT = Path(__file__).resolve().parents[1]
LIMIT = 1000
TYPES = {
    "armor": tuple(range(-8, 12)),
    "weapons": (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 15, 16, 17, 18, 19, 20),
}
SLOTS = {
    "armor": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16, 19, 23),
    "weapons": (13, 15, 17, 21, 22, 26),
}
# Match quoted strings first so name text resembling JS keys is never modified.
JS_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|\b([A-Za-z_$][\w$]*)(\s*:)')


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, delete=False) as stream:
            name = stream.name
            stream.write(text)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def build_url(category, quality, item_type=None, slot=None, levels=None):
    if category not in TYPES or quality not in (2, 3, 4):
        raise ValueError("Unsupported category or quality")
    facets = [f"quality:{quality}"]
    if item_type is not None:
        facets.append(f"type:{item_type}")
    if slot is not None:
        facets.append(f"slot:{slot}")
    if levels is not None:
        facets.extend((f"min-level:{levels[0]}", f"max-level:{levels[1]}"))
    # IDs from the previous crawler: available=161, equippable=195, disenchantable=8.
    return f"{BASE}/items/{category}/{'/'.join(facets)}?filter=161:195:8;1:1:1;0:0:0"


def parse_page(html):
    if re.search(r"cf-chl-|just a moment|access denied|<title[^>]*>[^<]*captcha", html, re.I):
        raise ValueError("Access challenge detected; no data will be published")
    match = re.search(r"\b(?:var\s+)?listviewitems\s*=\s*(\[)", html)
    if not match:
        if "Your criteria did not match any items." in html:
            return [], False
        raise ValueError("Missing listviewitems; page format may have changed")
    start = match.start(1)
    depth, quoted, escaped = 0, False, False
    end = None
    for pos in range(start, len(html)):
        char = html[pos]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                end = pos + 1
                break
    if end is None:
        raise ValueError("Incomplete listviewitems array")
    raw = JS_TOKENS.sub(lambda m: f'"{m[1]}"{m[2]}' if m[1] else m[0], html[start:end])
    items = json.loads(raw)
    if not isinstance(items, list):
        raise ValueError("Invalid item array")
    for item in items:
        if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
            raise ValueError("Invalid item ID")
    # Level facets expand bonus variants into multiple rows for the same base ID.
    ids = sorted({item["id"] for item in items})
    totals = [int(n) for n in re.findall(r'\b(?:totalCount|totalcount)\s*[=:]\s*(\d+)', html)]
    truncated = bool(re.search(r'\btruncated\s*:\s*(?:true|1)\b', html))
    return ids, len(ids) >= LIMIT or truncated or any(n > len(items) for n in totals)


class Crawler:
    def __init__(self, run_dir, delay=2.0, fetch=None, workers=3):
        self.run_dir = Path(run_dir)
        self.delay = delay
        self.fetch = fetch or self.download
        self.report = []
        self.workers = workers
        self.lock = threading.Lock()
        self.rate_lock = threading.Lock()
        self.stop = threading.Event()
        self.last_request = None

    def wait_for_request(self):
        # One global rate limit, not a separate allowance for each thread.
        with self.rate_lock:
            delay = 0 if self.last_request is None else max(0, self.delay - (time.monotonic() - self.last_request))
            if self.stop.wait(delay):
                raise ValueError("Crawl cancelled after another task failed")
            self.last_request = time.monotonic()

    def download(self, url):
        self.wait_for_request()
        request = Request(url, headers={"User-Agent": "RapidDisenchant-data-updater/0.1"})
        with urlopen(request, timeout=45) as response:
            if response.geturl().split("/items/", 1)[0] != BASE:
                raise ValueError("Unexpected redirect")
            return response.read().decode("utf-8")

    def query(self, category, quality, item_type=None, slot=None, levels=None):
        if self.stop.is_set():
            raise ValueError("Crawl cancelled after another task failed")
        url = build_url(category, quality, item_type, slot, levels)
        cache = self.run_dir / (hashlib.sha256(url.encode()).hexdigest() + ".html")
        print(url, flush=True)
        html = cache.read_text(encoding="utf-8") if cache.exists() else self.fetch(url)
        ids, truncated = parse_page(html)
        # Cache only validated pages; blocked/failed requests can be retried normally.
        atomic_write(cache, html)
        with self.lock:
            self.report.append({"url": url, "count": len(ids), "split": truncated})
        if not truncated:
            return set(ids)
        if item_type is None:
            children = [self.query(category, quality, t) for t in TYPES[category]]
        elif slot is None:
            children = [self.query(category, quality, item_type, s) for s in SLOTS[category]]
        else:
            low, high = levels if levels is not None else (0, 9999)
            if low == high:
                raise ValueError(f"Query still truncated at a single item level: {url}")
            middle = (low + high) // 2
            children = [self.query(category, quality, item_type, slot, bounds)
                        for bounds in ((low, middle), (middle + 1, high))]
        combined = set().union(*children)
        missing = set(ids) - combined
        if missing:
            raise ValueError(f"Split queries lost item IDs {sorted(missing)[:20]}; mappings may be outdated: {url}")
        return combined

    def collect(self):
        ids = set()
        # Parallelize independent category/quality trees. Recursive child queries
        # stay in their worker, avoiding nested thread-pool waits and deadlocks.
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = [pool.submit(self.query, category, quality)
                       for category in TYPES for quality in (2, 3, 4)]
            try:
                for future in as_completed(futures):
                    ids.update(future.result())
            except BaseException:
                self.stop.set()
                for future in futures:
                    future.cancel()
                raise
        if not ids:
            raise ValueError("Empty whitelist; refusing to replace existing data")
        return sorted(ids)


def render_lua(ids, generated_at):
    if not ids or any(type(i) is not int or i <= 0 for i in ids):
        raise ValueError("Whitelist must contain positive integer IDs")
    lines = ["-- Generated by crawler/update.py; do not edit.", "local _, ns = ...",
             "ns.disenchantData = {", "    schema = 1,", "    ready = true,",
             '    source = "https://www.wowhead.com",',
             f"    generatedAt = {json.dumps(generated_at)},",
             f"    count = {len(set(ids))},", "    items = {"]
    lines.extend(f"        [{i}] = true," for i in sorted(set(ids)))
    return "\n".join(lines + ["    },", "}", ""])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume", type=Path, help="Reuse a previous run's validated HTML cache")
    parser.add_argument("--output", type=Path, default=ROOT / "RapidDisenchant" / "DisenchantData.lua")
    parser.add_argument("--delay", type=float, default=2.0, help="Global seconds between request starts (minimum 1)")
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=3,
                        metavar="1-6", help="Parallel category/quality workers (default 3)")
    args = parser.parse_args(argv)
    if args.delay < 1 or not args.delay < float("inf"):
        parser.error("--delay must be finite and >= 1")
    now = datetime.now(timezone.utc)
    run_dir = args.resume or ROOT / "crawler" / "outputs" / now.strftime("%Y%m%dT%H%M%S%fZ")
    crawler = Crawler(run_dir, args.delay, workers=args.workers)
    print(f"Run directory: {run_dir}", flush=True)
    report = {"source": BASE, "filter": "disenchantable=yes", "complete": False,
              "workers": args.workers, "requestInterval": args.delay}
    try:
        ids = crawler.collect()
        timestamp = now.isoformat(timespec="seconds")
        atomic_write(run_dir / "items.unique.json", json.dumps(ids, indent=2) + "\n")
        atomic_write(args.output, render_lua(ids, timestamp))
        report.update(complete=True, count=len(ids), generatedAt=timestamp)
        print(f"Published {len(ids)} IDs to {args.output}")
        return 0
    except (OSError, ValueError) as error:
        report["error"] = str(error)
        print(f"FAILED; existing addon data unchanged: {error}", file=sys.stderr)
        return 1
    finally:
        report["queries"] = sorted(crawler.report, key=lambda query: query["url"])
        atomic_write(run_dir / "report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    sys.exit(main())
