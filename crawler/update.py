"""Fetch retail Wowhead disenchantable equipment; Python 3.10+, standard library only."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen
import zlib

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


def extract_title(html):
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def parse_page(html):
    if re.search(
        r"cf-chl-|cdn-cgi/challenge-platform|<title[^>]*>[^<]*(?:just a moment|access denied|attention required|captcha)",
        html,
        re.I,
    ):
        raise ValueError("Access challenge detected; no data will be published")
    match = re.search(r"\b(?:var\s+)?listviewitems\s*=\s*(\[)", html)
    if not match:
        if "Your criteria did not match any items." in html:
            return [], False
        if re.search(r"just a moment|access denied|attention required|captcha", html, re.I):
            raise ValueError("Access challenge detected; no data will be published")
        title = extract_title(html)
        detail = f" (title={title!r}, len={len(html)})" if title else f" (len={len(html)})"
        raise ValueError(f"Missing listviewitems; page format may have changed{detail}")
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


def validate_proxy(proxy):
    if not isinstance(proxy, str):
        raise ValueError("Proxy must be a string URL")
    proxy = proxy.strip()
    if not proxy or any(char.isspace() for char in proxy):
        raise ValueError("Proxy must be an http:// or https:// URL without whitespace")
    parsed = urlsplit(proxy)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("Proxy must be an http:// or https:// URL (e.g. http://127.0.0.1:7890)")
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError(f"Invalid proxy port: {error}") from error
    if port == 0:
        raise ValueError("Invalid proxy port: 0")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Proxy URL must not include a path, query, or fragment")
    return proxy


def sanitize_proxy(proxy):
    parsed = urlsplit(validate_proxy(proxy))
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    port = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme.lower()}://{host}{port}"


class Crawler:
    def __init__(self, run_dir, delay=2.0, fetch=None, workers=3, retries=3, proxy=None):
        self.run_dir = Path(run_dir)
        self.delay = delay
        self.fetch = fetch or self.download
        self.report = []
        self.workers = workers
        self.retries = retries
        self.proxy = validate_proxy(proxy) if proxy is not None else None
        self.opener = (build_opener(ProxyHandler({"http": self.proxy, "https": self.proxy}))
                       if self.proxy is not None else None)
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

    def _retry_backoff(self, attempt, retry_after=None):
        backoff = min(30.0, self.delay * (2 ** attempt)) + random.uniform(0, 0.5)
        if retry_after is not None:
            try:
                backoff = max(backoff, min(60.0, float(retry_after)))
            except ValueError:
                pass
        return backoff

    def download(self, url):
        open_url = self.opener.open if self.opener is not None else urlopen
        for attempt in range(self.retries + 1):
            self.wait_for_request()
            retry_after = None
            request = Request(url, headers={
                "User-Agent": "RapidDisenchant-data-updater/0.1",
                "Accept-Encoding": "gzip",
            })
            try:
                with open_url(request, timeout=45) as response:
                    if response.geturl().split("/items/", 1)[0] != BASE:
                        raise ValueError("Unexpected redirect")
                    raw = response.read()
                    headers = getattr(response, "headers", None)
                    encoding = (headers.get("Content-Encoding", "") if headers else "").lower()
                    if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8")
            except HTTPError as error:
                if error.code != 429 and not (500 <= error.code < 600):
                    raise
                retry_after = error.headers.get("Retry-After") if error.headers else None
                last_error = error
                if attempt < self.retries:
                    error.close()
            except (URLError, OSError, http.client.HTTPException, EOFError, zlib.error) as error:
                last_error = error
            if attempt >= self.retries:
                raise last_error
            backoff = self._retry_backoff(attempt, retry_after)
            print(f"Retrying ({attempt + 1}/{self.retries}) in {backoff:.1f}s for {url}: {last_error}",
                  file=sys.stderr, flush=True)
            if self.stop.wait(backoff):
                raise ValueError("Crawl cancelled after another task failed")

    def query(self, category, quality, item_type=None, slot=None, levels=None):
        if self.stop.is_set():
            raise ValueError("Crawl cancelled after another task failed")
        url = build_url(category, quality, item_type, slot, levels)
        cache = self.run_dir / (hashlib.sha256(url.encode()).hexdigest() + ".html")
        print(url, flush=True)
        from_cache = cache.exists()
        html = cache.read_text(encoding="utf-8") if from_cache else self.fetch(url)
        try:
            ids, truncated = parse_page(html)
        except ValueError as error:
            if not from_cache:
                try:
                    atomic_write(self.run_dir / "last_error.html", html)
                except OSError:
                    pass
            raise ValueError(f"{error} [{url}]") from error
        if not from_cache:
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
             "local data = {", "    schema = 1,", "    ready = true,",
             '    source = "https://www.wowhead.com",',
             f"    generatedAt = {json.dumps(generated_at)},",
             f"    count = {len(set(ids))},", "    items = {"]
    lines.extend(f"        [{i}] = true," for i in sorted(set(ids)))
    lines.extend([
        "    },",
        "}",
        "ns.disenchantData = data",
        "if _G.RapidDisenchant_SetData then",
        "    _G.RapidDisenchant_SetData(data)",
        "end",
        "",
    ])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume", type=Path, help="Reuse a previous run's validated HTML cache")
    parser.add_argument("--output", type=Path, default=ROOT / "RapidDisenchant_Data" / "DisenchantData.lua")
    parser.add_argument("--delay", type=float, default=2.0, help="Global seconds between request starts (minimum 1)")
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=3,
                        metavar="1-6", help="Parallel category/quality workers (default 3)")
    parser.add_argument("--retries", type=int, default=3,
                        help="Retry attempts for transient network/SSL/5xx errors (default 3)")
    parser.add_argument("--proxy",
                        help="HTTP/HTTPS proxy URL (e.g. http://127.0.0.1:7890); overrides HTTP_PROXY/HTTPS_PROXY")
    args = parser.parse_args(argv)
    if args.delay < 1 or not args.delay < float("inf"):
        parser.error("--delay must be finite and >= 1")
    if args.retries < 0:
        parser.error("--retries must be >= 0")
    proxy = None
    if args.proxy is not None:
        try:
            proxy = validate_proxy(args.proxy)
        except ValueError as error:
            parser.error(str(error))
    now = datetime.now(timezone.utc)
    run_dir = args.resume or ROOT / "crawler" / "outputs" / now.strftime("%Y%m%dT%H%M%S%fZ")
    crawler = Crawler(run_dir, args.delay, workers=args.workers, retries=args.retries, proxy=proxy)
    print(f"Run directory: {run_dir}", flush=True)
    report = {"source": BASE, "filter": "disenchantable=yes", "complete": False,
              "workers": args.workers, "requestInterval": args.delay, "retries": args.retries}
    if proxy is not None:
        safe_proxy = sanitize_proxy(proxy)
        report["proxy"] = safe_proxy
        print(f"Proxy: {safe_proxy}", flush=True)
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
