"""Fetch retail Wowhead disenchantable equipment; Python 3.10+, standard library only."""

import argparse
import base64
import bisect
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import io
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
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, getproxies, proxy_bypass, urlopen
import zlib

BASE = "https://www.wowhead.com"
BASE_HOST = "www.wowhead.com"
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "RapidDisenchant_Data" / "DisenchantData.lua"
DEFAULT_BASELINE = ROOT / "crawler" / "outputs" / "baseline.json"
LIMIT = 1000
BUCKET_TARGET = 800
WINDOW_INIT_STEP = 2500
WINDOW_TARGET = 650
USER_AGENT = "RapidDisenchant-data-updater/0.2"
DIAG_HEADERS = ("server", "cf-ray", "via", "x-cache", "content-type")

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


def build_url(min_id=None, max_id=None, strict_min=False):
    """Build a retail Wowhead list URL for quality 2-4 disenchantable items."""
    # Filter IDs from Wowhead Filter.init:
    # 161=available to players, 8=disenchantable, 151=item ID (1=">", 2=">=", 4="<=").
    # Omit 195 (equippable) because Wowhead excludes Profession equipment (classs=19) from it.
    filters = [161, 8]
    ops = [1, 1]
    vals = [0, 0]
    if min_id is not None:
        if type(min_id) is not int or min_id < 0:
            raise ValueError("min_id must be a non-negative integer")
        filters.append(151)
        ops.append(1 if strict_min else 2)
        vals.append(min_id)
    if max_id is not None:
        if type(max_id) is not int or max_id <= 0:
            raise ValueError("max_id must be a positive integer")
        if min_id is not None and (max_id <= min_id if strict_min else max_id < min_id):
            raise ValueError("max_id must exceed min_id")
        filters.append(151)
        ops.append(4)
        vals.append(max_id)
    f_str = ":".join(str(x) for x in filters)
    o_str = ":".join(str(x) for x in ops)
    v_str = ":".join(str(x) for x in vals)
    return f"{BASE}/items/quality:2:3:4?filter={f_str};{o_str};{v_str}"


def extract_title(html):
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def parse_page(html):
    """Parse a Wowhead list page into compact metadata without retaining HTML."""
    if re.search(
        r"cf-chl-|cdn-cgi/challenge-platform|<title[^>]*>[^<]*(?:just a moment|access denied|attention required|captcha)",
        html,
        re.I,
    ):
        raise ValueError("Access challenge detected; no data will be published")
    match = re.search(r"\b(?:var\s+)?listviewitems\s*=\s*(\[)", html)
    if not match:
        if "Your criteria did not match any items." in html:
            return {
                "ids": [],
                "excludedIds": [],
                "rawCount": 0,
                "totalFound": 0,
                "truncated": False,
            }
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
    equip_ids = set()
    excluded_ids = set()
    for item in items:
        if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
            raise ValueError("Invalid item ID")
        item_id = item["id"]
        # 2=Weapon, 4=Armor, 19=Profession equipment (tools & accessories).
        class_ok = item.get("classs") in (None, 2, 4, 19)
        quality_ok = item.get("quality") in (None, 2, 3, 4)
        if class_ok and quality_ok:
            equip_ids.add(item_id)
        else:
            excluded_ids.add(item_id)
    excluded_ids -= equip_ids
    raw_count = len(equip_ids) + len(excluded_ids)
    note_match = re.search(r'note\s*:\s*"([\d,]+)\s+items?\s+found\b', html, re.I)
    note_total = int(note_match.group(1).replace(",", "")) if note_match else None
    totals = [int(n) for n in re.findall(r'\b(?:totalCount|totalcount)\s*[=:]\s*(\d+)', html)]
    trunc_flag = bool(re.search(r'\btruncated\s*:\s*(?:true|1)\b', html))
    truncated = (
        trunc_flag
        or raw_count >= LIMIT
        or any(n > len(items) for n in totals)
        or (note_total is not None and note_total > raw_count)
    )
    if note_total is not None:
        total_found = note_total
    elif totals:
        total_found = max(totals)
    else:
        total_found = raw_count
    return {
        "ids": sorted(equip_ids),
        "excludedIds": sorted(excluded_ids),
        "rawCount": raw_count,
        "totalFound": total_found,
        "truncated": truncated,
    }


def _slice_sorted(sorted_ids, lo, hi):
    left = bisect.bisect_left(sorted_ids, lo)
    right = bisect.bisect_right(sorted_ids, hi)
    return sorted_ids[left:right]


def _extract_diag_headers(headers):
    if not headers:
        return {}
    found = {}
    for key in DIAG_HEADERS:
        val = headers.get(key)
        if val:
            found[key] = val
    return found


def _format_range_label(min_id=None, max_id=None, strict_min=False):
    if min_id is None and max_id is None:
        return "all"
    if max_id is None:
        return f"id>{min_id}" if strict_min else f"id>={min_id}"
    start = (min_id + 1) if (min_id is not None and strict_min) else (min_id or 1)
    return f"id {start}..{max_id}"


def load_lua_ids(path):
    path = Path(path)
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    if not re.search(r"\bready\s*=\s*true\b", text):
        return None
    ids = sorted({int(m) for m in re.findall(r"\[(\d+)\]\s*=\s*true", text) if int(m) > 0})
    return ids or None


def load_baseline(output_path, baseline_path=None):
    lua_ids = load_lua_ids(output_path)
    if not lua_ids:
        return None
    excluded_ids = []
    if baseline_path is not None and Path(baseline_path).exists():
        try:
            saved = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("ids") == lua_ids:
                raw_excl = saved.get("excludedIds", [])
                if isinstance(raw_excl, list) and all(type(x) is int and x > 0 for x in raw_excl):
                    excluded_ids = sorted(set(raw_excl) - set(lua_ids))
        except (OSError, ValueError):
            pass
    return {"ids": lua_ids, "excludedIds": excluded_ids}


def make_seed_buckets(sorted_ids, bucket_size=BUCKET_TARGET):
    """Split [1, max_id] into contiguous closed buckets of ~bucket_size historical items."""
    if not sorted_ids:
        return []
    buckets = []
    lo = 1
    total = len(sorted_ids)
    for start in range(0, total, bucket_size):
        hi = sorted_ids[min(start + bucket_size - 1, total - 1)]
        if hi >= lo:
            buckets.append((lo, hi))
            lo = hi + 1
    return buckets


class Crawler:
    def __init__(self, run_dir, delay=2.0, fetch=None, workers=2, retries=3, proxy=None, jitter=0.25):
        self.run_dir = Path(run_dir)
        self.delay = delay
        self.current_delay = delay
        self.jitter = jitter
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
        self.consecutive_ok = 0
        self.last_http_error = None
        self.last_excluded_ids = []
        self._thread_local = threading.local()
        self._connections = []

    def close(self):
        with self.lock:
            conns = list(self._connections)
            self._connections.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        if hasattr(self._thread_local, "conn"):
            self._thread_local.conn = None

    def _effective_proxy(self):
        if self.proxy is not None:
            return self.proxy
        if proxy_bypass(BASE_HOST):
            return None
        proxies = getproxies()
        return proxies.get("https") or proxies.get("http")

    def _build_keepalive_conn(self, proxy_url):
        if proxy_url is None:
            conn = http.client.HTTPSConnection(BASE_HOST, 443, timeout=45)
        else:
            parsed = urlsplit(proxy_url)
            port = parsed.port or 80
            conn = http.client.HTTPSConnection(parsed.hostname, port, timeout=45)
            tunnel_headers = {}
            if parsed.username is not None:
                user = unquote(parsed.username)
                password = unquote(parsed.password or "")
                creds = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
                tunnel_headers["Proxy-Authorization"] = f"Basic {creds}"
            conn.set_tunnel(BASE_HOST, 443, headers=tunnel_headers or None)
        with self.lock:
            self._connections.append(conn)
        return conn

    def _get_keepalive_conn(self, proxy_url):
        conn = getattr(self._thread_local, "conn", None)
        if conn is None or getattr(self._thread_local, "conn_proxy", None) != proxy_url:
            self._drop_keepalive_conn()
            conn = self._build_keepalive_conn(proxy_url)
            self._thread_local.conn = conn
            self._thread_local.conn_proxy = proxy_url
        return conn

    def _drop_keepalive_conn(self):
        conn = getattr(self._thread_local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
            with self.lock:
                try:
                    self._connections.remove(conn)
                except ValueError:
                    pass
            self._thread_local.conn = None

    def _send_keepalive(self, url, proxy_url):
        current_url = url
        for _ in range(4):
            parsed = urlsplit(current_url)
            if f"{parsed.scheme}://{parsed.netloc}" != BASE or not (
                parsed.path == "/items" or parsed.path.startswith("/items/")
            ):
                raise ValueError("Unexpected redirect")
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            conn = self._get_keepalive_conn(proxy_url)
            try:
                conn.request("GET", target, headers={
                    "Host": BASE_HOST,
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "gzip",
                    "Connection": "keep-alive",
                })
                response = conn.getresponse()
                raw = response.read()
                status = response.status
                reason = response.reason
                headers = response.headers
                should_close = response.will_close or headers.get("Connection", "").lower() == "close"
            except (OSError, http.client.HTTPException, EOFError):
                self._drop_keepalive_conn()
                raise
            if should_close:
                self._drop_keepalive_conn()
            if status in (301, 302, 303, 307, 308):
                location = headers.get("Location")
                if not location:
                    raise ValueError("Redirect without Location header")
                current_url = urljoin(current_url, location)
                continue
            if status >= 400:
                raise HTTPError(current_url, status, reason, headers, io.BytesIO(raw))
            return current_url, headers, raw
        raise ValueError("Too many redirects")

    def _send_urllib(self, url):
        open_url = self.opener.open if self.opener is not None else urlopen
        request = Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip",
        })
        with open_url(request, timeout=45) as response:
            final_url = response.geturl()
            parsed = urlsplit(final_url)
            if f"{parsed.scheme}://{parsed.netloc}" != BASE or not (
                parsed.path == "/items" or parsed.path.startswith("/items/")
            ):
                raise ValueError("Unexpected redirect")
            return final_url, getattr(response, "headers", None), response.read()

    def _send_request(self, url):
        proxy_url = self._effective_proxy()
        if proxy_url is None or urlsplit(proxy_url).scheme.lower() == "http":
            return self._send_keepalive(url, proxy_url)
        return self._send_urllib(url)

    def wait_for_request(self):
        # One global rate limit shared across all worker threads, with optional jitter.
        with self.rate_lock:
            jitter = random.uniform(0, min(0.8, self.current_delay * self.jitter)) if self.jitter > 0 else 0.0
            interval = self.current_delay + jitter
            wait_sec = 0 if self.last_request is None else max(0.0, interval - (time.monotonic() - self.last_request))
            if self.stop.wait(wait_sec):
                raise ValueError("Crawl cancelled after another task failed")
            self.last_request = time.monotonic()

    def _record_success(self):
        with self.rate_lock:
            self.consecutive_ok += 1
            if self.consecutive_ok >= 10 and self.current_delay > self.delay:
                self.current_delay = max(self.delay, self.current_delay * 0.85)
                self.consecutive_ok = 0

    def _record_transient_error(self):
        with self.rate_lock:
            self.consecutive_ok = 0
            self.current_delay = min(15.0, self.current_delay * 1.5)

    def _retry_backoff(self, attempt, retry_after=None):
        backoff = min(30.0, self.current_delay * (2 ** attempt)) + random.uniform(0, 0.5)
        if retry_after is not None:
            try:
                backoff = max(backoff, min(60.0, float(retry_after)))
            except ValueError:
                pass
        return backoff

    def _record_http_error(self, url, error):
        diag = _extract_diag_headers(getattr(error, "headers", None))
        body_text = ""
        try:
            raw = error.read() if error.fp else b""
            if raw:
                encoding = (error.headers.get("Content-Encoding", "") if error.headers else "").lower()
                if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
                    try:
                        raw = gzip.decompress(raw)
                    except OSError:
                        pass
                body_text = raw.decode("utf-8", errors="replace")
        except OSError:
            pass
        if body_text:
            try:
                atomic_write(self.run_dir / "last_error.html", body_text)
            except OSError:
                pass
        with self.lock:
            self.last_http_error = {
                "url": url,
                "status": error.code,
                "reason": error.reason,
                "headers": diag,
            }
        return diag

    def download(self, url):
        for attempt in range(self.retries + 1):
            self.wait_for_request()
            retry_after = None
            try:
                _, headers, raw = self._send_request(url)
                encoding = (headers.get("Content-Encoding", "") if headers else "").lower()
                if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                self._record_success()
                return raw.decode("utf-8")
            except HTTPError as error:
                if error.code != 429 and not (500 <= error.code < 600):
                    diag = self._record_http_error(url, error)
                    error.close()
                    detail = ", ".join(f"{k}={v}" for k, v in diag.items())
                    suffix = f" ({detail})" if detail else ""
                    raise ValueError(f"HTTP Error {error.code}: {error.reason}{suffix} [{url}]") from error
                retry_after = error.headers.get("Retry-After") if error.headers else None
                last_error = error
                if attempt < self.retries:
                    error.close()
            except (URLError, OSError, http.client.HTTPException, EOFError, zlib.error) as error:
                last_error = error
            self._record_transient_error()
            if attempt >= self.retries:
                raise last_error
            backoff = self._retry_backoff(attempt, retry_after)
            print(f"Retrying ({attempt + 1}/{self.retries}) in {backoff:.1f}s for {url}: {last_error}",
                  file=sys.stderr, flush=True)
            if self.stop.wait(backoff):
                raise ValueError("Crawl cancelled after another task failed")

    def query_range(self, min_id=None, max_id=None, strict_min=False):
        if self.stop.is_set():
            raise ValueError("Crawl cancelled after another task failed")
        url = build_url(min_id, max_id, strict_min=strict_min)
        label = _format_range_label(min_id, max_id, strict_min=strict_min)
        cache = self.run_dir / (hashlib.sha256(url.encode()).hexdigest() + ".json")
        from_cache = cache.exists()
        if from_cache:
            data = json.loads(cache.read_text(encoding="utf-8"))
            print(f"[cache] {label}: {len(data['ids'])} ids (total={data['totalFound']})", flush=True)
        else:
            print(f"[fetch] {label}: {url}", flush=True)
            html = self.fetch(url)
            try:
                data = parse_page(html)
            except ValueError as error:
                try:
                    atomic_write(self.run_dir / "last_error.html", html)
                except OSError:
                    pass
                raise ValueError(f"{error} [{url}]") from error
            payload = {"url": url, **data}
            atomic_write(cache, json.dumps(payload, separators=(",", ":")) + "\n")
        with self.lock:
            self.report.append({
                "url": url,
                "range": label,
                "count": len(data["ids"]),
                "totalFound": data["totalFound"],
                "split": data["truncated"],
                "cached": from_cache,
            })
        return data

    def _collect_range_bisect(self, lo, hi):
        data = self.query_range(lo, hi)
        parent_ids = set(data["ids"])
        parent_excl = set(data["excludedIds"])
        if not data["truncated"]:
            return parent_ids, parent_excl
        if lo == hi:
            raise ValueError(f"Query still truncated at a single item ID: {lo}")
        mid = (lo + hi) // 2
        left_ids, left_excl = self._collect_range_bisect(lo, mid)
        right_ids, right_excl = self._collect_range_bisect(mid + 1, hi)
        combined_ids = left_ids | right_ids
        combined_excl = (left_excl | right_excl) - combined_ids
        missing = (parent_ids | parent_excl) - (combined_ids | combined_excl)
        if missing:
            raise ValueError(f"Split queries lost item IDs {sorted(missing)[:20]} in range {lo}..{hi}")
        return combined_ids, combined_excl

    def _collect_sliding_window(self, start_id, init_step=None, target=None):
        if init_step is None:
            init_step = WINDOW_INIT_STEP
        if target is None:
            target = WINDOW_TARGET
        ids, excl = set(), set()
        tail = (self.query_range(min_id=start_id - 1, strict_min=True)
                if start_id > 1 else self.query_range(min_id=1))
        if not tail["truncated"]:
            return set(tail["ids"]), set(tail["excludedIds"])
        cur = start_id
        step = init_step
        known_more = False
        while True:
            hi = cur + step - 1
            data = self.query_range(cur, hi)
            if data["truncated"]:
                if step <= 1:
                    raise ValueError(f"Query still truncated at a single item ID: {cur}")
                denom = max(data["totalFound"], LIMIT)
                est = int(step * target / denom) if denom > target else (step // 2)
                step = max(1, min(step - 1, est, max(1, int(step * 0.75))))
                continue
            ids.update(data["ids"])
            excl.update(data["excludedIds"])
            next_cur = hi + 1
            if data["rawCount"] == 0:
                if not known_more:
                    probe = self.query_range(min_id=hi, strict_min=True)
                    if not probe["truncated"]:
                        ids.update(probe["ids"])
                        excl.update(probe["excludedIds"])
                        break
                    known_more = True
                cur = next_cur
                step = min(40000, step * 2)
            else:
                known_more = False
                cur = next_cur
                ratio = 0.5 + 0.5 * (target / data["rawCount"])
                step = max(1, min(20000, int(step * ratio)))
        excl -= ids
        return ids, excl

    def _collect_diff(self, max_id, base_ids, base_excl):
        ids, excl = set(), set()
        queue = [(1, max_id)]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            active = {}
            try:
                while queue or active:
                    while queue and len(active) < self.workers and not self.stop.is_set():
                        lo, hi = queue.pop(0)
                        active[pool.submit(self.query_range, lo, hi)] = (lo, hi)
                    if not active:
                        break
                    done = next(as_completed(active))
                    lo, hi = active.pop(done)
                    data = done.result()
                    local_ids = _slice_sorted(base_ids, lo, hi)
                    local_excl = _slice_sorted(base_excl, lo, hi)
                    local_all_set = set(local_ids) | set(local_excl)
                    local_total = len(local_all_set)
                    returned_set = set(data["ids"]) | set(data["excludedIds"])
                    if not data["truncated"]:
                        ids.update(data["ids"])
                        excl.update(data["excludedIds"])
                    elif data["totalFound"] == local_total and returned_set <= local_all_set:
                        print(f"[skip] id {lo}..{hi} unchanged ({local_total} items)", flush=True)
                        ids.update(local_ids)
                        excl.update(local_excl)
                    else:
                        if lo == hi:
                            raise ValueError(f"Query still truncated at a single item ID: {lo}")
                        local_all = sorted(local_ids + local_excl)
                        mid = local_all[len(local_all) // 2] if len(local_all) >= 2 else (lo + hi) // 2
                        if mid < lo or mid >= hi:
                            mid = (lo + hi) // 2
                        queue.append((lo, mid))
                        queue.append((mid + 1, hi))
            except BaseException:
                self.stop.set()
                for future in active:
                    future.cancel()
                raise
        excl -= ids
        return ids, excl

    def _collect_seeded_full(self, base_all):
        buckets = make_seed_buckets(base_all, BUCKET_TARGET)
        max_id = base_all[-1]
        ids, excl = set(), set()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = [pool.submit(self._collect_range_bisect, lo, hi) for lo, hi in buckets]
            futures.append(pool.submit(self._collect_sliding_window, max_id + 1))
            try:
                for future in as_completed(futures):
                    part_ids, part_excl = future.result()
                    ids.update(part_ids)
                    excl.update(part_excl)
            except BaseException:
                self.stop.set()
                for future in futures:
                    future.cancel()
                raise
        excl -= ids
        return ids, excl

    def collect(self, baseline=None, incremental=False):
        try:
            if baseline and baseline.get("ids"):
                base_ids = sorted(set(baseline["ids"]))
                base_excl = sorted(set(baseline.get("excludedIds", [])) - set(base_ids))
                base_all = sorted(set(base_ids) | set(base_excl))
                max_id = base_all[-1]
                if incremental:
                    new_ids, new_excl = self._collect_sliding_window(max_id + 1)
                    old_ids, old_excl = self._collect_diff(max_id, base_ids, base_excl)
                    ids = old_ids | new_ids
                    excl = (old_excl | new_excl) - ids
                else:
                    ids, excl = self._collect_seeded_full(base_all)
            else:
                ids, excl = self._collect_sliding_window(1)
        finally:
            self.close()
        if not ids:
            raise ValueError("Empty whitelist; refusing to replace existing data")
        self.last_excluded_ids = sorted(excl - ids)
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
    parser.add_argument("--resume", type=Path, help="Reuse a previous run's validated JSON cache")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--baseline", type=Path,
                        help="Optional baseline JSON sidecar path (default: crawler/outputs/baseline.json for default output)")
    parser.add_argument("--incremental", action="store_true",
                        help="Fast diff mode against existing output (skips unchanged ID ranges)")
    parser.add_argument("--delay", type=float, default=2.0, help="Global seconds between request starts (minimum 1)")
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=2,
                        metavar="1-6", help="Parallel range workers (default 2)")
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
    use_default_baseline = args.output.resolve() == DEFAULT_OUTPUT.resolve()
    baseline_path = args.baseline or (DEFAULT_BASELINE if use_default_baseline else None)
    baseline = load_baseline(args.output, baseline_path)
    mode = "incremental" if (args.incremental and baseline) else "full"
    crawler = Crawler(run_dir, args.delay, workers=args.workers, retries=args.retries, proxy=proxy)
    print(f"Run directory: {run_dir}", flush=True)
    print(f"Mode: {mode}" + (f" (baseline={len(baseline['ids'])} ids)" if baseline else " (cold start)"), flush=True)
    report = {
        "source": BASE,
        "filter": "disenchantable=yes",
        "mode": mode,
        "complete": False,
        "workers": args.workers,
        "requestInterval": args.delay,
        "retries": args.retries,
    }
    if proxy is not None:
        safe_proxy = sanitize_proxy(proxy)
        report["proxy"] = safe_proxy
        print(f"Proxy: {safe_proxy}", flush=True)
    try:
        ids = crawler.collect(baseline=baseline, incremental=args.incremental)
        timestamp = now.isoformat(timespec="seconds")
        atomic_write(run_dir / "items.unique.json", json.dumps(ids, indent=2) + "\n")
        atomic_write(args.output, render_lua(ids, timestamp))
        baseline_payload = json.dumps({
            "ids": ids,
            "excludedIds": crawler.last_excluded_ids,
            "generatedAt": timestamp,
        }, separators=(",", ":")) + "\n"
        atomic_write(run_dir / "baseline.json", baseline_payload)
        if baseline_path is not None:
            atomic_write(baseline_path, baseline_payload)
        report.update(complete=True, count=len(ids), generatedAt=timestamp)
        if baseline:
            old_set = set(baseline["ids"])
            new_set = set(ids)
            added = sorted(new_set - old_set)
            removed = sorted(old_set - new_set)
            report.update(addedCount=len(added), removedCount=len(removed))
            print(f"Diff vs baseline: +{len(added)} added, -{len(removed)} removed", flush=True)
        print(f"Published {len(ids)} IDs to {args.output}")
        return 0
    except (OSError, ValueError) as error:
        report["error"] = str(error)
        if crawler.last_http_error:
            report["httpError"] = crawler.last_http_error
        print(f"FAILED; existing addon data unchanged: {error}", file=sys.stderr)
        return 1
    finally:
        report["queries"] = sorted(crawler.report, key=lambda query: query["url"])
        atomic_write(run_dir / "report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    sys.exit(main())
